"""KupiKod Partner API adapter (https://kupikod.business) - direct top-up provider.

Auth: ``Authorization: Bearer <key>`` (``kkb_live_...`` or sandbox ``kkb_test_...``).
One pack per order: POST /v1/quotes locks the price, POST /v1/orders (with an
``idempotency-key`` header) places it, GET /v1/orders/{id} is polled until the
state is ``fulfilled`` or ``failed``.
"""

from .client import KupikodClient, KupikodProblem

__all__ = ["KupikodClient", "KupikodProblem"]
