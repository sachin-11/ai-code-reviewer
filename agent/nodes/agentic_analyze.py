import json
import logging
import os
import re

from agent import github_client, memory_store
from agent.fingerprint import fingerprint as compute_fingerprint
from agent.github_client import ALLOWED_EXTENSIONS
from agent.llm_client import (
    claude_request_kwargs,
    claude_text,
    extract_json,
    get_anthropic_client,
    get_openai_client,
    resolve_model,
    using_anthropic,
)
from agent.llm_cost import cost_from_response
from agent.schemas import AgentState, Issue, Patch
from agent.tools.agent_tools import TOOL_SCHEMAS, build_tool_dispatch

logger = logging.getLogger(__name__)

MODEL = resolve_model("gpt-4o")
TEMPERATURE = 0.1
MAX_ITERATIONS = 8

# Defense in depth alongside MAX_ITERATIONS: bounds spend on a single review
# directly (a huge diff or a chatty tool-calling loop can burn far more per
# iteration than a typical review), independent of the global daily cap in
# service/jobs.py, which only bounds spend *across* reviews.
MAX_COST_PER_REVIEW_USD = float(os.environ.get("MAX_COST_PER_REVIEW_USD", "0.50"))

SYSTEM_PROMPT = (
    "You are a senior security-focused code reviewer investigating a pull "
    "request diff. You have tools to search the codebase for similar "
    "patterns, read files, run tests, check past similar bugs, look up "
    "known CVEs, check this file's owner and their past dismissal notes, "
    "semantically search past issues you've found across PRs (even ones "
    "worded differently), stage fixes, and post comments. Use them as "
    "needed before concluding. If check_author_style shows the owner has "
    "repeatedly dismissed a category of finding, weigh that when deciding "
    "whether to report a similar one again.\n\n"
    "When you are done investigating, respond with ONLY a JSON object (no "
    "tool calls, no markdown) of the form:\n"
    '{"issues": [{"file": ..., "line_start": ..., "line_end": ..., '
    '"severity": "critical|high|medium|low", "category": "security|bug|'
    'performance|style", "title": ..., "description": ..., "suggestion": '
    '..., "confidence": 0-1, "fixable": true|false}], "fixed_issue_indexes": '
    '[indexes into "issues" for which you successfully called apply_fix and '
    "it was staged]}"
)


# Characters of diff sent in the first prompt. Was a hardcoded 8000, which
# silently cut most PRs down to their first few files -- and since git orders
# files alphabetically, .github/ config came first and the code changes were
# never seen. Override with MAX_DIFF_CHARS.
DEFAULT_MAX_DIFF_CHARS = 100_000


def _max_diff_chars() -> int:
    try:
        return max(1000, int(os.environ.get("MAX_DIFF_CHARS", DEFAULT_MAX_DIFF_CHARS)))
    except ValueError:
        return DEFAULT_MAX_DIFF_CHARS


# Marks an omitted-list entry for a file whose diff was sent only in part.
TRUNCATED_SUFFIX = " (diff cut off partway)"

_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def _split_diff_by_file(diff: str) -> list[tuple[str, str]]:
    """[(path, chunk)] in diff order; text before the first header is dropped."""
    chunks: list[tuple[str, list[str]]] = []
    for line in diff.splitlines(keepends=True):
        match = _DIFF_HEADER.match(line.rstrip("\r\n"))
        if match:
            chunks.append((match.group(2), [line]))
        elif chunks:
            chunks[-1][1].append(line)
    return [(path, "".join(lines)) for path, lines in chunks]


