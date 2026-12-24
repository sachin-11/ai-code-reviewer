import hashlib
import hmac
import json
import os

import pytest
from fastapi.testclient import TestClient

SECRET = "test-secret-123"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("REDIS_URL", raising=False)

    from service.config import get_settings

    get_settings.cache_clear()

    from service.webhooks import router as router_module

    router_module.get_job_queue.cache_clear()

    from service.main import app

    with TestClient(app) as c:
        yield c

    router_module.get_job_queue.cache_clear()
    get_settings.cache_clear()


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def _post(client, event_type: str, payload: dict, signature: str | None = None, delivery: str | None = None):
    body = json.dumps(payload).encode()
    sig = signature if signature is not None else _sign(body)
    headers = {
        "X-Hub-Signature-256": sig,
        "X-GitHub-Event": event_type,
        "Content-Type": "application/json",
    }
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    return client.post("/webhook/github", content=body, headers=headers)


def test_health_check(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_valid_pull_request_opened_is_queued(client):
    payload = {
        "action": "opened",
        "pull_request": {
            "number": 7,
            "head": {"sha": "abc123", "ref": "feature"},
            "base": {"sha": "def456", "ref": "main"},
        },
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "pull_request", payload)
    assert r.status_code == 200
    assert r.json() == {"status": "queued", "job": "review_pr"}


def test_invalid_signature_rejected(client):
    payload = {"action": "opened"}
    r = _post(client, "pull_request", payload, signature="sha256=deadbeef")
    assert r.status_code == 401


def test_missing_signature_rejected(client):
    body = json.dumps({"action": "opened"}).encode()
    r = client.post("/webhook/github", content=body, headers={"X-GitHub-Event": "pull_request"})
    assert r.status_code == 401


def test_unhandled_pr_action_ignored(client):
    payload = {
        "action": "closed",
        "pull_request": {
            "number": 7,
            "head": {"sha": "abc123", "ref": "feature"},
            "base": {"sha": "def456", "ref": "main"},
        },
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "pull_request", payload)
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}


def test_review_comment_reply_queued(client):
    payload = {
        "action": "created",
        "comment": {"id": 999, "in_reply_to_id": 111, "user": {"login": "reviewer1"}},
        "pull_request": {"number": 7, "head": {"sha": "abc123"}},
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "pull_request_review_comment", payload)
    assert r.status_code == 200
    assert r.json() == {"status": "queued", "job": "handle_conversation"}


def test_fix_pr_approve_comment_queued(client):
    payload = {
        "action": "created",
        "issue": {"number": 9, "pull_request": {"url": "https://api.github.com/.../pulls/9"}},
        "comment": {"body": "approve", "user": {"login": "owner1"}},
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "issue_comment", payload)
    assert r.status_code == 200
    assert r.json() == {"status": "queued", "job": "fix_pr_decision"}


def test_issue_comment_on_plain_issue_ignored(client):
    payload = {
        "action": "created",
        "issue": {"number": 9},
        "comment": {"body": "approve", "user": {"login": "owner1"}},
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "issue_comment", payload)
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}


def test_unrelated_event_type_ignored(client):
    r = _post(client, "issues", {"action": "opened"})
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}


def test_missing_server_secret_returns_500(client, monkeypatch):
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)

    from service.config import get_settings

    get_settings.cache_clear()

    payload = {
        "action": "opened",
        "pull_request": {
            "number": 7,
            "head": {"sha": "abc123", "ref": "feature"},
            "base": {"sha": "def456", "ref": "main"},
        },
        "repository": {"full_name": "org/repo"},
    }
    r = _post(client, "pull_request", payload)
    assert r.status_code == 500


_PR_OPENED = {
    "action": "opened",
    "pull_request": {
        "number": 7,
        "head": {"sha": "abc123", "ref": "feature"},
        "base": {"sha": "def456", "ref": "main"},
    },
    "repository": {"full_name": "org/repo"},
}


def _queue():
    from service.webhooks import router as router_module

    return router_module.get_job_queue()


def test_redelivered_webhook_is_queued_once(client):
    first = _post(client, "pull_request", _PR_OPENED, delivery="d-1")
    again = _post(client, "pull_request", _PR_OPENED, delivery="d-1")

    assert first.json() == {"status": "queued", "job": "review_pr"}
    assert again.status_code == 200
    assert again.json() == {"status": "duplicate", "job": "review_pr"}
    assert len(_queue().jobs) == 1


def test_distinct_deliveries_are_each_queued(client):
    _post(client, "pull_request", _PR_OPENED, delivery="d-1")
    _post(client, "pull_request", _PR_OPENED, delivery="d-2")
    assert len(_queue().jobs) == 2


def test_failed_enqueue_hides_the_error_and_lets_the_retry_through(client, monkeypatch):
    queue = _queue()
    real_enqueue = queue.enqueue

    def broken(job_type, payload):
        raise ConnectionError("redis://:hunter2@redis:6379 refused")

    monkeypatch.setattr(queue, "enqueue", broken)
    r = _post(client, "pull_request", _PR_OPENED, delivery="d-9")
    assert r.status_code == 503
    assert "hunter2" not in r.text

    monkeypatch.setattr(queue, "enqueue", real_enqueue)
    retry = _post(client, "pull_request", _PR_OPENED, delivery="d-9")
    assert retry.json() == {"status": "queued", "job": "review_pr"}


def test_review_detail_404_for_unknown_id(client, monkeypatch):
    from service import reviews_repo

    monkeypatch.setattr(reviews_repo, "get_review_detail", lambda review_id: None)
    assert client.get("/api/reviews/123").status_code == 404


def test_review_detail_route_does_not_swallow_literal_paths(client, monkeypatch):
    from service import reviews_repo

    monkeypatch.setattr(reviews_repo, "get_false_positive_rate", lambda repo: {"total": 0})
    assert client.get("/api/reviews/stats?repo=org/repo").json() == {"total": 0}


def test_offline_eval_endpoint(client, monkeypatch):
    from service import reviews_repo

    monkeypatch.setattr(reviews_repo, "get_offline_eval_runs", lambda limit: [{"id": 1, "recall": 0.8}])
    assert client.get("/api/eval/offline").json() == {"runs": [{"id": 1, "recall": 0.8}]}
