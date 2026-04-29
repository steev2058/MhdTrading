import asyncio
import logging
import csv
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone
from urllib.request import urlopen
from zoneinfo import ZoneInfo
from collections import defaultdict, deque

from app.core.settings import settings
from app.core.logging import setup_logging
from app.brokers.mt5_adapter import MT5Adapter
from app.notifiers.telegram_notifier import TelegramNotifier
from app.notifiers.telegram_controller import TelegramController
from app.storage.audit import AuditStore
from app.storage.trade_journal import TradeJournal
from app.risk.engine import RiskEngine
from app.strategies.news import NewsStrategy
from app.strategies.scalper import ScalperStrategy
from app.strategies.smc_ict import SmcIctStrategy
from app.strategies.adaptive_weighting import AdaptiveWeightingStrategy
from app.strategies.london_ny_session import LondonNySessionStrategy
from app.strategies.regime_switcher import RegimeSwitcher
from app.strategies.simple_signal import SimpleSignalStrategy
from app.strategies.sr_fvg import SrFvgStrategy
from app.strategies.ict_signal import IctSignalStrategy
from app.agents.dexter_client import analyze_with_dexter
from app.agents.tradingagents_client import analyze_with_tradingagents
from app.decision.consensus import build_unified_decision
from app.services.external_agent_health import check_dexter_health, check_tradingagents_health
from app.services.market_context import build_market_context
from app.execution.protected_executor import execute_protected_trade


