from agent.schemas import AgentState, Issue, Patch
from eval.trajectory_checks import (
    changed_line_ranges,
    check_changed_code_seen,
    check_distinct_patches,
    check_fixes_claimed,
    check_issues_on_changed_lines,
    check_known_tools,
    check_no_repeated_calls,
    check_within_budget,
    run_trajectory_checks,
    tool_sequence,
)

DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -10,3 +10,4 @@ def f():\n"
    " a\n"
    "+b\n"
    " c\n"
    " d\n"
    "@@ -50,0 +51,2 @@\n"
    "+e\n"
    "+f\n"
)


def _issue(title="Bug", line=11, file="app.py"):
    return Issue(
        file=file, line_start=line, line_end=line, severity="high", category="bug",
        title=title, description="d", suggestion="s", confidence=0.9,
    )


def _patch(issue, original="old", fixed="new"):
    return Patch(
        issue=issue, file=issue.file, original_snippet=original,
        fixed_snippet=fixed, commit_message="fix",
    )


def _step(tool, error=None, iteration=1, **args):
    return {"iteration": iteration, "tool": tool, "args": args, "error": error}


def test_changed_line_ranges_reads_new_side_of_each_hunk():
    assert changed_line_ranges(DIFF) == {"app.py": [(10, 13), (51, 52)]}


def test_clean_review_passes_every_check():
    issue = _issue()
    state = AgentState(
        diff=DIFF,
        changed_files=["app.py"],
        diff_files_sent=["app.py"],
        issues=[issue],
        patches=[_patch(issue)],
        trajectory=[_step("read_file", path="app.py"), _step("apply_fix", file="app.py")],
    )
    assert all(c.passed for c in run_trajectory_checks(state))


def test_code_file_cut_from_diff_and_never_read_fails():
    # PR #12: the diff was cut at 8000 chars, the model saw only the workflow
    # YAML, and reported "0 issues" on code it never looked at.
    state = AgentState(
        changed_files=[".github/workflows/ci.yml", "agent/llm_client.py", "README.md"],
        diff_files_sent=[".github/workflows/ci.yml"],
        diff_files_omitted=["agent/llm_client.py"],
    )
    result = check_changed_code_seen(state)
    assert not result.passed
    assert result.offenders == ["agent/llm_client.py"]


def test_code_file_cut_from_diff_but_read_with_tool_passes():
    state = AgentState(
        changed_files=["agent/llm_client.py"],
        diff_files_omitted=["agent/llm_client.py"],
        trajectory=[_step("read_file", path="./agent/llm_client.py")],
    )
    assert check_changed_code_seen(state).passed


def test_file_whose_diff_was_cut_partway_needs_a_read():
    # The first file alone was over the limit, so only its head was sent:
    # its header is in the sent diff, but most of its hunks are not.
    cut = AgentState(
        changed_files=["big.py"],
        diff_files_sent=["big.py"],
        diff_files_omitted=["big.py (diff cut off partway)"],
    )
    assert check_changed_code_seen(cut).offenders == ["big.py"]

    read = cut.model_copy(update={"trajectory": [_step("read_file", path="big.py")]})
    assert check_changed_code_seen(read).passed


def test_failed_read_does_not_count_as_seen():
    state = AgentState(
        changed_files=["a.py"],
        trajectory=[_step("read_file", error="not found", path="a.py")],
    )
    assert not check_changed_code_seen(state).passed


def test_issue_outside_changed_lines_fails_but_tolerance_applies():
    near = _issue("near hunk", line=8)  # 2 lines above the hunk at 10
    far = _issue("far away", line=30)
    other = _issue("other file", line=1, file="untouched.py")
    result = check_issues_on_changed_lines(AgentState(diff=DIFF, issues=[near, far, other]))
    assert not result.passed
    assert result.offenders == ["app.py:30", "untouched.py:1 (file not in diff)"]


def test_unclaimed_staged_fix_fails():
    assert check_fixes_claimed(AgentState(unmatched_fix_count=0)).passed
    assert not check_fixes_claimed(AgentState(unmatched_fix_count=2)).passed


def test_same_edit_attached_to_two_issues_fails():
    # PR #11: one guard was applied for four different issues.
    a, b = _issue("Missing guard", 11), _issue("SQL injection", 12)
    result = check_distinct_patches(AgentState(patches=[_patch(a), _patch(b)]))
    assert not result.passed
    assert len(result.offenders) == 1

    distinct = AgentState(patches=[_patch(a), _patch(b, original="other")])
    assert check_distinct_patches(distinct).passed


def test_identical_repeated_tool_call_fails_but_different_args_pass():
    looping = AgentState(
        trajectory=[_step("search_codebase", query="x"), _step("search_codebase", iteration=2, query="x")]
    )
    result = check_no_repeated_calls(looping)
    assert not result.passed
    assert result.offenders == ['search_codebase({"query": "x"}) x2']

    varied = AgentState(
        trajectory=[_step("search_codebase", query="x"), _step("search_codebase", query="y")]
    )
    assert check_no_repeated_calls(varied).passed


def test_unknown_tool_fails():
    state = AgentState(trajectory=[_step("delete_repo", error="unknown tool delete_repo")])
    result = check_known_tools(state)
    assert not result.passed
    assert result.offenders == ["delete_repo"]


def test_budget_exhaustion_fails():
    assert check_within_budget(AgentState()).passed
    result = check_within_budget(AgentState(hit_max_iterations=True, hit_cost_cap=True))
    assert not result.passed
    assert result.detail == "hit max iterations, hit cost cap"


def test_tool_sequence_collapses_consecutive_repeats():
    state = AgentState(
        trajectory=[_step("read_file"), _step("apply_fix"), _step("apply_fix"), _step("apply_fix"), _step("read_file")]
    )
    assert tool_sequence(state) == "read_file -> apply_fix x3 -> read_file"
    assert tool_sequence(AgentState()) == "(no tools)"


def test_verified_patch_with_nothing_run_fails_verify_ran():
    from eval.trajectory_checks import check_verify_ran

    checked = _patch(_issue("checked")).model_copy(update={"verified": True, "verify_ran": ["ruff"]})
    unchecked = _patch(_issue("unchecked")).model_copy(update={"verified": True, "verify_ran": []})
    rejected = _patch(_issue("rejected")).model_copy(update={"verified": False})

    assert check_verify_ran(AgentState()).passed  # verify didn't run: nothing to judge
    assert check_verify_ran(AgentState(verified_patches=[checked, rejected])).passed
    result = check_verify_ran(AgentState(verified_patches=[checked, unchecked]))
    assert not result.passed
    assert result.offenders == ["unchecked"]