def _fit_diff(diff: str, limit: int) -> tuple[str, list[str]]:
    """Fit the diff into `limit` characters, code files first.

    Returns (diff_text, omitted_paths). Whole files are kept or dropped, so
    the model never sees half a hunk; code files (the ones this reviewer
    analyzes) go before config/docs so a limit cuts those first. If even the
    first file doesn't fit on its own, its head is sent rather than nothing.
    """
    if len(diff) <= limit:
        return diff, []

    files = _split_diff_by_file(diff)
    if not files:
        return diff[:limit], []

    ordered = sorted(files, key=lambda item: not item[0].endswith(ALLOWED_EXTENSIONS))
    kept: list[str] = []
    omitted: list[str] = []
    used = 0
    for path, chunk in ordered:
        if used + len(chunk) <= limit:
            kept.append(chunk)
            used += len(chunk)
        elif not kept:
            kept.append(chunk[:limit])
            used = limit
            omitted.append(f"{path}{TRUNCATED_SUFFIX}")
        else:
            omitted.append(path)
    return "".join(kept), omitted


def _build_user_prompt(state: AgentState, fitted: tuple[str, list[str]] | None = None) -> str:
    files_list = "\n".join(f"- {f}" for f in state.changed_files) or "(none)"
    diff_text, omitted = fitted if fitted is not None else _fit_diff(state.diff, _max_diff_chars())
    if omitted:
        logger.warning("diff over the size limit; omitted %d file(s): %s", len(omitted), omitted)
    omitted_note = (
        "## Diff truncated\n"
        "The full diff was too large to include. These changed files are NOT "
        "shown above; use read_file on any you need to review:\n"
        + "\n".join(f"- {path}" for path in omitted)
        + "\n\n"
        if omitted
        else ""
    )
    return (
        f"## Diff\n{diff_text}\n\n"
        f"{omitted_note}"
        f"## Changed files\n{files_list}\n\n"
        "Investigate this change using your tools, then report your findings "
        "in the required JSON format."
    )


def _parse_final_response(content: str) -> tuple[list[dict], list[int]]:
    try:
        data = extract_json(content)
    except (json.JSONDecodeError, TypeError):
        return [], []
    if not isinstance(data, dict):
        return [], []

    issues = data.get("issues", [])
    if not isinstance(issues, list):
        issues = []

    fixed_indexes = data.get("fixed_issue_indexes", [])
    if not isinstance(fixed_indexes, list):
        fixed_indexes = []

    return issues, fixed_indexes


def _claude_tools() -> list[dict]:
    """TOOL_SCHEMAS are in OpenAI's function-calling shape; Claude takes the
    same JSON Schema under name/description/input_schema."""
    return [
        {
            "name": t["function"]["name"],
            "description": t["function"].get("description", ""),
            "input_schema": t["function"]["parameters"],
        }
        for t in TOOL_SCHEMAS
    ]


