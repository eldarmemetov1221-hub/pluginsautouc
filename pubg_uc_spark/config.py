"""Configuration for the PUBG UC / Spark plugin (task spec, section 14).

All tunable parameters live here. Values are read from environment variables
(optionally loaded from a ``.env`` file if python-dotenv is installed). Nothing
sensitive is hard-coded; see ``.env.example``.

Multi-lot ready: ``LOTS`` maps a FunPay ``lot_id`` -> product metadata, so new
denominations (120 UC, 180 UC, ...) are added by config only (section 14).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List

# Optional .env loading. Never required at import time.
def _load_env_file(path: str) -> None:
    """Minimal .env loader (KEY=VALUE lines). No external dependency.

    Does NOT override variables already present in the environment. Values may
    be optionally wrapped in single/double quotes. Lines starting with '#' and
    lines without '=' are ignored.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


# 1) Load the plugin-local .env (next to this package) so it works regardless of
#    FunPayCardinal's working directory - using our own parser, so python-dotenv
#    is NOT required. 2) If python-dotenv happens to be installed, also load a
#    .env from the CWD upward (without overriding what we already set).
_load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
try:  # pragma: no cover - optional
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:  # pragma: no cover
    pass


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _get_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_admin_ids() -> List[int]:
    raw = os.environ.get("ADMIN_IDS", "").strip()
    ids: List[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return ids


#: Base UC denominations the Spark bot can redeem from stock.
SPARK_BASE_DENOMINATIONS = ("60", "325", "660", "1800", "3850", "8100")


def _default_pack_costs() -> Dict[str, float]:
    """Cost (RUB) of each Spark base pack, for profit stats. From the
    ``PACK_COSTS`` env var (JSON), e.g. {"60": 45, "325": 210, "660": 400}."""
    raw = os.environ.get("PACK_COSTS", "").strip()
    if not raw:
        pf = os.environ.get("PACK_COSTS_FILE", "").strip()
        if pf and os.path.isfile(pf):
            try:
                with open(pf, encoding="utf-8") as fh:
                    raw = fh.read().strip()
            except OSError:
                raw = ""
    if not raw:
        return {}
    try:
        return {str(k): float(v) for k, v in json.loads(raw).items()}
    except (ValueError, AttributeError, TypeError):
        return {}


def _default_liog_variations() -> Dict[str, str]:
    """Optional {denom: variation_id} override for LioGames, from LIOG_VARIATIONS
    (JSON), e.g. {"60": "393960", "325": "393961"}. Empty -> resolve by label."""
    raw = os.environ.get("LIOG_VARIATIONS", "").strip()
    if not raw:
        return {}
    try:
        return {str(k): str(v) for k, v in json.loads(raw).items()}
    except (ValueError, AttributeError, TypeError):
        return {}


def _default_fazer_offers() -> Dict[str, str]:
    """Optional {denom: offer_id} override for FazerCards, from FAZER_OFFERS
    (JSON), e.g. {"60": "pubg-60", "325": "pubg-325"}. Empty -> resolve by the
    offer's name (the denom as a standalone number)."""
    raw = os.environ.get("FAZER_OFFERS", "").strip()
    if not raw:
        return {}
    try:
        return {str(k): str(v) for k, v in json.loads(raw).items()}
    except (ValueError, AttributeError, TypeError):
        return {}


def _default_kupikod_offers() -> Dict[str, str]:
    """Optional {denom: offer_id} override for KupiKod, from KUPIKOD_OFFERS
    (JSON), e.g. {"60": "off_01M86..."}. Empty -> resolve by the pack's UC
    number from GET /v1/catalog."""
    raw = os.environ.get("KUPIKOD_OFFERS", "").strip()
    if not raw:
        return {}
    try:
        return {str(k): str(v) for k, v in json.loads(raw).items()}
    except (ValueError, AttributeError, TypeError):
        return {}


@dataclass
class LotConfig:
    """Metadata for a single tracked FunPay lot.

    A FunPay lot advertises some UC amount (``uc``) which may be delivered as a
    COMBINATION of Spark base packs (``picks``). Examples:
        "60"  -> {"60": 1}
        "120" -> {"60": 2}
        "300" -> {"325": 1}          (buyer pays 300, gets 325)
        "445" -> {"325": 1, "60": 2}
        "1045"-> {"660": 1, "325": 1, "60": 1}
    For an order of N units, each pick count is multiplied by N.
    """

    lot_id: str
    product: str          # buyer-facing label, e.g. "300 UC"
    uc: str = "60"        # advertised amount (used for description matching)
    # Spark stock combination. If empty, defaults to {uc: 1}.
    picks: dict = field(default_factory=dict)
    # Keywords matched (AND, case-insensitive) against the FunPay order
    # description to recognise this lot. FunPay orders do NOT expose the offer
    # id, so matching is by description. Empty -> match by ``uc`` (as a whole
    # number) + "uc".
    keywords: list = field(default_factory=list)
    # Optional balance-guard stock ceiling (desired наличие). 0/absent -> the
    # guard captures the current FunPay наличие as the ceiling instead.
    stock: int = 0
    # Optional per-lot delivery provider ("spark" | "fazercards" | "kupikod").
    # Empty -> the global delivery_provider applies. The bot's per-lot switch
    # (finance.json "lot_providers") overrides this static value.
    provider: str = ""

    def base_picks(self) -> dict:
        """The Spark picks for ONE unit of this lot."""
        if self.picks:
            return {str(k): int(v) for k, v in self.picks.items()}
        return {str(self.uc): 1}

    def picks_for(self, quantity: int) -> dict:
        """Spark picks for ``quantity`` units (counts multiplied)."""
        q = max(1, int(quantity or 1))
        return {k: v * q for k, v in self.base_picks().items()}


def _default_lots() -> Dict[str, LotConfig]:
    """Default single-lot config for the task's PUBG 60 UC offer.

    Overridable via the ``LOTS`` env var (JSON). Each lot gives the advertised
    ``uc`` (for matching) and the Spark ``picks`` combination, e.g.::

        LOTS={
          "37330959": {"product": "60 UC",  "uc": "60",  "picks": {"60": 1}},
          "id120":    {"product": "120 UC", "uc": "120", "picks": {"60": 2}},
          "id300":    {"product": "300 UC", "uc": "300", "picks": {"325": 1}},
          "id445":    {"product": "445 UC", "uc": "445", "picks": {"325": 1, "60": 2}}
        }
    """
    raw = os.environ.get("LOTS", "").strip()
    # Alternatively point to a JSON file (e.g. lots.json) via LOTS_FILE.
    if not raw:
        lots_file = os.environ.get("LOTS_FILE", "").strip()
        if lots_file and os.path.isfile(lots_file):
            try:
                with open(lots_file, encoding="utf-8") as fh:
                    raw = fh.read().strip()
            except OSError:
                raw = ""
    if raw:
        try:
            data = json.loads(raw)
            return {
                str(lid): LotConfig(
                    lot_id=str(lid),
                    product=str(meta.get("product", "")),
                    uc=str(meta.get("uc", meta.get("denomination", "60"))),
                    picks={str(k): int(v) for k, v in (meta.get("picks", {}) or {}).items()},
                    keywords=list(meta.get("keywords", []) or []),
                    stock=int(meta.get("stock", 0) or 0),
                    provider=str(meta.get("provider", "") or ""),
                )
                for lid, meta in data.items()
            }
        except (ValueError, AttributeError, TypeError):
            # Fall through to the single-lot default on malformed JSON.
            pass

    lot_id = _get("FUNPAY_LOT_ID", "37330959")
    uc = _get("UC", _get("DENOMINATION", "60"))
    picks: Dict[str, int] = {}
    picks_raw = os.environ.get("PICKS", "").strip()
    if picks_raw:
        try:
            picks = {str(k): int(v) for k, v in json.loads(picks_raw).items()}
        except (ValueError, AttributeError, TypeError):
            picks = {}
    return {
        lot_id: LotConfig(
            lot_id=lot_id,
            product=_get("PRODUCT_NAME", "60 UC"),
            uc=uc,
            picks=picks,
        )
    }


@dataclass
class Messages:
    """Buyer-facing message templates (task spec, section 24.11).

    Flow: after payment the bot stays silent; the buyer sends their PUBG UID and
    the bot redeems UC from Spark stock and reports the result.

    Placeholders available in every template: ``{order_id}``, ``{product}``,
    ``{uid}``. Override any text via the matching ``MSG_*`` env var. These are
    working drafts - confirm/adjust the wording.
    """

    # Sent ONLY on an explicit admin resend (/uc_resend). The bot never messages
    # the buyer automatically after payment.
    ask_uid: str = field(
        default_factory=lambda: _get(
            "MSG_ASK_UID",
            "По заказу #{order_id} ({product}) пришлите, пожалуйста, ваш PUBG ID "
            "(только цифры, 9–11 знаков).",
        )
    )
    valid: str = field(
        default_factory=lambda: _get(
            "MSG_VALID",
            "✅ Успешное пополнение {product}\n\n"
            "🆔 ID игрока: {uid}\n"
            "👤 Имя игрока: {player_name}\n\n"
            "🙏 Пожалуйста, обязательно подтвердите выполнение заказа на странице:\n"
            "https://funpay.com/orders/{order}/\n"
            "Также буду благодарен за положительный отзыв ❤️",
        )
    )
    invalid: str = field(
        default_factory=lambda: _get(
            "MSG_INVALID",
            "Не удалось начислить {product} на ID {uid} (заказ #{order_id}). "
            "Проверьте ID или свяжитесь с продавцом.",
        )
    )
    # 1st UID error (account not found): ask the buyer to re-check and resend.
    account_not_found: str = field(
        default_factory=lambda: _get(
            "MSG_ACCOUNT_NOT_FOUND",
            "Ошибка UID! Проверьте правильность UID и попробуйте ещё раз.",
        )
    )
    # 2nd UID error on the same order: stop and hand over to the seller.
    account_not_found_final: str = field(
        default_factory=lambda: _get(
            "MSG_ACCOUNT_NOT_FOUND_FINAL",
            "Повторная ошибка в UID. Ожидайте ответ продавца!",
        )
    )
    bad_format: str = field(
        default_factory=lambda: _get(
            "MSG_BAD_FORMAT",
            "Это не похоже на игровой ID. Пришлите, пожалуйста, ваш PUBG ID — "
            "только цифры, 9–11 знаков (заказ #{order_id}).",
        )
    )
    error: str = field(
        default_factory=lambda: _get(
            "MSG_ERROR",
            "При начислении по заказу #{order_id} возникла ошибка. Продавец "
            "уведомлён, ожидайте, пожалуйста.",
        )
    )
    # Multi-pack order where only part was delivered.
    partial: str = field(
        default_factory=lambda: _get(
            "MSG_PARTIAL",
            "Заказ #{order_id} ({product}): начислено частично ({delivered} из "
            "{total} пакетов). По остатку продавец свяжется с вами.",
        )
    )
    temporary_error: str = field(
        default_factory=lambda: _get(
            "MSG_TEMPORARY_ERROR",
            "Начисление по заказу #{order_id} временно задерживается, повторяем "
            "автоматически. Пожалуйста, подождите.",
        )
    )
    duplicate: str = field(
        default_factory=lambda: _get(
            "MSG_DUPLICATE",
            "Этот ID по заказу #{order_id} уже принят в обработку, ожидайте "
            "результат.",
        )
    )


PROVIDER_LABELS = {"spark": "Spark", "fazercards": "FazerCards", "kupikod": "KupiKod"}
PROVIDER_ORDER = ("spark", "fazercards", "kupikod")


def normalize_provider(value) -> str:
    """Map an env/menu/finance.json provider value to a canonical id."""
    p = str(value or "spark").strip().lower()
    if p in ("fazer", "fazercards", "fzr"):
        return "fazercards"
    if p in ("kupikod", "kupi", "kk"):
        return "kupikod"
    return "spark"


@dataclass
class Config:
    """Top-level plugin configuration."""

    # FunPay / lots
    lots: Dict[str, LotConfig] = field(default_factory=_default_lots)

    # Spark HTTP API (api.pubgredeemerbot.com). SPARK_API_URL is the BASE url;
    # endpoints are derived from it (/v1/jobs/stock-redeem, /v1/jobs/{id}).
    spark_api_url: str = field(default_factory=lambda: _get("SPARK_API_URL", "").rstrip("/"))
    spark_api_key: str = field(default_factory=lambda: _get("SPARK_API_KEY", ""))
    spark_timeout: float = field(default_factory=lambda: _get_float("SPARK_TIMEOUT", 30.0))
    # Spark is a job API: POST creates a job, GET polls it. spark_job_wait is
    # the per-poll long-poll hold (<=60); spark_max_wait bounds total polling.
    spark_job_wait: float = field(default_factory=lambda: _get_float("SPARK_JOB_WAIT", 25.0))
    spark_max_wait: float = field(default_factory=lambda: _get_float("SPARK_MAX_WAIT", 120.0))
    # When True (or when no URL is configured) the SparkChecker runs in mock
    # mode - no network calls. Flip to False once a real code sample confirms
    # the finished-job result shape in spark/parser.py.
    spark_mock: bool = field(
        default_factory=lambda: _get_bool("SPARK_MOCK", not bool(_get("SPARK_API_URL")))
    )

    # Number of parallel redeem workers (higher = more throughput under bursts,
    # but watch Spark rate limits / quota). Default 1 = fully serial.
    spark_workers: int = field(default_factory=lambda: max(1, _get_int("SPARK_WORKERS", 1)))

    # ------------------------------------------------------------------ #
    # Delivery provider selection + FazerCards (https://api.fzr.cards).
    # FazerCards is an alternative DIRECT top-up provider (credits UC to the
    # player's UID, like Spark). Chosen globally via delivery_provider; a lot's
    # picks are fulfilled as one FazerCards top-up order per base pack, so combo
    # lots place several orders. Toggle live from the menu / /uc_provider;
    # persisted in finance.json.
    # ------------------------------------------------------------------ #
    delivery_provider: str = field(
        default_factory=lambda: (_get("DELIVERY_PROVIDER", "spark").strip().lower() or "spark"))
    # Per-lot provider overrides {lot_id: provider}, edited live in the bot's
    # "Провайдеры лотов" screen and persisted in finance.json. Empty -> each
    # lot falls back to its static LotConfig.provider, then the global default.
    lot_providers: Dict[str, str] = field(default_factory=dict)
    fazer_api_url: str = field(
        default_factory=lambda: _get("FAZER_API_URL", "https://api.fzr.cards").rstrip("/"))
    fazer_api_key: str = field(default_factory=lambda: _get("FAZER_API_KEY", ""))
    fazer_timeout: float = field(default_factory=lambda: _get_float("FAZER_TIMEOUT", 30.0))
    # Catalogue resolution: the game category name to match in /topups, plus
    # optional hard overrides so we never depend on name matching.
    fazer_category_name: str = field(default_factory=lambda: _get("FAZER_CATEGORY_NAME", "PUBG"))
    fazer_category_id: str = field(default_factory=lambda: _get("FAZER_CATEGORY_ID", ""))
    # Optional {denom: offer_id} map; empty -> resolve by offer name.
    fazer_offers: Dict[str, str] = field(default_factory=lambda: _default_fazer_offers())
    # Per sub-order status polling. Top-ups can take several minutes, so the
    # default window is generous (~12 min = 180 x 4s) to avoid a "did not finish
    # in time" on a delivery that actually completes. A timeout is still safe to
    # /uc_recheck: the idempotency-key reuses the same order (no double charge).
    fazer_poll_attempts: int = field(default_factory=lambda: max(1, _get_int("FAZER_POLL_ATTEMPTS", 180)))
    fazer_poll_interval: float = field(default_factory=lambda: _get_float("FAZER_POLL_INTERVAL", 4.0))
    # Validate the player UID (POST /topups/validate-id) before ordering.
    fazer_validate_id: bool = field(default_factory=lambda: _get_bool("FAZER_VALIDATE_ID", True))
    # Mock mode (no network; deterministic) for tests/dev. Defaults on when no
    # key is configured, so the plugin never half-calls a real API.
    fazer_mock: bool = field(
        default_factory=lambda: _get_bool("FAZER_MOCK", not bool(_get("FAZER_API_KEY"))))

    # ------------------------------------------------------------------ #
    # KupiKod Partner API (https://kupikod.business) - one more DIRECT
    # top-up provider. Auth: Authorization: Bearer <key> (kkb_live_... or the
    # sandbox kkb_test_...). One pack per order: POST /v1/quotes locks the
    # price, POST /v1/orders (Idempotency-Key) places it, GET /v1/orders/{id}
    # is polled until state is fulfilled or failed. A lot's picks are
    # fulfilled as one order per base pack, like FazerCards.
    # ------------------------------------------------------------------ #
    kupikod_api_url: str = field(
        default_factory=lambda: _get("KUPIKOD_API_URL", "https://kupikod.business").rstrip("/"))
    kupikod_api_key: str = field(default_factory=lambda: _get("KUPIKOD_API_KEY", ""))
    kupikod_timeout: float = field(default_factory=lambda: _get_float("KUPIKOD_TIMEOUT", 30.0))
    # Optional {denom: offer_id} map; empty -> resolve by the pack's UC number.
    kupikod_offers: Dict[str, str] = field(default_factory=lambda: _default_kupikod_offers())
    # Per sub-order status polling (orders usually finish within minutes).
    kupikod_poll_attempts: int = field(
        default_factory=lambda: max(1, _get_int("KUPIKOD_POLL_ATTEMPTS", 180)))
    kupikod_poll_interval: float = field(
        default_factory=lambda: _get_float("KUPIKOD_POLL_INTERVAL", 4.0))
    # Mock mode (no network; deterministic) for tests/dev. Defaults on when no
    # key is configured, so the plugin never half-calls a real API.
    kupikod_mock: bool = field(
        default_factory=lambda: _get_bool("KUPIKOD_MOCK", not bool(_get("KUPIKOD_API_KEY"))))

    # ------------------------------------------------------------------ #
    # Balance guard: when the FazerCards wallet can't cover a lot's cost, hide
    # that lot on FunPay (deactivate), and restore it when the balance recovers.
    # mode "monitor" only notifies (no FunPay edits); "enforce" actually
    # hides/shows. Toggle live from the menu / /uc_guard; persisted in
    # finance.json. Only applies while the active provider is FazerCards.
    # ------------------------------------------------------------------ #
    balance_guard_enabled: bool = field(default_factory=lambda: _get_bool("BALANCE_GUARD", False))
    balance_guard_mode: str = field(
        default_factory=lambda: (_get("BALANCE_GUARD_MODE", "monitor").strip().lower() or "monitor"))
    # Safety margin before RE-showing a lot (hysteresis, anti-flap): a hidden lot
    # is restored only when balance >= cost * (1 + pct/100) + usd.
    balance_guard_margin_pct: float = field(
        default_factory=lambda: _get_float("BALANCE_GUARD_MARGIN_PCT", 10.0))
    balance_guard_margin_usd: float = field(
        default_factory=lambda: _get_float("BALANCE_GUARD_MARGIN_USD", 0.0))
    balance_guard_interval: float = field(
        default_factory=lambda: max(30.0, _get_float("BALANCE_GUARD_INTERVAL", 180.0)))

    # Master switch for AUTOMATIC redemption. When False the plugin still tracks
    # orders and records the buyer's UID, but never calls Spark - instead it
    # pings the admin to deliver manually (use during a Spark outage). Toggle
    # live from the Telegram menu or /uc_pause /uc_resume; the choice is
    # persisted in finance.json and survives restarts.
    auto_delivery: bool = field(default_factory=lambda: _get_bool("AUTO_DELIVERY", True))

    # Retry (section 12)
    max_retries: int = field(default_factory=lambda: _get_int("MAX_RETRIES", 3))
    retry_delay: float = field(default_factory=lambda: _get_float("RETRY_DELAY", 5.0))
    retry_backoff: float = field(default_factory=lambda: _get_float("RETRY_BACKOFF", 2.0))

    # Finance stats (/uc_finance): FunPay commission % taken off the sale price,
    # and the RUB cost of each Spark base pack (себестоимость) for profit calc.
    commission_percent: float = field(
        default_factory=lambda: _get_float("COMMISSION_PERCENT", 3.0)
    )
    pack_costs: Dict[str, float] = field(default_factory=_default_pack_costs)
    # Local timezone offset (hours from UTC) for finance "day"/"today"
    # boundaries. created_at is stored in UTC; MSK = 3. Env: STATS_TZ_OFFSET.
    stats_tz_offset: int = field(default_factory=lambda: _get_int("STATS_TZ_OFFSET", 3))
    # Statistics epoch: when set (UTC ISO), finance & counts ignore orders
    # created before it - a safe "reset stats" that never deletes order rows
    # (those are the double-redeem guard). Set live via /uc_finance_reset;
    # persisted in finance.json. Env seed: FINANCE_RESET_AT.
    finance_reset_at: str = field(default_factory=lambda: _get("FINANCE_RESET_AT", ""))
    # Runtime-editable finance settings (via the Telegram /uc_prices menu) are
    # persisted here as JSON so edits survive restarts. Default: next to .env.
    finance_config_file: str = field(
        default_factory=lambda: _get(
            "FINANCE_CONFIG_FILE",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "finance.json"),
        )
    )
    # A Spark pack at/below this count is flagged as low (⚠️) in the stock menu.
    stock_low_threshold: int = field(
        default_factory=lambda: max(0, _get_int("STOCK_LOW_THRESHOLD", 10))
    )
    # Stock menu demand window: packs consumed by delivered orders over the last
    # N days are compared to current stock to show what to restock. 0 = all time.
    stock_demand_days: int = field(
        default_factory=lambda: max(0, _get_int("STOCK_DEMAND_DAYS", 30))
    )

    # ------------------------------------------------------------------ #
    # LioGames bulk voucher purchasing (standalone "drip" buyer).
    #
    # Completely separate from Spark/FunPay delivery: the admin runs /uc_buy
    # <denom> <qty>, the plugin buys that many PUBG UC VOUCHER codes from
    # LioGames one order at a time (their order-create has no quantity field and
    # a ~60s gap is required between purchases), then sends all the codes back as
    # one file. The seller tops up the LioGames wallet themselves; the plugin
    # only spends it. Signing: HMAC-SHA256 over the exact raw JSON body, header
    # ``x-liog-sign`` (+ optional ``X-LIOG-KEY-ID`` for a scoped key).
    # ------------------------------------------------------------------ #
    liog_base_url: str = field(
        default_factory=lambda: _get(
            "LIOG_BASE_URL", "https://distribution.liogames.com/api/v1"
        ).rstrip("/")
    )
    liog_member_code: str = field(default_factory=lambda: _get("LIOG_MEMBER_CODE", ""))
    liog_secret: str = field(default_factory=lambda: _get("LIOG_SECRET", ""))
    # Optional scoped-key id (lk_...); when set it is sent as X-LIOG-KEY-ID and
    # LIOG_SECRET must be that key's secret.
    liog_key_id: str = field(default_factory=lambda: _get("LIOG_KEY_ID", ""))
    liog_timeout: float = field(default_factory=lambda: _get_float("LIOG_TIMEOUT", 30.0))
    # Catalogue resolution: product name to match in /products, plus optional
    # hard overrides so we never depend on name matching if LioGames renames it.
    liog_product_name: str = field(
        default_factory=lambda: _get("LIOG_PRODUCT_NAME", "PUBG Mobile Code (Global)")
    )
    liog_product_id: int = field(default_factory=lambda: _get_int("LIOG_PRODUCT_ID", 0))
    # Optional map {denom: variation_id}, e.g. {"60": 393960}. Overrides the
    # by-label variation lookup. Env: LIOG_VARIATIONS (JSON).
    liog_variations: Dict[str, str] = field(default_factory=lambda: _default_liog_variations())
    # Seconds to wait between successive order-create calls (LioGames rate limit).
    liog_buy_interval: float = field(default_factory=lambda: _get_float("LIOG_BUY_INTERVAL", 60.0))
    # Hard safety cap on a single /uc_buy batch (fat-finger / runaway guard).
    liog_max_batch: int = field(default_factory=lambda: max(1, _get_int("LIOG_MAX_BATCH", 200)))
    # order-status polling after a create (per item): how long/often to poll for
    # the voucher code before leaving the item to be reconciled on the next pass.
    liog_poll_attempts: int = field(default_factory=lambda: max(1, _get_int("LIOG_POLL_ATTEMPTS", 20)))
    liog_poll_interval: float = field(default_factory=lambda: _get_float("LIOG_POLL_INTERVAL", 6.0))
    # How many parallel collection passes to make before giving up on a still-
    # processing order (money already spent; it stays recoverable via
    # /uc_buy_status). ~passes x poll_interval seconds of waiting after the last
    # create; default 60 x 6s = 6 min, comfortably over the ~2 min delivery time.
    liog_collect_max_passes: int = field(
        default_factory=lambda: max(1, _get_int("LIOG_COLLECT_MAX_PASSES", 60)))
    # Use the sandbox endpoints (no live wallet spend) to validate wiring.
    liog_sandbox: bool = field(default_factory=lambda: _get_bool("LIOG_SANDBOX", False))
    # Mock mode (no network; deterministic fake codes) for tests/dev. Defaults on
    # when no secret is configured, so the plugin never half-calls a real API.
    liog_mock: bool = field(
        default_factory=lambda: _get_bool("LIOG_MOCK", not bool(_get("LIOG_SECRET")))
    )

    # UID format (section 9). Single source of truth for the pattern.
    # A PUBG player UID is digits only, 9-11 long. Kept configurable so the
    # rule can change without touching business logic. (Env: UID_PATTERN, with
    # legacy CODE_PATTERN accepted as a fallback.)
    code_pattern: str = field(
        default_factory=lambda: _get("UID_PATTERN", _get("CODE_PATTERN", r"[0-9]{9,11}"))
    )

    # Database (section 6). Separate file, does NOT touch FPC's own storage.
    database_path: str = field(
        default_factory=lambda: _get("DATABASE_PATH", "storage/pubg_uc_spark.db")
    )

    # Admin whitelist (section 18) - Telegram user IDs.
    admin_ids: List[int] = field(default_factory=_get_admin_ids)

    # Logging
    log_level: str = field(default_factory=lambda: _get("LOG_LEVEL", "INFO"))
    log_file: str = field(default_factory=lambda: _get("LOG_FILE", ""))

    messages: Messages = field(default_factory=Messages)

    # Spark endpoint helpers (derived from the base url).
    def spark_stock_redeem_url(self) -> str:
        return f"{self.spark_api_url}/v1/jobs/stock-redeem"

    def spark_job_url(self, job_id: str) -> str:
        return f"{self.spark_api_url}/v1/jobs/{job_id}"

    # LioGames endpoint helpers (sandbox-aware for the write endpoints).
    def liog_order_create_url(self) -> str:
        seg = "/sandbox/order-create" if self.liog_sandbox else "/order-create"
        return f"{self.liog_base_url}{seg}"

    def liog_order_status_url(self) -> str:
        seg = "/sandbox/order-status" if self.liog_sandbox else "/order-status"
        return f"{self.liog_base_url}{seg}"

    def liog_balance_url(self) -> str:
        return f"{self.liog_base_url}/balance"

    def liog_products_url(self) -> str:
        return f"{self.liog_base_url}/products"

    def liog_variations_url(self, product_id) -> str:
        return f"{self.liog_base_url}/products/{product_id}/variations"

    # FazerCards endpoint helpers.
    def fazer_topups_url(self) -> str:
        return f"{self.fazer_api_url}/api/v2/topups"

    def fazer_offers_url(self) -> str:
        return f"{self.fazer_api_url}/api/v2/topups/offers"

    def fazer_validate_url(self) -> str:
        return f"{self.fazer_api_url}/api/v2/topups/validate-id"

    def fazer_order_url(self) -> str:
        return f"{self.fazer_api_url}/api/v2/topups/order"

    def fazer_order_status_url(self, order_id) -> str:
        return f"{self.fazer_api_url}/api/v2/orders/{order_id}"

    def fazer_balance_url(self) -> str:
        return f"{self.fazer_api_url}/api/v2/balance"

    def kupikod_catalog_url(self) -> str:
        return f"{self.kupikod_api_url}/v1/catalog"

    def kupikod_quotes_url(self) -> str:
        return f"{self.kupikod_api_url}/v1/quotes"

    def kupikod_orders_url(self) -> str:
        return f"{self.kupikod_api_url}/v1/orders"

    def kupikod_order_url(self, order_id) -> str:
        return f"{self.kupikod_api_url}/v1/orders/{order_id}"

    def kupikod_balance_url(self) -> str:
        return f"{self.kupikod_api_url}/v1/balance"

    def kupikod_ping_url(self) -> str:
        return f"{self.kupikod_api_url}/v1/ping"

    def provider(self) -> str:
        """Normalised active delivery provider: 'spark' | 'fazercards' | 'kupikod'."""
        return normalize_provider(getattr(self, "delivery_provider", "spark"))

    def provider_label(self) -> str:
        """Human-readable name of the active provider."""
        return PROVIDER_LABELS.get(self.provider(), self.provider())

    def provider_for_lot(self, lot_id) -> str:
        """Effective delivery provider for a lot: live per-lot override
        (finance.json) -> static LotConfig.provider (LOTS) -> global default."""
        lid = str(lot_id)
        ov = (getattr(self, "lot_providers", None) or {}).get(lid)
        if ov:
            return normalize_provider(ov)
        lot = self.lot(lid)
        if lot is not None and getattr(lot, "provider", ""):
            return normalize_provider(lot.provider)
        return self.provider()

    def provider_label_for(self, lot_id) -> str:
        """Human-readable provider name for a lot."""
        p = self.provider_for_lot(lot_id)
        return PROVIDER_LABELS.get(p, p)

    def guard_on(self) -> bool:
        return bool(getattr(self, "balance_guard_enabled", False))

    def guard_enforce(self) -> bool:
        """True only when the guard may actually hide/show lots on FunPay."""
        return (self.guard_on()
                and str(getattr(self, "balance_guard_mode", "monitor")).lower() == "enforce")

    def guard_show_threshold(self, cost_usd: float) -> float:
        """Balance needed to RE-show a hidden lot (cost + margin)."""
        pct = float(getattr(self, "balance_guard_margin_pct", 0.0) or 0.0)
        usd = float(getattr(self, "balance_guard_margin_usd", 0.0) or 0.0)
        return cost_usd * (1.0 + pct / 100.0) + usd

    def lot(self, lot_id) -> LotConfig | None:
        return self.lots.get(str(lot_id))

    def order_cost(self, lot_id, quantity: int = 1) -> float:
        """Total себестоимость of an order = sum of consumed Spark packs × their
        cost. Returns 0 if the lot is unknown or pack costs aren't configured."""
        lot = self.lot(lot_id)
        if lot is None:
            return 0.0
        total = 0.0
        for denom, count in lot.picks_for(quantity).items():
            total += self.pack_costs.get(str(denom), 0.0) * count
        return total

    def is_tracked_lot(self, lot_id) -> bool:
        return str(lot_id) in self.lots

    def is_admin(self, user_id) -> bool:
        try:
            return int(user_id) in self.admin_ids
        except (TypeError, ValueError):
            return False


# Singleton-style accessor so every module reads the same instance.
_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config()
    return _config


def reset_config() -> None:
    """Testing helper: force re-read of env on next :func:`get_config`."""
    global _config
    _config = None
