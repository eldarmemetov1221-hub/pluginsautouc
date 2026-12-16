"""KupikodChecker: a Spark-compatible delivery provider backed by KupiKod.

Exposes the same ``redeem(player_id, picks, idempotency_prefix)`` surface as
:class:`SparkChecker` and :class:`FazerChecker`, returning a
:class:`SparkResult`, so the order pipeline uses it interchangeably.

KupiKod sells ONE pack per order (quote -> order -> poll), so a lot's picks are
fulfilled as one order per base pack, like FazerCards:

    picks {"8100": 1, "325": 1}  ->  order(8100) + order(325)

Idempotency: each sub-order uses a deterministic idempotency key derived from
the prefix (the plugin passes the code id), so a retry never double-tops-up.
The aggregate is VALID only if every sub-order succeeds; some-but-not-all ->
PARTIAL. Failure classification (KupiKod ``failure_reason``):
  * invalid_player_id -> ACCOUNT_NOT_FOUND (the buyer's two-strike flow);
  * anything else     -> ERROR (operational; the seller is notified).
"""
from __future__ import annotations

import time
from typing import Dict

from ..errors import SparkCriticalError, SparkTemporaryError
from ..spark.models import SparkResult, UnifiedStatus
from ..utils.logger import get_logger, mask_code
from .client import KupikodClient, KupikodProblem

log = get_logger("kupikod.checker")

# Quote-time problems that mean "this pack cannot be ordered right now" - the
# pack is recorded as failed instead of aborting the whole redemption.
_PACK_UNAVAILABLE_CODES = {"offer_unavailable", "offer_disabled", "no_capacity"}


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
        delivered = 0
        seq = 0
        bad_player = False
        last_err = ""
        for denom, count in picks.items():
            if not self.client.pack_available(denom):
                last_err = f"pack {denom} UC unavailable"
                log.warning("[KupiKod] %s", last_err)
                continue
            offer_id = self.client.resolve_offer_id(denom)
            for _ in range(int(count)):
                seq += 1
                idem = self._idem_key(prefix, denom, seq)
                outcome = self._place_and_wait(offer_id, player_id, idem, denom)
                if outcome.get("_ok"):
                    delivered += 1
                elif outcome.get("_bad_player"):
                    bad_player = True
                    last_err = outcome.get("_msg", "invalid player")
                    break
                else:
                    last_err = outcome.get("_msg", "failed")
            if bad_player:
                break

        if delivered == total:
            return SparkResult(status=UnifiedStatus.VALID, player_name="",
                               delivered=delivered, total=total, message="ok")
        if delivered == 0:
            if bad_player:
                return SparkResult(status=UnifiedStatus.ACCOUNT_NOT_FOUND,
                                   message="account_not_found", total=total)
            return SparkResult(status=UnifiedStatus.ERROR, message=last_err or "topup failed",
                               delivered=0, total=total)
        return SparkResult(status=UnifiedStatus.PARTIAL, player_name="",
                           delivered=delivered, total=total,
                           message=f"partial {delivered}/{total}")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _idem_key(prefix: str, denom: str, seq: int) -> str:
        """Deterministic Idempotency-Key (the API wants 8..200 chars)."""
        key = f"uc-{prefix}-{denom}-{seq}"
        if len(key) < 8:
            key = key.ljust(8, "0")
        return key[:200]

    def _place_and_wait(self, offer_id: str, player_id: str, idem: str,
                        denom: str = "") -> dict:
        """Place one top-up order and poll it to a terminal state.

        Returns {_ok|_bad_player, _player_name, _msg}. Raises SparkTemporaryError
        for transport/not-finished issues (the retry layer polls again with the
        SAME idempotency key, which reuses the same order), like FazerChecker.
        """
        try:
            order = self.client.place_order(offer_id, player_id, idem)
        except KupikodProblem as exc:
            if exc.code in _PACK_UNAVAILABLE_CODES:
                return {"_ok": False, "_msg": f"{denom or offer_id} UC: {exc.code}"}
            raise

        verdict = self._verdict(order)
        if verdict is not None:
            return verdict

        order_id = self.client.order_id_of(order)
        if not order_id:
            raise SparkCriticalError("KupiKod: order has no id and is not terminal")

        attempts = max(1, int(self.cfg.kupikod_poll_attempts))
        for i in range(attempts):
            o = self.client.order_status(order_id)
            verdict = self._verdict(o)
            if verdict is not None:
                return verdict
            if i < attempts - 1:
                time.sleep(self.cfg.kupikod_poll_interval)
        raise SparkTemporaryError(f"KupiKod order {order_id} did not finish in time")

    def _verdict(self, order: dict) -> dict:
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
