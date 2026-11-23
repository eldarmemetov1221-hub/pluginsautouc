"""End-to-end flow tests for the UID -> Spark stock-redeem flow.

Flow: buyer pays (bot stays silent) -> buyer sends PUBG UID -> validate it is a
UID (digits, 9-11) -> redeem from Spark stock -> report result.

The mock SparkChecker keys its outcome off the leading digit of the UID:
  1x -> success, 2x -> account not found, 3x -> temporary, 4x -> critical,
  5x -> out of stock (ERROR), 7x -> invalid/declined.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from conftest import FakeMessage, make_order  # noqa: E402

from pubg_uc_spark.database.models import CodeStatus, OrderStatus  # noqa: E402

VALID = "100000000"
INVALID = "700000000"
NOACC = "200000000"
NOACC2 = "200000001"
TEMP = "300000000"
CRIT = "400000000"
STOCK = "500000000"
VALID2 = "100000001"


def _order_status(plugin, funpay_id):
    return plugin.repo.get_order_by_funpay_id(funpay_id).status


def _msg(plugin, cardinal, buyer_id, chat_id, text, mid):
    plugin.on_new_message(FakeMessage(mid, buyer_id, chat_id, text))


def _codes(plugin, funpay_id):
    return plugin.repo.get_codes_for_order(plugin.repo.get_order_by_funpay_id(funpay_id).id)


# 1. New order -> WAITING_FOR_CODE, and NO message is sent to the buyer.
def test_new_order_is_silent(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1001"))
    assert _order_status(plugin, "1001") == OrderStatus.WAITING_FOR_CODE.value
    assert cardinal.sent == []  # nothing sent after payment


# 1b. Untracked lot is skipped entirely.
def test_untracked_lot_skipped(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1002", lot_id="99999999"))
    assert plugin.repo.get_order_by_funpay_id("1002") is None


# 2. Message without a UID is ignored, order stays waiting, no message.
def test_message_without_uid_ignored(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1003"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", "привет, когда пополнение?", "m1")
    assert _order_status(plugin, "1003") == OrderStatus.WAITING_FOR_CODE.value
    assert cardinal.sent == []


# 2b. A malformed "UID" (not 9-11 digits) -> bad_format reply once, no redeem.
def test_bad_uid_format_hint_once(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1003b"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", "мой id 12345678", "mbf1")     # 8 digits (too short)
    _msg(plugin, cardinal, "buyer-1", "chat-1", "1234567890123", "mbf2")       # 13 digits (too long)
    assert _order_status(plugin, "1003b") == OrderStatus.WAITING_FOR_CODE.value
    hints = [t for t in cardinal.texts_to("chat-1") if "игровой ID" in t]
    assert len(hints) == 1  # hint sent once, then silent
    # no code stored, no redeem attempted
    assert _codes(plugin, "1003b") == []


# 3. Valid UID -> VALID + success message mentioning the UID.
def test_valid_uid(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1004"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "m2")
    assert _order_status(plugin, "1004") == OrderStatus.VALID.value
    assert _codes(plugin, "1004")[0].status == CodeStatus.VALID.value
    success = [t for t in cardinal.texts_to("chat-1") if "Успешное пополнение" in t]
    assert success, cardinal.sent
    # UID and resolved player name are rendered into the message.
    assert VALID in success[0]
    assert "MockPlayer" in success[0]


# 4. Redeem declined -> INVALID.
def test_invalid_redeem(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1005"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", INVALID, "m3")
    assert _order_status(plugin, "1005") == OrderStatus.INVALID.value


# 5. Account not found (1st strike) -> ACCOUNT_NOT_FOUND + "try again" message.
def test_account_not_found_first_strike(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1006"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", NOACC, "m4")
    order = plugin.repo.get_order_by_funpay_id("1006")
    assert order.status == OrderStatus.ACCOUNT_NOT_FOUND.value
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.status == CodeStatus.ACCOUNT_NOT_FOUND.value
    assert code.error_message == "account_not_found"
    assert any("Проверьте правильность UID" in t for t in cardinal.texts_to("chat-1"))


# 5b. Second UID error -> escalate to seller; further UIDs ignored.
def test_account_not_found_two_strikes(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1006b"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", NOACC, "s1")   # 1st bad UID
    assert _order_status(plugin, "1006b") == OrderStatus.ACCOUNT_NOT_FOUND.value
    _msg(plugin, cardinal, "buyer-1", "chat-1", NOACC2, "s2")  # 2nd bad UID (new)
    assert _order_status(plugin, "1006b") == OrderStatus.ERROR.value
    assert any("Ожидайте ответ продавца" in t for t in cardinal.texts_to("chat-1"))
    # Order is escalated: a subsequent (even valid) UID is no longer processed.
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "s3")
    assert _order_status(plugin, "1006b") == OrderStatus.ERROR.value


# 6. Out of stock -> ERROR + admin, buyer gets the error message.
def test_out_of_stock(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1007"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", STOCK, "m5")
    assert _order_status(plugin, "1007") == OrderStatus.ERROR.value
    assert _codes(plugin, "1007")[0].status == CodeStatus.FAILED.value


# 7. Same UID sent twice -> only one redeem, one duplicate notice.
def test_duplicate_uid_message(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1008"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "m6")
    before = len(_codes(plugin, "1008"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "m7")
    after = len(_codes(plugin, "1008"))
    assert before == after == 1


# 8a. Duplicate NEW_ORDER event -> single order row, still silent.
def test_duplicate_order_event(plugin, cardinal):
    shortcut = make_order(cardinal, "1009")
    plugin.on_new_order(shortcut)
    plugin.on_new_order(shortcut)  # replay
    assert plugin.repo.get_order_by_funpay_id("1009") is not None
    assert cardinal.sent == []


# 8b. Duplicate NEW_MESSAGE event (same message_id) -> processed once.
def test_duplicate_message_event(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1010"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "same-id")
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "same-id")  # replay
    assert len(_codes(plugin, "1010")) == 1


# 9/10/11. Temporary Spark error -> retries then FINAL failure (no auto-retry).
def test_temporary_error_exhausted_is_final(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1011"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", TEMP, "m8")
    order = plugin.repo.get_order_by_funpay_id("1011")
    assert order.status == OrderStatus.ERROR.value
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.status == CodeStatus.FAILED.value
    assert code.attempts == plugin.cfg.max_retries
    # It must NEVER auto-retry: a restart resume does nothing with it.
    assert plugin.orders.resume_unfinished() == 0
    assert _order_status(plugin, "1011") == OrderStatus.ERROR.value


# 12. Critical / unknown Spark response -> FAILED + ERROR, no retry.
def test_critical_error(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1012"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", CRIT, "m9")
    order = plugin.repo.get_order_by_funpay_id("1012")
    assert order.status == OrderStatus.ERROR.value
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.status == CodeStatus.FAILED.value
    assert code.attempts == 1


# 13. Restart recovery: an interrupted check (CHECKING) is NOT re-redeemed
# (double-delivery risk) - it is flagged for manual review instead.
def test_restart_does_not_re_redeem_interrupted_check(plugin, cardinal):
    from pubg_uc_spark.database.models import CodeRecord, CodeStatus, OrderStatus
    from pubg_uc_spark.utils.validators import code_hash

    plugin.on_new_order(make_order(cardinal, "1013"))
    order = plugin.repo.get_order_by_funpay_id("1013")
    # Simulate a redeem interrupted by a restart: a code left in CHECKING.
    rec = CodeRecord(code=VALID, code_hash=code_hash(VALID), order_id=order.id,
                     funpay_order_id="1013", buyer_id="buyer-1", product="60 UC",
                     status=CodeStatus.CHECKING.value)
    plugin.repo.create_code(rec)
    plugin.repo.set_order_status(order.id, OrderStatus.CODE_RECEIVED)
    plugin.repo.set_order_status(order.id, OrderStatus.CHECKING)

    flagged = plugin.orders.resume_unfinished()
    assert flagged == 1
    # NOT re-redeemed: order flagged for review, code marked FAILED.
    assert _order_status(plugin, "1013") == OrderStatus.ERROR.value
    assert plugin.repo.get_codes_for_order(order.id)[0].status == CodeStatus.FAILED.value
    # a second restart does nothing (no CHECKING codes remain).
    assert plugin.orders.resume_unfinished() == 0


# 14. Two orders (two buyers) processed independently.
def test_two_orders_concurrent(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "2001", buyer_id="A", chat_id="cA"))
    plugin.on_new_order(make_order(cardinal, "2002", buyer_id="B", chat_id="cB"))
    _msg(plugin, cardinal, "A", "cA", VALID, "mA")
    _msg(plugin, cardinal, "B", "cB", INVALID, "mB")
    assert _order_status(plugin, "2001") == OrderStatus.VALID.value
    assert _order_status(plugin, "2002") == OrderStatus.INVALID.value


# 16. Multi-quantity order (3 packs) -> picks {60:3}, all delivered -> VALID.
def test_multi_quantity_all_delivered(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "5001", amount=3))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "mq1")
    assert _order_status(plugin, "5001") == OrderStatus.VALID.value
    # success message reflects the quantity
    assert any("×3" in t for t in cardinal.texts_to("chat-1"))


# 17. Multi-quantity partial delivery -> PARTIAL -> ERROR + seller notified.
def test_multi_quantity_partial(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "5002", amount=3))
    _msg(plugin, cardinal, "buyer-1", "chat-1", "800000000", "mq2")  # head 8 -> partial
    assert _order_status(plugin, "5002") == OrderStatus.ERROR.value
    assert any("1 из 3" in t and "частично" in t for t in cardinal.texts_to("chat-1"))


# 18. /uc_skip: manually-fulfilled order is not auto-redeemed on event replay.
def test_admin_skip_prevents_redeem(plugin, cardinal):
    # admin marks the order to skip BEFORE the (replayed) events arrive
    plugin.admin.skip("SKIP1")
    # now the outage ends and FunPay replays NEW_ORDER + the buyer's UID
    plugin.on_new_order(make_order(cardinal, "SKIP1", buyer_id="Z", chat_id="cZ"))
    _msg(plugin, cardinal, "Z", "cZ", VALID, "mz")
    order = plugin.repo.get_order_by_funpay_id("SKIP1")
    assert order.status == OrderStatus.CANCELLED.value
    # nothing was redeemed
    assert plugin.repo.get_codes_for_order(order.id) == []


# 19. Auto-delivery PAUSED: buyer's UID is recorded but NOT redeemed.
def test_auto_delivery_paused_holds_uid(plugin, cardinal):
    plugin.cfg.auto_delivery = False
    plugin.on_new_order(make_order(cardinal, "6001"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "p1")
    order = plugin.repo.get_order_by_funpay_id("6001")
    # order held at CODE_RECEIVED (UID in), NOT auto-redeemed
    assert order.status == OrderStatus.CODE_RECEIVED.value
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.code == VALID                       # UID captured for manual delivery
    assert code.status == CodeStatus.RECEIVED.value  # not CHECKING -> never resumed
    # no success/redeem message sent to the buyer
    assert not any("Успешное пополнение" in t for t in cardinal.texts_to("chat-1"))


# 19b. A held (paused) order is NOT auto-redeemed on restart either.
def test_paused_hold_survives_restart(plugin, cardinal):
    plugin.cfg.auto_delivery = False
    plugin.on_new_order(make_order(cardinal, "6002"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "p2")
    # a restart resume must do nothing while paused
    assert plugin.orders.resume_unfinished() == 0
    assert _order_status(plugin, "6002") == OrderStatus.CODE_RECEIVED.value


# 19c. Resuming auto-delivery: a NEW order redeems automatically again.
def test_resume_auto_delivery_redeems(plugin, cardinal):
    plugin.cfg.auto_delivery = False
    plugin.on_new_order(make_order(cardinal, "6003"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "p3")
    assert _order_status(plugin, "6003") == OrderStatus.CODE_RECEIVED.value  # held
    # turn it back on; a fresh order flows normally
    plugin.cfg.auto_delivery = True
    plugin.on_new_order(make_order(cardinal, "6004", buyer_id="D", chat_id="cD"))
    _msg(plugin, cardinal, "D", "cD", VALID, "p4")
    assert _order_status(plugin, "6004") == OrderStatus.VALID.value


# 20. /uc_addorder: a plugin-missed order is registered and delivered manually.
# 20d. /uc_deliver: attach a UID to an order that's WAITING (buyer's UID missed)
def test_deliver_attaches_uid_to_waiting_order(plugin, cardinal):
    # order exists (NEW_ORDER fired) but the buyer's UID was missed -> waiting
    plugin.on_new_order(make_order(cardinal, "WAIT1"))
    assert _order_status(plugin, "WAIT1") == OrderStatus.WAITING_FOR_CODE.value
    out = plugin.admin.deliver("WAIT1", VALID)
    assert "отправлен на выдачу" in out
    assert _order_status(plugin, "WAIT1") == OrderStatus.VALID.value
    assert _codes(plugin, "WAIT1")[0].status == CodeStatus.VALID.value


# 20e. /uc_deliver: order not in DB + lot_id -> registers and delivers.
def test_deliver_creates_missing_order(plugin, cardinal):
    assert plugin.repo.get_order_by_funpay_id("MISS1") is None
    out = plugin.admin.deliver("MISS1", VALID, lot_id="37330959")
    assert "заведён" in out or "выдачу" in out
    order = plugin.repo.get_order_by_funpay_id("MISS1")
    assert order is not None and order.status == OrderStatus.VALID.value


# 20f. /uc_deliver without lot_id for a missing order -> asks for lot_id.
def test_deliver_missing_without_lot_asks(plugin, cardinal):
    out = plugin.admin.deliver("MISS2", VALID)
    assert "lot_id" in out
    assert plugin.repo.get_order_by_funpay_id("MISS2") is None


def test_addorder_delivers_missed_order(plugin, cardinal):
    # FunPay never dispatched NEW_ORDER for this one; admin adds it by hand.
    plugin.cfg.pack_costs = {"60": 45.0}                  # so cost snapshot is non-zero
    assert plugin.repo.get_order_by_funpay_id("YN9198Z5") is None
    out = plugin.admin.add_order("YN9198Z5", "37330959", VALID, price="165.47")
    assert "заведён" in out
    order = plugin.repo.get_order_by_funpay_id("YN9198Z5")
    assert order is not None
    assert order.status == OrderStatus.VALID.value       # redeemed through pipeline
    assert order.price == 165.47                          # counts in finance
    assert order.cost == 45.0                             # frozen cost snapshot (60-pack)
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.code == VALID
    assert code.status == CodeStatus.VALID.value


# 20b. /uc_addorder is idempotent: it never re-credits an existing order.
def test_addorder_refuses_existing_order(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "1004x"))
    _msg(plugin, cardinal, "buyer-1", "chat-1", VALID, "mx")
    assert _order_status(plugin, "1004x") == OrderStatus.VALID.value
    before = len(_codes(plugin, "1004x"))
    out = plugin.admin.add_order("1004x", "37330959", VALID)
    assert "уже есть" in out
    # no extra code, order untouched
    assert len(_codes(plugin, "1004x")) == before
    assert _order_status(plugin, "1004x") == OrderStatus.VALID.value


# 20c. /uc_addorder respects the auto-delivery kill switch: register + hold.
def test_addorder_respects_pause(plugin, cardinal):
    plugin.cfg.auto_delivery = False
    out = plugin.admin.add_order("PAUSED1", "37330959", VALID)
    assert "ВЫКЛЮЧЕНА" in out
    order = plugin.repo.get_order_by_funpay_id("PAUSED1")
    assert order.status == OrderStatus.CODE_RECEIVED.value   # held, not redeemed
    code = plugin.repo.get_codes_for_order(order.id)[0]
    assert code.status == CodeStatus.RECEIVED.value          # never CHECKING -> never resumed
    assert plugin.orders.resume_unfinished() == 0


# 20d. /uc_addorder validates the lot id and the UID format.
def test_addorder_rejects_bad_input(plugin, cardinal):
    assert "не найден" in plugin.admin.add_order("O1", "99999999", VALID)
    assert "формат" in plugin.admin.add_order("O2", "37330959", "abc")
    # nothing was created for either rejection
    assert plugin.repo.get_order_by_funpay_id("O1") is None
    assert plugin.repo.get_order_by_funpay_id("O2") is None


# 15. One buyer with multiple orders -> UID applies to the oldest active order.
def test_one_buyer_multiple_orders(plugin, cardinal):
    plugin.on_new_order(make_order(cardinal, "3001", buyer_id="C", chat_id="cC"))
    plugin.on_new_order(make_order(cardinal, "3002", buyer_id="C", chat_id="cC"))
    _msg(plugin, cardinal, "C", "cC", VALID, "mC")
    assert _order_status(plugin, "3001") == OrderStatus.VALID.value
    assert _order_status(plugin, "3002") == OrderStatus.WAITING_FOR_CODE.value
