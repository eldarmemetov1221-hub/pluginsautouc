"""Plugin wiring for FunPayCardinal (task spec, sections 15, 16, 22).

Builds the object graph and exposes handlers that the FPC loader binds to
events. It does NOT create its own polling loop - it rides FPC's existing
event loop (section 16). Everything transport-facing is duck-typed so the
core is testable without FunPayCardinal installed.
"""

from __future__ import annotations

from typing import Optional

from .config import (Config, PROVIDER_LABELS, PROVIDER_ORDER,
                     SPARK_BASE_DENOMINATIONS, get_config, normalize_provider)
from .database.db import Database
from .database.repository import Repository
from .errors import SparkCriticalError
from .fazer.checker import FazerChecker
from .kupikod.checker import KupikodChecker
from .funpay import orders as funpay_orders
from .funpay.messenger import FunPayMessenger
from .liogames.client import LioGamesClient
from .services.admin_service import AdminService
from .services.buyer_service import BuyerService
from .services.finance_store import FinanceStore
from .services.order_service import OrderService
from .services.retry_service import RetryService
from .spark.client import SparkChecker
from .utils.logger import get_logger

log = get_logger("plugin")

# Must match UUID in plugins/pubg_uc_spark.py - used to catch FPC's plugin-card
# "Настройки" callback for THIS plugin.
PLUGIN_UUID = "8f3a2c10-9b7e-4d5a-8c21-1f6e37330959"


class Plugin:
    """Holds the wired object graph for one FPC instance."""

    def __init__(self, cardinal, config: Optional[Config] = None, *, async_mode: bool = True):
        self.cardinal = cardinal
        self.cfg = config or get_config()
        self.db = Database(self.cfg.database_path)
        self.repo = Repository(self.db)
        self.messenger = FunPayMessenger(cardinal, self.cfg, self.repo)
        self.checker = SparkChecker(self.cfg)
        self.fazer = FazerChecker(self.cfg)
        self.kupikod = KupikodChecker(self.cfg)
        # retry calls _perform_check(code_id) and reports via _on_result.
        self.retry = RetryService(
            self.cfg, self._perform_check, self._on_result, async_mode=async_mode
        )
        self.orders = OrderService(self.cfg, self.repo, self.messenger, self.retry)
        self.admin = AdminService(self.cfg, self.repo, self.orders)
        self.finance_store = FinanceStore(self.cfg)
        # Standalone LioGames voucher buyer (/uc_buy) - independent of Spark.
        self.liogames = LioGamesClient(self.cfg)
        self.buyer = BuyerService(
            self.cfg, self.db, self.liogames,
            notifier=self._buy_notify, file_sender=self._buy_send_files,
            async_mode=async_mode,
        )
        # Balance guard: hide lots FazerCards can't cover (monitor/enforce).
        from .services.balance_guard import BalanceGuard
        self.guard = BalanceGuard(
            self.cfg, self.db, self.fazer.client, cardinal,
            notifier=self.messenger.notify_admin, async_mode=async_mode,
            kupikod_client=self.kupikod.client,
        )

    # ------------------------------------------------------------------ #
    def _telegram_bot(self):
        tg = getattr(self.cardinal, "telegram", None)
        return getattr(tg, "bot", None)

    def _buy_notify(self, admin_id, text: str) -> None:
        """Send a drip-buyer progress/status message to the admin."""
        bot = self._telegram_bot()
        targets = [admin_id] if admin_id else list(self.cfg.admin_ids)
        if bot is None:
            log.info("[BUY->%s] %s", admin_id, text)
            return
        for t in targets:
            if not t:
                continue
            try:
                bot.send_message(t, text, parse_mode="")
            except Exception:
                log.exception("Failed to send buy notification to %s", t)

    def _buy_send_files(self, admin_id, batch: dict, txt_path: str, csv_path: str) -> None:
        """Send the finished batch's code files to the admin."""
        bot = self._telegram_bot()
        targets = [admin_id] if admin_id else list(self.cfg.admin_ids)
        if bot is None:
            log.info("[BUY-FILES->%s] %s | %s", admin_id, txt_path, csv_path)
            return
        caption = f"PUBG {batch.get('denom')} UC — закупка #{batch.get('id')} ({batch.get('note')})"
        for t in targets:
            if not t:
                continue
            for path in (txt_path, csv_path):
                try:
                    with open(path, "rb") as fh:
                        bot.send_document(t, fh, caption=caption)
                    caption = ""  # caption only on the first file
                except Exception:
                    log.exception("Failed to send buy file %s to %s", path, t)

    def _on_result(self, code_id, result, error, attempts):
        self.orders.apply_result(code_id, result, error, attempts)
        # A successful FazerCards top-up drops the wallet; re-check lot coverage.
        try:
            from .spark.models import UnifiedStatus
            if (result is not None and result.status is UnifiedStatus.VALID
                    and self.cfg.guard_on()):
                self.guard.poke()
        except Exception:
            log.debug("guard poke after result failed", exc_info=True)

    def _perform_check(self, code_id: int):
        """Build the redeem request for a stored UID and run it on the lot's
        effective provider (per-lot override -> static lot config -> global)."""
        code = self.repo.get_code(code_id)
        if code is None:
            raise SparkCriticalError(f"code_id {code_id} vanished")
        order = self.repo.get_order(code.order_id) if code.order_id else None
        lot = self.cfg.lot(order.lot_id) if order else None
        quantity = order.quantity if order else 1
        # Picks are the lot's base-pack combination multiplied by the quantity.
        picks = lot.picks_for(quantity) if lot else {"60": max(1, quantity)}
        # Pin the delivery provider on the code at FIRST fulfilment. Every later
        # run (retry, /uc_recheck, after a restart) reuses the pinned provider
        # so an admin switching the lot's provider mid-flight can never re-route
        # the same UID to a second provider and double-top-up.
        provider = code.provider
        if not provider:
            provider = (self.cfg.provider_for_lot(order.lot_id) if order
                        else self.cfg.provider())
            self.repo.update_code(code_id, provider=provider)
        if provider == "fazercards":
            # Direct top-up to the UID; combo lots place one order per pack.
            # Idempotency per sub-order keyed by our code id -> no double top-up.
            return self.fazer.redeem(code.code, picks, idempotency_prefix=f"code{code_id}")
        if provider == "kupikod":
            # Direct top-up via KupiKod: one pack per order (quote -> order ->
            # poll), idempotency per sub-order keyed by our code id.
            return self.kupikod.redeem(code.code, picks, idempotency_prefix=f"code{code_id}")
        return self.checker.redeem(code.code, picks)

    # ------------------------------------------------------------------ #
    def start(self) -> None:
        self.retry.start()
        self.finance_store.load_into_cfg()
        self.buyer.start()
        self.guard.start()
        resumed = self.orders.resume_unfinished()
        log.info(
            "Plugin started (mock=%s, provider=%s, lots=%s, resumed=%s)",
            self.cfg.spark_mock,
            self.cfg.provider(),
            list(self.cfg.lots.keys()),
            resumed,
        )

    def stop(self) -> None:
        self.retry.stop()
        self.buyer.stop_worker()
        self.guard.stop()
        self.db.close()

    # ------------------------------------------------------------------ #
    # Event handlers
    # ------------------------------------------------------------------ #
    def on_new_order(self, order_shortcut) -> None:
        funpay_order_id = str(getattr(order_shortcut, "id", "") or "")
        if not funpay_order_id:
            return
        # Idempotent event guard (section 20).
        if not self.repo.mark_event_processed(f"order:{funpay_order_id}"):
            log.info("[FunPay] Duplicate NEW_ORDER event #%s ignored", funpay_order_id)
            return

        # FunPay orders carry no offer id, so match the tracked lot by the
        # order description (configurable keywords / denomination + "uc").
        lot = funpay_orders.match_lot(self.cfg, order_shortcut)
        if lot is None:
            desc = getattr(order_shortcut, "description", "") or ""
            log.info("[FunPay] Order #%s not a tracked lot (desc=%r), skipped",
                     funpay_order_id, desc[:80])
            return
        record = funpay_orders.build_order_record(order_shortcut, lot)
        if not record.funpay_order_id:
            return
        self.orders.handle_new_order(record)

    def on_new_message(self, message) -> None:
        message_id = str(getattr(message, "id", "") or "")
        author_id = str(getattr(message, "author_id", "") or "")
        chat_id = str(getattr(message, "chat_id", "") or "")
        text = getattr(message, "text", "") or ""

        # Ignore our own / bot messages.
        if getattr(message, "by_bot", False):
            return
        our_id = str(getattr(getattr(self.cardinal, "account", None), "id", "") or "")
        if our_id and author_id == our_id:
            return

        if message_id and not self.repo.mark_event_processed(f"msg:{message_id}"):
            return  # duplicate event (section 10 & 20)

        self.orders.handle_message(author_id, chat_id, text, message_id)


