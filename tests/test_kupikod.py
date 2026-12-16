"""KupiKod provider: client, checker, provider switch and plugin dispatch."""

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from pubg_uc_spark.config import Config, LotConfig  # noqa: E402
from pubg_uc_spark.errors import SparkTemporaryError  # noqa: E402
from pubg_uc_spark.kupikod import client as kk_client_mod  # noqa: E402
from pubg_uc_spark.kupikod.checker import KupikodChecker  # noqa: E402
from pubg_uc_spark.kupikod.client import KupikodClient, KupikodProblem  # noqa: E402
from pubg_uc_spark.services.finance_store import FinanceStore  # noqa: E402
from pubg_uc_spark.spark.models import UnifiedStatus  # noqa: E402


class FakeKupikodClient:
    """No-network stand-in exposing the surface KupikodChecker uses."""

    PRICES = {"60": 0.80, "325": 4.00, "660": 8.00, "8100": 88.00}

    def __init__(self, *, state="fulfilled", failure_reason=None, unavailable=(),
                 pending_first=0, ok_fail_states=None, balance=9999.0,
                 insufficient_after=None):
        self.state = state
        self.failure_reason = failure_reason
        self.unavailable = set(unavailable)
        self.pending_first = pending_first
        self.balance_usd = balance
        self.insufficient_after = insufficient_after   # raise 402 after N creates
        self.orders = []            # (offer_id, idem, player_id)
        self.events = []            # ("quote"|"create"|"poll", key)
        self._quotes = {}
        self._orders_by_idem = {}
        self._by_id = {}
        self._pending_left = {}
        self.poll_count = 0
        self.ok_fail_states = ok_fail_states or {}

    def pack_available(self, denom):
        return str(denom) not in self.unavailable

    def resolve_offer_id(self, denom):
        return f"off-{denom}"

    def ensure_quote(self, offer_id, idem):
        if idem in self._orders_by_idem:
            return None  # an order was already created for this key
        if idem in self._quotes:
            return self._quotes[idem]
        denom = str(offer_id).split("-", 1)[1] if "-" in str(offer_id) else str(offer_id)
        q = {"id": f"qt_{idem}", "offer_id": offer_id,
             "amount_usd": self.PRICES.get(denom, 0.80)}
        self._quotes[idem] = q
        self.events.append(("quote", idem))
        return q

    def balance(self):
        return self.balance_usd

    def place_order(self, offer_id, player_id, idem):
        if idem in self._orders_by_idem:
            # cached on the client: same order, never a second purchase
            return {"id": self._orders_by_idem[idem], "state": "awaiting_fulfillment",
                    "failure_reason": None, "quote_id": f"qt_{idem}"}
        if self.insufficient_after is not None and len(self.orders) >= self.insufficient_after:
            raise KupikodProblem("KupiKod POST HTTP 402 insufficient_funds",
                                 code="insufficient_funds", http_status=402)
        self.orders.append((offer_id, idem, player_id))
        self.events.append(("create", idem))
        oid = f"ord_{idem}"
        st = self.ok_fail_states.get(offer_id, (self.state, self.failure_reason))
        self._by_id[oid] = {"state": st[0], "failure_reason": st[1]}
        self._pending_left[oid] = self.pending_first
        self._orders_by_idem[idem] = oid
        return {"id": oid, "state": "awaiting_fulfillment",
                "failure_reason": None, "quote_id": f"qt_{idem}"}

    def order_status(self, order_id):
        self.poll_count += 1
        self.events.append(("poll", order_id))
        left = self._pending_left.get(order_id, 0)
        if left > 0:
            self._pending_left[order_id] = left - 1
            return {"id": order_id, "state": "awaiting_fulfillment", "failure_reason": None}
        fin = self._by_id[order_id]
        return {"id": order_id, "state": fin["state"], "failure_reason": fin["failure_reason"]}

    # classification helpers mirror the real client
    @staticmethod
    def is_ok(o):
        return str(o.get("state", "")).lower() == "fulfilled"

    @staticmethod
    def is_failed(o):
        return str(o.get("state", "")).lower() == "failed"

    @staticmethod
    def fail_reason(o):
        return str(o.get("failure_reason") or "").lower()

    @classmethod
    def is_bad_player(cls, o):
        return cls.fail_reason(o) == "invalid_player_id"

    @staticmethod
    def order_id_of(o):
        return str(o.get("id") or "")


