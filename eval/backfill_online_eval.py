"""Judge past reviews that the online eval never sampled.

The worker judges only a sample of reviews (ONLINE_EVAL_SAMPLE_RATE, 15% by
default), so most reviews show no accuracy on the dashboard. This grades the
ones that were skipped, the same way the worker would have: the LLM judge
reads the PR diff and marks every finding valid or false positive.

    python -m eval.backfill_online_eval --repo owner/name [--limit 20]

Needs DATABASE_URL (the hosted service's Postgres), GitHub auth
(GITHUB_TOKEN or the GitHub App vars) and an LLM key, like the worker.
Each review costs one judge call.
"""

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# Before the agent imports, for the same reason as run_offline_eval.py:
# model names are resolved from the provider env vars at import time.
_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / "service" / ".env")

from agent import github_client  # noqa: E402
from agent.schemas import Issue  # noqa: E402
from eval.judge import judge_online_sample  # noqa: E402
from service import reviews_repo  # noqa: E402
from service.db import init_schema  # noqa: E402


def _diff_from_github(base_sha: str, head_sha: str) -> str:
    """The PR diff from GitHub's compare API, so no clone is needed."""
    comparison = github_client.get_repo().compare(base_sha, head_sha)
    parts = []
    for f in comparison.files:
        if f.patch:
            parts.append(f"diff --git a/{f.filename} b/{f.filename}\n--- a/{f.filename}\n+++ b/{f.filename}\n{f.patch}")
    return "\n".join(parts)


def _issues_for(review_id: int) -> list[Issue]:
    detail = reviews_repo.get_review_detail(review_id) or {"issues": []}
    issues = []
    for row in detail["issues"]:
        line = row.get("line_start") or 1
        issues.append(
            Issue(
                file=row["file"],
                line_start=line,
                line_end=line,
                severity=row["severity"],
                category=row["category"],
                title=row["title"][:80],
                # Older rows stored no description: the title is all there is.
                description=row.get("description") or row["title"],
                suggestion=row.get("suggestion") or "",
                confidence=row["confidence"],
                fixable=row["fixable"],
            )
        )
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name, as shown on the dashboard")
    parser.add_argument("--limit", type=int, default=20, help="most reviews to judge (default 20)")
    args = parser.parse_args(argv)

    if not os.environ.get("DATABASE_URL"):
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1

    os.environ["REPO_FULL_NAME"] = args.repo  # github_client routes by this
    init_schema()

    pending = reviews_repo.get_unjudged_reviews(args.repo, args.limit)
    if not pending:
        print(f"Every review of {args.repo} with findings is already judged.")
        return 0

    for review in pending:
        label = f"review {review['id']} (PR #{review['pr_number']})"
        try:
            issues = _issues_for(review["id"])
            diff = _diff_from_github(review["base_sha"], review["head_sha"])
            verdict = judge_online_sample(diff, issues)
            results = verdict.get("results", [])
            valid = sum(1 for r in results if r.get("status") == "valid")
            reviews_repo.record_eval_sample(review["id"], len(results), valid, verdict)
            print(f"{label}: {valid}/{len(results)} valid")
        except Exception as exc:  # noqa: BLE001 -- one bad review must not stop the rest
            print(f"{label}: skipped, {exc}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
