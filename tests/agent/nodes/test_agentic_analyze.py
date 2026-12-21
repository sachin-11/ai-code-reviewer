import json
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

from agent.fingerprint import fingerprint
from agent.nodes.agentic_analyze import agentic_analyze_node
from agent.schemas import AgentState


def _final_response(payload):
    msg = MagicMock()
    msg.tool_calls = None
    msg.content = json.dumps(payload)
    resp = MagicMock()
    resp.choices = [MagicMock(message=msg)]
    resp.usage.prompt_tokens = 100
    resp.usage.completion_tokens = 50
    return resp


def test_previously_dismissed_issue_is_suppressed_even_if_model_reports_it_again():
    dismissed_fp = fingerprint("a.py", "security", "SQL injection")
    payload = {
        "issues": [
            {
                "file": "a.py",
                "line_start": 1,
                "line_end": 1,
                "severity": "critical",
                "category": "security",
                "title": "SQL injection",
                "description": "d",
                "suggestion": "s",
                "confidence": 0.9,
                "fixable": True,
            },
            {
                "file": "b.py",
                "line_start": 1,
                "line_end": 1,
                "severity": "high",
                "category": "bug",
                "title": "Null deref",
                "description": "d",
                "suggestion": "s",
                "confidence": 0.9,
                "fixable": True,
            },
        ],
        "fixed_issue_indexes": [],
    }
    fake_memory = {
        "dismissed_fingerprints": {
            dismissed_fp: {
                "file": "a.py",
                "category": "security",
                "title": "SQL injection",
                "dismissed_by": "alice",
                "dismissed_at": "x",
            }
        },
        "author_notes": {},
    }

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals", return_value=fake_memory
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client:
        mock_get_client.return_value.chat.completions.create.side_effect = lambda *a, **k: _final_response(
            payload
        )
        state = AgentState(diff="d", workspace=".", pr_number=1)
        new_state = agentic_analyze_node(state)

    titles = [issue.title for issue in new_state.issues]
    assert "SQL injection" not in titles
    assert "Null deref" in titles


def test_max_iterations_does_not_hang_and_returns_empty():
    def make_tool_call_message():
        tc = MagicMock()
        tc.id = "call_x"
        tc.function.name = "search_codebase"
        tc.function.arguments = json.dumps({"query": "foo"})
        msg = MagicMock()
        msg.tool_calls = [tc]
        msg.content = None
        msg.model_dump = lambda exclude_none=True: {"role": "assistant", "tool_calls": []}
        resp = MagicMock()
        resp.choices = [MagicMock(message=msg)]
        resp.usage.prompt_tokens = 100
        resp.usage.completion_tokens = 50
        return resp

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client:
        mock_get_client.return_value.chat.completions.create.side_effect = (
            lambda *a, **k: make_tool_call_message()
        )
        state = AgentState(diff="d", workspace=".", pr_number=1)
        new_state = agentic_analyze_node(state)

    assert new_state.issues == []
    assert new_state.patches == []


def test_per_review_cost_cap_stops_the_loop_early():
    def make_expensive_tool_call_message():
        tc = MagicMock()
        tc.id = "call_x"
        tc.function.name = "search_codebase"
        tc.function.arguments = json.dumps({"query": "foo"})
        msg = MagicMock()
        msg.tool_calls = [tc]
        msg.content = None
        msg.model_dump = lambda exclude_none=True: {"role": "assistant", "tool_calls": []}
        resp = MagicMock()
        resp.choices = [MagicMock(message=msg)]
        # Far above MAX_COST_PER_REVIEW_USD's $0.50 default in a single call.
        resp.usage.prompt_tokens = 1_000_000
        resp.usage.completion_tokens = 0
        return resp

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client:
        mock_get_client.return_value.chat.completions.create.side_effect = (
            lambda *a, **k: make_expensive_tool_call_message()
        )
        state = AgentState(diff="d", workspace=".", pr_number=1)
        new_state = agentic_analyze_node(state)

    assert new_state.hit_cost_cap is True
    assert new_state.hit_max_iterations is False
    assert new_state.iteration_count == 1
    assert new_state.cost_usd < 3.0  # one call's worth, not eight


def test_llm_failure_returns_empty_without_crashing():
    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client:
        mock_get_client.return_value.chat.completions.create.side_effect = RuntimeError("API down")
        state = AgentState(diff="d", workspace=".", pr_number=1)
        new_state = agentic_analyze_node(state)

    assert new_state.issues == []
    assert new_state.patches == []


def test_claude_path_runs_tool_loop_and_returns_tool_results_in_one_user_message(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    # MODEL is resolved at import time, when the test session pins the OpenAI path.
    monkeypatch.setattr("agent.nodes.agentic_analyze.MODEL", "claude-opus-5-5")
    usage = SimpleNamespace(
        input_tokens=100, output_tokens=50, cache_creation_input_tokens=0, cache_read_input_tokens=0
    )
    tool_turn = SimpleNamespace(
        stop_reason="tool_use",
        stop_details=None,
        model="claude-opus-5-5",
        usage=usage,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="tool_use", id="toolu_1", name="read_file", input={"path": "a.py"}),
            SimpleNamespace(type="tool_use", id="toolu_2", name="read_file", input={"path": "b.py"}),
        ],
    )
    final_payload = {
        "issues": [
            {
                "file": "a.py", "line_start": 1, "line_end": 1, "severity": "high",
                "category": "bug", "title": "Null deref", "description": "d",
                "suggestion": "s", "confidence": 0.9, "fixable": False,
            }
        ],
        "fixed_issue_indexes": [],
    }
    final_turn = SimpleNamespace(
        stop_reason="end_turn",
        stop_details=None,
        model="claude-opus-5-5",
        usage=usage,
        content=[SimpleNamespace(type="text", text="```json\n" + json.dumps(final_payload) + "\n```")],
    )

    sent_messages = []

    def fake_create(**kwargs):
        sent_messages.append(list(kwargs["messages"]))
        return tool_turn if len(sent_messages) == 1 else final_turn

    client = MagicMock()
    client.beta.messages.create.side_effect = fake_create

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_anthropic_client", return_value=client), mock_patch(
        "agent.nodes.agentic_analyze.build_tool_dispatch",
        return_value={"read_file": lambda path: {"content": f"contents of {path}"}},
    ):
        state = AgentState(diff="d", workspace=".", pr_number=1)
        new_state = agentic_analyze_node(state)

    assert [i.title for i in new_state.issues] == ["Null deref"]
    assert new_state.iteration_count == 2

    first_call = client.beta.messages.create.call_args_list[0].kwargs
    assert first_call["tools"][0].keys() == {"name", "description", "input_schema"}
    assert "temperature" not in first_call
    assert first_call["system"]

    second_messages = sent_messages[1]
    assert second_messages[1] == {"role": "assistant", "content": tool_turn.content}
    tool_results = second_messages[2]
    assert tool_results["role"] == "user"
    assert [b["tool_use_id"] for b in tool_results["content"]] == ["toolu_1", "toolu_2"]
    assert all(b["type"] == "tool_result" for b in tool_results["content"])