def _cfg(**kw):
    c = Config()
    c.kupikod_api_key = ""
    c.kupikod_mock = True
    c.kupikod_poll_attempts = 1
    c.kupikod_poll_interval = 0.0
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# --------------------------------------------------------------------------- #
# provider switch
# --------------------------------------------------------------------------- #
def test_provider_normalization_and_label():
    c = Config()
    for raw, want in (("kupikod", "kupikod"), ("KupiKod", "kupikod"), ("kk", "kupikod"),
                      ("fzr", "fazercards"), ("spark", "spark"), ("", "spark"),
                      ("garbage", "spark")):
        c.delivery_provider = raw
        assert c.provider() == want, raw
    c.delivery_provider = "kupikod"
    assert c.provider_label() == "KupiKod"


def test_provider_switch_persists_kupikod(tmp_path):
    c = Config()
    c.finance_config_file = str(tmp_path / "finance.json")
    store = FinanceStore(c)
    store.load_into_cfg()
    store.set_delivery_provider("kupikod")
    assert c.provider() == "kupikod"
    c2 = Config()
    c2.finance_config_file = str(tmp_path / "finance.json")
    c2.delivery_provider = "spark"
    FinanceStore(c2).load_into_cfg()
    assert c2.provider() == "kupikod"
    # and back to spark
    FinanceStore(c2).set_delivery_provider("spark")
    assert c2.provider() == "spark"


# --------------------------------------------------------------------------- #
# client (mock mode + HTTP transport via fake requests)
# --------------------------------------------------------------------------- #
def test_client_mock_catalog_prices_balance():
    c = _cfg()
    cl = KupikodClient(c)
    assert cl.resolve_offer_id("60") == "mock-off-60"
    assert cl.offer_price("60") == 0.80
    assert cl.lot_cost_usd({"60": 2, "660": 1}) == round(0.80 * 2 + 8.00, 4)
    assert cl.balance() == 9999.0
    assert "MOCK" in cl.diagnose()


def test_client_mock_order_states():
    cl = KupikodClient(_cfg())
    ok = cl.place_order("mock-off-60", "100000001", "uc-x-60-1")
    assert cl.is_ok(ok) and not cl.is_failed(ok)
    bad = cl.place_order("mock-off-60", "200000000", "uc-x-60-2")
    assert cl.is_failed(bad) and cl.is_bad_player(bad)
    assert cl.fail_reason(bad) == "invalid_player_id"
    # the same idempotency key returns the cached order (no second order)
    again = cl.place_order("mock-off-60", "100000001", "uc-x-60-1")
    assert again is ok


class _Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text if text else (str(body) if body is not None else "")

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_http_problem_mapping_and_idempotent_retry(monkeypatch):
    calls = []

    def fake_request(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/v1/catalog"):
            return _Resp(200, {"data": [{"id": "off-60", "uc": 60, "available": True,
                                         "price": {"amount": "0.80", "amount_minor": "800000",
                                                   "currency": "USDT"}}],
                               "next_revision": None})
        if url.endswith("/v1/quotes"):
            return _Resp(201, {"id": "qt_1", "offer_id": "off-60",
                               "estimated_debit": {"amount": "0.80"},
                               "expires_at": "2999-01-01T00:00:00Z"})
        if url.endswith("/v1/orders"):
            return _Resp(202, {"id": "ord_1", "quote_id": "qt_1",
                               "state": "fulfilled", "failure_reason": None})
        if url.endswith("/v1/orders/ord_1"):
            return _Resp(200, {"id": "ord_1", "state": "fulfilled", "failure_reason": None})
        return _Resp(404, {"code": "not_found"})

    monkeypatch.setattr(kk_client_mod, "requests",
                        types.SimpleNamespace(request=fake_request))
    c = _cfg(kupikod_mock=False, kupikod_api_key="kkb_test_key")
    cl = KupikodClient(c)
    assert cl.resolve_offer_id("60") == "off-60"
    o = cl.place_order("off-60", "100000001", "uc-code1-60-1")
    assert cl.is_ok(o) and cl.order_id_of(o) == "ord_1"
    # second call with the same key reuses the cached order: no new HTTP calls
    n_before = len(calls)
    o2 = cl.place_order("off-60", "100000001", "uc-code1-60-1")
    assert o2 is o and len(calls) == n_before
    # auth header is a Bearer key and the order POST carried the idempotency key
    post = [cw for (m, u, cw) in calls if u.endswith("/v1/orders")][0]
    assert post["headers"]["idempotency-key"] == "uc-code1-60-1"
    assert post["headers"]["Authorization"] == "Bearer kkb_test_key"


def test_http_error_classification(monkeypatch):
    responses = {}

    def fake_request(method, url, **kw):
        return responses["resp"]

    monkeypatch.setattr(kk_client_mod, "requests",
                        types.SimpleNamespace(request=fake_request))
    c = _cfg(kupikod_mock=False, kupikod_api_key="k")
    cl = KupikodClient(c)

    responses["resp"] = _Resp(429, {"code": "rate_limited", "retryable": True,
                                    "retry_after_seconds": 2})
    with pytest.raises(SparkTemporaryError):
        cl.balance()

    responses["resp"] = _Resp(401, {"code": "unauthorized"})
    with pytest.raises(Exception) as ei:
        cl.balance()
    assert "auth" in str(ei.value).lower()

    responses["resp"] = _Resp(409, {"code": "offer_unavailable", "retryable": False})
    with pytest.raises(KupikodProblem) as ei:
        cl.create_quote("off-60")
    assert ei.value.code == "offer_unavailable"


# --------------------------------------------------------------------------- #
# checker
# --------------------------------------------------------------------------- #
def test_checker_single_pack_success():
    client = FakeKupikodClient()
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"60": 1}, idempotency_prefix="code7")
    assert r.status is UnifiedStatus.VALID and r.delivered == 1 and r.total == 1
    assert len(client.orders) == 1 and client.orders[0][0] == "off-60"
    assert client.orders[0][1] == "uc-code7-60-1"


