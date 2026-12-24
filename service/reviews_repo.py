from datetime import datetime
from typing import Optional

from psycopg.types.json import Jsonb

from service.db import get_connection


def record_review(
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    base_sha: str,
    issues: list[dict],
    verified_patch_count: int,
    fix_pr_url: Optional[str],
    summary: Optional[str],
    cost_usd: float = 0.0,
    trace_url: Optional[str] = None,
    latency_seconds: Optional[float] = None,
    iteration_count: Optional[int] = None,
    hit_max_iterations: bool = False,
    hit_cost_cap: bool = False,
    node_latencies: Optional[dict] = None,
) -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO reviews
                    (repo_full_name, pr_number, head_sha, base_sha, issue_count,
                     verified_patch_count, fix_pr_url, summary, cost_usd, trace_url,
                     latency_seconds, iteration_count, hit_max_iterations, hit_cost_cap,
                     node_latencies)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    repo_full_name,
                    pr_number,
                    head_sha,
                    base_sha,
                    len(issues),
                    verified_patch_count,
                    fix_pr_url,
                    summary,
                    cost_usd,
                    trace_url,
                    latency_seconds,
                    iteration_count,
                    hit_max_iterations,
                    hit_cost_cap,
                    Jsonb(node_latencies) if node_latencies else None,
                ),
            )
            review_id = cur.fetchone()["id"]

            for issue in issues:
                cur.execute(
                    """
                    INSERT INTO review_issues
                        (review_id, fingerprint, file, category, severity, title, confidence, fixable,
                         line_start, description, suggestion)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        review_id,
                        issue["fingerprint"],
                        issue["file"],
                        issue["category"],
                        issue["severity"],
                        issue["title"],
                        issue["confidence"],
                        issue["fixable"],
                        issue.get("line_start"),
                        issue.get("description"),
                        issue.get("suggestion"),
                    ),
                )
        conn.commit()

    return review_id


def get_known_repos() -> list[str]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT repo_full_name FROM reviews ORDER BY repo_full_name")
            return [row["repo_full_name"] for row in cur.fetchall()]


def get_review_history(repo_full_name: str, limit: int = 20) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, repo_full_name, pr_number, head_sha, base_sha, issue_count,
                       verified_patch_count, fix_pr_url, summary, cost_usd, trace_url,
                       latency_seconds, iteration_count, hit_max_iterations, hit_cost_cap,
                       node_latencies, created_at
                FROM reviews
                WHERE repo_full_name = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (repo_full_name, limit),
            )
            reviews = cur.fetchall()

            if not reviews:
                return []

            review_ids = [r["id"] for r in reviews]
            cur.execute(
                """
                SELECT review_id, severity, COUNT(*) AS count
                FROM review_issues
                WHERE review_id = ANY(%s)
                GROUP BY review_id, severity
                """,
                (review_ids,),
            )
            severity_rows = cur.fetchall()

            cur.execute(
                """
                SELECT review_id, SUM(issues_judged) AS judged, SUM(issues_valid) AS valid
                FROM eval_samples
                WHERE review_id = ANY(%s)
                GROUP BY review_id
                """,
                (review_ids,),
            )
            eval_by_review = {row["review_id"]: row for row in cur.fetchall()}

    severity_by_review: dict[int, dict[str, int]] = {}
    for row in severity_rows:
        severity_by_review.setdefault(row["review_id"], {})[row["severity"]] = row["count"]

    for review in reviews:
        review["severity_breakdown"] = severity_by_review.get(review["id"], {})
        judged = eval_by_review.get(review["id"])
        # None, not 0: "not judged" must not read as "0% accurate".
        review["eval_judged"] = int(judged["judged"]) if judged else None
        review["eval_valid"] = int(judged["valid"]) if judged else None

    return reviews


def _normalize_title(title: str) -> str:
    return " ".join((title or "").lower().split())


def get_review_detail(review_id: int) -> Optional[dict]:
    """One review with every finding and, where the online judge sampled
    it, that finding's verdict. None if there is no such review."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, repo_full_name, pr_number, head_sha, base_sha, issue_count,
                       verified_patch_count, fix_pr_url, summary, cost_usd, trace_url,
                       latency_seconds, iteration_count, hit_max_iterations, hit_cost_cap,
                       node_latencies, created_at
                FROM reviews
                WHERE id = %s
                """,
                (review_id,),
            )
            review = cur.fetchone()
            if review is None:
                return None

            cur.execute(
                """
                SELECT id, fingerprint, file, line_start, category, severity, title,
                       description, suggestion, confidence, fixable, dismissed
                FROM review_issues
                WHERE review_id = %s
                ORDER BY CASE severity
                    WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, id
                """,
                (review_id,),
            )
            issues = cur.fetchall()

            cur.execute(
                """
                SELECT issues_judged, issues_valid, details, created_at
                FROM eval_samples
                WHERE review_id = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (review_id,),
            )
            sample = cur.fetchone()

    # The judge answers per finding by title; match those back to the rows.
    verdicts: dict[str, dict] = {}
    for result in ((sample or {}).get("details") or {}).get("results", []):
        verdicts.setdefault(_normalize_title(result.get("title", "")), result)

    for issue in issues:
        verdict = verdicts.get(_normalize_title(issue["title"]))
        issue["verdict"] = verdict.get("status") if verdict else None
        issue["verdict_reason"] = verdict.get("reason") if verdict else None

    review["issues"] = issues
    review["severity_breakdown"] = {}
    for issue in issues:
        review["severity_breakdown"][issue["severity"]] = review["severity_breakdown"].get(issue["severity"], 0) + 1
    review["eval_judged"] = sample["issues_judged"] if sample else None
    review["eval_valid"] = sample["issues_valid"] if sample else None
    review["eval_judged_at"] = sample["created_at"] if sample else None
    return review


