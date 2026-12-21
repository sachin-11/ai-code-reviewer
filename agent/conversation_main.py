import os
import sys
import traceback

from dotenv import load_dotenv

# Load .env before importing agent modules: their model constants are
# resolved at import time from the configured provider (LLM_PROVIDER /
# ANTHROPIC_API_KEY / OLLAMA_BASE_URL).
load_dotenv()

from agent.llm_client import has_llm_credentials
from agent.logging_config import configure_logging
from agent.nodes.conversation import handle_comment

REQUIRED_ENV_VARS = [
    "GITHUB_TOKEN",
    "REPO_FULL_NAME",
    "PR_NUMBER",
    "COMMENT_ID",
    "COMMENT_AUTHOR",
    "WORKSPACE",
]


def _check_env_vars() -> None:
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    # Any one LLM backend satisfies this (see agent/llm_client.py's provider()).
    if not has_llm_credentials():
        missing.append("ANTHROPIC_API_KEY (or OPENAI_API_KEY / OLLAMA_BASE_URL)")
    if missing:
        print(f"Missing required environment variable(s): {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    _check_env_vars()
    configure_logging()

    try:
        handle_comment(
            comment_id=int(os.environ["COMMENT_ID"]),
            comment_author=os.environ["COMMENT_AUTHOR"],
            pr_number=int(os.environ["PR_NUMBER"]),
            workspace=os.environ["WORKSPACE"],
        )
    except Exception:
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
