"""Trajectory checks: did the agent take sensible steps, not just reach a
good-looking answer?

The offline eval's judge scores the *outcome* (which issues were reported).
An agent can score well there while working badly -- reviewing a file it
never saw, staging one fix four times, looping on the same tool call. Each
check here is a pure function over the final AgentState, so it is cheap,
deterministic, and runs on any review: golden-dataset cases, a CI run, or a
replayed production state.

Every check returns a CheckResult; a review's trajectory passes when every
check passes.
"""

import json
import re
from dataclasses import dataclass, field

from agent.github_client import ALLOWED_EXTENSIONS
from agent.nodes.agentic_analyze import TRUNCATED_SUFFIX
from agent.schemas import AgentState

# An issue may point a few lines outside a hunk (the function header above
# a changed body, say) and still be about the change.
LINE_TOLERANCE = 3

_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    offenders: list = field(default_factory=list)


def changed_line_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """{path: [(first, last)]} of new-side line ranges covered by each hunk."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff.splitlines():
        header = _DIFF_HEADER.match(line)
        if header:
            current = header.group(2)
            ranges.setdefault(current, [])
            continue
        hunk = _HUNK_HEADER.match(line)
        if hunk and current is not None:
            start = int(hunk.group(1))
            count = int(hunk.group(2)) if hunk.group(2) is not None else 1
            if count:
                ranges[current].append((start, start + count - 1))
    return ranges


def check_changed_code_seen(state: AgentState) -> CheckResult:
    """Every changed code file reached the model: in the diff it was sent,
    or opened with read_file. A file in neither was never reviewed. A file
    whose diff was cut partway counts only if it was read in full."""
    read = {
        str(step.get("args", {}).get("path", "")).removeprefix("./")
        for step in state.trajectory
        if step.get("tool") == "read_file" and not step.get("error")
    }
    partial = {
        entry.removesuffix(TRUNCATED_SUFFIX)
        for entry in state.diff_files_omitted
        if entry.endswith(TRUNCATED_SUFFIX)
    }
    seen = (set(state.diff_files_sent) - partial) | read
    unseen = [
        path for path in state.changed_files
        if path.endswith(ALLOWED_EXTENSIONS) and path not in seen
    ]
    return CheckResult(
        "changed_code_seen",
        not unseen,
        f"{len(unseen)} changed code file(s) never reached the model" if unseen else "",
        unseen,
    )


def check_issues_on_changed_lines(state: AgentState) -> CheckResult:
    """Reported issues point at code the PR touched (within LINE_TOLERANCE).
    An issue on an untouched line is either a hallucinated location or a
    pre-existing problem the reviewer was told not to report."""
    ranges = changed_line_ranges(state.diff)
    off: list[str] = []
    for issue in state.issues:
        spans = ranges.get(issue.file)
        if spans is None:
            off.append(f"{issue.file}:{issue.line_start} (file not in diff)")
            continue
        if not any(
            first - LINE_TOLERANCE <= issue.line_start <= last + LINE_TOLERANCE
            for first, last in spans
        ):
            off.append(f"{issue.file}:{issue.line_start}")
    return CheckResult(
        "issues_on_changed_lines",
        not off,
        f"{len(off)} issue(s) outside the changed lines" if off else "",
        off,
    )


def check_fixes_claimed(state: AgentState) -> CheckResult:
    """Every apply_fix the agent staged was claimed by a reported issue.
    An unclaimed fix is wasted work at best, and at worst a change nobody
    can trace back to a finding."""
    n = state.unmatched_fix_count
    return CheckResult(
        "fixes_claimed",
        n == 0,
        f"{n} staged fix(es) not tied to any reported issue" if n else "",
    )


def check_distinct_patches(state: AgentState) -> CheckResult:
    """No two patches carry the same change. Two issues fixed by the same
    edit means fixes were matched to issues wrongly (PR #11: one guard
    applied four times because fixes were keyed by file)."""
    seen: dict[tuple, str] = {}
    dupes: list[str] = []
    for patch in state.patches:
        key = (patch.file, patch.original_snippet, patch.fixed_snippet)
        if key in seen:
            dupes.append(f"{patch.issue.title!r} duplicates {seen[key]!r}")
        else:
            seen[key] = patch.issue.title
    return CheckResult(
        "distinct_patches",
        not dupes,
        f"{len(dupes)} duplicate patch(es)" if dupes else "",
        dupes,
    )


def check_no_repeated_calls(state: AgentState) -> CheckResult:
    """The agent never made the exact same tool call twice: a repeat returns
    the same result, so it is a sign of looping rather than investigating."""
    counts: dict[str, int] = {}
    for step in state.trajectory:
        key = f"{step.get('tool')}({json.dumps(step.get('args', {}), sort_keys=True)})"
        counts[key] = counts.get(key, 0) + 1
    repeats = [f"{key} x{n}" for key, n in counts.items() if n > 1]
    return CheckResult(
        "no_repeated_calls",
        not repeats,
        f"{len(repeats)} tool call(s) repeated" if repeats else "",
        repeats,
    )


def check_known_tools(state: AgentState) -> CheckResult:
    """Every tool the agent called exists (no invented tool names)."""
    unknown = sorted(
        {
            step.get("tool")
            for step in state.trajectory
            if str(step.get("error", "")).startswith("unknown tool")
        }
    )
    return CheckResult(
        "known_tools",
        not unknown,
        f"called unknown tool(s): {unknown}" if unknown else "",
        unknown,
    )


def check_within_budget(state: AgentState) -> CheckResult:
    """The agent reached a final answer on its own, rather than being cut
    off by the iteration limit or the per-review cost cap."""
    reasons = []
    if state.hit_max_iterations:
        reasons.append("hit max iterations")
    if state.hit_cost_cap:
        reasons.append("hit cost cap")
    return CheckResult("within_budget", not reasons, ", ".join(reasons), reasons)


def check_verify_ran(state: AgentState) -> CheckResult:
    """Every patch marked verified was actually checked by something (a
    linter or tests). "Verified" with nothing run is how a broken fix ships
    looking green. Passes trivially when verify didn't run (offline eval)."""
    unchecked = [p.issue.title for p in state.verified_patches if p.verified and not p.verify_ran]
    return CheckResult(
        "verify_ran",
        not unchecked,
        f"{len(unchecked)} patch(es) 'verified' with no linter or tests run" if unchecked else "",
        unchecked,
    )


CHECKS = (
    check_changed_code_seen,
    check_issues_on_changed_lines,
    check_fixes_claimed,
    check_distinct_patches,
    check_no_repeated_calls,
    check_known_tools,
    check_within_budget,
    check_verify_ran,
)


def run_trajectory_checks(state: AgentState) -> list[CheckResult]:
    return [check(state) for check in CHECKS]


def tool_sequence(state: AgentState) -> str:
    """Compact human-readable trajectory, e.g. 'read_file -> apply_fix x2'."""
    names = [step.get("tool", "?") for step in state.trajectory]
    if not names:
        return "(no tools)"
    parts: list[str] = []
    for name in names:
        if parts and parts[-1].split(" x")[0] == name:
            base, _, n = parts[-1].partition(" x")
            parts[-1] = f"{base} x{int(n or 1) + 1}"
        else:
            parts.append(name)
    return " -> ".join(parts)