def get_unjudged_reviews(repo_full_name: str, limit: int) -> list[dict]:
    """Reviews with findings but no online-eval sample yet (for backfill)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT r.id, r.pr_number, r.base_sha, r.head_sha
                FROM reviews r
                WHERE r.repo_full_name = %s
                  AND r.issue_count > 0
                  AND NOT EXISTS (SELECT 1 FROM eval_samples es WHERE es.review_id = r.id)
                ORDER BY r.created_at DESC
                LIMIT %s
                """,
                (repo_full_name, limit),
            )
            return cur.fetchall()


def record_offline_eval_run(run: dict) -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO eval_runs
                    (model, recall, false_positive_rate, expected_total, caught_total,
                     reported_total, false_positive_total, cost_usd, passed, cases)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    run.get("model"),
                    run["recall"],
                    run["false_positive_rate"],
                    run["expected_total"],
                    run["caught_total"],
                    run["reported_total"],
                    run["false_positive_total"],
                    run.get("cost_usd", 0.0),
                    run["passed"],
                    Jsonb(run["cases"]),
                ),
            )
            run_id = cur.fetchone()["id"]
        conn.commit()
    return run_id


def get_offline_eval_runs(limit: int = 10) -> list[dict]:
    """Newest first; `cases` only on the newest, the rest are for the trend."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, model, recall, false_positive_rate, expected_total, caught_total,
                       reported_total, false_positive_total, cost_usd, passed, cases, created_at
                FROM eval_runs
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            runs = cur.fetchall()
    for run in runs[1:]:
        run.pop("cases", None)
    return runs


def get_false_positive_rate(repo_full_name: str) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE dismissed) AS dismissed
                FROM review_issues ri
                JOIN reviews r ON r.id = ri.review_id
                WHERE r.repo_full_name = %s
                """,
                (repo_full_name,),
            )
            row = cur.fetchone()

    total = row["total"] or 0
    dismissed = row["dismissed"] or 0
    rate = dismissed / total if total else 0.0

    return {"total": total, "dismissed": dismissed, "false_positive_rate": rate}


def record_eval_sample(review_id: int, issues_judged: int, issues_valid: int, details: dict) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO eval_samples (review_id, issues_judged, issues_valid, details)
            VALUES (%s, %s, %s, %s)
            """,
            (review_id, issues_judged, issues_valid, Jsonb(details)),
        )
        conn.commit()


def get_eval_quality_summary(repo_full_name: str) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS sample_count,
                       COALESCE(SUM(es.issues_judged), 0) AS total_judged,
                       COALESCE(SUM(es.issues_valid), 0) AS total_valid
                FROM eval_samples es
                JOIN reviews r ON r.id = es.review_id
                WHERE r.repo_full_name = %s
                """,
                (repo_full_name,),
            )
            row = cur.fetchone()

    sample_count = row["sample_count"] or 0
    total_judged = row["total_judged"] or 0
    total_valid = row["total_valid"] or 0
    valid_rate = total_valid / total_judged if total_judged else None

    return {"sample_count": sample_count, "total_judged": total_judged, "valid_rate": valid_rate}


def get_latency_summary(repo_full_name: str) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS review_count,
                       AVG(latency_seconds) AS avg_latency_seconds,
                       MAX(latency_seconds) AS max_latency_seconds,
                       AVG(iteration_count) AS avg_iteration_count,
                       MAX(iteration_count) AS max_iteration_count,
                       COUNT(*) FILTER (WHERE hit_max_iterations) AS hit_max_iterations_count
                FROM reviews
                WHERE repo_full_name = %s
                """,
                (repo_full_name,),
            )
            row = cur.fetchone()

    review_count = row["review_count"] or 0
    hit_max_count = row["hit_max_iterations_count"] or 0

    return {
        "review_count": review_count,
        "avg_latency_seconds": float(row["avg_latency_seconds"]) if row["avg_latency_seconds"] is not None else None,
        "max_latency_seconds": float(row["max_latency_seconds"]) if row["max_latency_seconds"] is not None else None,
        "avg_iteration_count": float(row["avg_iteration_count"]) if row["avg_iteration_count"] is not None else None,
        "max_iteration_count": row["max_iteration_count"],
        "hit_max_iterations_count": hit_max_count,
        "hit_max_iterations_rate": (hit_max_count / review_count) if review_count else None,
    }


def get_cost_summary(repo_full_name: str) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS review_count, COALESCE(SUM(cost_usd), 0) AS total_cost_usd,
                       COALESCE(AVG(cost_usd), 0) AS avg_cost_usd
                FROM reviews
                WHERE repo_full_name = %s
                """,
                (repo_full_name,),
            )
            row = cur.fetchone()

    return {
        "review_count": row["review_count"] or 0,
        "total_cost_usd": float(row["total_cost_usd"]),
        "avg_cost_per_pr_usd": float(row["avg_cost_usd"]),
    }


def get_total_cost_since(since: datetime) -> float:
    # Global (not repo-scoped): the OpenAI bill is one shared budget across
    # every repo this deployment reviews.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS total_cost_usd FROM reviews WHERE created_at >= %s",
                (since,),
            )
            row = cur.fetchone()

    return float(row["total_cost_usd"])
