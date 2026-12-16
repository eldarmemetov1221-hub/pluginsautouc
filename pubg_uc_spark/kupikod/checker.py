"""KupikodChecker: a Spark-compatible delivery provider backed by KupiKod.

Exposes the same ``redeem(player_id, picks, idempotency_prefix)`` surface as
:class:`SparkChecker` and :class:`FazerChecker`, returning a
:class:`SparkResult`, so the order pipeline uses it interchangeably.

KupiKod sells ONE pack per order (quote -> order -> poll), so a lot's picks are
fulfilled as one order per base pack (e.g. 660x1 + 60x4 -> 5 orders).

Flow (parallel packs):
  1. expand picks into sub-orders (denom, seq, deterministic Idempotency-Key);
  2. resolve packs, create quotes and sum their prices; compare the total to
     the available wallet balance. If it cannot cover EVERY pack, no order is
     created at all -> ERROR (the seller is notified and can top up, then
     /uc_recheck - the idempotency keys were not burnt);
  3. create ALL orders up front (each atomically holds its quoted price), then
     poll every pending order in one loop until terminal;
  4. aggregate: all ok -> VALID; some failed -> PARTIAL; none -> ACCOUNT_NOT_FOUND
     (invalid_player_id) or ERROR.

Idempotency: each sub-order key is derived from the prefix (the plugin passes
the code id), so a retry reuses the same quote/order and never double-tops-up.
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from ..errors import SparkCriticalError, SparkTemporaryError
from ..spark.models import SparkResult, UnifiedStatus
from ..utils.logger import get_logger, mask_code
from .client import KupikodClient, KupikodProblem

log = get_logger("kupikod.checker")

# Quote/create-time problems meaning "this pack cannot be ordered right now":
# the pack is recorded as failed instead of aborting the rest.
_PACK_UNAVAILABLE_CODES = {"offer_unavailable", "offer_disabled", "no_capacity"}
_INSUFFICIENT = "insufficient_funds"


class KupikodChecker:
    def __init__(self, config, client: KupikodClient = None):
        self.cfg = config
        self.client = client or KupikodClient(config)

    # ------------------------------------------------------------------ #
    def redeem(self, player_id: str, picks: Dict[str, int],
               idempotency_prefix: str = "") -> SparkResult:
        picks = {str(k): int(v) for k, v in (picks or {}).items() if int(v) > 0}
        total = sum(picks.values()) or 1
        log.info("[KupiKod] Top-up picks=%s uid=%s (total=%s)",
                 picks, mask_code(player_id), total)

        prefix = idempotency_prefix or f"uid{player_id}"
        items = self._expand(prefix, picks)
        errors: List[str] = []

        # 1) Resolve packs; drop unavailable ones.
        active = []
        for it in items:
            denom = it["denom"]
            if not self.client.pack_available(denom):
                msg = f"pack {denom} UC unavailable"
                log.warning("[KupiKod] %s", msg)
                errors.append(msg)
                continue
            it["offer_id"] = self.client.resolve_offer_id(denom)
            active.append(it)

        # 2) Quote every pack not ordered yet and pre-check the wallet balance:
        #    if it cannot cover ALL packs, create no order at all.
        needed = 0.0
        for it in active:
            try:
                q = self.client.ensure_quote(it["offer_id"], it["idem"])
            except KupikodProblem as exc:
                msg = f"{it['denom']} UC: {exc.code or 'quote failed'}"
                log.warning("[KupiKod] quote failed: %s", msg)
                errors.append(msg)
                it["_skip"] = True
                continue
            if q is None:
                continue  # an order already exists (retry) - no new funds needed
            price = q.get("amount_usd")
            if price is not None:
                needed += float(price)

        if needed > 0:
            balance = None
            try:
                balance = self.client.balance()
            except Exception as exc:
                log.warning("[KupiKod] balance pre-check skipped: %s", exc)
            if balance is not None and balance + 1e-9 < needed:
                msg = (f"KupiKod: недостаточно баланса — нужно ${needed:.2f}, "
                       f"доступно ${balance:.2f}")
                log.warning("[KupiKod] %s", msg)
                return SparkResult(status=UnifiedStatus.ERROR, message=msg,
                                   delivered=0, total=total)

        # 3) Create ALL orders up front (cached ones are returned as-is).
        pending = {}      # idem -> (item, order_id)
        outcomes = []     # [(item, verdict dict)]
        for it in active:
            if it.get("_skip"):
                continue
            try:
                order = self.client.place_order(it["offer_id"], player_id, it["idem"])
            except KupikodProblem as exc:
                if exc.code in _PACK_UNAVAILABLE_CODES or exc.code == _INSUFFICIENT:
                    msg = f"{it['denom']} UC: {exc.code}"
                    log.warning("[KupiKod] order create refused: %s", msg)
                    errors.append(msg)
                    if exc.code == _INSUFFICIENT:
                        # Race: the balance dropped after the pre-check. Stop
                        # creating; orders already created still complete.
                        errors.append("KupiKod: недостаточно баланса")
                        break
                    continue
                raise
            verdict = self._verdict(order)
            if verdict is not None:
                outcomes.append((it, verdict))
                continue
            oid = self.client.order_id_of(order)
            if not oid:
                raise SparkCriticalError("KupiKod: order has no id and is not terminal")
            pending[it["idem"]] = (it, oid)

        # 4) Poll every pending order in a single loop (all run concurrently
        #    on the provider side).
        attempts = max(1, int(self.cfg.kupikod_poll_attempts))
        for tick in range(attempts):
            if not pending:
                break
            for idem in list(pending.keys()):
                it, oid = pending[idem]
                verdict = self._verdict(self.client.order_status(oid))
                if verdict is not None:
                    outcomes.append((it, verdict))
                    pending.pop(idem, None)
            if pending and tick < attempts - 1:
                time.sleep(self.cfg.kupikod_poll_interval)
        if pending:
            _, oid = next(iter(pending.values()))
            raise SparkTemporaryError(f"KupiKod order {oid} did not finish in time")

        # 5) Aggregate.
        delivered = 0
        bad_player = False
        last_err = ""
        for _it, v in outcomes:
            if v.get("_ok"):
                delivered += 1
            elif v.get("_bad_player"):
                bad_player = True
                last_err = v.get("_msg", "invalid player")
            else:
                last_err = v.get("_msg", "failed")

        if delivered == total:
            return SparkResult(status=UnifiedStatus.VALID, player_name="",
                               delivered=delivered, total=total, message="ok")
        if delivered == 0:
            if bad_player:
                return SparkResult(status=UnifiedStatus.ACCOUNT_NOT_FOUND,
                                   message="account_not_found", total=total)
            return SparkResult(status=UnifiedStatus.ERROR,
                               message=last_err or (errors[-1] if errors else "topup failed"),
                               delivered=0, total=total)
        return SparkResult(status=UnifiedStatus.PARTIAL, player_name="",
                           delivered=delivered, total=total,
                           message=f"partial {delivered}/{total}")

    # ------------------------------------------------------------------ #
    def _expand(self, prefix: str, picks: Dict[str, int]) -> List[dict]:
        items = []
        seq = 0
        for denom, count in picks.items():
            for _ in range(int(count)):
                seq += 1
                items.append({"denom": denom, "seq": seq,
                              "idem": self._idem_key(prefix, denom, seq)})
        return items

    @staticmethod
    def _idem_key(prefix: str, denom: str, seq: int) -> str:
        """Deterministic Idempotency-Key (the API wants 8..200 chars)."""
        key = f"uc-{prefix}-{denom}-{seq}"
        if len(key) < 8:
            key = key.ljust(8, "0")
        return key[:200]

    def _verdict(self, order: dict) -> Optional[dict]:
        """Classify a terminal order, or None if it is still in progress."""
        if self.client.is_ok(order):
            return {"_ok": True, "_player_name": ""}
        if self.client.is_bad_player(order):
            return {"_bad_player": True, "_msg": "invalid player"}
        if self.client.is_failed(order):
            reason = self.client.fail_reason(order) or "failed"
            return {"_ok": False, "_msg": reason}
        return None

    # ------------------------------------------------------------------ #
    def stock_summary(self):  # parity with SparkChecker; KupiKod has no stock API
        raise SparkCriticalError("KupiKod не предоставляет остатки стока")
