"""KupikodClient: HTTP adapter for the kupikod.business Partner API.

Flow (one pack per order):
    GET  /v1/catalog        -> packs (id, uc, available, price in USDT)
    POST /v1/quotes         {offer_id}            -> {id, expires_at, estimated_debit}
    POST /v1/orders         {quote_id, customer_fields:{player_id}}
                            + header "idempotency-key" -> order {id, state, ...}
    GET  /v1/orders/{id}    -> poll until state == fulfilled | failed
    GET  /v1/balance        -> {available: Money, ...}

Auth: ``Authorization: Bearer <key>`` (kkb_live_... or sandbox kkb_test_...).
Errors are RFC 9457 ``application/problem+json`` with a stable ``code``.

Mapping to the plugin's error taxonomy:
  * network / timeout / 429 / 5xx / retryable problem -> SparkTemporaryError
  * 401/403, 402 insufficient_funds, 422, other 4xx  -> KupikodProblem
    (a SparkCriticalError subclass carrying ``code`` / ``order_id``)
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..errors import SparkCriticalError, SparkTemporaryError
from ..utils.logger import get_logger, mask_code

log = get_logger("kupikod")

try:  # requests is a FunPayCardinal dependency; optional for tests/mock
    import requests
except Exception:  # pragma: no cover
    requests = None  # type: ignore

# Order states.
_PENDING = {"accepted", "funds_held", "priced", "submitting", "submitted",
            "awaiting_fulfillment"}
_OK = {"fulfilled"}
_FAIL = {"failed"}

# Error codes that are retry-friendly regardless of the HTTP status.
_RETRYABLE_CODES = {
    "rate_limited", "idempotency_in_progress", "spend_cap_exceeded",
    "internal", "service_unavailable",
}

# Mock prices (USDT) for guard/finance estimates when no key is configured.
_MOCK_PRICES = {
    "60": 0.80, "325": 4.00, "660": 8.00, "1800": 22.00,
    "3850": 44.00, "8100": 88.00, "16200": 175.00,
}


class KupikodProblem(SparkCriticalError):
    """A non-retryable structured API error (RFC 9457)."""

    def __init__(self, message: str, *, code: str = "", http_status: Optional[int] = None,
                 detail: str = "", order_id: str = "", retryable: bool = False,
                 retry_after: Optional[float] = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.detail = detail
        self.order_id = order_id
        self.retryable = retryable
        self.retry_after = retry_after


class KupikodClient:
    def __init__(self, config):
        self.cfg = config
        self._catalog: Optional[List[dict]] = None
        self._offer_by_denom: Dict[str, str] = dict(getattr(config, "kupikod_offers", {}) or {})
        self._price_by_denom: Dict[str, float] = {}
        # Per-idempotency-key state so a retry reuses the same quote/order
        # instead of creating a second paid order.
        self._quotes: Dict[str, dict] = {}      # idem -> {"id", "expires_at", "created_mono"}
        self._orders: Dict[str, dict] = {}      # idem -> order dict (cached)
        self._mock_seq = 0

    # ------------------------------------------------------------------ #
    # Transport
    # ------------------------------------------------------------------ #
    def _headers(self, extra: Optional[dict] = None) -> Dict[str, str]:
        h = {"Accept": "application/json",
             "Authorization": f"Bearer {self.cfg.kupikod_api_key}"}
        if extra:
            h.update(extra)
        return h

    def _req(self, method: str, url: str, *, params=None, json_body=None,
             headers: Optional[dict] = None) -> Dict[str, Any]:
        if requests is None:  # pragma: no cover
            raise SparkCriticalError("requests is not installed")
        if not self.cfg.kupikod_api_key:
            raise SparkCriticalError("KUPIKOD_API_KEY is not configured")
        try:
            resp = requests.request(
                method, url, params=params, json=json_body,
                headers=self._headers(headers), timeout=self.cfg.kupikod_timeout)
        except Exception as exc:
            raise SparkTemporaryError(f"KupiKod {method} failed: {exc}") from exc

        code = resp.status_code
        body = None
        try:
            body = resp.json()
        except ValueError:
            body = None
        snippet = ""
        try:
            snippet = (resp.text or "").strip().replace("\n", " ")[:200]
        except Exception:
            pass

        if 200 <= code < 300:
            if isinstance(body, dict):
                return body
            return {"data": body}

        problem = body if isinstance(body, dict) else {}
        err_code = str(problem.get("code") or "")
        detail = str(problem.get("detail") or problem.get("title") or snippet or "")
        retryable = bool(problem.get("retryable")) or err_code in _RETRYABLE_CODES
        retry_after = problem.get("retry_after_seconds")
        try:
            retry_after = float(retry_after) if retry_after is not None else None
        except (TypeError, ValueError):
            retry_after = None
        order_id = str(problem.get("order_id") or "")
        msg = f"KupiKod {method} HTTP {code}" + (f" {err_code}" if err_code else "") + \
              (f": {detail}" if detail else "")

        if code in (429,) or code >= 500 or (retryable and code not in (401, 403)):
            raise SparkTemporaryError(msg)
        if code in (401, 403):
            raise SparkCriticalError(f"KupiKod auth error HTTP {code}: {snippet}")
        raise KupikodProblem(
            msg, code=err_code, http_status=code, detail=detail,
            order_id=order_id, retryable=False, retry_after=retry_after)

    # ------------------------------------------------------------------ #
    # Catalog / prices
    # ------------------------------------------------------------------ #
    def _load_catalog(self) -> List[dict]:
        if self._catalog is not None:
            return self._catalog
        if self.cfg.kupikod_mock:
            self._catalog = [
                {"id": f"mock-off-{d}", "uc": int(d), "available": True,
                 "removed_reason": None, "title": f"PUBG Mobile {d} UC",
                 "price": {"amount": f"{p:.2f}", "amount_minor": str(int(p * 1_000_000)),
                           "currency": "USDT"}}
                for d, p in _MOCK_PRICES.items()
            ]
            return self._catalog
        packs: Dict[str, dict] = {}
        updated_since = None
        for _ in range(10):  # hard page cap
            params = {"limit": 500}
            if updated_since:
                params["updated_since"] = updated_since
            body = self._req("GET", self.cfg.kupikod_catalog_url(), params=params)
            for it in (body.get("data") or []):
                if isinstance(it, dict) and it.get("id"):
                    packs[str(it["id"])] = it
            nxt = body.get("next_revision")
            if not nxt or nxt == updated_since:
                break
            updated_since = str(nxt)
        self._catalog = list(packs.values())
        return self._catalog

    def _pack_for_denom(self, denom: str) -> Optional[dict]:
        denom = str(denom)
        packs = self._load_catalog()
        want = self._offer_by_denom.get(denom)
        if want:
            for p in packs:
                if str(p.get("id")) == want:
                    return p
            return None
        for p in packs:
            try:
                if int(p.get("uc") or 0) == int(denom):
                    return p
            except (TypeError, ValueError):
                continue
        return None

    def resolve_offer_id(self, denom: str) -> str:
        """Pack ID for a UC denomination (from the catalog, or env override)."""
        denom = str(denom)
        if denom in self._offer_by_denom:
            return self._offer_by_denom[denom]
        pack = self._pack_for_denom(denom)
        if not pack:
            names = ", ".join(str(p.get("uc")) for p in self._load_catalog()[:20])
            raise SparkCriticalError(
                f"KupiKod: пак {denom} UC не найден в каталоге (есть UC: {names}). "
                f"Задай KUPIKOD_OFFERS.")
        oid = str(pack["id"])
        self._offer_by_denom[denom] = oid
        log.info("[KupiKod] %s UC -> offer_id=%s", denom, oid)
        return oid

    def pack_available(self, denom: str) -> bool:
        """True if the pack exists and is available for ordering right now."""
        if self.cfg.kupikod_mock:
            return True
        pack = self._pack_for_denom(denom)
        return bool(pack and pack.get("available"))

    def offer_price(self, denom: str) -> Optional[float]:
        """Current catalog price in USDT for one pack of ``denom`` UC, or None."""
        denom = str(denom)
        if denom in self._price_by_denom:
            return self._price_by_denom[denom]
        if self.cfg.kupikod_mock:
            p = _MOCK_PRICES.get(denom)
            if p is not None:
                self._price_by_denom[denom] = p
            return p
        pack = self._pack_for_denom(denom)
        if not pack:
            return None
        price = pack.get("price")
        if isinstance(price, dict):
            try:
                p = float(price.get("amount"))
                self._price_by_denom[denom] = p
                return p
            except (TypeError, ValueError):
                return None
        return None

    def lot_cost_usd(self, base_picks: Dict[str, int]) -> Optional[float]:
        """USD (USDT) cost of ONE lot unit = sum of its base packs' prices."""
        total = 0.0
        for denom, count in (base_picks or {}).items():
            p = self.offer_price(str(denom))
            if p is None:
                return None
            total += p * int(count)
        return round(total, 4)

    # ------------------------------------------------------------------ #
    # Quotes & orders
    # ------------------------------------------------------------------ #
    @staticmethod
    def _iso_ts(value) -> Optional[float]:
        """Parse an ISO-8601 timestamp into a UNIX epoch (None if unparsable)."""
        if not value:
            return None
        try:
            s = str(value).strip().replace("Z", "+00:00")
            return datetime.fromisoformat(s).timestamp()
        except (ValueError, TypeError):
            return None

    def _quote_alive(self, quote: dict) -> bool:
        """A quote is good for one order and lives ~100 seconds."""
        exp = quote.get("expires_epoch")
        if exp is not None:
            return time.time() < exp - 3.0
        created = quote.get("created_epoch")
        if created is not None:
            return time.time() < created + 80.0
        return False

    @staticmethod
    def _money_usd(money) -> Optional[float]:
        """Money {amount, amount_minor, currency} -> float USDT (or None)."""
        if isinstance(money, dict):
            try:
                if money.get("amount") is not None:
                    return float(money["amount"])
            except (TypeError, ValueError):
                pass
            try:
                if money.get("amount_minor") is not None:
                    return float(money["amount_minor"]) / 1_000_000.0
            except (TypeError, ValueError):
                pass
            return None
        try:
            return float(money)
        except (TypeError, ValueError):
            return None

    def _mock_price_for_offer(self, offer_id) -> float:
        for p in self._load_catalog():
            if str(p.get("id")) == str(offer_id):
                return float((p.get("price") or {}).get("amount") or 0.0)
        return 0.0

    def create_quote(self, offer_id: str) -> dict:
        """POST /v1/quotes: lock the price of one pack. Returns the quote body
        plus ``amount_usd`` (the locked price in USDT as a float)."""
        if self.cfg.kupikod_mock:
            self._mock_seq += 1
            now = time.time()
            price = self._mock_price_for_offer(offer_id)
            return {
                "id": f"qt_mock_{self._mock_seq}",
                "offer_id": offer_id,
                "estimated_debit": {
                    "amount": f"{price:.6f}",
                    "amount_minor": str(int(round(price * 1_000_000))),
                    "currency": "USDT",
                },
                "amount_usd": price,
                "expires_epoch": now + 100.0,
                "created_epoch": now,
            }
        body = self._req("POST", self.cfg.kupikod_quotes_url(),
                         json_body={"offer_id": str(offer_id), "quantity": 1})
        q = dict(body)
        q["created_epoch"] = time.time()
        q["expires_epoch"] = self._iso_ts(body.get("expires_at"))
        q["amount_usd"] = self._money_usd(body.get("estimated_debit"))
        return q

    def ensure_quote(self, offer_id: str, idem: str) -> Optional[dict]:
        """Return an alive quote for ``idem`` (creating one if needed).

        Returns None if a stale quote's order was found (it is cached in
        ``_orders`` and ``place_order`` will return it) - so a retry never
        re-quotes and never reuses an idempotency key with a different body.
        """
        if idem in self._orders:
            return None  # an order was already created for this key
        q = self._quotes.get(idem)
        if q is not None and self._quote_alive(q):
            return q
        if q is not None:
            if not self.cfg.kupikod_mock:
                found = self._find_order_by_quote(q["id"])
                if found is not None:
                    self._orders[idem] = found
                    self._quotes.pop(idem, None)
                    return None
            self._quotes.pop(idem, None)
        q = self.create_quote(offer_id)
        self._quotes[idem] = q
        return q

    def list_orders(self, limit: int = 200) -> List[dict]:
        """GET /v1/orders - newest orders in the environment of the key."""
        if self.cfg.kupikod_mock:
            return []
        body = self._req("GET", self.cfg.kupikod_orders_url(), params={"limit": limit})
        return [o for o in (body.get("data") or []) if isinstance(o, dict)]

    def _find_order_by_quote(self, quote_id: str) -> Optional[dict]:
        """Reconcile a stale quote: was an order already created from it?"""
        try:
            orders = self.list_orders()
        except Exception:
            log.warning("[KupiKod] order list unavailable for quote %s", quote_id, exc_info=True)
            return None
        for o in orders:
            if str(o.get("quote_id") or "") == str(quote_id):
                return o
        return None

    def place_order(self, offer_id: str, player_id: str, idem: str) -> dict:
        """Quote (once) + create the order (idempotent by ``idem``).

        Returns the order dict (fulfilled / failed / still pending). A retry
        with the same ``idem`` reuses the cached order, or - if the quote has
        expired - first checks whether an order was already created from it,
        so a transient failure never causes a second paid order.
        """
        if idem in self._orders:
            return self._orders[idem]
        if self.cfg.kupikod_mock:
            return self._place_order_mock(offer_id, player_id, idem)

        q = self.ensure_quote(offer_id, idem)
        if q is None:
            return self._orders[idem]  # reconciled: an order already existed

        payload = {"quote_id": q["id"], "customer_fields": {"player_id": str(player_id)}}
        try:
            order = self._req("POST", self.cfg.kupikod_orders_url(),
                              json_body=payload, headers={"idempotency-key": str(idem)})
        except KupikodProblem as exc:
            # The supplier refused the order outright (offer_unavailable,
            # no_capacity, validation_failed): the problem carries order_id and
            # that order is already failed. Read it so the caller sees the
            # failure_reason uniformly.
            if exc.order_id:
                order = self.order_status(exc.order_id)
                self._orders[idem] = order
                return order
            raise
        self._orders[idem] = order
        return order

    def _place_order_mock(self, offer_id: str, player_id: str, idem: str) -> dict:
        head = (str(player_id) or "0")[0]
        if head == "3":
            raise SparkTemporaryError("Mock KupiKod temporary error")
        if head == "4":
            raise SparkCriticalError("Mock KupiKod critical error")
        seq = 0
        tail = str(idem).rsplit("-", 1)[-1]
        if tail.isdigit():
            seq = int(tail)
        reason = None
        if head == "2":
            reason = "invalid_player_id"
        elif head == "5":
            reason = "not_delivered"
        elif head == "7":
            reason = "rejected"
        elif head == "8" and seq > 1:
            reason = "not_delivered"
        order = {
            "id": f"ord_mock_{str(idem).replace(':', '_')}",
            "quote_id": f"qt_mock_{idem}",
            "offer_id": offer_id,
            "state": "failed" if reason else "fulfilled",
            "failure_reason": reason,
            "fulfillment": {"ready": not reason, "mask": None if reason else "Top-up confirmed"},
        }
        self._orders[idem] = order
        return order

    def order_status(self, order_id: str) -> dict:
        """GET /v1/orders/{id} - current state of an order."""
        if self.cfg.kupikod_mock:
            for o in self._orders.values():
                if o.get("id") == order_id:
                    return o
            return {"id": order_id, "state": "fulfilled", "failure_reason": None}
        body = self._req("GET", self.cfg.kupikod_order_url(order_id))
        return body if isinstance(body, dict) else {}

    # ------------------------------------------------------------------ #
    # Balance
    # ------------------------------------------------------------------ #
    def balance(self) -> Optional[float]:
        """Available organization balance in USDT (float) or None."""
        if self.cfg.kupikod_mock:
            return 9999.0
        body = self._req("GET", self.cfg.kupikod_balance_url())
        avail = body.get("available")
        if isinstance(avail, dict):
            try:
                return float(avail.get("amount"))
            except (TypeError, ValueError):
                return None
        try:
            return float(avail)
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ #
    # Status classification (defensive)
    # ------------------------------------------------------------------ #
    @staticmethod
    def state_of(order: dict) -> str:
        if not isinstance(order, dict):
            return ""
        return str(order.get("state") or order.get("status") or "").lower()

    def is_ok(self, order: dict) -> bool:
        return self.state_of(order) in _OK

    def is_failed(self, order: dict) -> bool:
        return self.state_of(order) in _FAIL

    def is_pending(self, order: dict) -> bool:
        s = self.state_of(order)
        return s in _PENDING or (not s and not self.is_ok(order) and not self.is_failed(order))

    @staticmethod
    def fail_reason(order: dict) -> str:
        if not isinstance(order, dict):
            return ""
        return str(order.get("failure_reason") or "").lower()

    def is_bad_player(self, order: dict) -> bool:
        """UID rejected by the supplier (the buyer can retry with another one)."""
        return self.fail_reason(order) == "invalid_player_id"

    @staticmethod
    def order_id_of(order: dict) -> str:
        if not isinstance(order, dict):
            return ""
        return str(order.get("id") or order.get("order_id") or "")

    # ------------------------------------------------------------------ #
    # Diagnostics
    # ------------------------------------------------------------------ #
    def diagnose(self) -> str:
        if self.cfg.kupikod_mock:
            return "KupiKod в MOCK-режиме (KUPIKOD_API_KEY пуст)."
        lines = [f"base: {self.cfg.kupikod_api_url}",
                 f"key: {'задан' if self.cfg.kupikod_api_key else 'ПУСТО'}",
                 f"offers(env): {self.cfg.kupikod_offers or '—'}"]
        try:
            ping = self._req("GET", self.cfg.kupikod_ping_url())
            lines.append(f"ping: env={ping.get('environment')} scopes={ping.get('scopes')}")
        except Exception as exc:
            lines.append(f"ping: {type(exc).__name__}: {exc}")
            return "\n".join(lines)
        try:
            lines.append(f"balance: ${self.balance()}")
        except Exception as exc:
            lines.append(f"balance: {type(exc).__name__}: {exc}")
        try:
            packs = self._load_catalog()
            shown = []
            for p in packs:
                price = (((p.get("price") or {}).get("amount")) if isinstance(p.get("price"), dict) else None)
                shown.append(f"{p.get('uc')}UC={p.get('id')}"
                             + (f"(${price})" if price else "")
                             + ("" if p.get("available") else f"[{p.get('removed_reason') or 'off'}]"))
            lines.append("catalog: " + "; ".join(shown[:20]))
        except Exception as exc:
            lines.append(f"catalog: {type(exc).__name__}: {exc}")
        return "\n".join(lines)