def _openai_step(client, messages: list) -> tuple[list[tuple[str, str, dict]], str, float]:
    """One OpenAI turn. Returns (tool_calls as (id, name, args), final_text, cost)
    and appends the assistant turn to messages when it called tools."""
    response = client.chat.completions.create(
        model=MODEL,
        temperature=TEMPERATURE,
        messages=messages,
        tools=TOOL_SCHEMAS,
    )
    cost = cost_from_response(MODEL, response)
    message = response.choices[0].message
    calls = []
    for call in message.tool_calls or []:
        try:
            args = json.loads(call.function.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        calls.append((call.id, call.function.name, args))
    if calls:
        messages.append(message.model_dump(exclude_none=True))
    return calls, message.content or "", cost


def _claude_step(client, messages: list, tools: list[dict]) -> tuple[list[tuple[str, str, dict]], str, float]:
    """One Claude turn; same contract as _openai_step."""
    kwargs = claude_request_kwargs(MODEL)
    create = client.beta.messages.create if "betas" in kwargs else client.messages.create
    response = create(
        system=SYSTEM_PROMPT,
        messages=messages,
        tools=tools,
        # Caches the growing prefix (tools, system, prior turns) so each loop
        # iteration only pays full price for what's new since the last one.
        cache_control={"type": "ephemeral"},
        **kwargs,
    )
    cost = cost_from_response(response.model, response)

    if response.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined the request ({response.stop_details})")

    calls = [
        (block.id, block.name, block.input if isinstance(block.input, dict) else {})
        for block in response.content
        if block.type == "tool_use"
    ]
    if response.stop_reason == "tool_use" and calls:
        # Pass the assistant content back unchanged (thinking blocks included).
        messages.append({"role": "assistant", "content": response.content})
        return calls, "", cost
    return [], claude_text(response), cost


# How far (in lines) a staged fix may sit from an issue's reported lines and
# still count as fixing it: models often report the line of the call while
# the fix's snippet starts a line or two earlier.
FIX_MATCH_LINE_TOLERANCE = 3


def _match_staged_fix(issue: Issue, staged_fixes: list[dict], used: set[int]) -> int | None:
    """Index of the staged fix that addresses this issue, or None.

    A file can carry several staged fixes (one per issue), so matching by
    file alone attaches the wrong fix -- and the same one to every issue in
    that file. Pick, among this file's unused fixes, the one whose snippet
    overlaps the issue's lines (or sits closest to them, within tolerance).
    If the file has exactly one unused fix and no line info to go on, use it.
    """
    candidates = [
        i for i, fix in enumerate(staged_fixes) if fix.get("file") == issue.file and i not in used
    ]
    if not candidates:
        return None

    def distance(i: int) -> int | None:
        fix = staged_fixes[i]
        start, end = fix.get("line_start"), fix.get("line_end")
        if start is None or end is None:
            return None
        if end < issue.line_start:
            return issue.line_start - end
        if start > issue.line_end:
            return start - issue.line_end
        return 0  # overlaps

    located = [(distance(i), i) for i in candidates if distance(i) is not None]
    if located:
        best_distance, best = min(located)
        if best_distance <= FIX_MATCH_LINE_TOLERANCE:
            return best
        return None

    return candidates[0] if len(candidates) == 1 else None


def _load_memory_and_scan_dismissals(pr_number: int) -> dict:
    memory = memory_store.load_memory()

    try:
        repo = github_client.get_repo()
        pr = repo.get_pull(pr_number)
        new_dismissals = memory_store.scan_for_new_dismissals(pr, memory)
        if new_dismissals:
            logger.info("recorded %d new dismissal(s) from reactions", new_dismissals)
            memory_store.save_memory(memory)
    except Exception as exc:
        logger.warning("could not scan for dismissals: %s", exc)

    return memory


def agentic_analyze_node(state: AgentState) -> AgentState:
    memory = _load_memory_and_scan_dismissals(state.pr_number)

    claude = using_anthropic()
    client = get_anthropic_client() if claude else get_openai_client()
    claude_tools = _claude_tools() if claude else []
    dispatch = build_tool_dispatch(
        state.workspace, state.pr_number, memory["author_notes"], state.repo_full_name,
        allow_code_execution=state.allow_code_execution,
    )

    fitted = _fit_diff(state.diff, _max_diff_chars())
    user_prompt = _build_user_prompt(state, fitted)
    diff_files_sent = [path for path, _ in _split_diff_by_file(fitted[0])]
    diff_files_omitted = fitted[1]

    if claude:
        # Claude takes the system prompt as a separate parameter.
        messages = [{"role": "user", "content": user_prompt}]
    else:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

    trajectory: list[dict] = []
    trajectory_fields = {"diff_files_sent": diff_files_sent, "diff_files_omitted": diff_files_omitted}

    staged_fixes: list[dict] = []
    issues_raw: list[dict] = []
    fixed_indexes: list[int] = []
    cost_usd = 0.0
    iteration_count = 0
    hit_max_iterations = False
    hit_cost_cap = False

    for _ in range(MAX_ITERATIONS):
        if cost_usd >= MAX_COST_PER_REVIEW_USD:
            hit_cost_cap = True
            logger.warning(
                "hit per-review cost cap ($%.2f) after %d iteration(s), stopping",
                MAX_COST_PER_REVIEW_USD, iteration_count,
            )
            break

        iteration_count += 1
        try:
            if claude:
                tool_calls, final_text, step_cost = _claude_step(client, messages, claude_tools)
            else:
                tool_calls, final_text, step_cost = _openai_step(client, messages)
        except Exception as exc:
            logger.error("LLM call failed: %s", exc)
            return state.model_copy(
                update={
                    "issues": [],
                    "patches": [],
                    "cost_usd": state.cost_usd + cost_usd,
                    "iteration_count": iteration_count,
                    "trajectory": trajectory,
                    **trajectory_fields,
                }
            )

        cost_usd += step_cost

        if not tool_calls:
            issues_raw, fixed_indexes = _parse_final_response(final_text)
            break

        tool_results = []
        for call_id, name, args in tool_calls:
            logger.info("tool call: %s(%s)", name, args)

            fn = dispatch.get(name)
            if fn is None:
                result = {"error": f"unknown tool {name}"}
            else:
                try:
                    result = fn(**args)
                except Exception as exc:
                    result = {"error": str(exc)}

            if name == "apply_fix" and isinstance(result, dict) and result.get("staged"):
                staged_fixes.append(result)

            trajectory.append(
                {
                    "iteration": iteration_count,
                    "tool": name,
                    "args": args,
                    "error": result.get("error") if isinstance(result, dict) else None,
                }
            )

            tool_results.append((call_id, json.dumps(result)[:4000]))

        if claude:
            # All results for one assistant turn go back in a single user message.
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": call_id, "content": content}
                        for call_id, content in tool_results
                    ],
                }
            )
        else:
            for call_id, content in tool_results:
                messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
    else:
        hit_max_iterations = True
        logger.warning("hit max iterations (%d) without a final answer", MAX_ITERATIONS)

    all_issues: list[Issue] = []
    for item in issues_raw:
        try:
            all_issues.append(Issue(**item))
        except Exception:
            continue

    patches: list[Patch] = []
    used_fixes: set[int] = set()
    for idx in fixed_indexes:
        if not isinstance(idx, int) or idx < 0 or idx >= len(all_issues):
            continue
        issue = all_issues[idx]
        fix_index = _match_staged_fix(issue, staged_fixes, used_fixes)
        if fix_index is None:
            continue
        used_fixes.add(fix_index)
        staged = staged_fixes[fix_index]
        patches.append(
            Patch(
                issue=issue,
                file=issue.file,
                original_snippet=staged["original_snippet"],
                fixed_snippet=staged["fixed_snippet"],
                commit_message=f"fix: {issue.title[:43]}",
            )
        )

    dismissed_fps = set(memory["dismissed_fingerprints"].keys())

    def _is_dismissed(issue: Issue) -> bool:
        return compute_fingerprint(issue.file, issue.category.value, issue.title) in dismissed_fps

    issues = [issue for issue in all_issues if not _is_dismissed(issue)]
    patches = [patch for patch in patches if not _is_dismissed(patch.issue)]

    skipped = len(all_issues) - len(issues)
    if skipped:
        logger.info("skipped %d previously-dismissed issue(s)", skipped)

    logger.info(
        "%d issue(s), %d staged patch(es), $%.4f, %d iteration(s)",
        len(issues), len(patches), cost_usd, iteration_count,
    )

    return state.model_copy(
        update={
            "issues": issues,
            "patches": patches,
            "cost_usd": state.cost_usd + cost_usd,
            "iteration_count": iteration_count,
            "hit_max_iterations": hit_max_iterations,
            "hit_cost_cap": hit_cost_cap,
            "trajectory": trajectory,
            **trajectory_fields,
            "unmatched_fix_count": len(staged_fixes) - len(used_fixes),
        }
    )
