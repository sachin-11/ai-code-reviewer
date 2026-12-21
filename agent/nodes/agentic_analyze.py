import json
import logging
import os

from agent import github_client, memory_store
from agent.fingerprint import fingerprint as compute_fingerprint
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


def _build_user_prompt(state: AgentState) -> str:
    files_list = "\n".join(f"- {f}" for f in state.changed_files) or "(none)"
    return (
        f"## Diff\n{state.diff[:8000]}\n\n"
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
        state.workspace, state.pr_number, memory["author_notes"], state.repo_full_name
    )

    if claude:
        # Claude takes the system prompt as a separate parameter.
        messages = [{"role": "user", "content": _build_user_prompt(state)}]
    else:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(state)},
        ]

    staged_fixes: dict[str, dict] = {}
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
                staged_fixes[result["file"]] = result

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
    for idx in fixed_indexes:
        if not isinstance(idx, int) or idx < 0 or idx >= len(all_issues):
            continue
        issue = all_issues[idx]
        staged = staged_fixes.get(issue.file)
        if not staged:
            continue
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
        }
    )
