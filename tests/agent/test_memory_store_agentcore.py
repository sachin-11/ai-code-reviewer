from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agent import memory_store


@pytest.fixture(autouse=True)
def agentcore_env(monkeypatch):
    monkeypatch.setenv("AGENTCORE_MEMORY_ID", "mem-123")
    monkeypatch.setenv("REPO_FULL_NAME", "owner/my.repo")


def _event(fp, ts, category="security", by="alice"):
    content = {
        "type": "dismissal", "fingerprint": fp, "file": "a.py",
        "category": category, "title": "t", "dismissed_by": by,
        "dismissed_at": ts.isoformat(),
    }
    return {"eventTimestamp": ts, "payload": [{"json": {"content": content}}]}


def _ts(n):
    return datetime(2026, 1, n, tzinfo=timezone.utc)


def test_actor_id_is_sanitized():
    assert memory_store._agentcore_actor_id() == "owner-my-repo"


def test_load_folds_events_and_dedupes_by_fingerprint():
    client = MagicMock()
    client.list_events.return_value = {
        "events": [_event("b", _ts(2), "style"), _event("a", _ts(1)), _event("a", _ts(3))]
    }
    with patch("agent.memory_store._agentcore_client", return_value=client):
        memory = memory_store.load_memory()

    assert set(memory["dismissed_fingerprints"]) == {"a", "b"}
    assert memory["author_notes"]["alice"]["dismiss_counts"] == {"security": 1, "style": 1}


def test_load_follows_pagination():
    client = MagicMock()
    client.list_events.side_effect = [
        {"events": [_event("a", _ts(1))], "nextToken": "t"},
        {"events": [_event("b", _ts(2))]},
    ]
    with patch("agent.memory_store._agentcore_client", return_value=client):
        memory = memory_store.load_memory()

    assert set(memory["dismissed_fingerprints"]) == {"a", "b"}
    assert client.list_events.call_args_list[1].kwargs["nextToken"] == "t"


def test_load_returns_empty_on_aws_error():
    client = MagicMock()
    client.list_events.side_effect = RuntimeError("AccessDenied")
    with patch("agent.memory_store._agentcore_client", return_value=client):
        assert memory_store.load_memory() == memory_store._empty_memory()


def test_record_dismissal_appends_event_and_updates_dict():
    client = MagicMock()
    memory = memory_store._empty_memory()
    with patch("agent.memory_store._agentcore_client", return_value=client), patch(
        "agent.memory_store.pinecone_store.is_enabled", return_value=False
    ):
        memory_store.record_dismissal(memory, "fp1", "a.py", "security", "SQLi", "alice")

    kwargs = client.create_event.call_args.kwargs
    assert kwargs["memoryId"] == "mem-123"
    assert kwargs["actorId"] == "owner-my-repo"
    assert kwargs["payload"][0]["json"]["content"]["fingerprint"] == "fp1"
    assert "fp1" in memory["dismissed_fingerprints"]


def test_record_dismissal_survives_aws_write_failure():
    client = MagicMock()
    client.create_event.side_effect = RuntimeError("boom")
    memory = memory_store._empty_memory()
    with patch("agent.memory_store._agentcore_client", return_value=client), patch(
        "agent.memory_store.pinecone_store.is_enabled", return_value=False
    ):
        memory_store.record_dismissal(memory, "fp1", "a.py", "security", "SQLi", "alice")

    assert "fp1" in memory["dismissed_fingerprints"]


def test_save_memory_is_noop_and_skips_github():
    with patch("agent.memory_store.github_client.get_repo") as get_repo:
        assert memory_store.save_memory(memory_store._empty_memory()) is True
    get_repo.assert_not_called()


def test_falls_back_to_git_backend_when_unset(monkeypatch):
    monkeypatch.delenv("AGENTCORE_MEMORY_ID")
    with patch("agent.memory_store._agentcore_client") as client, patch(
        "agent.memory_store.github_client.get_repo", side_effect=RuntimeError("no github")
    ):
        assert memory_store.load_memory() == memory_store._empty_memory()
    client.assert_not_called()
