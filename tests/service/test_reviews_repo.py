from datetime import datetime, timedelta, timezone

from service import reviews_repo
from service.db import init_schema

TEST_REPO = "org/pytest-test-repo"


def test_record_review_and_read_back(postgres_conn):
    init_schema()

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()

    issues = [
        {
            "fingerprint": "fp1",
            "file": "a.py",
            "category": "security",
            "severity": "critical",
            "title": "SQLi",
            "confidence": 0.95,
            "fixable": True,
        },
        {
            "fingerprint": "fp2",
            "file": "b.py",
            "category": "style",
            "severity": "low",
            "title": "unused import",
            "confidence": 0.7,
            "fixable": False,
        },
    ]

    review_id = reviews_repo.record_review(
        TEST_REPO, 42, "headsha", "basesha", issues, 1, "https://github.com/x/y/pull/9", None, cost_usd=0.05
    )
    assert isinstance(review_id, int)

    history = reviews_repo.get_review_history(TEST_REPO)
    assert len(history) == 1
    assert history[0]["pr_number"] == 42
    assert history[0]["issue_count"] == 2
    assert history[0]["severity_breakdown"] == {"critical": 1, "low": 1}

    stats = reviews_repo.get_false_positive_rate(TEST_REPO)
    assert stats == {"total": 2, "dismissed": 0, "false_positive_rate": 0.0}

    cost = reviews_repo.get_cost_summary(TEST_REPO)
    assert cost["review_count"] == 1
    assert abs(cost["total_cost_usd"] - 0.05) < 1e-9

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()


def test_unknown_repo_returns_empty_history(postgres_conn):
    init_schema()
    assert reviews_repo.get_review_history("org/does-not-exist-xyz") == []


def test_eval_samples_aggregate_valid_rate(postgres_conn):
    init_schema()

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()

    review_id = reviews_repo.record_review(TEST_REPO, 1, "h1", "b1", [], 0, None, None)

    reviews_repo.record_eval_sample(review_id, 4, 3, {"results": [{"title": "x", "status": "valid"}]})

    summary = reviews_repo.get_eval_quality_summary(TEST_REPO)
    assert summary["sample_count"] == 1
    assert summary["total_judged"] == 4
    assert abs(summary["valid_rate"] - 0.75) < 1e-9

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()


def test_eval_quality_summary_with_no_samples_has_no_rate(postgres_conn):
    init_schema()
    summary = reviews_repo.get_eval_quality_summary("org/no-eval-samples-xyz")
    assert summary == {"sample_count": 0, "total_judged": 0, "valid_rate": None}


def test_latency_summary_aggregates_across_reviews(postgres_conn):
    init_schema()

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()

    reviews_repo.record_review(
        TEST_REPO, 1, "h1", "b1", [], 0, None, None,
        latency_seconds=10.0, iteration_count=2, hit_max_iterations=False,
        node_latencies={"fetch": 1.0, "analyze": 8.0},
    )
    reviews_repo.record_review(
        TEST_REPO, 2, "h2", "b2", [], 0, None, None,
        latency_seconds=30.0, iteration_count=6, hit_max_iterations=True,
        node_latencies={"fetch": 1.0, "analyze": 28.0},
    )

    summary = reviews_repo.get_latency_summary(TEST_REPO)
    assert summary["review_count"] == 2
    assert abs(summary["avg_latency_seconds"] - 20.0) < 1e-9
    assert abs(summary["max_latency_seconds"] - 30.0) < 1e-9
    assert abs(summary["avg_iteration_count"] - 4.0) < 1e-9
    assert summary["max_iteration_count"] == 6
    assert summary["hit_max_iterations_count"] == 1
    assert abs(summary["hit_max_iterations_rate"] - 0.5) < 1e-9

    history = reviews_repo.get_review_history(TEST_REPO)
    by_pr = {r["pr_number"]: r for r in history}
    assert by_pr[1]["node_latencies"] == {"fetch": 1.0, "analyze": 8.0}
    assert by_pr[2]["hit_max_iterations"] is True

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()


def test_total_cost_since_sums_only_recent_reviews(postgres_conn):
    # get_total_cost_since is deliberately global (not repo-scoped) -- one
    # shared OpenAI bill across every repo this deployment reviews. So this
    # asserts on the *delta* it contributes, not an absolute total, since
    # the real Postgres this points at may already hold other repos' recent
    # reviews (it does, in local dev: this same DB has been exercised by
    # real end-to-end tests all session).
    init_schema()

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=1)

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()

    baseline = reviews_repo.get_total_cost_since(cutoff)

    reviews_repo.record_review(TEST_REPO, 1, "h1", "b1", [], 0, None, None, cost_usd=1.5)
    reviews_repo.record_review(TEST_REPO, 2, "h2", "b2", [], 0, None, None, cost_usd=2.0)

    with postgres_conn.cursor() as cur:
        cur.execute(
            "UPDATE reviews SET created_at = %s WHERE repo_full_name = %s AND pr_number = 1",
            (now - timedelta(days=2), TEST_REPO),
        )
    postgres_conn.commit()

    total = reviews_repo.get_total_cost_since(cutoff)
    assert abs((total - baseline) - 2.0) < 1e-9  # only the recent $2.0 review, not the 2-day-old $1.5 one

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    postgres_conn.commit()