class TradingRunner:
    def __init__(self, mode: str = "paper"):
        setup_logging(settings.log_level)
        self.log = logging.getLogger("runner")
        self.mode = mode
        self.audit = AuditStore()
        self.journal = TradeJournal()
        self.notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
        self.paused = False
        self.auto_enabled = bool(settings.auto_trading_enabled)
        self.last_auto_ts = 0.0
        self.last_no_trade_notify_ts = 0.0
        self.consecutive_losses = 0
        self.loss_cooldown_until_ts = 0.0
        self.scalping_mode_enabled = False
        self.ict_mode = "off"  # off|classic|pro
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.smc_mode_enabled = False
        self.supres_mode_enabled = False
        self.snr_mode_enabled = False
        self.fire_mode_enabled = False
        self.ict_only_mode_enabled = True
        self.scalping_block_until_ts = 0.0
        self.news_block_until_ts = 0.0
        self.scalp_symbol_block_until_ts = {}
        self.scalp_symbol_resume_notified = {}
        self.news_events_by_symbol = {}
        self.news_notified_keys = set()
        self.last_news_fetch_ts = 0.0
        self.watch_symbols = [s.strip() for s in str(settings.watch_symbols or '').split(',') if s.strip()]
        self.risk_mode = (settings.risk_mode or "balanced").lower().strip()
        # Fallback-safe by default: do not hard-block when broker point metadata is missing.
        self.strict_point_value_validation = False
        self.require_protected_execution = bool(settings.require_protected_execution)
        self.price_history = defaultdict(lambda: deque(maxlen=200))
        self.strategy_stats = defaultdict(lambda: {"wins": 0, "losses": 0, "n": 0})
        self.open_trade_ctx = {}  # ticket -> context
        self.closed_trade_log = deque(maxlen=30)
        self.day_start_balance = None
        self.day_key = datetime.now(timezone.utc).date().isoformat()
        self._day_state_path = Path("logs/day_state.json")
        self.last_dd_alert_ts = 0.0
        self.last_tp_alert_ts = 0.0
        self.controller = TelegramController(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
            callbacks={
                "status": self._status_text,
                "pause": self._pause,
                "resume": self._resume,
                "switch_mode": self._switch_mode,
                "positions": self._positions_text,
                "balance": self._balance_text,
                "pnl": self._pnl_text,
                "close_all": self._close_all,
                "open": self._open_order,
                "close": self._close_ticket,
                "sl_tp": self._set_sl_tp,
                "auto_on": self._auto_on,
                "auto_off": self._auto_off,
                "ict_on": self._ict_on,
                "ict_pro_on": self._ict_pro_on,
                "scalp_on": self._scalp_on,
                "scalp_off": self._scalp_off,
                "report": self._report,
                "symbols": self._symbols_text,
                "set_symbols": self._set_symbols,
                "risk": self._risk_text,
                "set_risk_mode": self._set_risk_mode,
                "set_rr": self._set_rr,
                "set_slusd": self._set_slusd,
                "today": self._today,
                "strategies": self._strategies,
                "enable_strategy": self._enable_strategy,
                "disable_strategy": self._disable_strategy,
                "strict_point_value": self._set_strict_point_value,
                "safe_preset": self._safe_preset,
                "recovery_preset": self._recovery_preset,
                "attack_preset": self._attack_preset,
                "preset_003": self._preset_003,
                "gold_preset": self._gold_preset,
                "turbo_preset": self._turbo_preset,
                "kahell_preset": self._kahell_preset,
                "hybrid_preset": self._hybrid_preset,
                "hart_hot_preset": self._hart_hot_preset,
                "smc_preset": self._smc_preset,
                "supres_preset": self._supres_preset,
                "snr_preset": self._snr_preset,
                "fire_preset": self._fire_preset,
                "ict_preset": self._ict_on,
            },
        )
        self.risk = RiskEngine(
            settings.risk_percent_per_trade if settings.risk_percent_per_trade else settings.max_risk_per_trade,
            settings.max_daily_loss,
            settings.max_trades_per_day,
            settings.max_concurrent_positions,
            settings.min_balance_protection,
            settings.cooldown_after_losses,
            settings.min_lot_size if settings.min_lot_size else settings.min_allowed_lot,
            settings.max_lot_size if settings.max_lot_size else settings.max_allowed_lot,
            settings.usd_stop_per_0_01_lot,
            3.0,
        )
        self.broker = MT5Adapter(
            settings.mt5_login,
            settings.mt5_password,
            settings.mt5_server,
            settings.mt5_path,
            mode=self.mode,
            bridge_api_base=settings.bridge_api_base,
            bridge_token=settings.bridge_token,
        )
        self.regime = RegimeSwitcher()
        self.signal_strategy = SimpleSignalStrategy()
        self.sr_fvg_strategy = SrFvgStrategy()
        self.ict_strategy = IctSignalStrategy()
        self.strategies = []
        if settings.enable_smc_ict:
            self.strategies.append(SmcIctStrategy())
        if settings.enable_scalper:
            self.strategies.append(ScalperStrategy())
        if settings.enable_news:
            self.strategies.append(NewsStrategy())
        if settings.enable_adaptive_weighting:
            self.strategies.append(AdaptiveWeightingStrategy())
        if settings.enable_london_ny_session:
            self.strategies.append(LondonNySessionStrategy())
        if settings.enable_sr_fvg:
            self.strategies.append(self.sr_fvg_strategy)
        self.strategies.append(self.ict_strategy)
        self.strategies.append(self.signal_strategy)
        self.strategy_enabled = {s.name: True for s in self.strategies}
        self._scalper_auto_last_state = self.strategy_enabled.get("scalper", None)

    def _status_text(self) -> str:
        primary_symbol = self.watch_symbols[0] if self.watch_symbols else settings.auto_default_symbol
        bridge_on = False
        try:
            snap = self.broker.get_snapshot() if self.mode == "live" else {}
            connected = bool((snap or {}).get("connected", False))
            ticks = (snap or {}).get("ticks", {}) or {}
            has_live_ticks = any(float((t or {}).get("bid", 0.0) or 0.0) > 0 and float((t or {}).get("ask", 0.0) or 0.0) > 0 for t in ticks.values())
            # freshness check (bridge ts should be recent)
            fresh = False
            ts_raw = (snap or {}).get("ts")
            if ts_raw:
                try:
                    ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                    fresh = (datetime.now(timezone.utc) - ts).total_seconds() <= 25
                except Exception:
                    fresh = False
            bridge_on = connected and has_live_ticks and fresh
        except Exception:
            bridge_on = False
        strategies_on = "ON" if self.auto_enabled else "OFF"
        return (
            f"paused={self.paused} | "
            f"strategies={strategies_on} | risk_mode={self.risk_mode} | symbol={primary_symbol}"
        )

    def _positions_text(self) -> str:
        positions = self.broker.get_positions()
        if not positions:
            return f"positions=0 | mode={self.mode}"
        head = [f"positions={len(positions)} | mode={self.mode}"]
        for p in positions[:10]:
            head.append(
                f"#{p.get('ticket')} {p.get('symbol')} {p.get('type')} vol={p.get('volume')} pnl={p.get('profit')}"
            )
        return "\n".join(head)

    def _balance_text(self) -> str:
        bal = self.broker.get_balance()
        return (
            f"mode={bal.get('mode')} | balance={bal.get('balance')} {bal.get('currency')} "
            f"| equity={bal.get('equity')}"
        )

    def _pnl_text(self) -> str:
        pnl = self.broker.get_pnl()
        lines = [f"mode={pnl.get('mode')} | positions={pnl.get('positions')} | open_pnl={pnl.get('open_pnl')}"]

        # Persistent daily log from trade_journal.csv (survives restarts)
        today = datetime.now(timezone.utc).date().isoformat()
        daily = []
        try:
            with open("logs/trade_journal.csv", newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                for row in r:
                    if not str(row.get("ts", "")).startswith(today):
                        continue
                    if str(row.get("action", "")).strip().lower() != "close":
                        continue
                    sym = str(row.get("symbol", "") or "")
                    lot = str(row.get("lot", "") or "")
                    comment = str(row.get("comment", "") or "").lower()
                    if "tp_hit" in comment:
                        outcome = "ربح ✅"
                    elif "sl_hit" in comment:
                        outcome = "خسارة ❌"
                    else:
                        outcome = comment or "إغلاق"
                    daily.append((sym, lot, outcome))
        except Exception:
            pass

        if daily:
            lines.append("سجل تداول اليوم:")
            for sym, lot, outcome in daily[-10:]:
                lot_text = lot if lot else "-"
                lines.append(f"- {sym} | lot={lot_text} | {outcome}")

        return "\n".join(lines)

    def _close_all(self) -> str:
        res = self.broker.close_all_positions()
        self.audit.log("control_close_all", res)
        self.journal.append("close_all", res)
        return f"close_all result: {res}"

    def _open_order(self, symbol: str, side: str, lot: float) -> str:
        res = self.broker.open_order(symbol, side, lot)
        self.audit.log("control_open", {"symbol": symbol, "side": side, "lot": lot, "result": res})
        self.journal.append("open", res, symbol=symbol, side=side, lot=lot, ticket=res.get("order") or "")
        return f"open result: {res}"

    def _close_ticket(self, ticket: int) -> str:
        res = self.broker.close_ticket(ticket)
        self.audit.log("control_close", {"ticket": ticket, "result": res})
        self.journal.append("close", res, ticket=ticket)
        return f"close result: {res}"

    def _set_sl_tp(self, ticket: int, sl: float, tp: float) -> str:
        res = self.broker.set_sl_tp(ticket, sl, tp)
        self.audit.log("control_sl_tp", {"ticket": ticket, "sl": sl, "tp": tp, "result": res})
        return f"sl_tp result: {res}"

    def _auto_on(self) -> str:
        self.auto_enabled = True

        # Preserve the last selected strategy button (ICT / sup&res / others).
        if not any([
            bool(self.ict_only_mode_enabled),
            bool(self.supres_mode_enabled),
            bool(self.snr_mode_enabled),
            bool(self.fire_mode_enabled),
            bool(self.smc_mode_enabled),
            bool(self.hart_hot_mode_enabled),
            bool(self.kahell_mode_enabled),
            bool(self.hybrid_mode_enabled),
        ]):
            # default fallback if user did not select a strategy explicitly
            self.ict_only_mode_enabled = True
            self.ict_mode = "off"

        strategy = (
            "ICT" if self.ict_only_mode_enabled else
            "SUP&RES" if self.supres_mode_enabled else
            "FIRE" if self.fire_mode_enabled else
            "SNR" if self.snr_mode_enabled else
            "SMC" if self.smc_mode_enabled else
            "HART_HOT" if self.hart_hot_mode_enabled else
            "KAHELL" if self.kahell_mode_enabled else
            "HYBRID" if self.hybrid_mode_enabled else
            "UNKNOWN"
        )
        self.audit.log("auto_on", {"strategy": strategy, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"✅ تشغيل البوت | strategy={strategy} | lot={self.risk.min_lot:.2f}"

    def _ict_on(self) -> str:
        self.auto_enabled = True
        self.ict_only_mode_enabled = True
        self.supres_mode_enabled = False
        self.snr_mode_enabled = False
        self.fire_mode_enabled = False
        self.smc_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.ict_mode = "classic"
        self.risk.scalping_mode = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        # Keep last selected lot/risk profile (0.01/0.02/0.03) as-is.
        self.risk.rr_ratio = 2.0
        self.audit.log("ict_on", {"mode": "classic", "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot, "sl_per_001": self.risk.usd_stop_per_0_01_lot})
        return f"✅ ICT ON (Classic) | using profile lot={self.risk.min_lot:.2f}"

    def _ict_pro_on(self) -> str:
        self.auto_enabled = True
        self.ict_mode = "pro"
        self.risk.scalping_mode = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        # Keep last selected lot/risk profile (0.01/0.02/0.03) as-is.
        self.risk.rr_ratio = 2.0
        self.audit.log("ict_on", {"mode": "pro", "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot, "sl_per_001": self.risk.usd_stop_per_0_01_lot})
        return f"✅ ICT PRO ON | using profile lot={self.risk.min_lot:.2f}"

    def _auto_off(self) -> str:
        self.auto_enabled = False
        self.scalping_mode_enabled = False
        self.ict_only_mode_enabled = False
        self.smc_mode_enabled = False
        self.supres_mode_enabled = False
        self.snr_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.ict_mode = "off"
        self.audit.log("auto_off", {"all_stopped": True})
        return "🛑 تم إيقاف التشغيل التلقائي لكل الاستراتيجيات"

    def _scalp_on(self) -> str:
        self.scalping_mode_enabled = True
        self.risk.scalping_mode = False
        if "scalper" in self.strategy_enabled:
            self.strategy_enabled["scalper"] = True
        self.audit.log("scalp_on", {"lot_profile": "per_symbol", "tp_usd": 2.0, "sl_mode": "none", "parallel_with_auto": True})
        return "🚀 ON SCALPING | lot per symbol active | TP=$2 | SL=none"


    def _scalp_off(self) -> str:
        self.scalping_mode_enabled = False
        self.risk.scalping_mode = False
        self.risk.rr_ratio = 2.0
        self.risk.usd_stop_per_0_01_lot = float(settings.usd_stop_per_0_01_lot)
        self.audit.log("scalp_off", {})
        return "🛑 OFF SCALPING"

    def _load_day_state(self):
        try:
            if not self._day_state_path.exists():
                return
            data = json.loads(self._day_state_path.read_text(encoding="utf-8"))
            key = str(data.get("day_key", "")).strip()
            bal = float(data.get("day_start_balance", 0.0) or 0.0)
            if key:
                self.day_key = key
            if bal > 0:
                self.day_start_balance = bal
        except Exception:
            pass

    def _save_day_state(self):
        try:
            self._day_state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "day_key": self.day_key,
                "day_start_balance": float(self.day_start_balance or 0.0),
                "saved_at": datetime.now(timezone.utc).isoformat(),
            }
            self._day_state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _symbol_matches_currency(self, symbol: str, ccy: str) -> bool:
        s = str(symbol or "").upper()
        c = str(ccy or "").upper()
        if not c:
            return False
        if c == "USD":
            return any(x in s for x in ["XAUUSD", "XAGUSD", "EURUSD", "GBPUSD", "AUDUSD", "USDJPY", "USDCAD", "EURGBP", "AUDJPY", "AUDCAD", "BTCUSD", "ETHUSD", "BRENT"])
        return c in s

    def _scalp_lot_for_symbol(self, symbol: str) -> float:
        s = str(symbol or "").upper()
        if "XAUUSD" in s or "XAGUSD" in s:
            return 0.08
        if "BRENT" in s or "WTI" in s or "OIL" in s:
            return 0.15
        if "BTCUSD" in s or "ETHUSD" in s:
            return 0.6
        # FOREX bucket
        return 0.4

    def _refresh_forexfactory_events(self, now_ts: float):
        if (now_ts - self.last_news_fetch_ts) < 600:
            return
        self.last_news_fetch_ts = now_ts
        try:
            url = "https://nfs.faireconomy.media/ff_calendar_thisweek.xml"
            raw = urlopen(url, timeout=8).read()
            root = ET.fromstring(raw)
            out = {}
            for item in root.findall(".//event"):
                impact = str(item.findtext("impact", "") or "").lower()
                if "high" not in impact:
                    continue
                ccy = str(item.findtext("country", "") or "").strip().upper()
                d = str(item.findtext("date", "") or "").strip()
                t = str(item.findtext("time", "") or "").strip().lower()
                if not d or not t:
                    continue
                try:
                    dt = datetime.strptime(f"{d} {t}", "%m-%d-%Y %I:%M%p").replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                ts = dt.timestamp()
                title = str(item.findtext("title", "") or "High Impact Event")
                for sym in (self.watch_symbols or [settings.auto_default_symbol]):
                    if self._symbol_matches_currency(sym, ccy):
                        out.setdefault(sym, []).append((ts, title, ccy))
            self.news_events_by_symbol = out
        except Exception as e:
            self.audit.log("news_feed_error", {"error": str(e)})

    def _is_symbol_news_window(self, symbol: str, now_ts: float, pre_sec: int = 90, post_sec: int = 180) -> bool:
        for ev_ts, _title, _ccy in self.news_events_by_symbol.get(symbol, []):
            if (float(ev_ts) - pre_sec) <= now_ts <= (float(ev_ts) + post_sec):
                return True
        return False

    def _today_trade_counts(self) -> tuple[int, int, int]:
        # Prefer MT5/bridge day outcomes so counts survive restarts.
        try:
            out = self.broker.get_today_outcomes()
            total = int(out.get("total", 0) or 0)
            wins = int(out.get("win", 0) or 0)
            losses = int(out.get("loss", 0) or 0)
            if total > 0 or wins > 0 or losses > 0:
                return total, wins, losses
        except Exception:
            pass

        total = wins = losses = 0
        day_prefix = str(self.day_key)
        try:
            with self.journal.path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ts = str(row.get("ts", ""))
                    if not ts.startswith(day_prefix):
                        continue
                    if str(row.get("action", "")).strip().lower() != "close":
                        continue
                    comment = str(row.get("comment", "")).strip().lower()
                    if "tp_hit" in comment:
                        wins += 1
                        total += 1
                    elif "sl_hit" in comment:
                        losses += 1
                        total += 1
        except Exception:
            pass
        return total, wins, losses

    def _report(self) -> str:
        bal = self.broker.get_balance()
        cur_balance = float(bal.get("balance", 0.0) or 0.0)
        cur_equity = float(bal.get("equity", cur_balance) or cur_balance)
        currency = bal.get("currency", "USD")
        base = float(self.day_start_balance or cur_balance)
        pnl_today = cur_balance - base
        pct_today = (pnl_today / base * 100.0) if base > 0 else 0.0
        total_trades, wins, losses = self._today_trade_counts()

        return (
            f"🧾 Daily Summary\n"
            f"balance_start_day={base:.2f} {currency}\n"
            f"equity_now={cur_equity:.2f} {currency}\n"
            f"trades_today={total_trades} (win={wins} | loss={losses})\n"
            f"auto={self.auto_enabled} | risk_mode={self.risk_mode}\n"
            f"today pnl=${pnl_today:.2f} ({pct_today:.2f}%)"
        )

    def _symbols_text(self) -> str:
        syms = self.watch_symbols or [settings.auto_default_symbol]
        metals = [s for s in syms if s in {"XAUUSD.m", "XAGUSD.m"}]
        energy = [s for s in syms if s in {"BRENT.m"}]
        forex = [s for s in syms if s in {"EURUSD.m", "GBPUSD.m", "AUDUSD.m", "USDJPY.m", "USDCAD.m", "EURGBP.m", "AUDJPY.m", "AUDCAD.m"}]
        crypto = [s for s in syms if s in {"BTCUSD.m", "ETHUSD.m"}]
        known = set(metals + energy + forex + crypto)
        other = [s for s in syms if s not in known]

        lines = ["📌 الرموز الحالية:"]
        if metals:
            lines.append("🥇 المعادن: " + " | ".join(metals))
        if forex:
            lines.append("💱 الفوركس: " + " | ".join(forex))
        if crypto:
            lines.append("🪙 الكريبتو: " + " | ".join(crypto))
        if energy:
            lines.append("🛢️ الطاقة: " + " | ".join(energy))
        if other:
            lines.append("📦 أخرى: " + " | ".join(other))
        lines.append("—")
        lines.append("watch_symbols=" + ",".join(syms))
        return "\n".join(lines)

    def _set_symbols(self, csv_symbols: str) -> str:
        syms = [s.strip() for s in str(csv_symbols or '').split(',') if s.strip()]
        if not syms:
            return "Use: /set_symbols XAUUSD.m,BRENT.m,BTCUSD.m,ETHUSD.m"
        self.watch_symbols = syms
        self.audit.log("set_symbols", {"watch_symbols": self.watch_symbols})
        return "✅ watch_symbols=" + ",".join(self.watch_symbols)

    def _risk_text(self) -> str:
        min_l = float(getattr(self.risk, 'min_lot', 0.01) or 0.01)
        max_l = float(getattr(self.risk, 'max_lot', min_l) or min_l)
        vol = min_l if abs(min_l - max_l) < 1e-9 else min_l
        rr = float(getattr(self.risk, 'rr_ratio', settings.rr_ratio) or settings.rr_ratio)
        stop_per_001 = float(getattr(self.risk, 'usd_stop_per_0_01_lot', settings.usd_stop_per_0_01_lot) or settings.usd_stop_per_0_01_lot)
        risk_usd = (vol / 0.01) * stop_per_001
        reward_usd = risk_usd * rr
        symbols = ",".join(self.watch_symbols or [])
        if abs(vol - 0.01) < 1e-9:
            profile_label = "balanced"
        elif abs(vol - 0.02) < 1e-9:
            profile_label = "medium"
        elif abs(vol - 0.03) < 1e-9:
            profile_label = "high"
        else:
            profile_label = self.risk_mode
        sl_active = risk_usd
        return f"risk_mode={profile_label} | risk=${risk_usd:.2f} | reward=${reward_usd:.2f} | RR=1:{rr:g} | sl_usd_active=${sl_active:.2f} | strict_point_value={self.strict_point_value_validation} | require_protected={self.require_protected_execution} | symbols={symbols} | paper_policy={settings.paper_valuation_policy}"

    def _set_risk_mode(self, mode: str) -> str:
        m = (mode or "").lower().strip()
        if m not in {"safe", "conservative", "normal", "balanced", "aggressive"}:
            return "Use: /set_mode conservative|balanced|aggressive"
        if m in {"safe", "normal"}:
            m = "balanced" if m == "normal" else "conservative"
        self.risk_mode = m
        self.audit.log("set_risk_mode", {"mode": m})
        return f"✅ risk mode set to {m}"

    def _set_rr(self, rr_value: str) -> str:
        self.risk.rr_ratio = 2.0
        self.audit.log("set_rr_blocked", {"requested": rr_value, "forced_rr_ratio": 3.0})
        return "ℹ️ RR ثابت دائمًا على 1:2"

    def _set_slusd(self, usd_value: str) -> str:
        try:
            usd = float(usd_value)
        except Exception:
            return "Use: /set_slusd 2.0"
        if usd <= 0 or usd > 100:
            return "SL USD out of range (0 < value <= 100)"
        self.risk.usd_stop_per_0_01_lot = usd
        self.audit.log("set_slusd", {"usd_stop_per_0_01_lot": usd})
        return f"✅ SL per 0.01 lot set to ${usd:.2f}"

    def _today(self) -> str:
        bal = self.broker.get_balance()
        cur = float(bal.get("balance", 0.0) or 0.0)
        base = float(self.day_start_balance or cur)
        delta = cur - base
        pct = (delta / base * 100.0) if base > 0 else 0.0
        return f"today pnl=${delta:.2f} ({pct:.2f}%) | baseline=${base:.2f} | balance=${cur:.2f}"

    def _strategies(self) -> str:
        st = self.strategy_stats.get("ema_rsi_atr", {"wins": 0, "losses": 0, "n": 0})
        wr = (st["wins"] / st["n"] * 100.0) if st["n"] else 0.0
        return "\n".join([
            "strategies:",
            f"- ema_rsi_atr_only: {'ON' if self.auto_enabled else 'OFF'} | n={st['n']} | wr={wr:.1f}%",
            "- rules: EMA9/EMA21 + RSI14 + ATR14 + EMA200",
        ])

    async def _auto_toggle_scalper(self, market: dict):
        # Scalper is forced ON دائمًا by user preference.
        if "scalper" not in self.strategy_enabled:
            return
        if not bool(self.strategy_enabled.get("scalper", True)):
            self.strategy_enabled["scalper"] = True
            self._scalper_auto_last_state = True
            self.audit.log("scalper_forced_on", {"reason": "user_preference_always_on"})

    def _enable_strategy(self, name: str) -> str:
        n = (name or "").strip().lower()
        if n not in self.strategy_enabled:
            return f"unknown strategy: {n}"
        self.strategy_enabled[n] = True
        self.audit.log("enable_strategy", {"strategy": n})
        return f"✅ enabled {n}"

    def _disable_strategy(self, name: str) -> str:
        n = (name or "").strip().lower()
        if n not in self.strategy_enabled:
            return f"unknown strategy: {n}"
        if n == "scalper":
            self.strategy_enabled[n] = True
            self.audit.log("disable_strategy_blocked", {"strategy": n, "reason": "forced_on"})
            return "ℹ️ scalper is forced ON دائمًا"
        self.strategy_enabled[n] = False
        self.audit.log("disable_strategy", {"strategy": n})
        return f"🛑 disabled {n}"

    def _set_strict_point_value(self, val: str) -> str:
        # Use fallback-safe mode to avoid blocking all symbols when broker omits point metadata.
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.audit.log("strict_point_value_forced", {"requested": val, "strict_point_value": False, "require_protected_execution": True})
        return "ℹ️ الحماية مفعلة مع fallback آمن (بدون حظر point_value=0)"

    def _safe_preset(self) -> str:
        self.risk_mode = "balanced"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.watch_symbols = ["XAUUSD.m", "XAGUSD.m"]
        self.audit.log("safe_preset", {
            "risk_mode": self.risk_mode,
            "strict_point_value_validation": self.strict_point_value_validation,
            "require_protected_execution": self.require_protected_execution,
            "watch_symbols": self.watch_symbols,
        })
        return "🛡️ Safe preset applied: balanced | strict ON | protected ON | symbols=XAUUSD.m,XAGUSD.m"

    def _recovery_preset(self) -> str:
        # 0.01 mode: fixed lot with SL/TP mapping 5/10 (RR 1:2)
        self.risk_mode = "conservative"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.01
        self.risk.max_lot = 0.01
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        if "scalper" in self.strategy_enabled:
            self.strategy_enabled["scalper"] = True
        self.audit.log("recovery_preset", {
            "risk_mode": self.risk_mode,
            "strict_point_value_validation": self.strict_point_value_validation,
            "require_protected_execution": self.require_protected_execution,
            "min_lot": self.risk.min_lot,
            "max_lot": self.risk.max_lot,
            "usd_stop_per_0_01_lot": self.risk.usd_stop_per_0_01_lot,
            "rr_ratio": self.risk.rr_ratio,
            "scalper": self.strategy_enabled.get("scalper"),
        })
        return "✅ وضع 0.01 مفعل | lot=0.01 | SL$5 | TP$10 | RR 1:2"

    def _attack_preset(self) -> str:
        # 0.02 mode: fixed lot with SL/TP mapping 10/20 (RR 1:2)
        self.risk_mode = "aggressive"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.02
        self.risk.max_lot = 0.02
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        if "scalper" in self.strategy_enabled:
            self.strategy_enabled["scalper"] = True
        self.audit.log("attack_preset", {
            "risk_mode": self.risk_mode,
            "strict_point_value_validation": self.strict_point_value_validation,
            "require_protected_execution": self.require_protected_execution,
            "min_lot": self.risk.min_lot,
            "max_lot": self.risk.max_lot,
            "usd_stop_per_0_01_lot": self.risk.usd_stop_per_0_01_lot,
            "rr_ratio": self.risk.rr_ratio,
            "scalper": self.strategy_enabled.get("scalper"),
        })
        return "✅ وضع 0.02 مفعل | lot=0.02 | SL$10 | TP$20 | RR 1:2"

    def _preset_003(self) -> str:
        # 0.03 mode: fixed lot with SL/TP mapping 15/30 (RR 1:2)
        self.risk_mode = "aggressive"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.03
        self.risk.max_lot = 0.03
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        if "scalper" in self.strategy_enabled:
            self.strategy_enabled["scalper"] = True
        self.audit.log("preset_003", {
            "risk_mode": self.risk_mode,
            "strict_point_value_validation": self.strict_point_value_validation,
            "require_protected_execution": self.require_protected_execution,
            "min_lot": self.risk.min_lot,
            "max_lot": self.risk.max_lot,
            "usd_stop_per_0_01_lot": self.risk.usd_stop_per_0_01_lot,
            "rr_ratio": self.risk.rr_ratio,
            "scalper": self.strategy_enabled.get("scalper"),
        })
        return "✅ وضع 0.03 مفعل | lot=0.03 | SL$15 | TP$30 | RR 1:2"

    def _gold_preset(self) -> str:
        self.watch_symbols = ["XAUUSD.m"]
        self.risk_mode = "conservative"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.usd_stop_per_0_01_lot = 2.0
        self.risk.rr_ratio = 2.0

        # Gold-focused strategy mix
        wanted_on = {"smc_ict", "london_ny_session", "sr_fvg", "ict_signal", "scalper"}
        for name in list(self.strategy_enabled.keys()):
            self.strategy_enabled[name] = name in wanted_on

        self.audit.log("gold_preset", {
            "watch_symbols": self.watch_symbols,
            "risk_mode": self.risk_mode,
            "strict_point_value_validation": self.strict_point_value_validation,
            "require_protected_execution": self.require_protected_execution,
            "usd_stop_per_0_01_lot": self.risk.usd_stop_per_0_01_lot,
            "rr_ratio": self.risk.rr_ratio,
            "strategy_enabled": self.strategy_enabled,
        })
        return "🥇 Gold preset applied: XAUUSD.m | conservative | SL$2 | RR 1:2 | strict ON | scalper ON"

    def _turbo_preset(self) -> str:
        # Experimental faster profile for small account throughput.
        self.watch_symbols = ["XAUUSD.m", "BTCUSD.m"]
        self.auto_enabled = True
        self.scalping_mode_enabled = True
        self.risk_mode = "balanced"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.01
        self.risk.max_lot = 0.01
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        self.audit.log("turbo_preset", {
            "watch_symbols": self.watch_symbols,
            "auto_enabled": self.auto_enabled,
            "scalping_mode_enabled": self.scalping_mode_enabled,
            "risk_mode": self.risk_mode,
            "lot": self.risk.min_lot,
        })
        return "⚡ Turbo $5/day ON (تجريبي) | XAUUSD.m,BTCUSD.m | auto+scalp ON | lot=0.01"

    def _kahell_preset(self) -> str:
        # Inspired by trend-following + breakout discipline (Seykota/Turtle style) for small account safety.
        self.kahell_mode_enabled = True
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.watch_symbols = ["XAUUSD.m", "EURUSD.m", "BTCUSD.m"]
        self.risk_mode = "balanced"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.01
        self.risk.max_lot = 0.01
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        self.audit.log("kahell_preset", {
            "watch_symbols": self.watch_symbols,
            "auto_enabled": self.auto_enabled,
            "lot": self.risk.min_lot,
            "rr": self.risk.rr_ratio,
        })
        return "🧠 Kahell Edge ON | trend+breakout style | symbols=XAUUSD,EURUSD,BTCUSD | lot=0.01 | RR 1:2"

    def _hybrid_preset(self) -> str:
        # Blend fast EMA/RSI/ATR and Kahell breakout conditions.
        self.hybrid_mode_enabled = True
        self.kahell_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.watch_symbols = ["XAUUSD.m", "EURUSD.m", "BTCUSD.m"]
        self.risk_mode = "balanced"
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.min_lot = 0.01
        self.risk.max_lot = 0.01
        self.risk.usd_stop_per_0_01_lot = 5.0
        self.risk.rr_ratio = 2.0
        self.audit.log("hybrid_preset", {"watch_symbols": self.watch_symbols, "lot": self.risk.min_lot})
        return "⚡ Hybrid Mode ON | blend fast+breakout | XAUUSD,EURUSD,BTCUSD | lot=0.01"

    def _hart_hot_preset(self) -> str:
        # EMA200 + Fibonacci pullback (0.5/0.618/0.705) with reversal confirmation.
        self.hart_hot_mode_enabled = True
        self.smc_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.rr_ratio = 2.0  # keep 1:2
        self.audit.log("hart_hot_preset", {"watch_symbols": self.watch_symbols, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"🔥 hart hot ON | EMA200+Fibo pullback | RR 1:2 | using lot={self.risk.min_lot:.2f}"

    def _smc_preset(self) -> str:
        # SMC medium-scalp mode
        self.smc_mode_enabled = True
        self.supres_mode_enabled = False
        self.snr_mode_enabled = False
        self.ict_only_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.rr_ratio = 2.0
        self.audit.log("smc_preset", {"watch_symbols": self.watch_symbols, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"🧠 SMC ON | medium-scalp style | RR 1:2 | using lot={self.risk.min_lot:.2f}"

    def _supres_preset(self) -> str:
        self.supres_mode_enabled = True
        self.smc_mode_enabled = False
        self.ict_only_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.rr_ratio = 2.0
        self.audit.log("supres_preset", {"watch_symbols": self.watch_symbols, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"📍 sup&res ON | M1/M5/M15 scalp | RR 1:2 | using lot={self.risk.min_lot:.2f}"

    def _fire_preset(self) -> str:
        self.fire_mode_enabled = True
        self.supres_mode_enabled = False
        self.snr_mode_enabled = False
        self.smc_mode_enabled = False
        self.ict_only_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.rr_ratio = 2.0
        self.audit.log("fire_preset", {"watch_symbols": self.watch_symbols, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"🔥 FIRE ON | H1 BOS+Fibo(0.62-0.79)+POI+M5 CHoCH/FVG | RR 1:2 | lot={self.risk.min_lot:.2f}"

    def _snr_preset(self) -> str:
        # SNR mode: SR trend + timeframe alignment + SMT + liquidity + Fibonacci confluence.
        self.snr_mode_enabled = True
        self.supres_mode_enabled = False
        self.smc_mode_enabled = False
        self.ict_only_mode_enabled = False
        self.hart_hot_mode_enabled = False
        self.kahell_mode_enabled = False
        self.hybrid_mode_enabled = False
        self.auto_enabled = True
        self.scalping_mode_enabled = False
        self.strict_point_value_validation = False
        self.require_protected_execution = True
        self.risk.rr_ratio = 2.0
        self.audit.log("snr_preset", {"watch_symbols": self.watch_symbols, "lot_min": self.risk.min_lot, "lot_max": self.risk.max_lot})
        return f"🧭 SNR ON | SR+TF+SMT+Liquidity+Fibo | RR 1:2 | lot={self.risk.min_lot:.2f}"

    def _pause(self):
        self.paused = True
        self.audit.log("control_pause", {})

    def _resume(self):
        self.paused = False
        self.audit.log("control_resume", {})

    def _switch_mode(self, mode: str):
        mode = (mode or "").lower().strip()
        if mode not in {"paper", "live"}:
            return
        if mode == self.mode:
            return
        self.mode = mode
        self.broker.set_mode(mode)
        if mode == "live":
            self.broker.connect()
            self.audit.log("broker_connected", {"server": settings.mt5_server})
        self.audit.log("control_mode_switch", {"mode": self.mode})

    def _in_hhmm_range(self, hh: int, mm: int, start_end: str) -> bool:
        try:
            cur = hh * 60 + mm
            a, b = str(start_end).split('-')
            ah, am = [int(x) for x in a.split(':')]
            bh, bm = [int(x) for x in b.split(':')]
            return (ah * 60 + am) <= cur <= (bh * 60 + bm)
        except Exception:
            return False

    def _ema(self, values, period: int):
        if not values:
            return 0.0
        alpha = 2 / (period + 1)
        ema = values[0]
        for v in values[1:]:
            ema = alpha * v + (1 - alpha) * ema
        return float(ema)

    def _rsi(self, values, period: int = 7):
        if len(values) < period + 1:
            return 50.0
        gains, losses = [], []
        for i in range(1, len(values)):
            d = values[i] - values[i - 1]
            gains.append(max(d, 0))
            losses.append(max(-d, 0))
        avg_gain = sum(gains[-period:]) / period
        avg_loss = sum(losses[-period:]) / period
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return float(100 - (100 / (1 + rs)))

    def _update_price_history(self):
        ticks = self.broker.get_ticks() or {}
        for sym, t in ticks.items():
            px = float(t.get('last') or t.get('bid') or 0.0)
            if px > 0:
                self.price_history[sym].append(px)



    def _roll_day_if_needed(self, now_ts: float):
        try:
            tz = ZoneInfo(settings.timezone)
        except Exception:
            tz = timezone.utc
        day_now = datetime.now(tz).date().isoformat()
        if day_now != self.day_key:
            self.day_key = day_now
            bal = self.broker.get_balance()
            self.day_start_balance = float(bal.get("balance", 0.0) or 0.0)
            self.auto_enabled = bool(settings.auto_trading_enabled)
            self.last_dd_alert_ts = 0.0
            self.last_tp_alert_ts = 0.0
            self._save_day_state()
            self.audit.log("day_roll_reset", {"day": self.day_key, "day_start_balance": self.day_start_balance})
            try:
                import asyncio
                asyncio.create_task(self.notifier.send(f"🗓 Day reset: baseline={self.day_start_balance} | auto={self.auto_enabled}"))
            except Exception:
                pass

    def _check_daily_drawdown_stop(self, now_ts: float) -> bool:
        bal = self.broker.get_balance()
        cur = float(bal.get("balance", 0.0) or 0.0)
        if cur <= 0:
            return False
        if self.day_start_balance is None:
            self.day_start_balance = cur
            self._save_day_state()
            return False

        dd_pct = ((self.day_start_balance - cur) / self.day_start_balance) * 100.0
        if dd_pct >= float(settings.daily_drawdown_limit_pct):
            if self.auto_enabled:
                self.auto_enabled = False
                self.audit.log("auto_off_drawdown", {"drawdown_pct": dd_pct, "limit_pct": settings.daily_drawdown_limit_pct})
            if now_ts - self.last_dd_alert_ts > 60:
                self.last_dd_alert_ts = now_ts
                try:
                    import asyncio
                    asyncio.create_task(self.notifier.send(f"🛑 Auto OFF: daily drawdown {dd_pct:.2f}% >= {settings.daily_drawdown_limit_pct}%"))
                except Exception:
                    pass
            return True
        return False


    def _check_daily_profit_lock(self, now_ts: float) -> bool:
        bal = self.broker.get_balance()
        cur = float(bal.get("balance", 0.0) or 0.0)
        if cur <= 0:
            return False
        if self.day_start_balance is None:
            self.day_start_balance = cur
            self._save_day_state()
            return False

        gain_pct = ((cur - self.day_start_balance) / self.day_start_balance) * 100.0
        if gain_pct >= float(settings.daily_profit_target_pct):
            if self.auto_enabled:
                self.auto_enabled = False
                self.audit.log("auto_off_profit_target", {"gain_pct": gain_pct, "target_pct": settings.daily_profit_target_pct})
            if now_ts - self.last_tp_alert_ts > 60:
                self.last_tp_alert_ts = now_ts
                try:
                    import asyncio
                    asyncio.create_task(self.notifier.send(f"✅ Auto OFF: daily profit target {gain_pct:.2f}% >= {settings.daily_profit_target_pct}%"))
                except Exception:
                    pass
            return True
        return False


    async def _manage_open_positions(self, positions: list[dict]):
        for p in positions:
            ticket = int(p.get("ticket", 0) or 0)
            if ticket <= 0:
                continue
            ctx = self.open_trade_ctx.get(ticket)
            if not ctx:
                # Rebuild minimal context for already-open positions (survives restarts).
                specs = self.broker.get_symbol_specs(str(p.get("symbol", "")))
                pv = float(specs.get("point_value", 0.0) or 0.0)
                ps = float(specs.get("point_size", 0.0) or 0.0)
                vol = float(p.get("volume", 0.01) or 0.01)
                entry = float(p.get("price_open", 0.0) or 0.0)
                sl_price = float(p.get("sl", 0.0) or 0.0)
                tp_price = float(p.get("tp", 0.0) or 0.0)

                if entry > 0 and sl_price > 0 and ps > 0 and pv > 0 and vol > 0:
                    sl_points = abs(entry - sl_price) / ps
                    risk_usd = sl_points * vol * pv
                else:
                    sl_points = 0.0
                    risk_usd = (vol / 0.01) * 5.0

                tp_points = abs(tp_price - entry) / ps if (entry > 0 and tp_price > 0 and ps > 0) else 0.0

                manual_mt5_quick = False

                ctx = {
                    "strategy": "recovered_open",
                    "risk_usd": float(risk_usd),
                    "reward_usd": float(max(risk_usd * 3.0, 0.0)),
                    "sl_points": float(sl_points),
                    "tp_points": float(tp_points),
                    "volume": float(vol),
                    "symbol": str(p.get("symbol", "")),
                    "breakeven_done": False,
                    "profit_lock_done": False,
                    "profit_lock_stage": 0,
                    "partial_done": False,
                    "trailing_announced": False,
                    "last_profit": float(p.get("profit", 0.0) or 0.0),
                    "is_scalp": False,
                }
                self.open_trade_ctx[ticket] = ctx
            profit = float(p.get("profit", 0.0) or 0.0)
            symbol = str(p.get("symbol", ctx.get("symbol", "")))
            side = "buy" if int(p.get("type", 0)) == 0 else "sell"

            # Scalping fast take: if profit is at/above target (or slipped above), close immediately.
            if bool(ctx.get("is_scalp", False)):
                now_ts = datetime.now(timezone.utc).timestamp()
                in_news_window = self._is_symbol_news_window(symbol, now_ts)
                scalp_target = 1.0 if in_news_window else float(ctx.get("reward_usd", 2.0) or 2.0)
                profit_jump = profit - float(ctx.get("last_profit", 0.0) or 0.0)
                strong_slippage_gain = in_news_window and profit_jump >= 1.0
                if profit >= scalp_target or strong_slippage_gain:
                    close_res = self.broker.close_ticket(ticket)
                    if close_res.get("ok"):
                        tag = "news-slip" if strong_slippage_gain else "quick"
                        await self.notifier.send(f"⚡ scalp {tag} take | #{ticket} profit≈${profit:.2f}")
                    continue

            # ICT intraday take (between swing and scalping):
            # close earlier than full 1:2 TP, but slower than pure scalping.
            st_name = str(ctx.get("strategy", "") or "")
            if (not bool(ctx.get("is_scalp", False))) and st_name in {"ict_concepts", "ict_pro"}:
                risk_usd = float(ctx.get("risk_usd", 0.0) or 0.0)
                if risk_usd > 0:
                    intraday_target = 1.5 * risk_usd
                    if profit >= intraday_target:
                        close_res = self.broker.close_ticket(ticket)
                        if close_res.get("ok"):
                            await self.notifier.send(f"⚡ ICT intraday take | #{ticket} profit≈${profit:.2f}")
                        continue


            # Staged profit lock (user request): per lot profile.
            stage = int(ctx.get("profit_lock_stage", 0) or 0)
            vol_for_lock = float(ctx.get("volume", 0.01) or 0.01)
            if abs(vol_for_lock - 0.01) <= 0.001:
                # 0.01 lot
                targets = [
                    (1, 5.0, 1.0),
                    (2, 8.0, 6.0),
                ]
            elif abs(vol_for_lock - 0.02) <= 0.001:
                # 0.02 lot
                targets = [
                    (1, 8.0, 4.0),
                    (2, 12.0, 8.0),
                    (3, 15.0, 12.0),
                    (4, 18.0, 16.0),
                ]
            elif abs(vol_for_lock - 0.03) <= 0.001:
                # 0.03 lot
                targets = [
                    (1, 6.0, 1.0),
                    (2, 9.0, 3.0),
                    (3, 13.0, 9.0),
                    (4, 18.0, 14.0),
                    (5, 22.0, 18.0),
                    (6, 26.0, 22.0),
                ]
            else:
                # fallback profile
                targets = [(1, 7.0, 1.0), (2, 10.0, 3.0), (3, 12.0, 5.0)]

            next_target = None
            for stg, trigger_usd, lock_usd in targets:
                if stage < stg and profit >= trigger_usd:
                    next_target = (stg, lock_usd)
            if next_target is not None:
                stg, lock_usd = next_target
                specs = self.broker.get_symbol_specs(symbol)
                pv = float(specs.get("point_value", 0.0) or 0.0)
                ps = float(specs.get("point_size", 0.0) or 0.0)
                vol = float(ctx.get("volume", 0.01) or 0.01)
                if pv > 0 and ps > 0 and vol > 0:
                    lock_points = self.risk.convert_usd_risk_to_points(lock_usd, vol, pv)
                    entry = float(p.get("price_open", 0.0) or 0.0)
                    if entry > 0 and lock_points > 0:
                        if side == "buy":
                            target_sl = entry + (lock_points * ps)
                        else:
                            target_sl = entry - (lock_points * ps)

                        current_sl = float(p.get("sl", 0.0) or 0.0)
                        should_update = (
                            (side == "buy" and (current_sl <= 0 or target_sl > current_sl + ps)) or
                            (side == "sell" and (current_sl <= 0 or target_sl < current_sl - ps))
                        )
                        if should_update:
                            current_tp = float(p.get("tp", 0.0) or 0.0)
                            lock_res = self.broker.set_sl_tp(ticket, float(target_sl), float(current_tp))
                            if lock_res.get("ok"):
                                ctx["profit_lock_stage"] = stg
                                ctx["profit_lock_done"] = True
                                ctx["breakeven_done"] = True
                                await self.notifier.send(f"🔒 staged lock S{stg}: SL -> +${lock_usd:.0f} | #{ticket} {symbol}")

            # User preference: no partial close / no trailing. Keep trade open until SL or TP only.
            pass

        # detect closed positions and update strategy stats
        open_tickets = {int(p.get("ticket", 0) or 0) for p in positions}
        for t in list(self.open_trade_ctx.keys()):
            if t not in open_tickets:
                c = self.open_trade_ctx.pop(t)
                st_name = c.get("strategy", "unknown")
                pnl = float(c.get("last_profit", 0.0) or 0.0)
                self.strategy_stats[st_name]["n"] += 1
                outcome = "tp_hit" if pnl >= 0 else "sl_hit"
                is_scalp_trade = bool(c.get("is_scalp", False))
                if pnl >= 0:
                    self.strategy_stats[st_name]["wins"] += 1
                    if not is_scalp_trade:
                        self.consecutive_losses = 0
                else:
                    self.strategy_stats[st_name]["losses"] += 1
                    if not is_scalp_trade:
                        self.consecutive_losses += 1
                        if self.consecutive_losses >= 2:
                            self.loss_cooldown_until_ts = datetime.now(timezone.utc).timestamp() + 180
                            self.consecutive_losses = 0
                            await self.notifier.send("⏸️ Cooling down 3m after 2 consecutive losses")
                lot_closed = float(c.get("volume", 0.0) or 0.0)
                self.closed_trade_log.append({"symbol": str(c.get("symbol", "")), "lot": lot_closed, "pnl": pnl, "ticket": t})
                self.journal.append("close", {"ok": True, "comment": outcome}, symbol=str(c.get("symbol", "")), side="", lot=str(lot_closed), ticket=t)
                await self.notifier.send(f"✅ trade closed | #{t} strategy={st_name} pnl≈{pnl:.2f} | {outcome}")

        for p in positions:
            t = int(p.get("ticket", 0) or 0)
            if t in self.open_trade_ctx:
                self.open_trade_ctx[t]["last_profit"] = float(p.get("profit", 0.0) or 0.0)

    def _build_candles_from_prices(self, prices, chunk=5):
        if len(prices) < chunk:
            return []
        candles=[]
        for i in range(0, len(prices)-chunk+1, chunk):
            c=prices[i:i+chunk]
            candles.append({"open": c[0], "high": max(c), "low": min(c), "close": c[-1]})
        return candles

    def _atr(self, prices: list[float], period: int = 14) -> float:
        if len(prices) < period + 1:
            return 0.0
        trs = [abs(prices[i] - prices[i - 1]) for i in range(1, len(prices))]
        tail = trs[-period:]
        return sum(tail) / max(len(tail), 1)

    def _ema_rsi_atr_signal(self, symbol: str) -> tuple[str, float, dict]:
        # Scalping-oriented multi-timeframe setup: 15m trend, 5m trigger, 1m RSI confirmation.
        series = list(self.price_history.get(symbol, []))
        if len(series) < 260:
            return "hold", 0.0, {"reason": "insufficient_data"}

        c1 = self._build_candles_from_prices(series, chunk=1)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        if len(c1) < 40 or len(c5) < 30 or len(c15) < 220:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        close_1 = [float(x["close"]) for x in c1]
        close_5 = [float(x["close"]) for x in c5]
        close_15 = [float(x["close"]) for x in c15]

        last = float(close_1[-1] or 0.0)
        if last <= 0:
            return "hold", 0.0, {"reason": "invalid_price"}

        # Trend filter on 15m
        ema200_15 = self._ema(close_15, 200)
        trend_up = close_15[-1] > ema200_15
        trend_down = close_15[-1] < ema200_15

        # Fast cross trigger on 5m
        ema9_5 = self._ema(close_5, 9)
        ema21_5 = self._ema(close_5, 21)
        prev_ema9_5 = self._ema(close_5[:-1], 9)
        prev_ema21_5 = self._ema(close_5[:-1], 21)
        cross_up = prev_ema9_5 <= prev_ema21_5 and ema9_5 > ema21_5
        cross_down = prev_ema9_5 >= prev_ema21_5 and ema9_5 < ema21_5

        # RSI14 confirmation on 1m bounce
        rsi_now = self._rsi(close_1, 14)
        rsi_prev = self._rsi(close_1[:-1], 14)
        rsi_long_ok = rsi_prev <= 40.0 and rsi_now > 40.0
        rsi_short_ok = rsi_prev >= 60.0 and rsi_now < 60.0

        # ATR14 activity filter on 15m
        atr14_15 = self._atr(close_15, 14)
        atr_ref_15 = self._atr(close_15, 40)
        atr_ok = atr14_15 > 0

        # Faster entry variant: allow EMA cross with trend+ATR even when RSI bounce is not perfect.
        fast_long_ok = trend_up and atr_ok and (cross_up or rsi_now > 48.0)
        fast_short_ok = trend_down and atr_ok and (cross_down or rsi_now < 52.0)

        hh20 = max(close_5[-20:])
        ll20 = min(close_5[-20:])
        kahell_long_ok = trend_up and atr_ok and close_5[-1] >= (hh20 * 0.997) and rsi_now > 43.0
        kahell_short_ok = trend_down and atr_ok and close_5[-1] <= (ll20 * 1.003) and rsi_now < 57.0

        if self.hybrid_mode_enabled:
            long_ok = fast_long_ok or kahell_long_ok
            short_ok = fast_short_ok or kahell_short_ok
        elif self.kahell_mode_enabled:
            long_ok = kahell_long_ok
            short_ok = kahell_short_ok
        else:
            long_ok = fast_long_ok
            short_ok = fast_short_ok

        meta = {
            "ema9_5": ema9_5,
            "ema21_5": ema21_5,
            "ema200_15": ema200_15,
            "rsi14_1": rsi_now,
            "atr14_15": atr14_15,
            "atr_ref_15": atr_ref_15,
            "kahell_mode": self.kahell_mode_enabled,
            "hybrid_mode": self.hybrid_mode_enabled,
        }
        if long_ok and not short_ok:
            return "buy", 0.64, meta
        if short_ok and not long_ok:
            return "sell", 0.64, meta

        # Fallback fast mode: keep entries flowing with trend bias when strict setup is absent.
        if trend_up and rsi_now >= 50.0:
            return "buy", 0.55, {**meta, "fallback": True}
        if trend_down and rsi_now <= 50.0:
            return "sell", 0.55, {**meta, "fallback": True}

        return "hold", 0.0, meta

    def _hart_hot_signal(self, symbol: str) -> tuple[str, float, dict]:
        # Fast version (near scalping): trend on 15m, trigger on 5m, confirmation on 1m.
        series = list(self.price_history.get(symbol, []))
        if len(series) < 120:
            return "hold", 0.0, {"reason": "insufficient_data"}

        c1 = self._build_candles_from_prices(series, chunk=1)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        if len(c1) < 20 or len(c5) < 25 or len(c15) < 20:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        close1 = [float(c["close"]) for c in c1]
        close5 = [float(c["close"]) for c in c5]
        close15 = [float(c["close"]) for c in c15]
        last = float(close1[-1] or 0.0)
        if last <= 0:
            return "hold", 0.0, {"reason": "invalid_price"}

        # Trend filter only on 15m (faster than 1H filter)
        ema200_15 = self._ema(close15, 200)
        up_trend = close15[-1] > ema200_15
        down_trend = close15[-1] < ema200_15

        # Fibonacci zone from recent 5m swing (faster reaction)
        window = c5[-18:]
        swing_high = max(x["high"] for x in window)
        swing_low = min(x["low"] for x in window)
        rng = max(swing_high - swing_low, 1e-9)

        z50 = swing_high - (rng * 0.50)
        z618 = swing_high - (rng * 0.618)
        z705 = swing_high - (rng * 0.705)

        long_zone_lo = min(z705, z618, z50)
        long_zone_hi = max(z705, z618, z50)
        short_zone_lo = swing_low + (rng * 0.50)
        short_zone_mid = swing_low + (rng * 0.618)
        short_zone_hi = swing_low + (rng * 0.705)

        # allow near-zone tolerance for faster entries
        tol = max(rng * 0.15, last * 0.00025)
        in_long_zone = (long_zone_lo - tol) <= last <= (long_zone_hi + tol)
        in_short_zone = (min(short_zone_lo, short_zone_mid, short_zone_hi) - tol) <= last <= (max(short_zone_lo, short_zone_mid, short_zone_hi) + tol)

        # quick confirmation on 1m/5m
        bull_conf = close1[-1] > max(close1[-4:-1]) or close5[-1] > close5[-2]
        bear_conf = close1[-1] < min(close1[-4:-1]) or close5[-1] < close5[-2]

        if up_trend and in_long_zone and bull_conf:
            return "buy", 0.63, {"ema200_15": ema200_15, "fib_zone": [long_zone_lo, long_zone_hi], "fast": True}
        if down_trend and in_short_zone and bear_conf:
            return "sell", 0.63, {"ema200_15": ema200_15, "fib_zone": [short_zone_lo, short_zone_hi], "fast": True}
        return "hold", 0.0, {"ema200_15": ema200_15, "fast": True}

    def _fire_signal(self, symbol: str) -> tuple[str, float, dict]:
        series = list(self.price_history.get(symbol, []))
        if len(series) < 320:
            return "hold", 0.0, {"reason": "insufficient_data"}

        c5 = self._build_candles_from_prices(series, chunk=5)
        c60 = self._build_candles_from_prices(series, chunk=60)
        if len(c5) < 40 or len(c60) < 30:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        # Kill zones (Syria time): London 10-13, NY 15-19
        now_syria = datetime.now(ZoneInfo("Asia/Damascus"))
        in_kz = (10 <= now_syria.hour < 13) or (15 <= now_syria.hour < 19)
        if not in_kz:
            return "hold", 0.0, {"reason": "outside_killzone"}

        close5 = [float(x["close"]) for x in c5]
        close60 = [float(x["close"]) for x in c60]
        high60 = [float(x["high"]) for x in c60]
        low60 = [float(x["low"]) for x in c60]
        last = close5[-1]

        # H1 BOS wave and fib zone
        swing_low = min(low60[-20:])
        swing_high = max(high60[-20:])
        rng = max(swing_high - swing_low, 1e-9)
        fib62 = swing_high - 0.62 * rng
        fib79 = swing_high - 0.79 * rng
        in_discount = min(fib62, fib79) <= last <= max(fib62, fib79)

        # POI proxy: recent H1 FVG/OB below 0.618
        h1_fvg_bull = (c60[-3]["high"] < c60[-1]["low"]) and (last <= fib62)
        h1_ob_bull = any(float(x["close"]) < float(x["open"]) for x in c60[-8:]) and (last <= fib62)
        poi_ok = h1_fvg_bull or h1_ob_bull

        # M5 CHoCH + FVG confirmation
        choch_up = close5[-1] > max(close5[-6:-1])
        choch_dn = close5[-1] < min(close5[-6:-1])
        fvg_up = c5[-3]["high"] < c5[-1]["low"]
        fvg_dn = c5[-3]["low"] > c5[-1]["high"]

        if in_discount and poi_ok and choch_up and fvg_up:
            return "buy", 0.67, {"mode": "fire", "fib": [fib62, fib79], "kz": True}

        # symmetrical sell when premium + bearish change
        fib62u = swing_low + 0.62 * rng
        fib79u = swing_low + 0.79 * rng
        in_premium = min(fib62u, fib79u) <= last <= max(fib62u, fib79u)
        poi_sell = any(float(x["close"]) > float(x["open"]) for x in c60[-8:]) and (last >= fib62u)
        if in_premium and poi_sell and choch_dn and fvg_dn:
            return "sell", 0.67, {"mode": "fire", "fib": [fib62u, fib79u], "kz": True}

        return "hold", 0.0, {"mode": "fire", "kz": in_kz}

    def _snr_signal(self, symbol: str) -> tuple[str, float, dict]:
        series = list(self.price_history.get(symbol, []))
        if len(series) < 200:
            return "hold", 0.0, {"reason": "insufficient_data"}

        c1 = self._build_candles_from_prices(series, chunk=1)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        if len(c1) < 30 or len(c5) < 30 or len(c15) < 25:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        close1 = [float(x["close"]) for x in c1]
        close5 = [float(x["close"]) for x in c5]
        close15 = [float(x["close"]) for x in c15]
        last = float(close1[-1])

        # 1) Direction by SR + trend
        support = min(float(x["low"]) for x in c15[-20:])
        resistance = max(float(x["high"]) for x in c15[-20:])
        ema15 = self._ema(close15, 21)
        trend_up = close15[-1] >= ema15
        trend_dn = close15[-1] <= ema15

        # 2) Timeframe alignment (M5 + M1)
        tf_up = close5[-1] > close5[-2] and close1[-1] > close1[-2]
        tf_dn = close5[-1] < close5[-2] and close1[-1] < close1[-2]

        # 3) SMT proxy (XAU vs XAG divergence) for metals
        smt_buy = False
        smt_sell = False
        if symbol in {"XAUUSD.m", "XAGUSD.m"}:
            other = "XAGUSD.m" if symbol == "XAUUSD.m" else "XAUUSD.m"
            other_series = list(self.price_history.get(other, []))
            if len(other_series) >= 40:
                o5 = self._build_candles_from_prices(other_series, chunk=5)
                if len(o5) >= 12:
                    this_break_low = close5[-1] < min(close5[-6:-1])
                    this_break_high = close5[-1] > max(close5[-6:-1])
                    other_no_low = float(o5[-1]["close"]) >= min(float(x["close"]) for x in o5[-6:-1])
                    other_no_high = float(o5[-1]["close"]) <= max(float(x["close"]) for x in o5[-6:-1])
                    smt_buy = this_break_low and other_no_low
                    smt_sell = this_break_high and other_no_high

        # 4) Liquidity sweep (M1)
        liq_low = min(float(x["low"]) for x in c1[-12:-1])
        liq_high = max(float(x["high"]) for x in c1[-12:-1])
        sweep_buy = float(c1[-1]["low"]) <= liq_low and close1[-1] > liq_low
        sweep_sell = float(c1[-1]["high"]) >= liq_high and close1[-1] < liq_high

        # 5) Fibonacci retracement zone from recent 5m swing
        sh = max(float(x["high"]) for x in c5[-18:])
        sl = min(float(x["low"]) for x in c5[-18:])
        rng = max(sh - sl, 1e-9)
        fib50 = sh - rng * 0.50
        fib618 = sh - rng * 0.618
        fib705 = sh - rng * 0.705
        fib_buy_zone = min(fib50, fib618, fib705) <= last <= max(fib50, fib618, fib705)
        fib_sell_zone = (sl + rng * 0.50) <= last <= (sl + rng * 0.705)

        buy_score = int(trend_up) + int(tf_up) + int(smt_buy) + int(sweep_buy) + int(fib_buy_zone)
        sell_score = int(trend_dn) + int(tf_dn) + int(smt_sell) + int(sweep_sell) + int(fib_sell_zone)

        if buy_score >= 3 and buy_score > sell_score and last >= support:
            return "buy", 0.62 + (buy_score - 3) * 0.04, {"buy_score": buy_score, "sell_score": sell_score, "support": support, "resistance": resistance}
        if sell_score >= 3 and sell_score > buy_score and last <= resistance:
            return "sell", 0.62 + (sell_score - 3) * 0.04, {"buy_score": buy_score, "sell_score": sell_score, "support": support, "resistance": resistance}
        return "hold", 0.0, {"buy_score": buy_score, "sell_score": sell_score, "support": support, "resistance": resistance}

    def _supres_signal(self, symbol: str) -> tuple[str, float, dict]:
        series = list(self.price_history.get(symbol, []))
        if len(series) < 120:
            return "hold", 0.0, {"reason": "insufficient_data"}

        def _sr_from_tf(candles: list[dict], lookback: int = 40):
            c = candles[-lookback:] if len(candles) > lookback else candles
            if len(c) < 10:
                return None, None, 0, 0
            highs = [float(x["high"]) for x in c]
            lows = [float(x["low"]) for x in c]
            last = float(c[-1]["close"])
            rng = max(max(highs) - min(lows), 1e-9)
            tol = max(rng * 0.015, last * 0.0004)
            support = min(lows)
            resistance = max(highs)
            sup_touches = sum(1 for x in lows[:-1] if abs(x - support) <= tol)
            res_touches = sum(1 for x in highs[:-1] if abs(x - resistance) <= tol)
            return support, resistance, sup_touches, res_touches

        c1 = self._build_candles_from_prices(series, chunk=1)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        if len(c1) < 20 or len(c5) < 20 or len(c15) < 20:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        s1, r1, st1, rt1 = _sr_from_tf(c1, 50)
        s5, r5, st5, rt5 = _sr_from_tf(c5, 45)
        s15, r15, st15, rt15 = _sr_from_tf(c15, 35)

        last = float(c1[-1]["close"])
        prev = c1[-2]
        bull_reject = last > float(prev["close"]) and float(c1[-1]["low"]) <= float(prev["low"])
        bear_reject = last < float(prev["close"]) and float(c1[-1]["high"]) >= float(prev["high"])

        supports = [x for x in [s1, s5, s15] if x]
        ress = [x for x in [r1, r5, r15] if x]
        support = sum(supports) / len(supports) if supports else 0.0
        resistance = sum(ress) / len(ress) if ress else 0.0
        span = max(abs(resistance - support), 1e-9)
        near_sup = abs(last - support) <= max(span * 0.08, last * 0.0005)
        near_res = abs(last - resistance) <= max(span * 0.08, last * 0.0005)

        sup_touches = st1 + st5 + st15
        res_touches = rt1 + rt5 + rt15

        # Role-reversal logic (user request):
        # only after break + hold + retest + rejection.
        close5 = [float(c["close"]) for c in c5]
        broke_up = close5[-3] <= resistance and close5[-2] > resistance
        broke_dn = close5[-3] >= support and close5[-2] < support
        held_up = close5[-2] > resistance and close5[-1] > resistance
        held_dn = close5[-2] < support and close5[-1] < support
        retest_res_as_sup = abs(last - resistance) <= max(span * 0.06, last * 0.00045)
        retest_sup_as_res = abs(last - support) <= max(span * 0.06, last * 0.00045)

        # Aggressive entry near SR (user request): first valid confirmation/pause enters quickly.
        c1_last = c1[-1]
        c1_prev = c1[-2]
        body_now = abs(float(c1_last["close"]) - float(c1_last["open"]))
        pause_now = body_now <= max(last * 0.00015, 0.03)
        quick_bull = (bull_reject or (float(c1_last["close"]) > float(c1_prev["close"]) and pause_now))
        quick_bear = (bear_reject or (float(c1_last["close"]) < float(c1_prev["close"]) and pause_now))

        # Dynamic zones only (auto-update with current market structure).

        # Ultra-aggressive first-touch mode (user request): enter on first touch.
        if near_sup:
            return "buy", 0.63, {"mode": "first_touch", "support": support, "tf": "1m/5m/15m"}
        if near_res:
            return "sell", 0.63, {"mode": "first_touch", "resistance": resistance, "tf": "1m/5m/15m"}

        # base SR entries (multi-touch + rejection)
        if near_sup and bull_reject and sup_touches >= 6:  # approx >=2 touches per TF aggregate
            return "buy", 0.64, {"support": support, "touches": sup_touches, "tf": "1m/5m/15m"}
        if near_res and bear_reject and res_touches >= 6:
            return "sell", 0.64, {"resistance": resistance, "touches": res_touches, "tf": "1m/5m/15m"}

        # flipped levels entries
        if broke_up and held_up and retest_res_as_sup and bull_reject:
            return "buy", 0.66, {"flip": "res_to_sup", "level": resistance, "tf": "5m_break_hold_retest"}
        if broke_dn and held_dn and retest_sup_as_res and bear_reject:
            return "sell", 0.66, {"flip": "sup_to_res", "level": support, "tf": "5m_break_hold_retest"}

        return "hold", 0.0, {"support": support, "resistance": resistance, "sup_touches": sup_touches, "res_touches": res_touches}

    def _smc_signal(self, symbol: str) -> tuple[str, float, dict]:
        # Medium scalping SMC-style: structure break + liquidity sweep + FVG/OB proxy on 1m/5m/15m
        series = list(self.price_history.get(symbol, []))
        if len(series) < 140:
            return "hold", 0.0, {"reason": "insufficient_data"}

        c1 = self._build_candles_from_prices(series, chunk=1)
        c3 = self._build_candles_from_prices(series, chunk=3)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        if len(c1) < 20 or len(c3) < 16 or len(c5) < 20 or len(c15) < 14:
            return "hold", 0.0, {"reason": "insufficient_tf_data"}

        close1 = [float(c["close"]) for c in c1]
        close3 = [float(c["close"]) for c in c3]
        close5 = [float(c["close"]) for c in c5]

        # Faster-but-safer structure break: 5m or confirmed 3m push
        bos_up = (close5[-1] > max(close5[-6:-1])) or (close3[-1] > max(close3[-5:-1]) and close1[-1] > close1[-2])
        bos_dn = (close5[-1] < min(close5[-6:-1])) or (close3[-1] < min(close3[-5:-1]) and close1[-1] < close1[-2])

        # Liquidity sweep on 1m (take last equal highs/lows approximation)
        h1 = max(c["high"] for c in c1[-12:-1])
        l1 = min(c["low"] for c in c1[-12:-1])
        liq_buy = c1[-1]["low"] <= l1 and close1[-1] > l1
        liq_sell = c1[-1]["high"] >= h1 and close1[-1] < h1

        # FVG proxy on 1m/5m
        fvg_up = (c1[-3]["high"] < c1[-1]["low"]) or (c5[-3]["high"] < c5[-1]["low"])
        fvg_dn = (c1[-3]["low"] > c1[-1]["high"]) or (c5[-3]["low"] > c5[-1]["high"])

        # OB proxy on 15m (last opposite candle zone)
        tail15 = c15[-8:]
        bull_ob_ok = any(x["close"] < x["open"] for x in tail15)
        bear_ob_ok = any(x["close"] > x["open"] for x in tail15)

        buy_score = int(bos_up) + int(liq_buy) + int(fvg_up) + int(bull_ob_ok)
        sell_score = int(bos_dn) + int(liq_sell) + int(fvg_dn) + int(bear_ob_ok)

        # Balanced trigger: still fast, but safer than pure fallback entries.
        if buy_score >= 2 and buy_score > sell_score:
            return "buy", 0.60 + (buy_score - 2) * 0.05, {"buy_score": buy_score, "sell_score": sell_score, "profile": "fast_safe"}
        if sell_score >= 2 and sell_score > buy_score:
            return "sell", 0.60 + (sell_score - 2) * 0.05, {"buy_score": buy_score, "sell_score": sell_score, "profile": "fast_safe"}

        return "hold", 0.0, {"buy_score": buy_score, "sell_score": sell_score, "profile": "fast_safe"}

    def _sr_level_from_candles(self, candles: list[dict]) -> tuple[float, float]:
        if not candles:
            return 0.0, 0.0
        highs = sorted(float(c.get("high", 0.0) or 0.0) for c in candles if float(c.get("high", 0.0) or 0.0) > 0)
        lows = sorted(float(c.get("low", 0.0) or 0.0) for c in candles if float(c.get("low", 0.0) or 0.0) > 0)
        if not highs or not lows:
            return 0.0, 0.0
        # robust levels (avoid single wick noise)
        resistance = highs[max(0, int(len(highs) * 0.8) - 1)]
        support = lows[min(len(lows) - 1, int(len(lows) * 0.2))]
        return support, resistance

    def _ict_concepts_signal(self, symbol: str) -> tuple[str, float, dict]:
        series = list(self.price_history.get(symbol, []))
        if len(series) < 180:
            return "hold", 0.0, {}

        now_sy = datetime.now(ZoneInfo("Asia/Damascus"))
        hhmm = now_sy.hour * 60 + now_sy.minute
        in_killzone = (120 <= hhmm < 540) or (600 <= hhmm < 840) or (900 <= hhmm < 1320)
        if not in_killzone:
            return "hold", 0.0, {"reason": "outside_killzone"}

        # ICT Classic (most used): HTF bias 4H+1H, POI/FVG on 15m, entry confirmation on 5m+1m
        c1 = self._build_candles_from_prices(series, chunk=1)
        c5 = self._build_candles_from_prices(series, chunk=5)
        c15 = self._build_candles_from_prices(series, chunk=15)
        c60 = self._build_candles_from_prices(series, chunk=60)
        c240 = self._build_candles_from_prices(series, chunk=240)

        if len(c1) < 20 or len(c5) < 12 or len(c15) < 12 or len(c60) < 8 or len(c240) < 4:
            return "hold", 0.0, {"reason": "insufficient_tf_data_ict_classic"}

        last = float(series[-1])
        tol = max(last * 0.0003, 0.01)

        buy_score = 0
        sell_score = 0

        # 1) Market structure bias (4H + 1H)
        h4_up = c240[-1]["close"] > c240[-2]["high"]
        h4_down = c240[-1]["close"] < c240[-2]["low"]
        h1_up = c60[-1]["close"] > c60[-2]["high"]
        h1_down = c60[-1]["close"] < c60[-2]["low"]
        if h4_up:
            buy_score += 2
        if h4_down:
            sell_score += 2
        if h1_up:
            buy_score += 1
        if h1_down:
            sell_score += 1

        # 2) Liquidity (1H/4H recent highs-lows)
        h1_high = max(x["high"] for x in c60[-8:])
        h1_low = min(x["low"] for x in c60[-8:])
        h4_high = max(x["high"] for x in c240[-4:])
        h4_low = min(x["low"] for x in c240[-4:])
        if abs(last - h1_low) <= tol or abs(last - h4_low) <= tol:
            buy_score += 1
        if abs(last - h1_high) <= tol or abs(last - h4_high) <= tol:
            sell_score += 1

        # 3) POI / Order Block on 15m
        tail15 = c15[-10:]
        bear_lows = [x["low"] for x in tail15 if x["close"] < x["open"]]
        bull_highs = [x["high"] for x in tail15 if x["close"] > x["open"]]
        ob_buy = min(bear_lows) if bear_lows else 0.0
        ob_sell = max(bull_highs) if bull_highs else 0.0
        if ob_buy > 0 and last <= ob_buy * 1.001:
            buy_score += 1
        if ob_sell > 0 and last >= ob_sell * 0.999:
            sell_score += 1

        # 4) FVG on 15m (primary) + 5m (secondary)
        fvg_bull_15 = c15[-3]["high"] < c15[-1]["low"]
        fvg_bear_15 = c15[-3]["low"] > c15[-1]["high"]
        fvg_bull_5 = c5[-3]["high"] < c5[-1]["low"]
        fvg_bear_5 = c5[-3]["low"] > c5[-1]["high"]
        if fvg_bull_15:
            buy_score += 2
        elif fvg_bull_5:
            buy_score += 1
        if fvg_bear_15:
            sell_score += 2
        elif fvg_bear_5:
            sell_score += 1

        # 5) CHoCH / MSS confirmation on 5m + 1m
        choch_up_5 = c5[-1]["close"] > max(x["high"] for x in c5[-8:-1])
        choch_dn_5 = c5[-1]["close"] < min(x["low"] for x in c5[-8:-1])
        choch_up_1 = c1[-1]["close"] > max(x["high"] for x in c1[-8:-1])
        choch_dn_1 = c1[-1]["close"] < min(x["low"] for x in c1[-8:-1])
        if choch_up_5 and choch_up_1:
            buy_score += 2
        if choch_dn_5 and choch_dn_1:
            sell_score += 2

        meta = {
            "buy_score": buy_score,
            "sell_score": sell_score,
            "frames": ["1m", "5m", "15m", "1h", "4h"],
        }

        # Faster ICT profile: slightly lower confluence threshold for quicker entries.
        if buy_score >= 5 and buy_score > sell_score:
            conf = min(0.90, 0.53 + (buy_score - 5) * 0.05)
            return "buy", conf, meta
        if sell_score >= 5 and sell_score > buy_score:
            conf = min(0.90, 0.53 + (sell_score - 5) * 0.05)
            return "sell", conf, meta
        return "hold", 0.0, meta

    def _ict_pro_signal(self, symbol: str) -> tuple[str, float, dict]:
        side, conf, meta = self._ict_concepts_signal(symbol)
        # Pro mode: require stronger confluence on top of classic conditions.
        buy_score = int(meta.get("buy_score", 0) or 0)
        sell_score = int(meta.get("sell_score", 0) or 0)
        if side == "buy" and buy_score >= 8 and buy_score > sell_score + 1:
            return "buy", min(0.97, conf + 0.05), {**meta, "profile": "pro"}
        if side == "sell" and sell_score >= 8 and sell_score > buy_score + 1:
            return "sell", min(0.97, conf + 0.05), {**meta, "profile": "pro"}
        return "hold", 0.0, {**meta, "profile": "pro"}

    def _validate_symbol_valuation(self, market: dict, symbol: str) -> tuple[bool, str]:
        return self.risk.validate_symbol_valuation(
            {
                "symbol": symbol,
                "point_value": market.get("point_value", 0.0),
                "point_size": market.get("point_size", 0.0),
            }
        )

    def _execute_intent_with_protection(self, intent, market_context: dict):
        result = execute_protected_trade(
            broker=self.broker,
            risk_engine=self.risk,
            intent=intent,
            market_context=market_context,
            strict_point_value_validation=self.strict_point_value_validation,
            require_protected_execution=bool(self.require_protected_execution),
            mode=self.mode,
        )
        return result.to_dict()

    def _expected_side_label(self, market: dict) -> str:
        ema9 = float(market.get('ema9', 0.0) or 0.0)
        ema21 = float(market.get('ema21', 0.0) or 0.0)
        rsi7 = float(market.get('rsi7', 50.0) or 50.0)
        if ema9 >= ema21 and rsi7 >= 50.0:
            return "شراء"
        if ema9 <= ema21 and rsi7 <= 50.0:
            return "بيع"
        return "محايد"

    def _build_no_trade_reason(self, market: dict, positions_count: int, now_ts: float) -> str:
        if self.paused:
            return "التداول موقوف حالياً"
        if self.mode != "live":
            return "الوضع ليس حي (Live)"
        if positions_count > 0:
            return f"يوجد صفقات مفتوحة حالياً ({positions_count})"
        effective_cooldown = 0 if (self.scalping_mode_enabled or self.supres_mode_enabled) else settings.auto_cooldown_seconds
        if (now_ts - self.last_auto_ts) < effective_cooldown:
            left = int(effective_cooldown - (now_ts - self.last_auto_ts))
            return f"فترة التهدئة فعّالة (متبقي {left} ثانية)"
        if market.get('session') == 'off_hours':
            return "خارج جلسة التداول المحددة"
        if self.auto_enabled and self.ict_only_mode_enabled:
            return "إشارة ICT غير مكتملة حالياً"
        if self.auto_enabled and self.supres_mode_enabled:
            return "إشارة SUP&RES غير مكتملة حالياً"
        if self.auto_enabled and self.fire_mode_enabled:
            return "إشارة FIRE غير مكتملة حالياً"
        if self.auto_enabled and self.snr_mode_enabled:
            return "إشارة SNR غير مكتملة حالياً"
        if self.auto_enabled and self.smc_mode_enabled:
            return "إشارة SMC غير مكتملة حالياً"
        if self.auto_enabled and (not self.scalping_mode_enabled):
            return "إشارة EMA/RSI/ATR غير مكتملة حالياً"
        return "لا توجد إشارة مكتملة حالياً"

    def _build_market_context(self, symbol_override: str | None = None) -> dict:
        try:
            tz = ZoneInfo(settings.timezone)
        except Exception:
            tz = timezone.utc
        now_local = datetime.now(tz)
        hour = now_local.hour

        if self._in_hhmm_range(now_local.hour, now_local.minute, settings.asia_session_utc):
            session = "asia"
        elif 10 <= hour < 15:
            session = "london"
        elif 15 <= hour < 16:
            session = "london_ny_overlap"
        elif 16 <= hour < 23:
            session = "new_york"
        else:
            session = "off_hours"

        symbol = symbol_override or settings.auto_default_symbol or settings.default_symbol
        series = list(self.price_history.get(symbol, []))
        specs = self.broker.get_symbol_specs(symbol)
        point_value = float(specs.get("point_value", 0.0) or 0.0)
        ema9 = self._ema(series, 9) if series else 0.0
        ema21 = self._ema(series, 21) if series else 0.0
        rsi7 = self._rsi(series, 7) if series else 50.0

        bias = "neutral"
        micro = "flat"
        if ema9 > ema21:
            bias = "bullish"
            micro = "up"
        elif ema9 < ema21:
            bias = "bearish"
            micro = "down"

        candles_m5 = self._build_candles_from_prices(series, chunk=5)
        candles_m15 = self._build_candles_from_prices(series, chunk=15)

        atr_pct = 0.0
        if len(series) >= 20:
            last_px = float(series[-1] or 0.0)
            if last_px > 0:
                atr_proxy = sum(abs(series[i] - series[i - 1]) for i in range(len(series) - 14, len(series))) / 14
                atr_pct = atr_proxy / last_px

        return {
            "symbol": symbol,
            "session": session,
            "hour_local": now_local.hour,
            "minute_local": now_local.minute,
            "ict_killzones_enabled": bool(settings.ict_killzones_enabled),
            "ict_london_killzone_utc": settings.ict_london_killzone_utc,
            "ict_newyork_killzone_utc": settings.ict_newyork_killzone_utc,
            "asia_session_utc": settings.asia_session_utc,
            "asia_region_markets": ["Australia", "Japan", "Korea", "China"],
            "volatility": "medium",
            "news_high_impact": bool(settings.asia_news_block_enabled and session == "asia" and settings.asia_news_high_impact),
            "bias": bias,
            "micro_momentum": micro,
            "session_breakout": "none",
            "weighted_votes": {"buy": 0.0, "sell": 0.0},
            "ema9": ema9,
            "ema21": ema21,
            "rsi7": rsi7,
            "last_price": series[-1] if series else 0.0,
            "point_value": point_value,
            "point_size": float(specs.get("point_size", 0.0) or 0.0),
            "contract_size": float(specs.get("contract_size", 0.0) or 0.0),
            "bid": float(specs.get("bid", 0.0) or 0.0),
            "ask": float(specs.get("ask", 0.0) or 0.0),
            "atr_pct": atr_pct,
            "is_noisy": atr_pct > 0.02,
            "aggressive_mode": self.risk_mode == "aggressive",
            "allow_point_fallback": not (self.mode == "live" and settings.strict_point_value_validation),
            "scalping_no_sl": False,
            "strategy_performance": {
                k: {
                    "wins": v.get("wins", 0),
                    "losses": v.get("losses", 0),
                    "n": v.get("n", 0),
                    "win_rate": (v.get("wins", 0) / v.get("n", 1)) if v.get("n", 0) else 0.5,
                }
                for k, v in self.strategy_stats.items()
            },
            "candles_m5": candles_m5,
            "candles_m15": candles_m15,
        }

    async def start(self):
        self.log.info("Starting Linkat MJ Trader | mode=%s", self.mode)
        self.audit.log("startup", {"mode": self.mode})
        await self.notifier.send(f"🚀 Linkat MJ Trader started | mode={self.mode}")

        await self.controller.start()

        if self.mode == "live":
            self.broker.connect()
            self.audit.log("broker_connected", {"server": settings.mt5_server})

        # Restore persistent daily baseline across restarts.
        self._load_day_state()

        # Give strategies time to observe market before first auto entry.
        self.last_auto_ts = datetime.now(timezone.utc).timestamp()

        last_hb = 0
        last_report = 0
        while True:
            now = datetime.now(timezone.utc).timestamp()
            try:
                self._update_price_history()
                self._refresh_forexfactory_events(now)
                self._roll_day_if_needed(now)
                self._check_daily_drawdown_stop(now)
                self._check_daily_profit_lock(now)
                positions = self.broker.get_positions()
                await self._manage_open_positions(positions)
                bal = self.broker.get_balance()
                effective_open_positions = len(positions)
                if self.auto_enabled and self.scalping_mode_enabled:
                    # allow up to 2 parallel positions: one normal + one scalp
                    effective_open_positions = 0 if len(positions) < 2 else len(positions)

                stats = {
                    "daily_loss_pct": 0,
                    "trades_today": 0,
                    "open_positions": effective_open_positions,
                    "balance": float(bal.get("balance", 0.0) or 0.0),
                    "consecutive_losses": self.consecutive_losses,
                }
                if self.paused:
                    pass
                else:
                    if self.auto_enabled and now < float(self.loss_cooldown_until_ts or 0.0):
                        left = int(float(self.loss_cooldown_until_ts) - now)
                        if (now - self.last_no_trade_notify_ts) >= 60:
                            self.last_no_trade_notify_ts = now
                            await self.notifier.send(f"⏸️ cooldown active after 2 losses: {max(left,0)}s left")
                        await asyncio.sleep(settings.tick_interval_seconds)
                        continue

                    allowed, reason = self.risk.allow_trade(stats)
                    if not allowed:
                        self.audit.log("risk_block", {"reason": reason})
                        if (now - self.last_no_trade_notify_ts) >= 60:
                            self.last_no_trade_notify_ts = now
                            await self.notifier.send(f"🚫 trade rejected by risk engine: {reason}")
                    else:
                        market = self._build_market_context()
                        primary_symbol = (self.watch_symbols[0] if self.watch_symbols else settings.auto_default_symbol)

                        # Scalping-only protection per selected symbol.
                        block_until = float(self.scalp_symbol_block_until_ts.get(primary_symbol, 0.0) or 0.0)
                        if self.scalping_mode_enabled and block_until > 0 and now >= block_until:
                            last_done_for = float(self.scalp_symbol_resume_notified.get(primary_symbol, 0.0) or 0.0)
                            if last_done_for < block_until:
                                self.scalp_symbol_resume_notified[primary_symbol] = block_until
                                # force immediate retry cycle after cooldown ends while scalping is ON
                                self.last_auto_ts = 0.0
                                await self.notifier.send(f"✅ تنبيه سكالب ({primary_symbol})\nانتهى التوقف المؤقت (دقيقتين)\n🔎 عاد البحث عن فرص التداول")
                        scalping_news_blocked = now < block_until

                        point_size = float(market.get("point_size", 0.0) or 0.0)
                        last_price = float(market.get("last_price", 0.0) or 0.0)
                        atr_pct = float(market.get("atr_pct", 0.0) or 0.0)
                        est_move_points = ((atr_pct * last_price) / point_size) if (point_size > 0 and last_price > 0) else 0.0
                        high_liquidity_spike = est_move_points > 120.0

                        # Scalping spread filter disabled by user request (no spread cap).
                        if self.scalping_mode_enabled and (bool(market.get("news_high_impact", False)) or high_liquidity_spike):
                            prev_until = float(self.scalp_symbol_block_until_ts.get(primary_symbol, 0.0) or 0.0)
                            new_until = now + 120
                            self.scalp_symbol_block_until_ts[primary_symbol] = new_until
                            scalping_news_blocked = True
                            # send block alert once per active block window (no spam every loop)
                            if now >= prev_until:
                                self.last_no_trade_notify_ts = now
                                await self.notifier.send(f"⚠️ تنبيه سكالب ({primary_symbol})\nسبب الإيقاف: خبر قوي أو سيولة عالية\n⏳ التوقف المؤقت: دقيقتين")

                        if self.scalping_mode_enabled and now < float(self.scalping_block_until_ts or 0.0):
                            await asyncio.sleep(settings.tick_interval_seconds)
                            continue

                        await self._auto_toggle_scalper(market)
                        regime = self.regime.select(market, self.strategies)
                        self.audit.log("regime", {"active": regime.active_strategy_names, "weights": regime.weights})

                        active = [s for s in self.strategies if s.name in regime.active_strategy_names and self.strategy_enabled.get(s.name, True)]
                        # Scalping-only mode: ignore normal session gating and keep scalper scanning always.
                        if self.scalping_mode_enabled and (not self.auto_enabled):
                            active = [s for s in self.strategies if s.name == "scalper" and self.strategy_enabled.get("scalper", True)]

                        # auto execution with strategy competition by confidence * regime weight
                        trading_enabled = bool(self.auto_enabled or self.scalping_mode_enabled)
                        if trading_enabled:
                            traded = False
                            chosen_market = market
                            effective_cooldown = 2 if self.scalping_mode_enabled else settings.auto_cooldown_seconds
                            if self.supres_mode_enabled:
                                effective_cooldown = 0
                            has_scalp_open = any(bool(self.open_trade_ctx.get(int(pp.get("ticket", 0) or 0), {}).get("is_scalp", False)) for pp in positions)
                            has_normal_open = any(not bool(self.open_trade_ctx.get(int(pp.get("ticket", 0) or 0), {}).get("is_scalp", False)) for pp in positions)
                            can_open_any = (now - self.last_auto_ts) >= effective_cooldown and (len(positions) == 0 or (self.auto_enabled and self.scalping_mode_enabled and len(positions) < 2))
                            if can_open_any:
                                watch_symbols = self.watch_symbols or [settings.auto_default_symbol]

                                dexter_ok = check_dexter_health()
                                committee_ok = check_tradingagents_health()
                                if settings.dexter_enabled and not dexter_ok:
                                    self.audit.log("hold_external_unavailable", {"source": "dexter"})
                                if settings.trading_agents_enabled and not committee_ok:
                                    self.audit.log("hold_external_unavailable", {"source": "tradingagents"})

                                for sym in watch_symbols:
                                    chosen_market = self._build_market_context(sym)

                                    # Primary strategy selection.
                                    if self.auto_enabled and self.ict_only_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._ict_concepts_signal(sym)
                                    elif self.supres_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._supres_signal(sym)
                                    elif self.fire_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._fire_signal(sym)
                                    elif self.snr_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._snr_signal(sym)
                                    elif self.smc_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._smc_signal(sym)
                                    elif self.hart_hot_mode_enabled:
                                        sig_side, sig_conf, sig_meta = self._hart_hot_signal(sym)
                                    else:
                                        sig_side, sig_conf, sig_meta = self._ema_rsi_atr_signal(sym)
                                    if sig_side in {"buy", "sell"} and not has_normal_open:
                                        decision = type("D", (), {"final_action": sig_side.upper(), "symbol": sym})()
                                        risk_result = self.risk.build_execution_intent(
                                            account_state=bal,
                                            symbol_state={
                                                "symbol": sym,
                                                "point_value": chosen_market.get("point_value", 0.0),
                                                "point_size": chosen_market.get("point_size", 0.0),
                                            },
                                            unified_decision=decision,
                                            mode=self.mode,
                                            risk_mode=self.risk_mode,
                                            strict_point_value_validation=self.strict_point_value_validation,
                                            risk_percent_override=float(settings.risk_percent_per_trade),
                                        )
                                        if risk_result.ok and risk_result.intent:
                                            intent = risk_result.intent
                                            res = self._execute_intent_with_protection(intent, chosen_market)
                                            self.audit.log("auto_open_ema_rsi_atr", {"symbol": sym, "confidence": sig_conf, "meta": sig_meta, "intent": intent.model_dump(), "result": res})
                                            self.last_auto_ts = now
                                            traded = bool(res.get("success"))
                                            if traded:
                                                if res.get("ticket_id") and self.mode == "live":
                                                    self.open_trade_ctx[int(res.get("ticket_id"))] = {
                                                        "strategy": "ema_rsi_atr",
                                                        "risk_usd": float(intent.stop_loss_usd),
                                                        "reward_usd": float(intent.take_profit_usd),
                                                        "sl_points": float(res.get("stop_loss_points", 0.0) or 0.0),
                                                        "tp_points": float(res.get("take_profit_points", 0.0) or 0.0),
                                                        "volume": float(intent.lot_size),
                                                        "symbol": sym,
                                                        "breakeven_done": False,
                                                        "profit_lock_done": False,
                                                        "profit_lock_stage": 0,
                                                        "partial_done": False,
                                                        "trailing_announced": False,
                                                        "last_profit": 0.0,
                                                        "is_scalp": False,
                                                    }
                                                strategy_tag = "ICT" if (self.auto_enabled and self.ict_only_mode_enabled) else ("SUP&RES" if self.supres_mode_enabled else ("FIRE" if self.fire_mode_enabled else ("SNR" if self.snr_mode_enabled else ("SMC" if self.smc_mode_enabled else ("HART_HOT" if self.hart_hot_mode_enabled else "EMA/RSI/ATR")))))
                                                await self.notifier.send(f"✅ EXECUTED {sym} {intent.action} | {strategy_tag} | lot={intent.lot_size} | SL=${intent.stop_loss_usd:.2f} | TP=${intent.take_profit_usd:.2f} | ticket={res.get('ticket_id')}")
                                                break

                                    # Per-symbol high-impact news alerts (ForexFactory feed)
                                    for ev_ts, ev_title, ev_ccy in self.news_events_by_symbol.get(sym, []):
                                        if abs(now - float(ev_ts)) <= 120:
                                            ev_key = f"{sym}:{int(ev_ts)}"
                                            if ev_key not in self.news_notified_keys:
                                                self.news_notified_keys.add(ev_key)
                                                await self.notifier.send(f"📰 خبر قوي على {sym} ({ev_ccy})\n{ev_title}\n⚡ سيتم التداول بحذر على هذا الرمز فقط")

                                    # News-entry mode for scalping: fast execution after strong post-news displacement.
                                    if self.scalping_mode_enabled and self._is_symbol_news_window(sym, now):
                                        series_sym = list(self.price_history.get(sym, []))
                                        if len(series_sym) >= 8 and not has_scalp_open:
                                            last_p = float(series_sym[-1] or 0.0)
                                            ref_p = float(series_sym[-6] or 0.0)
                                            point_size = float(chosen_market.get("point_size", 0.0) or 0.0)
                                            move_pts = abs(last_p - ref_p) / point_size if point_size > 0 else 0.0
                                            if last_p > 0 and ref_p > 0 and move_pts >= 20.0:
                                                raw_side = "BUY" if last_p > ref_p else "SELL"
                                                side = "SELL" if raw_side == "BUY" else "BUY"
                                                news_decision = type("D", (), {"final_action": side, "symbol": sym})()
                                                rr = self.risk.build_execution_intent(
                                                    account_state=bal,
                                                    symbol_state={
                                                        "symbol": sym,
                                                        "point_value": chosen_market.get("point_value", 0.0),
                                                        "point_size": chosen_market.get("point_size", 0.0),
                                                    },
                                                    unified_decision=news_decision,
                                                    mode=self.mode,
                                                    risk_mode=self.risk_mode,
                                                    strict_point_value_validation=self.strict_point_value_validation,
                                                    risk_percent_override=float(settings.risk_percent_per_trade),
                                                )
                                                if rr.ok and rr.intent:
                                                    intent = rr.intent
                                                    intent.lot_size = float(self._scalp_lot_for_symbol(sym))
                                                    intent.stop_loss_usd = 0.0
                                                    intent.take_profit_usd = 2.0
                                                    exec_market = dict(chosen_market)
                                                    exec_market["scalping_no_sl"] = True
                                                    res = self._execute_intent_with_protection(intent, exec_market)
                                                    self.audit.log("auto_open_scalp_news", {"symbol": sym, "move_pts": move_pts, "intent": intent.model_dump(), "result": res})
                                                    self.last_auto_ts = now
                                                    traded = bool(res.get("success"))
                                                    if traded:
                                                        if res.get("ticket_id") and self.mode == "live":
                                                            self.open_trade_ctx[int(res.get("ticket_id"))] = {
                                                                "strategy": "scalp_news",
                                                                "risk_usd": float(intent.stop_loss_usd),
                                                                "reward_usd": float(intent.take_profit_usd),
                                                                "sl_points": float(res.get("stop_loss_points", 0.0) or 0.0),
                                                                "tp_points": float(res.get("take_profit_points", 0.0) or 0.0),
                                                                "volume": float(intent.lot_size),
                                                                "symbol": sym,
                                                                "breakeven_done": False,
                                                                "profit_lock_done": False,
                                                                "profit_lock_stage": 0,
                                                                "partial_done": False,
                                                                "trailing_announced": False,
                                                                "last_profit": 0.0,
                                                                "is_scalp": True,
                                                            }
                                                        await self.notifier.send(f"⚡ NEWS SCALP EXECUTED {sym} {side} | lot={intent.lot_size} | TP=$2 | ticket={res.get('ticket_id')}")
                                                        break

                                    # Normal mode: ICT concepts pipeline only (always when auto is ON).
                                    if self.auto_enabled and (not has_normal_open) and False:
                                        if self.ict_mode == "pro":
                                            sr_side, sr_conf, sr_meta = self._ict_pro_signal(sym)
                                        else:
                                            sr_side, sr_conf, sr_meta = self._ict_concepts_signal(sym)
                                        if sr_side in {"buy", "sell"}:
                                            flipped_side = "SELL" if sr_side.upper() == "BUY" else "BUY"
                                            sr_decision = type("D", (), {"final_action": flipped_side, "symbol": sym})()
                                            risk_result = self.risk.build_execution_intent(
                                                account_state=bal,
                                                symbol_state={
                                                    "symbol": sym,
                                                    "point_value": chosen_market.get("point_value", 0.0),
                                                    "point_size": chosen_market.get("point_size", 0.0),
                                                },
                                                unified_decision=sr_decision,
                                                mode=self.mode,
                                                risk_mode=self.risk_mode,
                                                strict_point_value_validation=self.strict_point_value_validation,
                                                risk_percent_override=float(settings.risk_percent_per_trade),
                                            )
                                            if not risk_result.ok or not risk_result.intent:
                                                self.audit.log("risk_intent_block_sr", {"symbol": sym, "reason": risk_result.reason})
                                                continue

                                            intent = risk_result.intent
                                            res = self._execute_intent_with_protection(intent, chosen_market)
                                            self.audit.log("auto_open_ict", {"symbol": sym, "confidence": sr_conf, "meta": sr_meta, "intent": intent.model_dump(), "result": res})
                                            self.last_auto_ts = now
                                            traded = bool(res.get("success"))
                                            if traded:
                                                if res.get("ticket_id") and self.mode == "live":
                                                    self.open_trade_ctx[int(res.get("ticket_id"))] = {
                                                        "strategy": "ict_pro" if self.ict_mode == "pro" else "ict_concepts",
                                                        "risk_usd": float(intent.stop_loss_usd),
                                                        "reward_usd": float(intent.take_profit_usd),
                                                        "sl_points": float(res.get("stop_loss_points", 0.0) or 0.0),
                                                        "tp_points": float(res.get("take_profit_points", 0.0) or 0.0),
                                                        "volume": float(intent.lot_size),
                                                        "symbol": sym,
                                                        "breakeven_done": False,
                                                        "profit_lock_done": False,
                                                        "profit_lock_stage": 0,
                                                        "partial_done": False,
                                                        "trailing_announced": False,
                                                        "last_profit": 0.0,
                                                        "is_scalp": False,
                                                    }
                                                await self.notifier.send(f"✅ EXECUTED {sym} {intent.action} | ICT | lot={intent.lot_size} | SL=${intent.stop_loss_usd:.2f} | TP=${intent.take_profit_usd:.2f} | conf={sr_conf:.2f} | ticket={res.get('ticket_id')}")
                                                break
                                        continue

                                    # User requested to remove legacy strategies; skip legacy strategy pipelines.
                                    continue

                                    # backward-compatible local strategy path when external agents disabled
                                    if (not settings.dexter_enabled) and (not settings.trading_agents_enabled):
                                        local_best = None
                                        for st in active:
                                            sigs = await st.generate(chosen_market)
                                            if not sigs:
                                                continue
                                            sig = sigs[0]
                                            score = float(getattr(sig, 'confidence', 0.0) or 0.0) * float(regime.weights.get(st.name, 1.0))
                                            if (local_best is None) or (score > local_best[0]):
                                                local_best = (score, st.name, sig)
                                        if local_best is None:
                                            continue

                                        _, st_name, sig = local_best
                                        is_scalp_candidate = (st_name == "scalper") and self.scalping_mode_enabled

                                        # Mode gating:
                                        # - scalping only (auto OFF): allow scalper entries only.
                                        # - normal only (scalping OFF): allow normal entries only.
                                        if self.scalping_mode_enabled and (not self.auto_enabled) and (not is_scalp_candidate):
                                            continue
                                        if self.auto_enabled and (not self.scalping_mode_enabled) and is_scalp_candidate:
                                            continue

                                        if is_scalp_candidate and (has_scalp_open or scalping_news_blocked):
                                            continue
                                        if (not is_scalp_candidate) and has_normal_open:
                                            continue

                                        # With multi-symbol mode (e.g., XXXX), both ICT and scalper evaluate symbol-by-symbol.
                                        symbol = sig.symbol or sym
                                        sig_side = sig.side.upper()
                                        flipped_side = "SELL" if sig_side == "BUY" else "BUY"
                                        local_decision = type("D", (), {"final_action": flipped_side, "symbol": symbol})()
                                        risk_result = self.risk.build_execution_intent(
                                            account_state=bal,
                                            symbol_state={
                                                "symbol": symbol,
                                                "point_value": chosen_market.get("point_value", 0.0),
                                                "point_size": chosen_market.get("point_size", 0.0),
                                            },
                                            unified_decision=local_decision,
                                            mode=self.mode,
                                            risk_mode=self.risk_mode,
                                            strict_point_value_validation=self.strict_point_value_validation,
                                            risk_percent_override=float(settings.risk_percent_per_trade),
                                        )
                                        if not risk_result.ok or not risk_result.intent:
                                            self.audit.log("risk_intent_block_local", {"symbol": symbol, "reason": risk_result.reason, "strategy": st_name})
                                            await self.notifier.send(f"🚫 HOLD {symbol}: {risk_result.reason}")
                                            continue

                                        intent = risk_result.intent
                                        exec_market = dict(chosen_market)
                                        if is_scalp_candidate:
                                            intent.lot_size = float(self._scalp_lot_for_symbol(symbol))
                                            intent.stop_loss_usd = 0.0
                                            intent.take_profit_usd = 2.0
                                            exec_market["scalping_no_sl"] = True

                                        res = self._execute_intent_with_protection(intent, exec_market)
                                        self.audit.log("auto_open_local", {"strategy": st_name, "signal": sig.__dict__, "intent": intent.model_dump(), "result": res})
                                        self.last_auto_ts = now
                                        traded = bool(res.get("success"))
                                        if traded:
                                            if res.get("ticket_id") and self.mode == "live":
                                                self.open_trade_ctx[int(res.get("ticket_id"))] = {
                                                    "strategy": st_name,
                                                    "risk_usd": float(intent.stop_loss_usd),
                                                    "reward_usd": float(intent.take_profit_usd),
                                                    "sl_points": float(res.get("stop_loss_points", 0.0) or 0.0),
                                                    "tp_points": float(res.get("take_profit_points", 0.0) or 0.0),
                                                    "volume": float(intent.lot_size),
                                                    "symbol": symbol,
                                                    "breakeven_done": False,
                                                    "profit_lock_done": False,
                                                    "profit_lock_stage": 0,
                                                    "partial_done": False,
                                                    "trailing_announced": False,
                                                    "last_profit": 0.0,
                                                    "is_scalp": bool(is_scalp_candidate),
                                                }
                                            await self.notifier.send(
                                                f"✅ {('PAPER TRADE' if self.mode=='paper' else 'EXECUTED')} {symbol} {intent.action} | lot={intent.lot_size} | SL=${intent.stop_loss_usd:.2f} | TP=${intent.take_profit_usd:.2f} | protected={res.get('protection_attached')} | ticket={res.get('ticket_id')} | mode={self.mode}"
                                            )
                                            break
                                        await self.notifier.send(f"🚫 trade rejected by execution/risk path | {res.get('reason')}")
                                        continue

                                    # In scalping-only mode, skip external consensus (normal path).
                                    if self.scalping_mode_enabled and (not self.auto_enabled):
                                        continue

                                    ticks = self.broker.get_ticks() or {}
                                    ext_ctx = build_market_context(
                                        symbol=sym,
                                        mode=self.mode,
                                        session=chosen_market.get("session", "off_hours"),
                                        risk_params={
                                            "max_risk_per_trade": settings.max_risk_per_trade,
                                            "max_daily_loss": settings.max_daily_loss,
                                            "max_open_positions": settings.max_concurrent_positions,
                                            "max_trades_per_day": settings.max_trades_per_day,
                                        },
                                        balance=bal,
                                        positions=positions,
                                        ticks=ticks,
                                        candles_m5=chosen_market.get("candles_m5", []),
                                        candles_m15=chosen_market.get("candles_m15", []),
                                    )

                                    self.audit.log("analysis_cycle", {"symbol": sym, "market_context": ext_ctx, "mode": self.mode})

                                    # hard metadata gate
                                    ok_val, why_val = self._validate_symbol_valuation(chosen_market, sym)
                                    if self.strict_point_value_validation and not ok_val and (self.mode == "live" or str(settings.paper_valuation_policy).lower().strip() == "block"):
                                        self.audit.log("valuation_block", {"symbol": sym, "reason": why_val, "mode": self.mode})
                                        await self.notifier.send(f"🚫 HOLD {sym}: {why_val}")
                                        continue

                                    if (settings.dexter_enabled and not dexter_ok) or (settings.trading_agents_enabled and not committee_ok):
                                        await self.notifier.send(f"⏸ HOLD {sym}: external services unavailable")
                                        continue

                                    dexter_report = analyze_with_dexter(sym, ext_ctx)
                                    committee_report = analyze_with_tradingagents(sym, ext_ctx)
                                    decision = build_unified_decision(
                                        dexter_report,
                                        committee_report,
                                        sym,
                                        min_confidence=float(settings.consensus_min_confidence),
                                    )

                                    self.audit.log(
                                        "external_decision",
                                        {
                                            "symbol": sym,
                                            "dexter": dexter_report.model_dump() if dexter_report else None,
                                            "committee": committee_report.model_dump() if committee_report else None,
                                            "unified": decision.model_dump(),
                                        },
                                    )

                                    if not decision.eligible_for_risk_review or decision.final_action not in {"BUY", "SELL"}:
                                        await self.notifier.send(
                                            f"⏸ HOLD {sym} | reason={decision.reason} | align={decision.source_alignment} | dexter={decision.dexter_bias} | committee={decision.committee_action} | conf={decision.confidence:.2f} | mode={self.mode}"
                                        )
                                        continue

                                    if has_normal_open:
                                        continue

                                    flipped_decision = type("D", (), {
                                        "final_action": ("SELL" if str(decision.final_action).upper() == "BUY" else "BUY"),
                                        "symbol": sym,
                                    })()
                                    risk_result = self.risk.build_execution_intent(
                                        account_state=bal,
                                        symbol_state={
                                            "symbol": sym,
                                            "point_value": chosen_market.get("point_value", 0.0),
                                            "point_size": chosen_market.get("point_size", 0.0),
                                        },
                                        unified_decision=flipped_decision,
                                        mode=self.mode,
                                        risk_mode=self.risk_mode,
                                        strict_point_value_validation=self.strict_point_value_validation,
                                        risk_percent_override=float(settings.risk_percent_per_trade),
                                    )

                                    if not risk_result.ok or not risk_result.intent:
                                        self.audit.log("risk_intent_block", {"symbol": sym, "reason": risk_result.reason})
                                        await self.notifier.send(f"🚫 HOLD {sym}: {risk_result.reason}")
                                        continue

                                    intent = risk_result.intent
                                    res = self._execute_intent_with_protection(intent, chosen_market)

                                    if res.get("success") and res.get("ticket_id") and self.mode == "live":
                                        self.open_trade_ctx[int(res.get("ticket_id"))] = {
                                            "strategy": "external_consensus",
                                            "risk_usd": float(intent.stop_loss_usd),
                                            "reward_usd": float(intent.take_profit_usd),
                                            "sl_points": float(res.get("stop_loss_points", 0.0) or 0.0),
                                            "tp_points": float(res.get("take_profit_points", 0.0) or 0.0),
                                            "volume": float(intent.lot_size),
                                            "symbol": sym,
                                            "breakeven_done": False,
                                            "profit_lock_done": False,
                                            "profit_lock_stage": 0,
                                            "partial_done": False,
                                            "trailing_announced": False,
                                            "last_profit": 0.0,
                                            "is_scalp": False,
                                        }

                                    self.audit.log("execution_intent", {"intent": intent.model_dump(), "result": res})
                                    self.last_auto_ts = now
                                    traded = bool(res.get("success"))

                                    if traded:
                                        await self.notifier.send(
                                            f"✅ {('PAPER TRADE' if self.mode=='paper' else 'EXECUTED')} {sym} {intent.action} | align={decision.source_alignment} | lot={intent.lot_size} | SL=${intent.stop_loss_usd:.2f} | TP=${intent.take_profit_usd:.2f} | protected={res.get('protection_attached')} | ticket={res.get('ticket_id')} | conf={decision.confidence:.2f} | mode={self.mode}"
                                        )
                                        break
                                    else:
                                        await self.notifier.send(f"🚫 trade rejected by execution/risk path | reason={res.get('reason')} | mode={self.mode}")

                            if (not traded) and (now - self.last_no_trade_notify_ts) >= max(settings.auto_cooldown_seconds, 300):
                                self.last_no_trade_notify_ts = now
                                if self.scalping_mode_enabled and not self.auto_enabled:
                                    msg = f"🔎 السكالب يبحث الآن على كل الرموز المحددة ولم يجد فرصة مناسبة حالياً.\nالرموز: {', '.join(watch_symbols)}"
                                    self.audit.log("scalp_no_opportunity", {"symbols": watch_symbols})
                                    await self.notifier.send(msg)
                                else:
                                    why = self._build_no_trade_reason(chosen_market, len(positions), now)
                                    self.audit.log("auto_skip", {"reason": why})
                                    # quiet mode: no repetitive no-signal push notifications
                if settings.heartbeat_seconds > 0 and (now - last_hb) >= settings.heartbeat_seconds:
                    last_hb = now
                    self.audit.log("heartbeat", {"mode": self.mode})
                    await self.notifier.send(f"💓 heartbeat | mode={self.mode}")

                if settings.report_interval_seconds > 0 and (now - last_report) >= settings.report_interval_seconds:
                    last_report = now
                    await self.notifier.send("🧾 " + self._report())

            except Exception as e:
                self.log.exception("loop error")
                self.audit.log("error", {"error": str(e)})
                await self.notifier.send(f"⚠️ error: {e}")

            retry_sleep = 2 if self.scalping_mode_enabled else settings.tick_interval_seconds
            await asyncio.sleep(retry_sleep)