def test_checker_combo_lot_splits_into_orders():
    client = FakeKupikodClient()
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"8100": 1, "325": 1}, idempotency_prefix="code9")
    assert r.status is UnifiedStatus.VALID and r.delivered == 2
    assert sorted(o[0] for o in client.orders) == ["off-325", "off-8100"]


def test_checker_quantity_multiplies_orders():
    client = FakeKupikodClient()
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"60": 3}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.VALID and r.delivered == 3
    assert len(client.orders) == 3


def test_checker_partial_delivery():
    client = FakeKupikodClient(ok_fail_states={"off-325": ("failed", "not_delivered")})
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"8100": 1, "325": 1}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.PARTIAL and r.delivered == 1 and r.total == 2


def test_checker_bad_player_is_account_not_found():
    client = FakeKupikodClient(state="failed", failure_reason="invalid_player_id")
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("200000000", {"60": 1}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.ACCOUNT_NOT_FOUND


def test_checker_failed_order_is_error():
    client = FakeKupikodClient(state="failed", failure_reason="not_delivered")
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"60": 1}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.ERROR and "not_delivered" in r.message


def test_checker_unavailable_pack_is_error_without_orders():
    client = FakeKupikodClient(unavailable={"60"})
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"60": 1}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.ERROR and client.orders == []


def test_checker_polls_until_fulfilled():
    client = FakeKupikodClient(pending_first=2)
    chk = KupikodChecker(_cfg(kupikod_poll_attempts=5), client=client)
    r = chk.redeem("100000001", {"60": 1}, idempotency_prefix="c")
    assert r.status is UnifiedStatus.VALID
    assert client.poll_count >= 2


def test_checker_poll_timeout_is_temporary():
    client = FakeKupikodClient(pending_first=10)
    chk = KupikodChecker(_cfg(kupikod_poll_attempts=2), client=client)
    with pytest.raises(SparkTemporaryError):
        chk.redeem("100000001", {"60": 1}, idempotency_prefix="c")


def test_checker_mock_end_to_end():
    chk = KupikodChecker(_cfg())
    assert chk.redeem("100000001", {"60": 2}).status is UnifiedStatus.VALID
    assert chk.redeem("200000000", {"60": 1}).status is UnifiedStatus.ACCOUNT_NOT_FOUND


