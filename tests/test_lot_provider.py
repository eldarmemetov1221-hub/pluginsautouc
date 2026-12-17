"""Per-lot delivery provider: precedence, persistence, dispatch, guard."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pubg_uc_spark.config import Config, LotConfig  # noqa: E402
from pubg_uc_spark.database.db import Database  # noqa: E402
from pubg_uc_spark.services.balance_guard import BalanceGuard  # noqa: E402
from pubg_uc_spark.services.finance_store import FinanceStore  # noqa: E402


def _cfg(tmp_path, **kw):
    c = Config()
    c.database_path = str(tmp_path / "lp.db")
    c.finance_config_file = str(tmp_path / "finance.json")
    c.spark_mock = True
    c.fazer_mock = True
    c.kupikod_mock = True
    c.kupikod_api_key = ""
    c.kupikod_poll_attempts = 1
    c.kupikod_poll_interval = 0.0
    c.max_retries = 1
    c.retry_delay = 0.0
    c.lots = {
        "L60": LotConfig("L60", "PUBG Mobile 60 UC", "60", {"60": 1}),
        "L660": LotConfig("L660", "PUBG Mobile 660 UC", "660", {"660": 1},
                          provider="kupikod"),
    }
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# --------------------------------------------------------------------------- #
# precedence: live override > static lot.provider > global default
# --------------------------------------------------------------------------- #
def test_provider_for_lot_precedence(tmp_path):
    c = _cfg(tmp_path, delivery_provider="spark")
    assert c.provider_for_lot("L60") == "spark"        # global default
    assert c.provider_for_lot("L660") == "kupikod"     # static lot.provider
    # live per-lot override wins over the static value
    c.lot_providers = {"L660": "fazercards"}
    assert c.provider_for_lot("L660") == "fazercards"
    assert c.provider_for_lot("L60") == "spark"        # untouched
    assert c.provider_label_for("L660") == "FazerCards"
    # unknown lot -> global
    assert c.provider_for_lot("nope") == "spark"


# --------------------------------------------------------------------------- #
# FinanceStore persists per-lot overrides in finance.json
# --------------------------------------------------------------------------- #
def test_finance_store_lot_providers_persist(tmp_path):
    c = _cfg(tmp_path, delivery_provider="spark")
    store = FinanceStore(c)
    store.load_into_cfg()

    store.set_lot_provider("L60", "fazercards")
    assert c.provider_for_lot("L60") == "fazercards"
    assert c.provider_for_lot("L660") == "kupikod"     # static stayed

    # reload in a fresh config
    c2 = _cfg(tmp_path, delivery_provider="spark")
    FinanceStore(c2).load_into_cfg()
    assert c2.provider_for_lot("L60") == "fazercards"
    assert c2.provider_for_lot("L660") == "kupikod"


def test_finance_store_set_all_lots_and_clear(tmp_path):
    c = _cfg(tmp_path, delivery_provider="spark")
    store = FinanceStore(c)
    store.load_into_cfg()

    store.set_all_lots_provider("kupikod")
    assert c.provider() == "kupikod"                   # global default too
    assert c.provider_for_lot("L60") == "kupikod"
    assert c.provider_for_lot("L660") == "kupikod"

    # a new lot added later follows the global default
    c.lots["L325"] = LotConfig("L325", "325 UC", "325", {"325": 1})
    assert c.provider_for_lot("L325") == "kupikod"

    store.set_delivery_provider("spark")             # global default changes
    assert c.provider_for_lot("L60") == "kupikod"      # explicit override stays
    store.clear_lot_providers()
    assert c.provider_for_lot("L60") == "spark"        # falls back to global default
    assert c.provider_for_lot("L660") == "kupikod"     # ...or the static lot.provider

    # persisted state survives a reload (lot_providers was cleared)
    store.set_lot_provider("L60", "fazercards")
    c2 = _cfg(tmp_path, delivery_provider="spark")
    FinanceStore(c2).load_into_cfg()
    assert c2.lot_providers == {"L60": "fazercards"}
    assert c2.provider_for_lot("L60") == "fazercards"


# --------------------------------------------------------------------------- #
# plugin dispatch picks the provider of the ORDER's lot
# --------------------------------------------------------------------------- #
def test_plugin_dispatch_uses_lot_provider(tmp_path):
    from conftest import FakeMessage
    from pubg_uc_spark.plugin import Plugin

    class _Card:
        class account:
            id = "seller-1"
        telegram = None

        def __init__(self):
            self.sent = []

        def send_message(self, chat_id, text):
            self.sent.append((str(chat_id), text))

    c = _cfg(tmp_path, delivery_provider="fazercards")
    card = _Card()
    p = Plugin(card, c, async_mode=False)
    try:
        # L60 (60 UC lot, description "PUBG Mobile 60 UC") -> global fazercards
        # L660 -> static lot.provider = kupikod
        from conftest import FakeOrderShortcut
        sc1 = FakeOrderShortcut("PROV1", "PUBG Mobile 60 UC по ID", "b1", "u1")
        sc2 = FakeOrderShortcut("PROV2", "PUBG Mobile 660 UC по ID", "b2", "u2")
        p.on_new_order(sc1)
        p.on_new_order(sc2)
        p.on_new_message(FakeMessage("pm2", "b2", "c2", "100000001"))
        assert p.repo.get_order_by_funpay_id("PROV2").status == "VALID"
        assert p.kupikod.client._orders            # PROV2 went through KupiKod
        p.on_new_message(FakeMessage("pm1", "b1", "c1", "100000001"))
        assert p.repo.get_order_by_funpay_id("PROV1").status == "VALID"
        assert p.fazer.client._offer_by_denom      # PROV1 went through FazerCards
    finally:
        p.stop()


# --------------------------------------------------------------------------- #
# guard: each lot is checked against its own provider's wallet
# --------------------------------------------------------------------------- #
class _Wallet:
    def __init__(self, balance, prices):
        self._balance = balance
        self._prices = prices

    def balance(self):
        return self._balance

    def lot_cost_usd(self, base_picks):
        total = 0.0
        for d, c in base_picks.items():
            if d not in self._prices:
                return None
            total += self._prices[d] * c
        return round(total, 4)


class _LF:
    def __init__(self, lid, amount, active):
        self.lot_id = lid
        self.amount = amount
        self.active = active
        self.fields = {}


class _GuardCardinal:
    def __init__(self, state):
        self.state = {str(k): dict(v) for k, v in state.items()}
        outer = self

        class _Acc:
            def get_lot_fields(self, key):
                st = outer.state[str(key)]
                return _LF(key, st["amount"], st["active"])

            def save_lot(self, lf):
                outer.state[str(lf.lot_id)] = {"amount": int(lf.amount),
                                               "active": bool(lf.active)}
        self.account = _Acc()


def test_guard_uses_each_lots_provider_wallet(tmp_path):
    c = _cfg(tmp_path, delivery_provider="spark")
    c.balance_guard_enabled = True
    c.balance_guard_mode = "enforce"
    c.lots = {
        "L60": LotConfig("L60", "60 UC", "60", {"60": 1}),                 # spark -> skipped
        "LF": LotConfig("LF", "120 UC", "120", {"60": 2}, provider="fazercards"),
        "LK": LotConfig("LK", "660 UC", "660", {"660": 1}, provider="kupikod"),
    }
    db = Database(c.database_path)
    card = _GuardCardinal({
        "L60": {"amount": 5, "active": True},
        "LF": {"amount": 4, "active": True},
        "LK": {"amount": 3, "active": True},
    })
    fazer = _Wallet(10.0, {"60": 0.80})      # 120 UC costs 1.60 -> affordable 6, desired 4
    kupikod = _Wallet(1.0, {"660": 8.00})    # can't cover even one 660 -> hide
    g = BalanceGuard(c, db, fazer, card,
                     notifier=lambda t: None, async_mode=False, kupikod_client=kupikod)
    r = g.check_once()
    assert r["skipped"] == ""
    assert r["balances"] == {"fazercards": 10.0, "kupikod": 1.0}
    by_id = {e["lot_id"]: e for e in r["lots"]}
    assert "L60" not in by_id                # spark lot is not touched by the guard
    assert by_id["LF"]["provider"] == "fazercards" and by_id["LF"]["cost"] == 1.6
    assert by_id["LK"]["provider"] == "kupikod" and by_id["LK"]["cost"] == 8.0
    assert card.state["LK"]["active"] is False   # hidden (kupikod wallet too low)
    assert card.state["LF"]["amount"] == 4       # fazercards covers desired -> unchanged
    txt = g.status_text()
    assert "KupiKod" in txt and "FazerCards" in txt
    db.close()
