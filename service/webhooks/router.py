import json
import logging
from functools import lru_cache

from fastapi import APIRouter, Header, HTTPException, Request

from service.config import get_settings
from service.queue.base import InMemoryJobQueue
from service.queue.redis_queue import RedisJobQueue
from service.webhooks.events import (
    parse_fix_pr_comment_event,
    parse_pull_request_event,
    parse_review_comment_event,
)
from service.webhooks.signature import verify_signature

logger = logging.getLogger(__name__)
router = APIRouter()


@lru_cache
def get_job_queue():
    settings = get_settings()
    if settings.redis_url:
        return RedisJobQueue(settings.redis_url)
    return InMemoryJobQueue()


def _enqueue(job_type: str, event: dict, delivery_id: str) -> dict:
    """Queue a job once per webhook delivery. GitHub redelivers on a timeout
    or a 5xx, and people redeliver by hand; without this every redelivery
    would be another full review, with its own comments, cost and fix PR."""
    queue = get_job_queue()
    if delivery_id:
        try:
            claimed = queue.claim_delivery(delivery_id)
        except Exception:
            # Fail open: a duplicate review is better than a lost one, and
            # if Redis is really down the enqueue below fails anyway.
            logger.exception("Could not record webhook delivery %s", delivery_id)
            claimed = True
        if not claimed:
            logger.info("Ignoring repeated webhook delivery %s (%s)", delivery_id, job_type)
            return {"status": "duplicate", "job": job_type}

    try:
        queue.enqueue(job_type, event)
    except Exception:
        # The exception can carry connection details (a Redis URL with its
        # password): log it, never send it back in the response.
        logger.exception("Failed to enqueue %s job", job_type)
        if delivery_id:
            try:
                queue.release_delivery(delivery_id)  # let GitHub's retry through
            except Exception:
                logger.exception("Could not release webhook delivery %s", delivery_id)
        raise HTTPException(status_code=503, detail="failed to enqueue job")
    return {"status": "queued", "job": job_type}


@router.post("/webhook/github")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str = Header(default=""),
    x_github_event: str = Header(default=""),
    x_github_delivery: str = Header(default=""),
):
    settings = get_settings()
    if not settings.github_webhook_secret:
        raise HTTPException(status_code=500, detail="server misconfigured: GITHUB_WEBHOOK_SECRET not set")

    body = await request.body()
    if not verify_signature(body, x_hub_signature_256, settings.github_webhook_secret):
        raise HTTPException(status_code=401, detail="invalid signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid JSON payload")

    if x_github_event == "pull_request":
        event = parse_pull_request_event(payload)
        if event:
            return _enqueue("review_pr", event, x_github_delivery)
        return {"status": "ignored"}

    if x_github_event == "pull_request_review_comment":
        event = parse_review_comment_event(payload)
        if event:
            return _enqueue("handle_conversation", event, x_github_delivery)
        return {"status": "ignored"}

    if x_github_event == "issue_comment":
        event = parse_fix_pr_comment_event(payload)
        if event:
            return _enqueue("fix_pr_decision", event, x_github_delivery)
        return {"status": "ignored"}

    return {"status": "ignored"}
