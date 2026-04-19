from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters


class TelegramController:
    def __init__(self, token: str, allowed_chat_id: str, callbacks: dict):
        self.enabled = bool(token and allowed_chat_id)
        self.allowed_chat_id = str(allowed_chat_id or "")
        self.callbacks = callbacks
        self.app = Application.builder().token(token).build() if self.enabled else None
        self.keyboard = ReplyKeyboardMarkup(
            [
                ["❗ الحالة", "⚙️ المخاطرة"],
                ["▶️ تشغيل البوت", "⏹️ إيقاف البوت"],
                ["0.01", "0.02", "0.03"],
                ["ICT", "sup&res", "SNR"],
                ["🥇 XAUUSD", "💱 FOREX"],
                ["🪙 CRYPTO", "🛢️ OIL"],
                ["🧩 X X X X"],
            ],
            resize_keyboard=True,
            one_time_keyboard=False,
            input_field_placeholder="اختر إجراء سريع أو اكتب /help",
        )

    def _is_allowed(self, update: Update) -> bool:
        cid = str(update.effective_chat.id) if update.effective_chat else ""
        return cid == self.allowed_chat_id

    async def _reject(self, update: Update):
        await update.message.reply_text("Unauthorized")

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text("✅ لوحة التحكم جاهزة\nاستخدم الأزرار السريعة بالأسفل أو /help للتفاصيل.", reply_markup=self.keyboard)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(
            "🎛️ *Linkat MJ Trader — Control Panel*\n\n"
            "*المراقبة:*\n"
            "• /status  • /balance  • /positions  • /pnl\n"
            "• /today   • /report\n\n"
            "*التشغيل:*\n"
            "• /auto_on  • /auto_off\n"
            "• /paper    • /live CONFIRM\n"
            "• /pause    • /resume\n\n"
            "*المخاطر والحماية:*\n"
            "• /risk\n"
            "• /set_mode conservative|balanced|aggressive\n"
            "• /set_slusd 2.0   (SL$ per 0.01 lot)\n"
            "• أزرار 0.01 / 0.02 / 0.03 لضبط lot+SL/TP مباشرة\n"
            "• RR ثابت دائمًا 1:2\n"
            "• /strict_point_value on|off\n"
            "• /recovery_preset  • /attack_preset  • /gold_preset\n"
            "• /close_all CONFIRM\n\n"
            "*الاستراتيجيات والرموز:*\n"
            "• /strategies\n"
            "• /enable smc_ict\n"
            "• /disable scalper\n"
            "• /symbols\n"
            "• /set_symbols XAUUSD.m,XAGUSD.m,USDCAD.m,GBPUSD.m,USDJPY.m,AUDJPY.m,AUDUSD.m,BTCUSD.m,ETHUSD.m\n"
            "• زر 🥇 XAUUSD: ذهب + فضة مقابل الدولار\n"
            "• زر 💱 FOREX: EURUSD + AUDUSD + EURGBP + USDJPY\n"
            "• زر 🪙 CRYPTO: BTCUSD + ETHUSD\n"
            "• زر 🛢️ OIL: BRENT\n"
            "• زر 🧩 X X X X: كل الرموز المضافة (ذهب + فوركس + كريبتو + نفط)\n\n"
            "*الأوامر اليدوية:*\n"
            "• /buy SYMBOL LOT\n"
            "• /sell SYMBOL LOT\n"
            "• /close TICKET\n"
            "• /sl_tp TICKET SL TP",
            reply_markup=self.keyboard,
            parse_mode="Markdown",
        )

    async def on_button_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        txt = (update.message.text or '').strip()

        awaiting = context.user_data.get("awaiting_value")
        if txt in {"🎚️ تعديل SL$", "ℹ️ المساعدة", "📊 الحالة"}:
            context.user_data.pop("awaiting_value", None)
        elif awaiting in {"slusd", "rr"}:
            try:
                float(txt)
            except Exception:
                await update.message.reply_text("❌ قيمة غير صالحة، ابعت رقم فقط.\nمثال: 2 أو 1.5")
                return
            if awaiting == "slusd":
                res = self.callbacks["set_slusd"](txt)
            else:
                res = self.callbacks["set_rr"](txt)
            context.user_data.pop("awaiting_value", None)
            await update.message.reply_text(res)
            return

        if txt in {'📊 الحالة', '❗ الحالة'}:
            return await self.cmd_status(update, context)
        if txt == '💰 الرصيد':
            return await self.cmd_balance(update, context)
        if txt in {'📂 الصفقات', '📂 ربح/خسارة', '📈 ربح/خسارة'}:
            return await self.cmd_pnl(update, context)
        if txt == '📈 الربح/الخسارة':
            return await self.cmd_pnl(update, context)
        if txt == '⏸ إيقاف':
            return await self.cmd_pause(update, context)
        if txt == '▶️ متابعة':
            return await self.cmd_resume(update, context)
        if txt == '🧪 وضع تجريبي':
            return await self.cmd_paper(update, context)
        if txt == '⚡ وضع حي':
            context.args = ['CONFIRM']
            return await self.cmd_live(update, context)
        if txt == '🛑 اغلاق الكل':
            context.args = ['CONFIRM']
            return await self.cmd_close_all(update, context)
        if txt == '🟢 شراء ذهب 0.01':
            context.args = ['XAUUSD.m', '0.01']
            return await self.cmd_buy(update, context)
        if txt == '🔴 بيع ذهب 0.01':
            context.args = ['XAUUSD.m', '0.01']
            return await self.cmd_sell(update, context)
        if txt == '🤖 تشغيل تلقائي':
            return await self.cmd_auto_on(update, context)
        if txt == '🛑 إيقاف تلقائي':
            return await self.cmd_auto_off(update, context)
        if txt in {'🧾 تقرير اليوم', '📊 trades_today'}:
            return await self.cmd_report(update, context)
        if txt == 'ℹ️ المساعدة':
            return await self.cmd_help(update, context)
        if txt in {'🧾 تقرير', '📊 trades_today'}:
            return await self.cmd_report(update, context)
        if txt == '📅 اليوم':
            return await self.cmd_today(update, context)
        if txt == '▶️ تشغيل البوت':
            return await self.cmd_auto_on(update, context)
        if txt in {'⏹️ إيقاف البوت', '⏸️ إيقاف مؤقت', '⛔ إيقاف التلقائي', '⛔ إيقاف الكل'}:
            return await self.cmd_auto_off(update, context)
        if txt == '⚙️ المخاطرة':
            return await self.cmd_risk(update, context)
        if txt == 'ICT':
            return await update.message.reply_text(self.callbacks["ict_preset"]())
        if txt == 'sup&res':
            return await update.message.reply_text(self.callbacks["supres_preset"]())
        if txt == 'SNR':
            return await update.message.reply_text(self.callbacks["snr_preset"]())
        if txt == '🛡️ إعداد آمن (Safe Preset)':
            return await self.cmd_safe_preset(update, context)
        if txt == '🎚️ تعديل SL$':
            context.user_data["awaiting_value"] = "slusd"
            return await update.message.reply_text("ابعث قيمة SL بالدولار لكل 0.01 لوت.\nمثال: 2")
        if txt == '🎚️ تعديل RR':
            return await update.message.reply_text("ℹ️ RR ثابت دائمًا على 1:2")
        if txt in {'0.01', '🧯 Recovery'}:
            return await self.cmd_recovery_preset(update, context)
        if txt in {'0.02', '🚀 Attack'}:
            return await self.cmd_attack_preset(update, context)
        if txt in {'0.03'}:
            return await update.message.reply_text(self.callbacks["preset_003"]())
        if txt == '🔥 hart hot':
            return await update.message.reply_text(self.callbacks["hart_hot_preset"]())
        if txt == '🧠 SMC':
            return await update.message.reply_text(self.callbacks["smc_preset"]())
        if txt == '🥇 Gold Focus':
            return await self.cmd_gold_preset(update, context)
        if txt == '🎯 الوضع المتوازن':
            context.args = ['balanced']
            return await self.cmd_set_mode(update, context)
        if txt == '🔥 الوضع الهجومي':
            context.args = ['aggressive']
            return await self.cmd_set_mode(update, context)
        if txt in {'🛡️ حماية مشددة ON', '🛡️ حماية ON', '🛡️ حماية مشددة OFF', '🛡️ حماية OFF'}:
            return await update.message.reply_text("ℹ️ مستوى الحماية مضبوط تلقائيًا على وضع آمن أعلى من الوسط")
        if txt == '🧠 الاستراتيجيات':
            return await self.cmd_strategies(update, context)
        if txt == '✅ تفعيل ICT':
            context.args = ['smc_ict']
            return await self.cmd_enable(update, context)
        if txt == '✅ تفعيل Scalper':
            context.args = ['scalper']
            return await self.cmd_enable(update, context)
        if txt == '🚫 تعطيل Scalper':
            context.args = ['scalper']
            return await self.cmd_disable(update, context)
        if txt == '🧭 الرموز':
            return await self.cmd_symbols(update, context)
        if txt in {'🥇 XAUUSD', '🥇 X AUUSD', '⚒️ X USD'}:
            context.args = ['XAUUSD.m,XAGUSD.m']
            return await self.cmd_set_symbols(update, context)
        if txt in {'🪙 CRYPTO', '🪙 CREBTO+OAIL', '🪙 CREBTO'}:
            context.args = ['BTCUSD.m,ETHUSD.m']
            return await self.cmd_set_symbols(update, context)
        if txt in {'🛢️ OIL', '🛢️ النفط'}:
            context.args = ['BRENT.m']
            return await self.cmd_set_symbols(update, context)
        if txt in {'💱 FOREX', '💱 FX MAJORS', '💱 Currency differences', '💱 FX Majors'}:
            context.args = ['EURUSD.m,AUDUSD.m,EURGBP.m,USDJPY.m']
            return await self.cmd_set_symbols(update, context)
        if txt in {'🧩 X X X X', 'X X X X'}:
            context.args = ['XAUUSD.m,XAGUSD.m,EURUSD.m,GBPUSD.m,USDJPY.m,AUDUSD.m,USDCAD.m,EURGBP.m,AUDJPY.m,AUDCAD.m,BTCUSD.m,ETHUSD.m,BRENT.m']
            return await self.cmd_set_symbols(update, context)

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        txt = self.callbacks["status"]()
        await update.message.reply_text(txt)

    async def cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        self.callbacks["pause"]()
        await update.message.reply_text("Paused")

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        self.callbacks["resume"]()
        await update.message.reply_text("Resumed")

    async def cmd_paper(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        self.callbacks["switch_mode"]("paper")
        await update.message.reply_text("Mode switched to paper")

    async def cmd_live(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        arg = context.args[0] if context.args else ""
        if arg != "CONFIRM":
            await update.message.reply_text("Use: /live CONFIRM")
            return
        self.callbacks["switch_mode"]("live")
        await update.message.reply_text("Mode switched to live")

    async def cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["positions"]())

    async def cmd_balance(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["balance"]())

    async def cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["pnl"]())

    async def cmd_close_all(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        arg = context.args[0] if context.args else ""
        if arg != "CONFIRM":
            await update.message.reply_text("Use: /close_all CONFIRM")
            return
        await update.message.reply_text(self.callbacks["close_all"]())

    async def cmd_buy(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        if len(context.args) < 2:
            return await update.message.reply_text("Use: /buy SYMBOL LOT")
        symbol = context.args[0]
        lot = float(context.args[1])
        await update.message.reply_text(self.callbacks["open"](symbol, "buy", lot))

    async def cmd_sell(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        if len(context.args) < 2:
            return await update.message.reply_text("Use: /sell SYMBOL LOT")
        symbol = context.args[0]
        lot = float(context.args[1])
        await update.message.reply_text(self.callbacks["open"](symbol, "sell", lot))

    async def cmd_close(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        if len(context.args) < 1:
            return await update.message.reply_text("Use: /close TICKET")
        ticket = int(context.args[0])
        await update.message.reply_text(self.callbacks["close"](ticket))

    async def cmd_sl_tp(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        if len(context.args) < 3:
            return await update.message.reply_text("Use: /sl_tp TICKET SL TP")
        ticket = int(context.args[0])
        sl = float(context.args[1])
        tp = float(context.args[2])
        await update.message.reply_text(self.callbacks["sl_tp"](ticket, sl, tp))

    async def cmd_auto_on(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["auto_on"]())

    async def cmd_auto_off(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["auto_off"]())

    async def cmd_report(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["report"]())

    async def cmd_symbols(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["symbols"]())

    async def cmd_risk(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["risk"]())

    async def cmd_set_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        mode = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["set_risk_mode"](mode))

    async def cmd_set_rr(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        rr = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["set_rr"](rr))

    async def cmd_set_slusd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        usd = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["set_slusd"](usd))

    async def cmd_today(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["today"]())

    async def cmd_strict_point_value(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        val = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["strict_point_value"](val))

    async def cmd_safe_preset(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["safe_preset"]())

    async def cmd_recovery_preset(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["recovery_preset"]())

    async def cmd_attack_preset(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["attack_preset"]())

    async def cmd_gold_preset(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["gold_preset"]())

    async def cmd_strategies(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        await update.message.reply_text(self.callbacks["strategies"]())

    async def cmd_enable(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        name = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["enable_strategy"](name))

    async def cmd_disable(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        name = context.args[0] if context.args else ""
        await update.message.reply_text(self.callbacks["disable_strategy"](name))

    async def cmd_set_symbols(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._is_allowed(update):
            return await self._reject(update)
        if len(context.args) < 1:
            return await update.message.reply_text("Use: /set_symbols XAUUSD.m,XAGUSD.m,USDCAD.m,GBPUSD.m,USDJPY.m,AUDJPY.m,AUDUSD.m,BTCUSD.m,ETHUSD.m")
        csv_symbols = " ".join(context.args).replace(" ", "")
        await update.message.reply_text(self.callbacks["set_symbols"](csv_symbols))

    async def start(self):
        if not self.enabled:
            return
        self.app.add_handler(CommandHandler("start", self.cmd_start))
        self.app.add_handler(CommandHandler("help", self.cmd_help))
        self.app.add_handler(CommandHandler("status", self.cmd_status))
        self.app.add_handler(CommandHandler("pause", self.cmd_pause))
        self.app.add_handler(CommandHandler("resume", self.cmd_resume))
        self.app.add_handler(CommandHandler("paper", self.cmd_paper))
        self.app.add_handler(CommandHandler("live", self.cmd_live))
        self.app.add_handler(CommandHandler("positions", self.cmd_positions))
        self.app.add_handler(CommandHandler("balance", self.cmd_balance))
        self.app.add_handler(CommandHandler("pnl", self.cmd_pnl))
        self.app.add_handler(CommandHandler("close_all", self.cmd_close_all))
        self.app.add_handler(CommandHandler("buy", self.cmd_buy))
        self.app.add_handler(CommandHandler("sell", self.cmd_sell))
        self.app.add_handler(CommandHandler("close", self.cmd_close))
        self.app.add_handler(CommandHandler("sl_tp", self.cmd_sl_tp))
        self.app.add_handler(CommandHandler("auto_on", self.cmd_auto_on))
        self.app.add_handler(CommandHandler("auto_off", self.cmd_auto_off))
        self.app.add_handler(CommandHandler("report", self.cmd_report))
        self.app.add_handler(CommandHandler("today", self.cmd_today))
        self.app.add_handler(CommandHandler("risk", self.cmd_risk))
        self.app.add_handler(CommandHandler("strict_point_value", self.cmd_strict_point_value))
        self.app.add_handler(CommandHandler("safe_preset", self.cmd_safe_preset))
        self.app.add_handler(CommandHandler("recovery_preset", self.cmd_recovery_preset))
        self.app.add_handler(CommandHandler("attack_preset", self.cmd_attack_preset))
        self.app.add_handler(CommandHandler("gold_preset", self.cmd_gold_preset))
        self.app.add_handler(CommandHandler("set_mode", self.cmd_set_mode))
        self.app.add_handler(CommandHandler("set_rr", self.cmd_set_rr))
        self.app.add_handler(CommandHandler("set_slusd", self.cmd_set_slusd))
        self.app.add_handler(CommandHandler("strategies", self.cmd_strategies))
        self.app.add_handler(CommandHandler("enable", self.cmd_enable))
        self.app.add_handler(CommandHandler("disable", self.cmd_disable))
        self.app.add_handler(CommandHandler("symbols", self.cmd_symbols))
        self.app.add_handler(CommandHandler("set_symbols", self.cmd_set_symbols))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_button_text))
        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling(drop_pending_updates=True)

    async def stop(self):
        if not self.enabled:
            return
        await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()
