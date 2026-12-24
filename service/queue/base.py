import logging
import time
from typing import Protocol

logger = logging.getLogger(__name__)

# How long a webhook delivery id is remembered. GitHub retries a failed
# delivery within minutes and a person can redeliver one by hand from the
# webhook settings page later on; a day covers both.
DELIVERY_TTL_SECONDS = 24 * 60 * 60


class JobQueue(Protocol):
    def enqueue(self, job_type: str, payload: dict) -> None: ...

    def claim_delivery(self, delivery_id: str) -> bool:
        """Record a webhook delivery id. False if it was already recorded:
        the same delivery arrived again and must not be processed twice."""
        ...

    def release_delivery(self, delivery_id: str) -> None:
        """Forget a delivery id, so GitHub's retry of it is processed."""
        ...


class InMemoryJobQueue:
    """Placeholder queue for local development before the Redis-backed queue
    (a later module) is wired in. Jobs are kept in memory and logged, not
    persisted or processed by a worker."""

    def __init__(self) -> None:
        self.jobs: list[dict] = []
        self._deliveries: dict[str, float] = {}  # delivery id -> expiry (monotonic)

    def enqueue(self, job_type: str, payload: dict) -> None:
        job = {"type": job_type, "payload": payload}
        self.jobs.append(job)
        logger.info("[queue:stub] enqueued %s: pr=%s", job_type, payload.get("pr_number"))

    def claim_delivery(self, delivery_id: str) -> bool:
        now = time.monotonic()
        self._deliveries = {d: exp for d, exp in self._deliveries.items() if exp > now}
        if delivery_id in self._deliveries:
            return False
        self._deliveries[delivery_id] = now + DELIVERY_TTL_SECONDS
        return True

    def release_delivery(self, delivery_id: str) -> None:
        self._deliveries.pop(delivery_id, None)