def test_latency_summary_with_no_reviews_has_no_rate(postgres_conn):
    init_schema()
    summary = reviews_repo.get_latency_summary("org/no-latency-data-xyz")
    assert summary["review_count"] == 0
    assert summary["avg_latency_seconds"] is None
    assert summary["hit_max_iterations_rate"] is None


def _clear(conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM reviews WHERE repo_full_name = %s", (TEST_REPO,))
    conn.commit()


def _issue(title, severity="high", **extra):
    return {
        "fingerprint": f"fp-{title}", "file": "app.py", "category": "bug", "severity": severity,
        "title": title, "confidence": 0.9, "fixable": True, **extra,
    }


def test_review_detail_carries_findings_and_judge_verdicts(postgres_conn):
    init_schema()
    _clear(postgres_conn)
    review_id = reviews_repo.record_review(
        TEST_REPO, 7, "head", "base",
        [
            _issue("Low thing", "low"),
            _issue("SQL injection in login", "critical", line_start=12, description="f-string query", suggestion="bind params"),
        ],
        0, None, None,
    )
    reviews_repo.record_eval_sample(review_id, 2, 1, {"results": [
        # The judge's casing/spacing differs from the stored title: still matched.
        {"title": "sql  injection in LOGIN", "status": "valid", "reason": "user input reaches the query"},
        {"title": "Low thing", "status": "false_positive", "reason": "not a bug"},
    ]})

    detail = reviews_repo.get_review_detail(review_id)

    assert [i["title"] for i in detail["issues"]] == ["SQL injection in login", "Low thing"]  # by severity
    sqli = detail["issues"][0]
    assert (sqli["line_start"], sqli["description"], sqli["suggestion"]) == (12, "f-string query", "bind params")
    assert (sqli["verdict"], sqli["verdict_reason"]) == ("valid", "user input reaches the query")
    assert detail["issues"][1]["verdict"] == "false_positive"
    assert (detail["eval_judged"], detail["eval_valid"]) == (2, 1)
    assert detail["severity_breakdown"] == {"critical": 1, "low": 1}

    history = reviews_repo.get_review_history(TEST_REPO)
    assert (history[0]["eval_judged"], history[0]["eval_valid"]) == (2, 1)
    _clear(postgres_conn)


def test_unjudged_review_reads_as_not_judged_not_zero(postgres_conn):
    init_schema()
    _clear(postgres_conn)
    review_id = reviews_repo.record_review(TEST_REPO, 8, "h", "b", [_issue("x")], 0, None, None)

    assert reviews_repo.get_review_history(TEST_REPO)[0]["eval_judged"] is None
    detail = reviews_repo.get_review_detail(review_id)
    assert detail["eval_judged"] is None and detail["issues"][0]["verdict"] is None
    assert [r["id"] for r in reviews_repo.get_unjudged_reviews(TEST_REPO, 10)] == [review_id]
    _clear(postgres_conn)


def test_missing_review_detail_is_none(postgres_conn):
    init_schema()
    assert reviews_repo.get_review_detail(2_000_000_000) is None


def test_offline_eval_runs_newest_first_with_cases_only_on_newest(postgres_conn):
    init_schema()
    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM eval_runs WHERE model = 'pytest-model'")
    postgres_conn.commit()

    def run(recall):
        return {
            "model": "pytest-model", "recall": recall, "false_positive_rate": 0.1, "expected_total": 10,
            "caught_total": int(recall * 10), "reported_total": 10, "false_positive_total": 1,
            "cost_usd": 0.2, "passed": recall >= 0.7, "cases": [{"name": "sqli", "caught": 1, "missed": 0}],
        }

    older = reviews_repo.record_offline_eval_run(run(0.6))
    newer = reviews_repo.record_offline_eval_run(run(0.9))
    runs = [r for r in reviews_repo.get_offline_eval_runs(50) if r["model"] == "pytest-model"]

    assert [r["id"] for r in runs] == [newer, older]
    assert runs[0]["cases"] == [{"name": "sqli", "caught": 1, "missed": 0}]
    assert "cases" not in runs[1]

    with postgres_conn.cursor() as cur:
        cur.execute("DELETE FROM eval_runs WHERE model = 'pytest-model'")
    postgres_conn.commit()
