from agent.llm_client import CLAUDE_MODELS, complete, extract_json, using_anthropic
from agent.schemas import Issue

# Deliberately not resolve_model(): the judge must stay on a fixed, trusted
# model (never a local Ollama one) so scores are comparable across runs.
JUDGE_MODEL = CLAUDE_MODELS["gpt-4o"] if using_anthropic() else "gpt-4o"
JUDGE_TEMPERATURE = 0.0

OFFLINE_SYSTEM_PROMPT = (
    "You are an expert code review judge. You are given a code snippet, a "
    "list of EXPECTED issues a good reviewer should find, and a list of "
    "ACTUAL issues an AI reviewer actually reported. Your job is to grade "
    "the AI reviewer's output.\n\n"
    "For each EXPECTED issue, decide if any ACTUAL issue substantively "
    "covers it (same underlying problem, even if worded differently) -- "
    "mark it 'caught' or 'missed'.\n"
    "For each ACTUAL issue that does not correspond to an EXPECTED issue, "
    "decide if it is still a genuinely valid, well-grounded finding in the "
    "code ('valid_extra') or if it is incorrect, hallucinated, or not "
    "actually a problem in this code ('false_positive').\n\n"
    'Respond with ONLY a JSON object: {"expected_results": '
    '[{"description": ..., "status": "caught|missed"}], "actual_results": '
    '[{"title": ..., "status": "valid_extra|false_positive"}]}'
)

ONLINE_SYSTEM_PROMPT = (
    "You are an expert code review judge. You are given a code diff and a "
    "list of issues an AI reviewer reported about it. For each issue, "
    "decide whether it is a genuinely valid, well-grounded finding in the "
    "actual code shown, or whether it looks incorrect, hallucinated, or not "
    "actually a problem here.\n\n"
    'Respond with ONLY a JSON object: {"results": [{"title": ..., "status": '
    '"valid|false_positive", "reason": ...}]}'
)


def _format_actual_issues(issues: list[Issue]) -> str:
    lines = [f"- [{i.severity.value}/{i.category.value}] {i.title}: {i.description}" for i in issues]
    return "\n".join(lines) or "(none)"


def judge_offline_case(file_content: str, expected_issues: list[dict], actual_issues: list[Issue]) -> dict:
    expected_text = "\n".join(f"- {e['description']}" for e in expected_issues) or "(none)"
    user_prompt = (
        f"## Code\n{file_content}\n\n"
        f"## Expected issues\n{expected_text}\n\n"
        f"## Actual issues reported by the AI reviewer\n{_format_actual_issues(actual_issues)}"
    )

    raw, _ = complete(JUDGE_MODEL, OFFLINE_SYSTEM_PROMPT, user_prompt, JUDGE_TEMPERATURE, json_mode=True)
    return extract_json(raw)


def judge_online_sample(diff: str, actual_issues: list[Issue]) -> dict:
    if not actual_issues:
        return {"results": []}

    user_prompt = f"## Diff\n{diff[:6000]}\n\n## Issues reported\n{_format_actual_issues(actual_issues)}"

    raw, _ = complete(JUDGE_MODEL, ONLINE_SYSTEM_PROMPT, user_prompt, JUDGE_TEMPERATURE, json_mode=True)
    return extract_json(raw)
