"""Admin operations (task spec, section 18).

Pure, transport-agnostic methods returning human-readable text. The plugin
wires these to FPC Telegram commands; access is gated by the admin whitelist
(``ADMIN_IDS``) at the call site.
"""

from __future__ import annotations

from ..config import SPARK_BASE_DENOMINATIONS
from ..database.models import CodeStatus, OrderStatus
from ..utils.logger import get_logger, mask_code

log = get_logger("admin")


class AdminService:
    def __init__(self, config, repo, order_service):
        self.cfg = config
        self.repo = repo
        self.orders = order_service

    # ---- help / stats ---- #
    def help_text(self) -> str:
        return (
            "🛠 Команды PUBG UC Spark:\n\n"
            "📋 Просмотр:\n"
            "/uc_help — этот список\n"
            "/uc_stats — сводка по заказам (всего и за сегодня)\n"
            "/uc_order <order_id> — статус заказа и его коды\n"
            "/uc_code <code_id> — детали кода\n"
            "/uc_history <order_id> — журнал событий заказа\n\n"
            "🔧 Действия:\n"
            "/uc_recheck <code_id|order_id> — повторить проверку/начисление\n"
            "/uc_cancel <code_id> — отменить автоповторы (FAILED)\n"
            "/uc_setstatus <order_id> <СТАТУС> — сменить статус заказа\n"
            "/uc_resend <order_id> — попросить покупателя прислать UID\n"
            "/uc_skip <order_id> — не начислять (если выдали вручную)\n"
            "/uc_addorder <order_id> <lot_id> <uid> [цена] — завести и выдать "
            "пропущенный заказ (если плагин его не увидел)\n"
            "/uc_deliver <order_id> <uid> [lot_id] — выдать пропущенный/зависший "
            "заказ: заведёт при необходимости, привяжет UID и начислит\n\n"
            "⏯ Автовыдача:\n"
            "/uc_pause — выключить автоначисление (ручная выдача)\n"
            "/uc_resume — снова включить автоначисление\n"
            "/uc_provider [spark|fazercards|kupikod] — чем пополнять заказы\n"
            "/uc_guard [on|enforce|off] — страж баланса FazerCards/KupiKod (скрывать лоты)\n"
            "/uc_fazer_ping — диагностика FazerCards\n"
            "/uc_kupikod_ping — диагностика KupiKod\n\n"
            "🛒 Закупка кодов LioGames (отдельно от выдачи):\n"
            "/uc_buy <номинал> <кол-во> — купить ваучер-коды пачкой "
            "(напр. /uc_buy 60 50), придёт файл с кодами\n"
            "/uc_buy 60x50, 325x10 — несколько номиналов за раз\n"
            "(удобнее — кнопка «🛒 Закупка кодов» в меню /uc_prices)\n"
            "/uc_buy_status — ход закупки\n"
            "/uc_buy_stop — остановить закупку\n"
            "/uc_buy_resume — продолжить после пополнения баланса\n\n"
            "💰 Финансы:\n"
            "/uc_finance — прибыль (всё время + сегодня)\n"
            "/uc_finance <дней> — за период (напр. /uc_finance 7)\n"
            "/uc_finance ГГГГ-ММ-ДД — за конкретный день\n"
            "/uc_codes — сколько и каких пачек активировано (сегодня)\n"
            "/uc_codes <дней> / ГГГГ-ММ-ДД — за период/день\n"
            "/uc_prices — меню: цены, период, себестоимость, комиссия\n"
            "/uc_finance_reset — обнулить статистику (счёт с этого момента)\n"
            "/uc_finance_reset off — вернуть всю историю\n"
            "/uc_stock — остатки стока Spark и каких пачек не хватает"
        )

    def stock_report(self, stock: dict, lot_amounts: dict = None) -> str:
        """Compare Spark stock to what the active lots' FunPay availability needs.

        ``stock``       = {denom: available_in_spark}
        ``lot_amounts`` = {lot_id: наличие} (units the seller listed on FunPay);
                          a lot with None is counted as "наличие неизвестно".

        For every active lot: needed packs = наличие × its pack combo. Summed per
        pack and compared to Spark stock -> how many of each to restock.
        """
        lot_amounts = lot_amounts or {}

        need: dict = {}          # denom -> packs required to cover listed наличие
        unknown = []             # lots whose наличие couldn't be read
        for lot in self.cfg.lots.values():
            amt = lot_amounts.get(str(lot.lot_id))
            if amt is None:
                unknown.append(lot.product)
                continue
            for denom, cnt in lot.base_picks().items():
                need[str(denom)] = need.get(str(denom), 0) + cnt * int(amt)

        # Packs used by active lots (stable order by base denomination).
        used = [d for d in SPARK_BASE_DENOMINATIONS
                if any(d in lot.base_picks() for lot in self.cfg.lots.values())]

        rows = []                # (denom, have, req, restock)
        for d in used:
            have = int(stock.get(d, 0))
            req = int(need.get(d, 0))
            rows.append((d, have, req, max(0, req - have)))
        rows.sort(key=lambda r: (-r[3], r[1]))   # biggest shortage first

        out = ["📦 Сток Spark vs наличие лотов", ""]
        to_buy = []
        for d, have, req, restock in rows:
            if restock > 0:
                out.append(f"🟥 {d} UC — нужно {req}, в Spark {have} → не хватает {restock}")
                to_buy.append(f"{d}×{restock}")
            else:
                out.append(f"🟢 {d} UC — нужно {req}, в Spark {have}")

        # Total cost value of everything currently in Spark stock.
        stock_value = 0.0
        for d in SPARK_BASE_DENOMINATIONS:
            stock_value += int(stock.get(d, 0)) * float(self.cfg.pack_costs.get(d, 0) or 0)
        out.append("")
        out.append(f"💵 Себестоимость всего стока: {stock_value:.2f} ₽")

        out.append("")
        if to_buy:
            out.append("🛒 Докупить: " + ", ".join(to_buy))
        else:
            out.append("✅ Стока хватает под всё выставленное наличие.")

        if unknown:
            out.append("")
            out.append("⚠️ Не удалось прочитать наличие: " + ", ".join(unknown))
        return "\n".join(out)

    def _finance_calc(self, rows):
        revenue = cost = 0.0
        priced = skipped = 0
        for r in rows:
            p = float(r.get("price") or 0)
            if p <= 0:
                skipped += 1              # order captured before price tracking
                continue
            priced += 1
            revenue += p
            # Use the cost frozen when the order arrived; fall back to the
            # current calc only for legacy rows that have no snapshot (0).
            c = float(r.get("cost") or 0)
            if c <= 0:
                c = self.cfg.order_cost(r.get("lot_id"), r.get("quantity") or 1)
            cost += c
        commission = revenue * (self.cfg.commission_percent / 100.0)
        net = revenue - commission - cost
        return priced, skipped, revenue, commission, cost, net

    def _finance_block(self, t) -> str:
        priced, skipped, rev, com, cost, net = t
        head = f"  Заказов: {priced}" + (f" (+{skipped} без цены)" if skipped else "")
        return (
            f"{head}\n"
            f"  Выручка: {rev:.2f} ₽\n"
            f"  Комиссия {self.cfg.commission_percent:g}%: −{com:.2f} ₽\n"
            f"  Себестоимость: −{cost:.2f} ₽\n"
            f"  Чистая прибыль: {net:.2f} ₽"
        )

    def _cost_warn(self) -> str:
        if not self.cfg.pack_costs:
            return "\n\n⚠️ PACK_COSTS не заданы — себестоимость считается как 0."
        return ""

    def _since(self):
        return getattr(self.cfg, "finance_reset_at", "") or None

    def _reset_note(self) -> str:
        since = self._since()
        if not since:
            return ""
        return f"\n\n(с момента сброса статистики: {since[:10]})"

    def finance(self) -> str:
        """Overview: revenue / commission / cost / net for all time and today."""
        tz = getattr(self.cfg, "stats_tz_offset", 0)
        since = self._since()
        all_time = self._finance_calc(self.repo.finance_orders(since=since))
        today = self._finance_calc(
            self.repo.finance_orders(today_only=True, tz_offset=tz, since=since))
        return (
            "💰 Финансы PUBG UC (выполненные заказы)\n\n"
            f"За всё время:\n{self._finance_block(all_time)}\n\n"
            f"Сегодня:\n{self._finance_block(today)}" + self._cost_warn() + self._reset_note()
        )

    def finance_period(self, days: int = None, day: str = None) -> str:
        """Single-scope finance report: last ``days`` days, or a specific ``day``
        (YYYY-MM-DD), or all time. Days/day boundaries use the local timezone."""
        tz = getattr(self.cfg, "stats_tz_offset", 0)
        since = self._since()
        if day:
            rows = self.repo.finance_orders(day=day, tz_offset=tz, since=since)
            title = f"💰 Финансы PUBG UC — {day}"
        elif days and int(days) == 1:
            rows = self.repo.finance_orders(today_only=True, tz_offset=tz, since=since)
            title = "💰 Финансы PUBG UC — сегодня"
        elif days:
            rows = self.repo.finance_orders(days=int(days), tz_offset=tz, since=since)
            title = f"💰 Финансы PUBG UC — за {int(days)} дн."
        else:
            rows = self.repo.finance_orders(since=since)
            title = "💰 Финансы PUBG UC — за всё время"
        return (f"{title}\n\n{self._finance_block(self._finance_calc(rows))}"
                + self._cost_warn() + self._reset_note())

    def codes_activated(self, days: int = None, day: str = None) -> str:
        """Per-denomination count of Spark packs (codes) delivered in a scope.

        Counts the base-pack combination of every delivered (VALID) order in the
        period: e.g. a 120 UC order (2×60) contributes two 60-packs. Respects the
        stats reset epoch and the local timezone."""
        tz = getattr(self.cfg, "stats_tz_offset", 0)
        since = self._since()
        if day:
            rows = self.repo.finance_orders(day=day, tz_offset=tz, since=since)
            title = f"🎟 Активировано кодов — {day}"
        elif days and int(days) == 1:
            rows = self.repo.finance_orders(today_only=True, tz_offset=tz, since=since)
            title = "🎟 Активировано кодов — сегодня"
        elif days:
            rows = self.repo.finance_orders(days=int(days), tz_offset=tz, since=since)
            title = f"🎟 Активировано кодов — за {int(days)} дн."
        else:
            rows = self.repo.finance_orders(since=since)
            title = "🎟 Активировано кодов — за всё время"

        per: dict = {}
        total_uc = 0
        orders = 0
        for r in rows:
            orders += 1
            lot = self.cfg.lot(r.get("lot_id"))
            if not lot:
                continue
            for denom, cnt in lot.picks_for(r.get("quantity") or 1).items():
                per[str(denom)] = per.get(str(denom), 0) + cnt
                total_uc += int(denom) * cnt

        lines = [title, ""]
        if not per:
            lines.append("  — за этот период активаций нет")
            return "\n".join(lines) + self._reset_note()
        # known base denominations first, then any leftovers
        order_keys = [d for d in SPARK_BASE_DENOMINATIONS if per.get(d)]
        order_keys += [d for d in per if d not in SPARK_BASE_DENOMINATIONS]
        for d in order_keys:
            lines.append(f"  {d} UC × {per[d]} шт.")
        lines.append("")
        lines.append(f"Заказов: {orders}")
        lines.append(f"Кодов всего: {sum(per.values())}")
        lines.append(f"UC выдано: {total_uc}")
        return "\n".join(lines) + self._reset_note()

    def finance_reset(self) -> str:
        """Reset the stats epoch to now: past orders drop out of stats (order
        rows are kept as the double-redeem guard)."""
        from datetime import datetime, timezone
        from .finance_store import FinanceStore
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        FinanceStore(self.cfg).set_finance_reset(now)
        return ("🧹 Статистика обнулена. С этого момента прибыль и счётчики "
                f"считаются заново (эпоха: {now[:19]} UTC).\n"
                "Старые заказы сохранены (защита от повторной выдачи), просто "
                "не учитываются в статистике.\n"
                "Вернуть всю историю: /uc_finance_reset off")

    def finance_reset_off(self) -> str:
        from .finance_store import FinanceStore
        FinanceStore(self.cfg).set_finance_reset("")
        return "↩️ Сброс отменён — статистика снова считается за всю историю."

    def stats(self) -> str:
        since = self._since()
        o_all = self.repo.order_status_counts(since=since)
        o_day = self.repo.order_status_counts(today_only=True, since=since)
        c_all = self.repo.code_status_counts(since=since)

        def line(d: dict) -> str:
            if not d:
                return "  —"
            return "  " + ", ".join(f"{k}={v}" for k, v in sorted(d.items()))

        return (
            "📊 Статистика PUBG UC Spark\n\n"
            f"Заказы (всего): {sum(o_all.values())}\n{line(o_all)}\n\n"
            f"Заказы (сегодня): {sum(o_day.values())}\n{line(o_day)}\n\n"
            f"Коды (всего): {sum(c_all.values())}\n{line(c_all)}"
        )

    # ---- read ---- #
    def order_status(self, funpay_order_id: str) -> str:
        order = self.repo.get_order_by_funpay_id(str(funpay_order_id))
        if not order:
            return f"Order #{funpay_order_id} not found."
        codes = self.repo.get_codes_for_order(order.id)
        lines = [
            f"Order #{order.funpay_order_id}",
            f"  lot={order.lot_id} buyer={order.buyer_username} ({order.buyer_id})",
            f"  qty={order.quantity} status={order.status}",
            f"  created={order.created_at} updated={order.updated_at}",
            f"  codes: {len(codes)}",
        ]
        for c in codes:
            lines.append(
                f"    #{c.id} {mask_code(c.code)} status={c.status} "
                f"spark={c.spark_status} attempts={c.attempts}"
            )
        return "\n".join(lines)

    def code_status(self, code_id: int) -> str:
        c = self.repo.get_code(int(code_id))
        if not c:
            return f"Code #{code_id} not found."
        return (
            f"Code #{c.id} order=#{c.funpay_order_id}\n"
            f"  {mask_code(c.code)} status={c.status} spark={c.spark_status}\n"
            f"  attempts={c.attempts} error={c.error_message}\n"
            f"  created={c.created_at} checked={c.checked_at}"
        )

    def history(self, funpay_order_id: str) -> str:
        order = self.repo.get_order_by_funpay_id(str(funpay_order_id))
        if not order:
            return f"Order #{funpay_order_id} not found."
        logs = self.repo.get_logs_for_order(order.id)
        if not logs:
            return f"Order #{funpay_order_id}: no log entries."
        return "\n".join(
            f"[{l['created_at']}] {l['level']} {l['event']}: {l['message']}" for l in logs
        )

    # ---- write ---- #
    def recheck(self, ref) -> str:
        """Force a re-check of a code, overriding final-negative guard.

        ``ref`` may be a numeric code_id OR a FunPay order id (then the order's
        latest code is re-checked) - so /uc_recheck works with either."""
        s = str(ref).lstrip("#").strip()
        c = self.repo.get_code(int(s)) if s.isdigit() else None
        if c is None:
            order = self.repo.get_order_by_funpay_id(s)
            if order:
                codes = self.repo.get_codes_for_order(order.id)
                if codes:
                    c = codes[-1]            # latest code on the order
        if not c:
            return f"Не найдено: нет кода #{ref} и нет заказа #{ref}."
        self.repo.update_code(c.id, status=CodeStatus.CHECKING, error_message="")
        if c.order_id:
            self.repo.set_order_status(c.order_id, OrderStatus.CHECKING, force=True)
        self.repo.add_log("admin_recheck", f"code #{c.id}", order_id=c.order_id, code_id=c.id)
        self.orders.retry.enqueue(c.id)
        return f"Code #{c.id} (заказ #{c.funpay_order_id}) поставлен на повторную выдачу."

    def cancel_retry(self, code_id: int) -> str:
        """Stop future automatic retries for a code."""
        c = self.repo.get_code(int(code_id))
        if not c:
            return f"Code #{code_id} not found."
        self.repo.update_code(c.id, status=CodeStatus.FAILED, error_message="cancelled by admin")
        self.repo.add_log("admin_cancel", f"code #{c.id}", order_id=c.order_id, code_id=c.id)
        return f"Code #{c.id} retries cancelled (marked FAILED)."

    def set_status(self, funpay_order_id: str, status: str) -> str:
        order = self.repo.get_order_by_funpay_id(str(funpay_order_id))
        if not order:
            return f"Order #{funpay_order_id} not found."
        try:
            new_status = OrderStatus(status.upper())
        except ValueError:
            return f"Unknown status '{status}'. Valid: {', '.join(s.value for s in OrderStatus)}"
        self.repo.set_order_status(order.id, new_status, force=True)
        self.repo.add_log("admin_set_status", new_status.value, order_id=order.id)
        return f"Order #{funpay_order_id} status forced to {new_status.value}."

    def skip(self, funpay_order_id: str) -> str:
        """Pre-mark an order as CANCELLED so the plugin never auto-redeems it.

        Use this when you fulfilled an order MANUALLY (e.g. during a FunPay/
        network outage): once connectivity returns and FunPayCardinal replays the
        missed NEW_ORDER / NEW_MESSAGE events, the plugin will see the order is
        cancelled and do nothing - no double top-up. Works even if the order is
        not in the DB yet (it is created in CANCELLED state).
        """
        oid = str(funpay_order_id)
        order = self.repo.get_order_by_funpay_id(oid)
        if order is None:
            from ..database.models import OrderRecord
            order = self.repo.create_order(
                OrderRecord(funpay_order_id=oid, lot_id="", status=OrderStatus.CANCELLED.value)
            )
        self.repo.set_order_status(order.id, OrderStatus.CANCELLED, force=True)
        self.repo.add_log("admin_skip", "manual fulfilment - auto-redeem disabled",
                          order_id=order.id)
        return (f"Order #{oid} marked CANCELLED - the plugin will NOT auto-redeem it "
                f"(use this after manual fulfilment).")

    def add_order(self, funpay_order_id: str, lot_id: str, uid: str,
                  price=None, quantity=1) -> str:
        """Manually register a plugin-missed order and deliver it via the plugin.

        Use this for the rare case where FunPayCardinal never dispatched a
        NEW_ORDER event (e.g. FunPay served an unparseable page), so the order
        is not in the DB and would otherwise need fully manual fulfilment. This
        creates the order (with a frozen cost snapshot, so finance stays correct),
        stores the buyer's UID as a code and pushes it through the normal redeem
        pipeline - counting toward statistics like any other order.

        Safety: it is a deliberate manual action, not an auto-scan (auto-scan is
        never rebuilt - it caused double-deliveries). It is idempotent: if the
        order already exists it refuses and points at /uc_order, so re-running the
        command can never double-credit. When auto-delivery is paused it only
        registers the order and holds it for manual fulfilment.
        """
        from ..database.models import CodeRecord, OrderRecord
        from ..utils.validators import code_hash, is_valid_format

        oid = str(funpay_order_id)
        lot = self.cfg.lot(str(lot_id))
        if lot is None:
            avail = ", ".join(str(lc.lot_id) for lc in self.cfg.lots.values()) or "—"
            return (f"❌ Лот '{lot_id}' не найден.\n"
                    f"Доступные lot_id: {avail}")

        uid = str(uid).strip()
        if not is_valid_format(uid, self.cfg.code_pattern):
            return (f"❌ UID '{uid}' не проходит проверку формата — похоже на "
                    f"опечатку. Проверь игровой ID и повтори.")

        try:
            qty = max(1, int(quantity))
        except (TypeError, ValueError):
            qty = 1

        # Idempotency guard: never touch an order that already exists (it may
        # already be delivered/in-flight) - re-issuing would double-credit.
        existing = self.repo.get_order_by_funpay_id(oid)
        if existing is not None:
            return (f"⚠️ Заказ #{oid} уже есть в базе (статус {existing.status}). "
                    f"Не трогаю — риск повторной выдачи.\n"
                    f"Проверь: /uc_order {oid}")

        p = 0.0
        if price is not None:
            try:
                p = float(str(price).replace(",", "."))
            except (TypeError, ValueError):
                p = 0.0
        # Freeze cost-of-goods at the current pack costs, exactly like a normal
        # arrival, so later price changes never recompute this order.
        cost = self.cfg.order_cost(str(lot_id), qty)
        order = self.repo.create_order(OrderRecord(
            funpay_order_id=oid, lot_id=str(lot_id), quantity=qty,
            status=OrderStatus.WAITING_FOR_CODE.value, price=p, cost=cost,
        ))
        self.repo.add_log(
            "admin_addorder",
            f"lot={lot_id} qty={qty} uid={mask_code(uid)} price={p:.2f} cost={cost:.2f}",
            order_id=order.id,
        )

        record = CodeRecord(
            code=uid, code_hash=code_hash(uid), order_id=order.id,
            funpay_order_id=oid, buyer_id=order.buyer_id, product=lot.product,
            status=CodeStatus.RECEIVED.value, source="admin_addorder",
        )
        code, _created = self.repo.create_code(record)
        self.repo.set_order_status(order.id, OrderStatus.CODE_RECEIVED, force=True)

        # Respect the auto-delivery kill switch: when paused, register + hold.
        if not getattr(self.cfg, "auto_delivery", True):
            self.repo.update_code(code.id, status=CodeStatus.RECEIVED)
            return (f"⏸ Автовыдача ВЫКЛЮЧЕНА — заказ зарегистрирован, но не начислен.\n"
                    f"Заказ #{oid}\nТовар: {lot.product}"
                    + (f" ×{qty}" if qty > 1 else "")
                    + f"\nUID: {uid}\n\n"
                    f"Выдай вручную, затем: /uc_setstatus {oid} VALID\n"
                    f"Либо включи автовыдачу (/uc_resume) и: /uc_recheck {code.id}")

        # Deliver through the normal pipeline (same path as a live order).
        self.repo.set_order_status(order.id, OrderStatus.CHECKING, force=True)
        self.repo.update_code(code.id, status=CodeStatus.CHECKING)
        self.orders.retry.enqueue(code.id)
        return (f"✅ Заказ #{oid} заведён и отправлен на выдачу.\n"
                f"Товар: {lot.product}" + (f" ×{qty}" if qty > 1 else "")
                + f"\nUID: {uid}\nКод #{code.id}\n\n"
                f"Результат придёт сюда. Статус: /uc_order {oid}")

    def deliver(self, funpay_order_id: str, uid: str, lot_id: str = None) -> str:
        """One-shot manual delivery for an order missed/interrupted during a
        FunPay outage (the order-list updater failed so NEW_ORDER never fired, or
        the buyer's UID arrived while no active order existed). Works whatever the
        state: not in DB -> needs lot_id, registers + delivers (via add_order);
        waiting for the UID -> attaches it and delivers; already VALID -> no-op.
        Idempotent (code dedup) and respects the auto-delivery pause."""
        from ..database.models import CodeRecord
        from ..utils.validators import code_hash, is_valid_format

        oid = str(funpay_order_id)
        uid = str(uid).strip()
        order = self.repo.get_order_by_funpay_id(oid)

        if order is None:
            if not lot_id:
                avail = ", ".join(str(lc.lot_id) for lc in self.cfg.lots.values()) or "—"
                return (f"Заказа #{oid} нет в базе — укажи lot_id:\n"
                        f"/uc_deliver {oid} {uid} <lot_id>\nДоступные: {avail}")
            return self.add_order(oid, lot_id, uid)

        if OrderStatus(order.status) == OrderStatus.VALID:
            return f"Заказ #{oid} уже VALID — ничего не делаю."
        lot = self.cfg.lot(order.lot_id)
        if lot is None:
            return (f"У заказа #{oid} неизвестный лот ({order.lot_id}) — "
                    f"не могу подобрать товар. Задай статус вручную: "
                    f"/uc_setstatus {oid} VALID после ручной выдачи.")
        if not is_valid_format(uid, self.cfg.code_pattern):
            return f"❌ UID '{uid}' не проходит проверку формата. Проверь игровой ID."

        record = CodeRecord(
            code=uid, code_hash=code_hash(uid), order_id=order.id,
            funpay_order_id=oid, buyer_id=order.buyer_id, product=lot.product,
            status=CodeStatus.RECEIVED.value, source="admin_deliver",
        )
        code, _created = self.repo.create_code(record)
        self.repo.add_log("admin_deliver", f"uid={mask_code(uid)}",
                          order_id=order.id, code_id=code.id)
        self.repo.set_order_status(order.id, OrderStatus.CODE_RECEIVED, force=True)

        if not getattr(self.cfg, "auto_delivery", True):
            self.repo.update_code(code.id, status=CodeStatus.RECEIVED)
            return (f"⏸ Автовыдача ВЫКЛЮЧЕНА — UID принят, но не начислен.\n"
                    f"Заказ #{oid}\nUID: {uid}\n"
                    f"Выдай вручную, затем /uc_setstatus {oid} VALID, "
                    f"или /uc_resume и /uc_recheck {code.id}.")

        self.repo.set_order_status(order.id, OrderStatus.CHECKING, force=True)
        self.repo.update_code(code.id, status=CodeStatus.CHECKING)
        self.orders.retry.enqueue(code.id)
        return (f"✅ Заказ #{oid}: UID принят, отправлен на выдачу.\n"
                f"Товар: {lot.product}\nUID: {uid}\nКод #{code.id}\n"
                f"Статус: /uc_order {oid}")

    def resend_ask(self, funpay_order_id: str) -> str:
        """Manually ask the buyer for their UID (the bot never does this auto)."""
        order = self.repo.get_order_by_funpay_id(str(funpay_order_id))
        if not order:
            return f"Order #{funpay_order_id} not found."
        lot = self.cfg.lot(order.lot_id)
        text = self.cfg.messages.ask_uid.format(
            order_id=order.funpay_order_id, product=(lot.product if lot else ""), uid=""
        )
        # Force send (bypass the once-guard) since the admin explicitly asked.
        ok = self.orders.messenger.send(order.chat_id, text)
        self.repo.add_log("admin_resend", "ask_code", order_id=order.id)
        return "Message re-sent." if ok else "Failed to send (no chat_id?)."