# --------------------------------------------------------------------------- #
# Module-level singleton used by the FPC loader.
# --------------------------------------------------------------------------- #
_plugin: Optional[Plugin] = None


def init(cardinal, *args) -> Plugin:
    global _plugin
    if _plugin is None:
        _plugin = Plugin(cardinal)
        _plugin.start()
        _register_admin_commands(cardinal, _plugin)
    return _plugin


def on_new_order(cardinal, event, *args) -> None:
    if _plugin is None:
        init(cardinal)
    _plugin.on_new_order(getattr(event, "order", event))


def on_new_message(cardinal, event, *args) -> None:
    if _plugin is None:
        init(cardinal)
    _plugin.on_new_message(getattr(event, "message", event))


# --------------------------------------------------------------------------- #
# Admin Telegram commands (section 18) - best effort; skipped if FPC has no
# telegram bot. Guarded by the ADMIN_IDS whitelist.
# --------------------------------------------------------------------------- #
def _register_admin_commands(cardinal, plugin: Plugin) -> None:
    tg = getattr(cardinal, "telegram", None)
    bot = getattr(tg, "bot", None)
    if bot is None:
        log.info("Telegram bot unavailable - admin commands not registered")
        return

    cfg = plugin.cfg
    admin = plugin.admin

    def guard(message):
        return cfg.is_admin(getattr(getattr(message, "from_user", None), "id", None))

    def reply(message, text):
        # parse_mode="" forces plain text (None would use the bot's HTML default,
        # which rejects any '<...>' in usage hints with a 400 error).
        try:
            bot.reply_to(message, text, parse_mode="")
        except Exception:
            log.exception("Failed to reply to admin command")

    def _args(message):
        parts = (getattr(message, "text", "") or "").split()
        return parts[1:]

    try:
        @bot.message_handler(commands=["uc_help"])
        def _help(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            reply(message, admin.help_text())

        @bot.message_handler(commands=["uc_stats"])
        def _stats(message):  # pragma: no cover
            if not guard(message):
                return
            reply(message, admin.stats())

        @bot.message_handler(commands=["uc_order"])
        def _order(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.order_status(a[0]) if a else "Usage: /uc_order <funpay_order_id>")

        @bot.message_handler(commands=["uc_code"])
        def _code(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.code_status(a[0]) if a else "Usage: /uc_code <code_id>")

        @bot.message_handler(commands=["uc_history"])
        def _hist(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.history(a[0]) if a else "Usage: /uc_history <funpay_order_id>")

        @bot.message_handler(commands=["uc_recheck"])
        def _recheck(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.recheck(a[0]) if a else "Usage: /uc_recheck <code_id | order_id>")

        @bot.message_handler(commands=["uc_cancel"])
        def _cancel(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.cancel_retry(a[0]) if a else "Usage: /uc_cancel <code_id>")

        @bot.message_handler(commands=["uc_setstatus"])
        def _setstatus(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(
                message,
                admin.set_status(a[0], a[1]) if len(a) >= 2
                else "Usage: /uc_setstatus <funpay_order_id> <STATUS>",
            )

        @bot.message_handler(commands=["uc_resend"])
        def _resend(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.resend_ask(a[0]) if a else "Usage: /uc_resend <funpay_order_id>")

        @bot.message_handler(commands=["uc_skip"])
        def _skip(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            reply(message, admin.skip(a[0]) if a else "Usage: /uc_skip <funpay_order_id>")

        @bot.message_handler(commands=["uc_addorder"])
        def _addorder(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            if len(a) < 3:
                reply(message, "Usage: /uc_addorder <order_id> <lot_id> <uid> [price]")
                return
            price = a[3] if len(a) >= 4 else None
            reply(message, admin.add_order(a[0], a[1], a[2], price=price))

        @bot.message_handler(commands=["uc_deliver"])
        def _deliver(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            if len(a) < 2:
                reply(message, "Usage: /uc_deliver <order_id> <uid> [lot_id]\n"
                               "Заводит/привязывает UID и выдаёт пропущенный заказ.")
                return
            lot_id = a[2] if len(a) >= 3 else None
            reply(message, admin.deliver(a[0], a[1], lot_id=lot_id))

        # ---- LioGames drip buyer (/uc_buy ...) ---- #
        def _buy_confirm_markup(batch_id):
            from telebot import types
            kb = types.InlineKeyboardMarkup()
            kb.add(
                types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"ucbuy:confirm:{batch_id}"),
                types.InlineKeyboardButton("❌ Отмена", callback_data=f"ucbuy:cancel:{batch_id}"),
            )
            return kb

        def _eta(qty):
            mins = int(cfg.liog_buy_interval) * qty // 60
            return f"≈{mins} мин на {qty} шт." if mins else f"~{int(cfg.liog_buy_interval)}с"

        def _start_single(chat_id, denom, qty):  # pragma: no cover - requires telebot
            try:
                est = plugin.buyer.estimate(denom, qty)
                batch_id = plugin.buyer.create_pending(
                    denom, qty, chat_id, variation_id=est["variation_id"],
                    unit_price=est.get("unit_price") or 0.0)
            except Exception as exc:
                bot.send_message(chat_id, f"Не получилось подготовить закупку: {exc}", parse_mode="")
                return
            up, total, bal = est.get("unit_price"), est.get("total"), est.get("balance")
            card = [f"🛒 Закупка LioGames — подтверждение (#{batch_id})",
                    f"Товар: PUBG {denom} UC (ваучер-коды)", f"Количество: {qty} шт."]
            if up is not None:
                card.append(f"Цена за шт.: ${up:g}")
            if total is not None:
                card.append(f"Итого: ${total:g}")
            if bal is not None:
                card.append(f"Баланс: ${bal:g}")
                if total is not None and bal < total:
                    card.append("⚠️ Баланса не хватит на всю партию — встанет на паузу, "
                                "пополнишь → /uc_buy_resume.")
            card.append(f"\n⏱ По одной, ~{int(cfg.liog_buy_interval)}с между заказами ({_eta(qty)}).")
            card.append("«✅ Подтвердить» — начать. Спишется только после подтверждения.")
            bot.send_message(chat_id, "\n".join(card),
                             reply_markup=_buy_confirm_markup(batch_id), parse_mode="")

        def _start_multi(chat_id, specs):  # pragma: no cover - requires telebot
            try:
                est = plugin.buyer.estimate_multi(specs)
                batch_id = plugin.buyer.create_pending_multi(specs, chat_id)
            except Exception as exc:
                bot.send_message(chat_id, f"Не получилось подготовить закупку: {exc}", parse_mode="")
                return
            total, bal, qty = est.get("total"), est.get("balance"), est.get("qty")
            card = [f"🛒 Закупка LioGames — подтверждение (#{batch_id})", "Несколько номиналов:"]
            for ln in est["lines"]:
                price = f" — ${ln['unit_price']:g}/шт" if ln.get("unit_price") is not None else ""
                card.append(f"  • {ln['denom']} UC × {ln['qty']}{price}")
            card.append(f"Всего: {qty} шт.")
            if total is not None:
                card.append(f"Итого: ${total:g}")
            if bal is not None:
                card.append(f"Баланс: ${bal:g}")
                if total is not None and bal < total:
                    card.append("⚠️ Баланса не хватит на всё — встанет на паузу (/uc_buy_resume).")
            card.append(f"\n⏱ По одной, ~{int(cfg.liog_buy_interval)}с между заказами ({_eta(qty)}).")
            card.append("«✅ Подтвердить» — начать.")
            bot.send_message(chat_id, "\n".join(card),
                             reply_markup=_buy_confirm_markup(batch_id), parse_mode="")

        def _parse_multi(text):
            import re
            specs = []
            for part in re.split(r"[,\n;]+", str(text or "")):
                nums = re.findall(r"\d+", part)
                if len(nums) >= 2:
                    specs.append((nums[0], int(nums[1])))
            return specs

        @bot.message_handler(commands=["uc_buy"])
        def _uc_buy(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            # Multi form: /uc_buy 60x50, 325x10   OR   single: /uc_buy 60 50
            joined = " ".join(a)
            if ("," in joined) or ("x" in joined.lower()) or ("х" in joined.lower()):
                specs = _parse_multi(joined.replace("x", " ").replace("X", " ").replace("х", " "))
                if specs:
                    _start_multi(message.chat.id, specs)
                    return
            if len(a) < 2 or not a[1].isdigit():
                reply(message, "Usage: /uc_buy <номинал> <кол-во>\n"
                               "Напр.: /uc_buy 60 50  или  /uc_buy 60x50, 325x10")
                return
            _start_single(message.chat.id, a[0], int(a[1]))

        @bot.message_handler(commands=["uc_buy_ping"])
        def _uc_buy_ping(message):  # pragma: no cover
            if not guard(message):
                return
            try:
                reply(message, "🔎 LioGames диагностика:\n" + plugin.liogames.diagnose())
            except Exception as exc:
                reply(message, f"Диагностика упала: {exc}")

        @bot.message_handler(commands=["uc_provider"])
        def _uc_provider(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            if a:
                plugin.finance_store.set_all_lots_provider(a[0])
            prov = cfg.provider_label()
            reply(message,
                  f"Провайдер выдачи (для всех лотов): {prov}\n"
                  "Сменить: /uc_provider spark | fazercards | kupikod\n"
                  "(или кнопка «🔀 Провайдер» в меню /uc_prices; "
                  "по отдельным лотам — «🧩 Провайдеры лотов»)")

        @bot.message_handler(commands=["uc_fazer_ping"])
        def _uc_fazer_ping(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            try:
                reply(message, "🔎 FazerCards диагностика:\n" + plugin.fazer.client.diagnose())
            except Exception as exc:
                reply(message, f"Диагностика упала: {exc}")

        @bot.message_handler(commands=["uc_kupikod_ping"])
        def _uc_kupikod_ping(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            try:
                reply(message, "🔎 KupiKod диагностика:\n" + plugin.kupikod.client.diagnose())
            except Exception as exc:
                reply(message, f"Диагностика упала: {exc}")

        @bot.message_handler(commands=["uc_guard"])
        def _uc_guard(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = [x.lower() for x in _args(message)]
            if a:
                if a[0] in ("off", "выкл"):
                    plugin.finance_store.set_balance_guard(enabled=False)
                elif a[0] in ("on", "вкл", "monitor"):
                    plugin.finance_store.set_balance_guard(enabled=True, mode="monitor")
                elif a[0] in ("enforce", "скрывать"):
                    plugin.finance_store.set_balance_guard(enabled=True, mode="enforce")
                plugin.guard.poke()
            try:
                reply(message, plugin.guard.status_text()
                      + "\n\nУправление: /uc_guard on | enforce | off")
            except Exception as exc:
                reply(message, f"Страж: {exc}")

        @bot.message_handler(commands=["uc_fazer_order"])
        def _uc_fazer_order(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            import json as _json
            a = _args(message)
            if not a:
                reply(message, "Usage: /uc_fazer_order <orderId> — сырой ответ заказа FazerCards")
                return
            try:
                body = plugin.fazer.client.order_status_raw(a[0])
                txt = _json.dumps(body, ensure_ascii=False, indent=2)
            except Exception as exc:
                txt = f"{type(exc).__name__}: {exc}"
            reply(message, f"order {a[0]}:\n{txt[:3500]}")

        @bot.message_handler(commands=["uc_fazer_test"])
        def _uc_fazer_test(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            import json as _json
            import time as _time
            a = _args(message)
            if len(a) < 2:
                reply(message, "Usage: /uc_fazer_test <номинал> <uid>\n"
                               "Напр.: /uc_fazer_test 60 5241... — ОДИН реальный заказ "
                               "(спишет деньги), покажет сырой ответ (ник/статус/код).")
                return
            denom, uid = a[0], a[1]
            try:
                offer_id = plugin.fazer.client.resolve_offer_id(denom)
                idem = f"uctest:{denom}:{uid}"   # idempotent: повтор не задвоит
                created = plugin.fazer.client.create_order(offer_id, uid, "", idem)
                out = [f"offer_id={offer_id}  idem={idem}", "", "— create —",
                       _json.dumps(created, ensure_ascii=False, indent=2)]
                oid = created.get("order_id")
                if oid:
                    _time.sleep(5)
                    raw = plugin.fazer.client.order_status_raw(oid)
                    out += ["", "— order-status —", _json.dumps(raw, ensure_ascii=False, indent=2)]
                reply(message, ("🧪 FazerCards тест:\n" + "\n".join(out))[:3900])
            except Exception as exc:
                reply(message, f"{type(exc).__name__}: {exc}")

        @bot.message_handler(commands=["uc_buy_probe"])
        def _uc_buy_probe(message):  # pragma: no cover
            if not guard(message):
                return
            import json as _json
            a = _args(message)
            if not a:
                reply(message, "Usage: /uc_buy_probe <liog_order_id>\n"
                               "Напр.: /uc_buy_probe 536857 (твой прошлый заказ 60 UC) — "
                               "покажет product_id, variation_id и где лежит код.")
                return
            try:
                body = plugin.liogames.order_status_raw(order_id=a[0], live=True)
                txt = _json.dumps(body, ensure_ascii=False, indent=2)
            except Exception as exc:
                txt = f"{type(exc).__name__}: {exc}"
            reply(message, f"order-status (live) {a[0]}:\n{txt[:3500]}")

        @bot.message_handler(commands=["uc_buy_status"])
        def _uc_buy_status(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            bid = int(a[0]) if a and a[0].isdigit() else None
            reply(message, plugin.buyer.status_text(bid))

        @bot.message_handler(commands=["uc_buy_stop"])
        def _uc_buy_stop(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            bid = int(a[0]) if a and a[0].isdigit() else None
            reply(message, plugin.buyer.stop(bid))

        @bot.message_handler(commands=["uc_buy_resume"])
        def _uc_buy_resume(message):  # pragma: no cover
            if not guard(message):
                return
            a = _args(message)
            bid = int(a[0]) if a and a[0].isdigit() else None
            reply(message, plugin.buyer.resume(bid))

        @bot.callback_query_handler(func=lambda c: (getattr(c, "data", "") or "").startswith("ucbuy:"))
        def _uc_buy_cb(call):  # pragma: no cover - requires telebot
            if not cfg.is_admin(getattr(getattr(call, "from_user", None), "id", None)):
                bot.answer_callback_query(call.id, "Нет доступа")
                return
            parts = (call.data or "").split(":")
            action = parts[1] if len(parts) > 1 else ""
            batch_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
            chat_id = call.message.chat.id
            try:
                if action == "confirm" and batch_id:
                    bot.answer_callback_query(call.id, "Запускаю…")
                    text = plugin.buyer.confirm(batch_id)
                elif action == "cancel" and batch_id:
                    bot.answer_callback_query(call.id, "Отменено")
                    text = plugin.buyer.cancel_pending(batch_id)
                else:
                    bot.answer_callback_query(call.id)
                    return
                try:
                    bot.edit_message_text(text, chat_id, call.message.message_id, parse_mode="")
                except Exception:
                    bot.send_message(chat_id, text, parse_mode="")
            except Exception:
                log.exception("Buy callback failed")

        # ---- LioGames buy menu (inside the root menu) ---- #
        def _liog_denoms():
            keys = list((getattr(cfg, "liog_variations", {}) or {}).keys())
            try:
                return sorted(keys, key=lambda x: int(x))
            except Exception:
                return keys

        def _liog_text():
            return (plugin.buyer.account_summary()
                    + "\n\nВыбери номинал для закупки, «🧮 Несколько» для микса, "
                      "или «📊 Статус».")

        def _liog_markup():
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=3)
            btns = [types.InlineKeyboardButton(f"{d} UC", callback_data=f"ucfin:liogbuy:{d}")
                    for d in _liog_denoms()]
            for i in range(0, len(btns), 3):
                kb.add(*btns[i:i + 3])
            kb.add(types.InlineKeyboardButton("🧮 Несколько номиналов", callback_data="ucfin:liogmulti"))
            kb.add(
                types.InlineKeyboardButton("📊 Статус", callback_data="ucfin:liogstatus"),
                types.InlineKeyboardButton("⏹ Стоп", callback_data="ucfin:liogstop"),
                types.InlineKeyboardButton("▶️ Продолжить", callback_data="ucfin:liogresume"),
            )
            kb.add(
                types.InlineKeyboardButton("🔄 Обновить", callback_data="ucfin:liog"),
                types.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
            )
            return kb

        def _liog_qty_step(denom):  # pragma: no cover - requires telebot
            def _step(message):
                if not guard(message):
                    return
                import re
                m = re.search(r"\d+", getattr(message, "text", "") or "")
                if not m:
                    reply(message, "Нужно число. Отменено.")
                    return
                _start_single(message.chat.id, denom, int(m.group(0)))
            return _step

        def _liog_multi_step(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            specs = _parse_multi(getattr(message, "text", ""))
            if not specs:
                reply(message, "Не разобрал. Формат: 60x50, 325x10. Отменено.")
                return
            _start_multi(message.chat.id, specs)

        @bot.message_handler(commands=["uc_finance"])
        def _finance(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            import re
            a = _args(message)
            if a:
                arg = a[0]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
                    reply(message, admin.finance_period(day=arg)); return
                if arg.isdigit():
                    reply(message, admin.finance_period(days=int(arg))); return
            reply(message, admin.finance()
                  + "\n\n📅 Период: /uc_finance <дней> (напр. /uc_finance 7)"
                  + "\n📆 Конкретный день: /uc_finance ГГГГ-ММ-ДД"
                  + "\n⚙️ Настроить цены: /uc_prices")

        # ---- Interactive price/commission menu (/uc_prices) ---- #
        def _fmt_money(v):
            try:
                return f"{float(v):g}"
            except (TypeError, ValueError):
                return "0"

        def _menu_markup():
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(types.InlineKeyboardButton(
                f"Комиссия: {_fmt_money(cfg.commission_percent)}%", callback_data="ucfin:comm"))
            btns = [
                types.InlineKeyboardButton(
                    f"{d}: {_fmt_money(cfg.pack_costs.get(d, 0))}₽",
                    callback_data=f"ucfin:pack:{d}")
                for d in SPARK_BASE_DENOMINATIONS
            ]
            kb.add(*btns)
            kb.add(
                types.InlineKeyboardButton("💰 Отчёт", callback_data="ucfin:report"),
                types.InlineKeyboardButton("📦 Сток", callback_data="ucfin:stock"),
            )
            kb.add(
                types.InlineKeyboardButton("🔄 Обновить", callback_data="ucfin:refresh"),
                types.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
            )
            return kb

        def _menu_text():
            lines = "\n".join(
                f"  {d} UC: {_fmt_money(cfg.pack_costs.get(d, 0))} ₽"
                for d in SPARK_BASE_DENOMINATIONS
            )
            return (
                "📊 Статистика и цены\n\n"
                f"Комиссия FunPay: {_fmt_money(cfg.commission_percent)}%\n"
                "Себестоимость пачек Spark:\n"
                f"{lines}\n\n"
                "Нажми «💰 Отчёт» для прибыли, или кнопку значения, чтобы изменить."
            )

        # ---- Root menu (opened from the plugin card / /uc_prices) ---- #
        def _auto_on():
            return bool(getattr(cfg, "auto_delivery", True))

        def _lotprov_text():
            lines = ["🧩 Провайдер выдачи по лотам", ""]
            overrides = getattr(cfg, "lot_providers", None) or {}
            for lot in cfg.lots.values():
                prov = cfg.provider_for_lot(lot.lot_id)
                label = PROVIDER_LABELS.get(prov, prov)
                mark = "" if str(lot.lot_id) in overrides else " (как общий)"
                lines.append(f"  • {lot.product} — {label}{mark}")
            lines.append("")
            lines.append("Нажми на лот — переключить его провайдера. "
                         "Кнопки «Все → …» задают одного провайдера сразу всем лотам.")
            lines.append("«↩️ Как общий» снимает пер-лотовые привязки.")
            return "\n".join(lines)

        def _lotprov_markup():
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("Все → Spark", callback_data="ucfin:lotprovall:spark"),
                types.InlineKeyboardButton("Все → FazerCards",
                                           callback_data="ucfin:lotprovall:fazercards"),
            )
            kb.add(
                types.InlineKeyboardButton("Все → KupiKod", callback_data="ucfin:lotprovall:kupikod"),
                types.InlineKeyboardButton(f"↩️ Как общий ({cfg.provider_label()})",
                                           callback_data="ucfin:lotprovclear"),
            )
            for lot in cfg.lots.values():
                prov = cfg.provider_for_lot(lot.lot_id)
                label = PROVIDER_LABELS.get(prov, prov)
                kb.add(types.InlineKeyboardButton(
                    f"{lot.product}: {label}",
                    callback_data=f"ucfin:lotprov:{lot.lot_id}"))
            kb.add(
                types.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
                types.InlineKeyboardButton("❌ Закрыть", callback_data="ucfin:close"),
            )
            return kb

        def _root_markup():
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("📊 Статистика", callback_data="ucfin:menu"),
                types.InlineKeyboardButton("📦 Сток", callback_data="ucfin:stock"),
            )
            toggle = ("⏸ Выключить автовыдачу" if _auto_on()
                      else "▶️ Включить автовыдачу")
            kb.add(types.InlineKeyboardButton(toggle, callback_data="ucfin:toggle"))
            kb.add(types.InlineKeyboardButton(f"🔀 Провайдер: {cfg.provider_label()} (сменить)",
                                              callback_data="ucfin:provider"))
            kb.add(types.InlineKeyboardButton("🧩 Провайдеры лотов",
                                              callback_data="ucfin:lotprov"))
            g_on = cfg.guard_on()
            g_mode = "enforce" if cfg.guard_enforce() else "monitor"
            g_lbl = f"🛡 Страж баланса: {'ВКЛ·'+g_mode if g_on else 'ВЫКЛ'}"
            kb.add(types.InlineKeyboardButton(g_lbl, callback_data="ucfin:guard"))
            kb.add(types.InlineKeyboardButton("🛒 Закупка кодов (LioGames)", callback_data="ucfin:liog"))
            kb.add(types.InlineKeyboardButton("❌ Закрыть", callback_data="ucfin:close"))
            return kb

        def _root_text():
            state = "🟢 ВКЛ" if _auto_on() else "🔴 ВЫКЛ — ручная выдача"
            return ("🎮 PUBG UC Spark\n\n"
                    f"Автовыдача: {state}\n"
                    f"Провайдер выдачи: {cfg.provider_label()}\n\n"
                    "📊 Статистика — прибыль, выручка, себестоимость, цены\n"
                    "📦 Сток — остатки Spark и каких пачек не хватает\n"
                    "🔀 Провайдер — чем пополнять заказы (Spark / FazerCards / KupiKod)\n"
                    "🧩 Провайдеры лотов — провайдер для каждого лота или для всех сразу\n"
                    "🛒 Закупка кодов — купить ваучеры PUBG UC на LioGames\n"
                    "⏸/▶️ — вкл/выкл автоматическое начисление")

        def _back_markup():
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
                types.InlineKeyboardButton("❌ Закрыть", callback_data="ucfin:close"),
            )
            return kb

        def _fin_markup():
            """Period picker under the finance report."""
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=3)
            kb.add(
                types.InlineKeyboardButton("Сегодня", callback_data="ucfin:fin:1"),
                types.InlineKeyboardButton("5 дней", callback_data="ucfin:fin:5"),
                types.InlineKeyboardButton("7 дней", callback_data="ucfin:fin:7"),
            )
            kb.add(
                types.InlineKeyboardButton("20 дней", callback_data="ucfin:fin:20"),
                types.InlineKeyboardButton("Всё время", callback_data="ucfin:fin:all"),
                types.InlineKeyboardButton("📅 День", callback_data="ucfin:finpick"),
            )
            kb.add(
                types.InlineKeyboardButton("🎟 Коды", callback_data="ucfin:codes:1"),
                types.InlineKeyboardButton("🧹 Сбросить статистику", callback_data="ucfin:resetask"),
            )
            kb.add(
                types.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
                types.InlineKeyboardButton("❌ Закрыть", callback_data="ucfin:close"),
            )
            return kb

        def _codes_markup():
            """Period picker for the 'activated codes' report."""
            from telebot import types
            kb = types.InlineKeyboardMarkup(row_width=3)
            kb.add(
                types.InlineKeyboardButton("Сегодня", callback_data="ucfin:codes:1"),
                types.InlineKeyboardButton("5 дней", callback_data="ucfin:codes:5"),
                types.InlineKeyboardButton("7 дней", callback_data="ucfin:codes:7"),
            )
            kb.add(
                types.InlineKeyboardButton("20 дней", callback_data="ucfin:codes:20"),
                types.InlineKeyboardButton("Всё время", callback_data="ucfin:codes:all"),
                types.InlineKeyboardButton("📅 День", callback_data="ucfin:codespick"),
            )
            kb.add(
                types.InlineKeyboardButton("💰 Финансы", callback_data="ucfin:report"),
                types.InlineKeyboardButton("❌ Закрыть", callback_data="ucfin:close"),
            )
            return kb

        def _force_reply():
            from telebot import types
            return types.ForceReply(selective=False)

        def _parse_num(text):
            import re
            m = re.search(r"[0-9]+(?:[.,][0-9]+)?", str(text or ""))
            return float(m.group(0).replace(",", ".")) if m else None

        def _show_menu(chat_id):
            bot.send_message(chat_id, _menu_text(), reply_markup=_menu_markup())

        def _show_root(chat_id):
            bot.send_message(chat_id, _root_text(), reply_markup=_root_markup())

        def _stock_text():
            try:
                stock = plugin.checker.stock_summary()
            except Exception as exc:
                return f"Не удалось получить сток Spark: {exc}"
            try:
                amounts = funpay_orders.get_lot_amounts(cardinal, list(cfg.lots.keys()))
            except Exception:
                amounts = {}
            return admin.stock_report(stock, amounts)

        @bot.message_handler(commands=["uc_stock"])
        def _stock(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            reply(message, _stock_text())

        @bot.message_handler(commands=["uc_prices"])
        def _prices(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            _show_root(message.chat.id)

        @bot.message_handler(commands=["uc_finance_reset"])
        def _fin_reset(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            a = _args(message)
            if a and a[0].lower() in ("off", "отмена", "undo", "reset"):
                reply(message, admin.finance_reset_off())
            else:
                reply(message, admin.finance_reset())

        @bot.message_handler(commands=["uc_codes"])
        def _codes(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            import re
            a = _args(message)
            if a:
                arg = a[0]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
                    reply(message, admin.codes_activated(day=arg)); return
                if arg.isdigit():
                    reply(message, admin.codes_activated(days=int(arg))); return
            reply(message, admin.codes_activated(days=1)
                  + "\n\n📅 Период: /uc_codes <дней> (напр. /uc_codes 7)"
                  + "\n📆 День: /uc_codes ГГГГ-ММ-ДД")

        @bot.message_handler(commands=["uc_pause"])
        def _pause(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            plugin.finance_store.set_auto_delivery(False)
            reply(message,
                  "⏸ Автовыдача ВЫКЛЮЧЕНА.\n"
                  "Покупатели присылают UID как обычно, но начисление НЕ идёт — "
                  "плагин копит заказы и присылает тебе UID для ручной выдачи.\n"
                  "После выдачи помечай: /uc_setstatus <order_id> VALID\n"
                  "Включить обратно: /uc_resume")

        @bot.message_handler(commands=["uc_resume"])
        def _resume(message):  # pragma: no cover - requires telebot
            if not guard(message):
                return
            plugin.finance_store.set_auto_delivery(True)
            reply(message,
                  "▶️ Автовыдача ВКЛЮЧЕНА. Новые заказы начисляются автоматически.\n"
                  "⚠️ Заказы, пришедшие на паузе, автоматически НЕ до-начисляются — "
                  "проверь их вручную (/uc_stats).")

        def _set_commission(message):  # pragma: no cover
            if not guard(message):
                return
            v = _parse_num(getattr(message, "text", ""))
            if v is None:
                reply(message, "Не похоже на число. Изменение отменено.")
                return
            plugin.finance_store.set_commission(v)
            reply(message, f"✅ Комиссия FunPay: {_fmt_money(v)}%")
            _show_menu(message.chat.id)

        def _set_pack(message, denom):  # pragma: no cover
            if not guard(message):
                return
            v = _parse_num(getattr(message, "text", ""))
            if v is None:
                reply(message, "Не похоже на число. Изменение отменено.")
                return
            plugin.finance_store.set_pack_cost(denom, v)
            reply(message, f"✅ Себестоимость {denom} UC: {_fmt_money(v)} ₽")
            _show_menu(message.chat.id)

        def _finance_day(message):  # pragma: no cover
            if not guard(message):
                return
            import re
            t = (getattr(message, "text", "") or "").strip()
            m = re.search(r"\d{4}-\d{2}-\d{2}", t)
            if not m:
                reply(message, "Не похоже на дату. Нужен формат ГГГГ-ММ-ДД, например 2026-09-15. Отменено.")
                return
            bot.send_message(message.chat.id, admin.finance_period(day=m.group(0)),
                             reply_markup=_fin_markup())

        def _codes_day(message):  # pragma: no cover
            if not guard(message):
                return
            import re
            t = (getattr(message, "text", "") or "").strip()
            m = re.search(r"\d{4}-\d{2}-\d{2}", t)
            if not m:
                reply(message, "Не похоже на дату. Нужен формат ГГГГ-ММ-ДД, например 2026-09-15. Отменено.")
                return
            bot.send_message(message.chat.id, admin.codes_activated(day=m.group(0)),
                             reply_markup=_codes_markup())

        @bot.callback_query_handler(func=lambda c: (getattr(c, "data", "") or "").startswith("ucfin:"))
        def _fin_cb(call):  # pragma: no cover - requires telebot
            uid = getattr(getattr(call, "from_user", None), "id", None)
            if not cfg.is_admin(uid):
                return
            data = call.data or ""
            chat_id = call.message.chat.id
            try:
                if data == "ucfin:close":
                    bot.answer_callback_query(call.id)
                    try:
                        bot.delete_message(chat_id, call.message.message_id)
                    except Exception:
                        pass
                    return
                if data in ("ucfin:refresh", "ucfin:menu"):
                    bot.answer_callback_query(call.id, "Обновлено" if data == "ucfin:refresh" else None)
                    try:
                        bot.edit_message_text(_menu_text(), chat_id, call.message.message_id,
                                              reply_markup=_menu_markup())
                    except Exception:
                        _show_menu(chat_id)
                    return
                if data == "ucfin:root":
                    bot.answer_callback_query(call.id)
                    try:
                        bot.edit_message_text(_root_text(), chat_id, call.message.message_id,
                                              reply_markup=_root_markup())
                    except Exception:
                        _show_root(chat_id)
                    return
                if data == "ucfin:toggle":
                    new_state = not _auto_on()
                    plugin.finance_store.set_auto_delivery(new_state)
                    bot.answer_callback_query(
                        call.id,
                        "▶️ Автовыдача включена" if new_state else "⏸ Автовыдача выключена")
                    try:
                        bot.edit_message_text(_root_text(), chat_id, call.message.message_id,
                                              reply_markup=_root_markup())
                    except Exception:
                        _show_root(chat_id)
                    return
                if data == "ucfin:provider":
                    order = list(PROVIDER_ORDER)
                    cur = normalize_provider(cfg.provider())
                    new_prov = order[(order.index(cur) + 1) % len(order)]
                    plugin.finance_store.set_all_lots_provider(new_prov)
                    label = cfg.provider_label()
                    bot.answer_callback_query(call.id, f"Провайдер для всех лотов: {label}")
                    try:
                        bot.edit_message_text(_root_text(), chat_id, call.message.message_id,
                                              reply_markup=_root_markup())
                    except Exception:
                        _show_root(chat_id)
                    return
                if data == "ucfin:guard" or data.startswith("ucfin:guardset:") or data == "ucfin:guardcheck":
                    from telebot import types as _t
                    if data.startswith("ucfin:guardset:"):
                        m = data.split(":", 2)[2]
                        if m == "off":
                            plugin.finance_store.set_balance_guard(enabled=False)
                        elif m == "enforce":
                            plugin.finance_store.set_balance_guard(enabled=True, mode="enforce")
                        else:
                            plugin.finance_store.set_balance_guard(enabled=True, mode="monitor")
                    bot.answer_callback_query(call.id, "Проверяю…" if data == "ucfin:guardcheck" else None)
                    kb = _t.InlineKeyboardMarkup(row_width=3)
                    kb.add(
                        _t.InlineKeyboardButton("👀 monitor", callback_data="ucfin:guardset:monitor"),
                        _t.InlineKeyboardButton("🛡 enforce", callback_data="ucfin:guardset:enforce"),
                        _t.InlineKeyboardButton("⛔ выкл", callback_data="ucfin:guardset:off"),
                    )
                    kb.add(
                        _t.InlineKeyboardButton("🔄 Проверить", callback_data="ucfin:guardcheck"),
                        _t.InlineKeyboardButton("⬅️ Назад", callback_data="ucfin:root"),
                    )
                    try:
                        txt = plugin.guard.status_text()
                    except Exception as exc:
                        txt = f"Страж: {exc}"
                    try:
                        bot.edit_message_text(txt, chat_id, call.message.message_id, reply_markup=kb)
                    except Exception:
                        bot.send_message(chat_id, txt, reply_markup=kb)
                    return
                if data == "ucfin:liog":
                    bot.answer_callback_query(call.id, "Загружаю…")
                    try:
                        bot.edit_message_text(_liog_text(), chat_id, call.message.message_id,
                                              reply_markup=_liog_markup())
                    except Exception:
                        bot.send_message(chat_id, _liog_text(), reply_markup=_liog_markup())
                    return
                if data.startswith("ucfin:liogbuy:"):
                    denom = data.split(":", 2)[2]
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(chat_id, f"Сколько штук {denom} UC купить? (число)",
                                         reply_markup=_force_reply())
                    bot.register_next_step_handler(m, _liog_qty_step(denom))
                    return
                if data == "ucfin:liogmulti":
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(
                        chat_id, "Введи номиналы и количество, напр.:\n60x50, 325x10, 8100x2",
                        reply_markup=_force_reply())
                    bot.register_next_step_handler(m, _liog_multi_step)
                    return
                if data == "ucfin:liogstatus":
                    bot.answer_callback_query(call.id)
                    try:
                        bot.edit_message_text(plugin.buyer.status_text(), chat_id,
                                              call.message.message_id, reply_markup=_liog_markup())
                    except Exception:
                        bot.send_message(chat_id, plugin.buyer.status_text(), reply_markup=_liog_markup())
                    return
                if data in ("ucfin:liogstop", "ucfin:liogresume"):
                    msg = (plugin.buyer.stop() if data == "ucfin:liogstop"
                           else plugin.buyer.resume())
                    bot.answer_callback_query(call.id)
                    bot.send_message(chat_id, msg, reply_markup=_liog_markup(), parse_mode="")
                    return
                if data == "ucfin:lotprov":
                    bot.answer_callback_query(call.id)
                    try:
                        bot.edit_message_text(_lotprov_text(), chat_id, call.message.message_id,
                                              reply_markup=_lotprov_markup())
                    except Exception:
                        bot.send_message(chat_id, _lotprov_text(), reply_markup=_lotprov_markup())
                    return
                if data.startswith("ucfin:lotprovall:"):
                    prov = normalize_provider(data.split(":", 2)[2])
                    plugin.finance_store.set_all_lots_provider(prov)
                    label = PROVIDER_LABELS.get(prov, prov)
                    bot.answer_callback_query(call.id, f"Все лоты → {label}")
                    try:
                        bot.edit_message_text(_lotprov_text(), chat_id, call.message.message_id,
                                              reply_markup=_lotprov_markup())
                    except Exception:
                        bot.send_message(chat_id, _lotprov_text(), reply_markup=_lotprov_markup())
                    return
                if data == "ucfin:lotprovclear":
                    plugin.finance_store.clear_lot_providers()
                    bot.answer_callback_query(call.id, "Лоты снова используют общий провайдер")
                    try:
                        bot.edit_message_text(_lotprov_text(), chat_id, call.message.message_id,
                                              reply_markup=_lotprov_markup())
                    except Exception:
                        bot.send_message(chat_id, _lotprov_text(), reply_markup=_lotprov_markup())
                    return
                if data.startswith("ucfin:lotprov:"):
                    lid = data.split(":", 2)[2]
                    order = list(PROVIDER_ORDER)
                    cur = cfg.provider_for_lot(lid)
                    nxt = order[(order.index(cur) + 1) % len(order)]
                    plugin.finance_store.set_lot_provider(lid, nxt)
                    lot = cfg.lot(lid)
                    label = PROVIDER_LABELS.get(nxt, nxt)
                    bot.answer_callback_query(
                        call.id, f"{(lot.product if lot else lid)} → {label}")
                    try:
                        bot.edit_message_text(_lotprov_text(), chat_id, call.message.message_id,
                                              reply_markup=_lotprov_markup())
                    except Exception:
                        bot.send_message(chat_id, _lotprov_text(), reply_markup=_lotprov_markup())
                    return
                if data == "ucfin:report":
                    bot.answer_callback_query(call.id)
                    bot.send_message(chat_id, admin.finance(), reply_markup=_fin_markup())
                    return
                if data.startswith("ucfin:fin:"):
                    arg = data.split(":", 2)[2]
                    bot.answer_callback_query(call.id)
                    txt = (admin.finance_period() if arg == "all"
                           else admin.finance_period(days=int(arg)))
                    try:
                        bot.edit_message_text(txt, chat_id, call.message.message_id,
                                              reply_markup=_fin_markup())
                    except Exception:
                        bot.send_message(chat_id, txt, reply_markup=_fin_markup())
                    return
                if data == "ucfin:finpick":
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(
                        chat_id, "Введите дату в формате ГГГГ-ММ-ДД (например 2026-09-15):",
                        reply_markup=_force_reply())
                    bot.register_next_step_handler(m, _finance_day)
                    return
                if data.startswith("ucfin:codes:"):
                    arg = data.split(":", 2)[2]
                    bot.answer_callback_query(call.id)
                    txt = (admin.codes_activated() if arg == "all"
                           else admin.codes_activated(days=int(arg)))
                    try:
                        bot.edit_message_text(txt, chat_id, call.message.message_id,
                                              reply_markup=_codes_markup())
                    except Exception:
                        bot.send_message(chat_id, txt, reply_markup=_codes_markup())
                    return
                if data == "ucfin:codespick":
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(
                        chat_id, "Введите дату в формате ГГГГ-ММ-ДД (например 2026-09-15):",
                        reply_markup=_force_reply())
                    bot.register_next_step_handler(m, _codes_day)
                    return
                if data == "ucfin:resetask":
                    from telebot import types
                    kb = types.InlineKeyboardMarkup()
                    kb.add(
                        types.InlineKeyboardButton("✅ Да, обнулить", callback_data="ucfin:resetyes"),
                        types.InlineKeyboardButton("❌ Отмена", callback_data="ucfin:report"),
                    )
                    bot.answer_callback_query(call.id)
                    bot.edit_message_text(
                        "🧹 Обнулить всю статистику?\n\nПрибыль и счётчики начнут "
                        "считаться заново с этого момента. Старые заказы останутся "
                        "в базе (защита от повторной выдачи), просто не будут "
                        "учитываться в статистике.",
                        chat_id, call.message.message_id, reply_markup=kb)
                    return
                if data == "ucfin:resetyes":
                    bot.answer_callback_query(call.id, "Статистика обнулена")
                    try:
                        bot.edit_message_text(admin.finance_reset(), chat_id,
                                              call.message.message_id, reply_markup=_fin_markup())
                    except Exception:
                        bot.send_message(chat_id, admin.finance_reset(), reply_markup=_fin_markup())
                    return
                if data == "ucfin:stock":
                    bot.answer_callback_query(call.id, "Запрашиваю сток...")
                    bot.send_message(chat_id, _stock_text(), reply_markup=_back_markup())
                    return
                if data == "ucfin:comm":
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(chat_id, "Введите комиссию FunPay в % (например 3):",
                                         reply_markup=_force_reply())
                    bot.register_next_step_handler(m, _set_commission)
                    return
                if data.startswith("ucfin:pack:"):
                    denom = data.split(":", 2)[2]
                    bot.answer_callback_query(call.id)
                    m = bot.send_message(
                        chat_id, f"Введите себестоимость пачки {denom} UC в ₽ (число):",
                        reply_markup=_force_reply())
                    bot.register_next_step_handler(m, lambda msg: _set_pack(msg, denom))
                    return
            except Exception:
                log.exception("Finance menu callback failed")

        # FPC's plugin-card "⚙️ Настройки" button (shown because SETTINGS_PAGE=True)
        # -> open our stats/prices menu. Resolve FPC's callback prefix at runtime.
        try:
            from tg_bot import CBT as _CBT  # type: ignore
            _PS = getattr(_CBT, "PLUGIN_SETTINGS", "plugin_settings")
        except Exception:
            _PS = "plugin_settings"

        @bot.callback_query_handler(
            func=lambda c: (getattr(c, "data", "") or "").startswith(f"{_PS}:")
            and PLUGIN_UUID in (c.data or "")
        )
        def _open_settings(call):  # pragma: no cover - requires telebot
            if not cfg.is_admin(getattr(getattr(call, "from_user", None), "id", None)):
                bot.answer_callback_query(call.id, "Нет доступа")
                return
            bot.answer_callback_query(call.id)
            _show_root(call.message.chat.id)

        log.info("Admin commands registered")
    except Exception:
        log.exception("Failed to register admin commands")