# --------------------------------------------------------------------------- #
# plugin dispatch
# --------------------------------------------------------------------------- #
def test_plugin_dispatches_to_kupikod(cfg, cardinal):
    from conftest import FakeMessage, make_order
    from pubg_uc_spark.plugin import Plugin

    cfg.delivery_provider = "kupikod"
    cfg.kupikod_api_key = ""
    cfg.kupikod_mock = True
    cfg.kupikod_poll_attempts = 1
    cfg.kupikod_poll_interval = 0.0
    p = Plugin(cardinal, cfg, async_mode=False)
    try:
        assert p.cfg.provider() == "kupikod"
        p.on_new_order(make_order(cardinal, "K1"))
        p.on_new_message(FakeMessage("km1", "buyer-1", "chat-1", "100000001"))
        assert p.repo.get_order_by_funpay_id("K1").status == "VALID"
        msgs = cardinal.texts_to("chat-1")
        assert any("Успешное пополнение" in t for t in msgs)
        # KupiKod returns no in-game nickname -> that line is dropped
        assert not any("Имя игрока" in t for t in msgs)
        # bad UID -> ACCOUNT_NOT_FOUND (1st strike)
        p.on_new_order(make_order(cardinal, "K2", buyer_id="buyer-2"))
        p.on_new_message(FakeMessage("km2", "buyer-2", "chat-2", "200000000"))
        assert p.repo.get_order_by_funpay_id("K2").status == "ACCOUNT_NOT_FOUND"
    finally:
        p.stop()


# --------------------------------------------------------------------------- #
# parallel packs + balance pre-check
# --------------------------------------------------------------------------- #
PICKS_900 = {"660": 1, "60": 4}     # 8.00 + 4 x 0.80 = 11.20 USDT


def test_client_quote_price_and_ensure_quote_cache():
    cl = KupikodClient(_cfg())
    q = cl.ensure_quote("mock-off-60", "uc-x-60-1")
    assert q["amount_usd"] == 0.80
    assert cl.ensure_quote("mock-off-60", "uc-x-60-1") is q   # cached
    cl.place_order("mock-off-60", "100000001", "uc-x-60-1")
    assert cl.ensure_quote("mock-off-60", "uc-x-60-1") is None  # order exists


def test_checker_creates_all_packs_before_polling():
    client = FakeKupikodClient(pending_first=1)
    chk = KupikodChecker(_cfg(kupikod_poll_attempts=5), client=client)
    r = chk.redeem("100000001", PICKS_900, idempotency_prefix="par")
    assert r.status is UnifiedStatus.VALID and r.delivered == 5 and r.total == 5
    assert len(client.orders) == 5
    kinds = [k for k, _ in client.events]
    first_poll = kinds.index("poll")
    # all five orders were created BEFORE the first status poll
    assert kinds[:first_poll].count("create") == 5
    assert "create" not in kinds[first_poll:]


def test_checker_insufficient_balance_creates_no_orders():
    client = FakeKupikodClient(balance=5.0)
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", PICKS_900, idempotency_prefix="bal")
    assert r.status is UnifiedStatus.ERROR
    assert "недостаточно баланса" in r.message
    assert "11.20" in r.message and "5.00" in r.message
    assert client.orders == []                       # no order / no hold created
    assert client._orders_by_idem == {}


def test_checker_exact_balance_proceeds():
    client = FakeKupikodClient(balance=11.20)
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", PICKS_900, idempotency_prefix="exact")
    assert r.status is UnifiedStatus.VALID and r.delivered == 5
    assert len(client.orders) == 5


def test_checker_race_insufficient_funds_gives_partial():
    # pre-check passes (balance 9999), but the wallet runs dry after 2 orders
    client = FakeKupikodClient(insufficient_after=2)
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", PICKS_900, idempotency_prefix="race")
    assert r.status is UnifiedStatus.PARTIAL
    assert r.delivered == 2 and r.total == 5
    assert len(client.orders) == 2                   # stopped creating after 402


def test_checker_balance_read_failure_still_orders():
    client = FakeKupikodClient()

    def _boom():
        raise SparkTemporaryError("balance endpoint down")
    client.balance = _boom
    chk = KupikodChecker(_cfg(), client=client)
    r = chk.redeem("100000001", {"60": 1}, idempotency_prefix="bf")
    assert r.status is UnifiedStatus.VALID
    assert len(client.orders) == 1


def test_checker_retry_reuses_created_orders():
    client = FakeKupikodClient(pending_first=1)
    chk = KupikodChecker(_cfg(kupikod_poll_attempts=1), client=client)
    with pytest.raises(SparkTemporaryError):
        chk.redeem("100000001", PICKS_900, idempotency_prefix="ret")
    assert len(client.orders) == 5                   # all five already placed
    quotes_before = sum(1 for k, _ in client.events if k == "quote")
    # the pending orders finish now; retry must NOT create new orders/quotes
    client._pending_left = {k: 0 for k in client._pending_left}
    r = chk.redeem("100000001", PICKS_900, idempotency_prefix="ret")
    assert r.status is UnifiedStatus.VALID and r.delivered == 5
    assert len(client.orders) == 5
    assert sum(1 for k, _ in client.events if k == "quote") == quotes_before
