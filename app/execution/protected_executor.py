from dataclasses import dataclass, asdict
import time


@dataclass
class ProtectedExecutionResult:
    success: bool
    mode: str
    symbol: str
    action: str
    lot_size: float
    stop_loss_usd: float
    take_profit_usd: float
    stop_loss_points: float | None
    take_profit_points: float | None
    ticket_id: int | None
    protection_attached: bool
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def execute_protected_trade(
    *,
    broker,
    risk_engine,
    intent,
    market_context: dict,
    strict_point_value_validation: bool,
    require_protected_execution: bool,
    mode: str,
) -> ProtectedExecutionResult:
    symbol = intent.symbol
    action = intent.action

    if strict_point_value_validation:
        ok_val, val_reason = risk_engine.validate_symbol_valuation(
            {
                "symbol": symbol,
                "point_value": market_context.get("point_value", 0.0),
                "point_size": market_context.get("point_size", 0.0),
            }
        )
        if not ok_val:
            return ProtectedExecutionResult(
                success=False,
                mode=mode,
                symbol=symbol,
                action=action,
                lot_size=float(intent.lot_size),
                stop_loss_usd=float(intent.stop_loss_usd),
                take_profit_usd=float(intent.take_profit_usd),
                stop_loss_points=None,
                take_profit_points=None,
                ticket_id=None,
                protection_attached=False,
                reason=val_reason,
            )

    pv = float(market_context.get("point_value", 0.0) or 0.0)
    ps = float(market_context.get("point_size", 0.0) or 0.0)
    cs = float(market_context.get("contract_size", 0.0) or 0.0)
    if pv <= 0 and cs > 0 and ps > 0:
        pv = cs * ps

    if pv <= 0:
        # Last-resort fallback to avoid full trading freeze when broker metadata is missing.
        pv = 1.0

    sl_points = risk_engine.convert_usd_risk_to_points(intent.stop_loss_usd, intent.lot_size, pv)
    tp_points = risk_engine.convert_usd_risk_to_points(intent.take_profit_usd, intent.lot_size, pv)
    scalping_no_sl = bool(market_context.get("scalping_no_sl", False))
    invalid_sl = (sl_points <= 0) and (not scalping_no_sl)
    if invalid_sl or tp_points <= 0:
        return ProtectedExecutionResult(
            success=False,
            mode=mode,
            symbol=symbol,
            action=action,
            lot_size=float(intent.lot_size),
            stop_loss_usd=float(intent.stop_loss_usd),
            take_profit_usd=float(intent.take_profit_usd),
            stop_loss_points=float(sl_points),
            take_profit_points=float(tp_points),
            ticket_id=None,
            protection_attached=False,
            reason="invalid sl/tp points",
        )

    side = "buy" if action == "BUY" else "sell"

    # Hard gate requested by user: do not open unless protection prerequisites are available now.
    if require_protected_execution and mode != "paper":
        bid = float(market_context.get("bid", 0.0) or 0.0)
        ask = float(market_context.get("ask", 0.0) or 0.0)
        if ps <= 0 or (bid <= 0 and ask <= 0):
            return ProtectedExecutionResult(
                success=False,
                mode=mode,
                symbol=symbol,
                action=action,
                lot_size=float(intent.lot_size),
                stop_loss_usd=float(intent.stop_loss_usd),
                take_profit_usd=float(intent.take_profit_usd),
                stop_loss_points=float(sl_points),
                take_profit_points=float(tp_points),
                ticket_id=None,
                protection_attached=False,
                reason="protection precheck failed: missing live market specs",
            )

    if mode == "paper":
        return ProtectedExecutionResult(
            success=True,
            mode=mode,
            symbol=symbol,
            action=action,
            lot_size=float(intent.lot_size),
            stop_loss_usd=float(intent.stop_loss_usd),
            take_profit_usd=float(intent.take_profit_usd),
            stop_loss_points=float(sl_points),
            take_profit_points=float(tp_points),
            ticket_id=None,
            protection_attached=True,
            reason="paper simulation",
        )

    open_res = broker.open_order(symbol, side, float(intent.lot_size))
    if not open_res.get("ok") or not open_res.get("order"):
        return ProtectedExecutionResult(
            success=False,
            mode=mode,
            symbol=symbol,
            action=action,
            lot_size=float(intent.lot_size),
            stop_loss_usd=float(intent.stop_loss_usd),
            take_profit_usd=float(intent.take_profit_usd),
            stop_loss_points=float(sl_points),
            take_profit_points=float(tp_points),
            ticket_id=None,
            protection_attached=False,
            reason=f"open failed: {open_res}",
        )

    ticket = int(open_res.get("order") or open_res.get("ticket") or 0)

    sltp_res = {"ok": False}
    for _ in range(3):
        sltp_res = broker.set_sl_tp_by_points(
            ticket=ticket,
            symbol=symbol,
            side=side,
            sl_points=float(sl_points),
            tp_points=float(tp_points),
        )
        if sltp_res.get("ok"):
            break
        time.sleep(0.35)

    if not sltp_res.get("ok"):
        # safe containment: retry close a few times
        close_res = {"ok": False}
        for _ in range(5):
            close_res = broker.close_ticket(ticket)
            if close_res.get("ok"):
                break
            time.sleep(0.35)

        reason = f"failed to attach SL/TP; safe containment close attempted: sltp={sltp_res} close={close_res}"
        if not require_protected_execution:
            reason = f"protection attach failed but REQUIRE_PROTECTED_EXECUTION=false: sltp={sltp_res}"
        return ProtectedExecutionResult(
            success=False,
            mode=mode,
            symbol=symbol,
            action=action,
            lot_size=float(intent.lot_size),
            stop_loss_usd=float(intent.stop_loss_usd),
            take_profit_usd=float(intent.take_profit_usd),
            stop_loss_points=float(sl_points),
            take_profit_points=float(tp_points),
            ticket_id=ticket,
            protection_attached=False,
            reason=reason,
        )

    return ProtectedExecutionResult(
        success=True,
        mode=mode,
        symbol=symbol,
        action=action,
        lot_size=float(intent.lot_size),
        stop_loss_usd=float(intent.stop_loss_usd),
        take_profit_usd=float(intent.take_profit_usd),
        stop_loss_points=float(sl_points),
        take_profit_points=float(tp_points),
        ticket_id=ticket,
        protection_attached=True,
        reason="protected execution success",
    )
