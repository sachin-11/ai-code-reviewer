from typing import Optional

HANDLED_PR_ACTIONS = {"opened", "synchronize", "reopened"}
FIX_PR_DECISIONS = {"approve", "reject"}


def parse_pull_request_event(payload: dict) -> Optional[dict]:
    if payload.get("action") not in HANDLED_PR_ACTIONS:
        return None

    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}

    # Read by service/jobs.py to decide whether this PR's code may be run
    # (tests, eslint). A head repo of None means the fork was deleted:
    # still not this repo's code.
    head_repo = (head.get("repo") or {}).get("full_name")
    return {
        "pr_number": pr.get("number"),
        "head_sha": head.get("sha"),
        "base_sha": base.get("sha"),
        "head_branch": head.get("ref"),
        "base_branch": base.get("ref"),
        "repo_full_name": repo.get("full_name"),
        "author_association": pr.get("author_association"),
        "is_fork": head_repo != repo.get("full_name"),
    }


def parse_review_comment_event(payload: dict) -> Optional[dict]:
    if payload.get("action") != "created":
        return None

    comment = payload.get("comment") or {}
    if comment.get("in_reply_to_id") is None:
        return None

    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    user = comment.get("user") or {}
    head = pr.get("head") or {}

    return {
        "pr_number": pr.get("number"),
        "comment_id": comment.get("id"),
        "comment_author": user.get("login"),
        "repo_full_name": repo.get("full_name"),
        "head_sha": head.get("sha"),
    }


def parse_fix_pr_comment_event(payload: dict) -> Optional[dict]:
    if payload.get("action") != "created":
        return None

    issue = payload.get("issue") or {}
    if "pull_request" not in issue:
        return None  # a comment on a plain issue, not a PR

    comment = payload.get("comment") or {}
    decision = (comment.get("body") or "").strip().lower()
    if decision not in FIX_PR_DECISIONS:
        return None

    user = comment.get("user") or {}
    repo = payload.get("repository") or {}

    return {
        "pr_number": issue.get("number"),
        "decision": decision,
        "comment_author": user.get("login"),
        "repo_full_name": repo.get("full_name"),
    }
