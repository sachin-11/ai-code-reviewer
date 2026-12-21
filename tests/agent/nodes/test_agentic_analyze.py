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


DEMO_FILE = (
    "import subprocess\n"                                         # 1
    "\n"                                                          # 2
    "def get_user(cursor, user_id):\n"                            # 3
    '    cursor.execute(f"SELECT * FROM users WHERE id={user_id}")\n'  # 4
    "\n"                                                          # 5
    "def avg(nums):\n"                                            # 6
    "    total = 0\n"                                             # 7
    "    for n in nums:\n"                                        # 8
    "        total += n\n"                                        # 9
    "    return total / len(nums)\n"                              # 10
)


def _issue(title, line, category="bug"):
    return {
        "file": "demo.py", "line_start": line, "line_end": line, "severity": "high",
        "category": category, "title": title, "description": "d", "suggestion": "s",
        "confidence": 0.9, "fixable": True,
    }


def test_two_fixes_in_one_file_each_reach_their_own_issue(tmp_path):
    """Regression: staged fixes were keyed by file, so a second apply_fix on
    the same file overwrote the first and every issue in that file got the
    last fix (seen live: one guard applied four times, three fixes lost)."""
    from agent.tools import agent_tools

    (tmp_path / "demo.py").write_text(DEMO_FILE, encoding="utf-8")
    ws = str(tmp_path)

    sql_fix = {
        "file": "demo.py",
        "original": '    cursor.execute(f"SELECT * FROM users WHERE id={user_id}")',
        "fixed": '    cursor.execute("SELECT * FROM users WHERE id=%s", (user_id,))',
    }
    # Starts at line 7, while the model reports the issue on line 10.
    avg_fix = {
        "file": "demo.py",
        "original": "    total = 0\n    for n in nums:",
        "fixed": "    if not nums:\n        return 0\n    total = 0\n    for n in nums:",
    }

    def tool_turn():
        calls = []
        for i, args in enumerate((sql_fix, avg_fix)):
            tc = MagicMock()
            tc.id = f"call_{i}"
            tc.function.name = "apply_fix"
            tc.function.arguments = json.dumps(args)
            calls.append(tc)
        msg = MagicMock()
        msg.tool_calls = calls
        msg.content = None
        msg.model_dump = lambda exclude_none=True: {"role": "assistant", "tool_calls": []}
        resp = MagicMock()
        resp.choices = [MagicMock(message=msg)]
        resp.usage.prompt_tokens = 100
        resp.usage.completion_tokens = 50
        return resp

    # The final list reports the avg issue first, so a by-order match would be wrong too.
    final = _final_response(
        {
            "issues": [_issue("ZeroDivisionError on empty list", 10), _issue("SQL injection", 4, "security")],
            "fixed_issue_indexes": [0, 1],
        }
    )
    responses = iter([tool_turn(), final])

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client, mock_patch(
        "agent.nodes.agentic_analyze.build_tool_dispatch",
        return_value={"apply_fix": lambda file, original, fixed: agent_tools.apply_fix(file, original, fixed, ws)},
    ):
        mock_get_client.return_value.chat.completions.create.side_effect = lambda *a, **k: next(responses)
        new_state = agentic_analyze_node(AgentState(diff="d", workspace=ws, pr_number=1))

    by_title = {p.issue.title: p for p in new_state.patches}
    assert set(by_title) == {"SQL injection", "ZeroDivisionError on empty list"}
    assert by_title["SQL injection"].original_snippet == sql_fix["original"]
    assert by_title["ZeroDivisionError on empty list"].original_snippet == avg_fix["original"]

    # The trajectory records both calls, and both fixes were claimed.
    assert [(s["iteration"], s["tool"], s["error"]) for s in new_state.trajectory] == [
        (1, "apply_fix", None),
        (1, "apply_fix", None),
    ]
    assert new_state.trajectory[0]["args"] == sql_fix
    assert new_state.unmatched_fix_count == 0


def test_trajectory_records_diff_files_sent_and_omitted(monkeypatch):
    monkeypatch.setenv("MAX_DIFF_CHARS", "1000")
    code = "diff --git a/agent/core.py b/agent/core.py\n" + "+x = 1\n" * 50
    yaml = "diff --git a/ci.yml b/ci.yml\n" + "+a: b\n" * 200
    final = _final_response({"issues": [], "fixed_issue_indexes": []})

    with mock_patch(
        "agent.nodes.agentic_analyze._load_memory_and_scan_dismissals",
        return_value={"dismissed_fingerprints": {}, "author_notes": {}},
    ), mock_patch("agent.nodes.agentic_analyze.get_openai_client") as mock_get_client:
        mock_get_client.return_value.chat.completions.create.return_value = final
        new_state = agentic_analyze_node(AgentState(diff=yaml + code, pr_number=1))

    assert new_state.diff_files_sent == ["agent/core.py"]
    assert new_state.diff_files_omitted == ["ci.yml"]
    assert new_state.trajectory == []


def test_fix_far_from_the_issue_is_not_attached():
    from agent.nodes.agentic_analyze import _match_staged_fix
    from agent.schemas import Issue

    issue = Issue(**_issue("Bug at the bottom", 200))
    staged = [{"file": "demo.py", "line_start": 4, "line_end": 4}]
    assert _match_staged_fix(issue, staged, set()) is None


def test_each_staged_fix_is_used_at_most_once():
    from agent.nodes.agentic_analyze import _match_staged_fix
    from agent.schemas import Issue

    issue = Issue(**_issue("Bug", 4))
    staged = [{"file": "demo.py", "line_start": 4, "line_end": 4}]
    assert _match_staged_fix(issue, staged, set()) == 0
    assert _match_staged_fix(issue, staged, {0}) is None


def _file_diff(path, body_chars):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+{'x' * body_chars}\n"


def test_fit_diff_sends_code_before_config_when_over_limit():
    """Regression: the diff was cut at a fixed 8000 chars, and git orders
    .github/ first, so a PR's code changes never reached the model."""
    from agent.nodes.agentic_analyze import _fit_diff

    diff = (
        _file_diff(".github/workflows/a.yml", 5000)
        + _file_diff(".github/workflows/b.yml", 5000)
        + _file_diff("agent/core.py", 3000)
    )
    text, omitted = _fit_diff(diff, 9000)

    assert "agent/core.py" in text and "x" * 3000 in text
    assert len(text) <= 9000
    assert omitted == [".github/workflows/b.yml"]


def test_fit_diff_under_limit_is_unchanged():
    from agent.nodes.agentic_analyze import _fit_diff

    diff = _file_diff("a.py", 100)
    assert _fit_diff(diff, 10_000) == (diff, [])


def test_fit_diff_sends_head_of_a_single_oversized_file():
    from agent.nodes.agentic_analyze import _fit_diff

    text, omitted = _fit_diff(_file_diff("big.py", 50_000), 2000)
    assert len(text) == 2000
    assert omitted == ["big.py (diff cut off partway)"]


def test_prompt_lists_omitted_files_for_read_file(monkeypatch):
    from agent.nodes.agentic_analyze import _build_user_prompt

    monkeypatch.setenv("MAX_DIFF_CHARS", "6000")
    diff = _file_diff("agent/core.py", 3000) + _file_diff("docs/guide.yml", 5000)
    prompt = _build_user_prompt(AgentState(diff=diff, changed_files=["agent/core.py"]))

    assert "x" * 3000 in prompt
    assert "## Diff truncated" in prompt
    assert "- docs/guide.yml" in prompt
