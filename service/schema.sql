CREATE TABLE IF NOT EXISTS reviews (
    id SERIAL PRIMARY KEY,
    repo_full_name TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    issue_count INTEGER NOT NULL DEFAULT 0,
    verified_patch_count INTEGER NOT NULL DEFAULT 0,
    fix_pr_url TEXT,
    summary TEXT,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    trace_url TEXT,
    latency_seconds DOUBLE PRECISION,
    iteration_count INTEGER,
    hit_max_iterations BOOLEAN NOT NULL DEFAULT FALSE,
    hit_cost_cap BOOLEAN NOT NULL DEFAULT FALSE,
    node_latencies JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Kept alongside the columns above so upgrading an existing database (where
-- CREATE TABLE IF NOT EXISTS above is a no-op) still gets the new columns.
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS trace_url TEXT;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS latency_seconds DOUBLE PRECISION;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS iteration_count INTEGER;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS hit_max_iterations BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS hit_cost_cap BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS node_latencies JSONB;

CREATE TABLE IF NOT EXISTS review_issues (
    id SERIAL PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    file TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    confidence REAL NOT NULL,
    fixable BOOLEAN NOT NULL,
    dismissed BOOLEAN NOT NULL DEFAULT FALSE
);

-- What the finding said, for the review detail page. Older rows have NULLs.
ALTER TABLE review_issues ADD COLUMN IF NOT EXISTS line_start INTEGER;
ALTER TABLE review_issues ADD COLUMN IF NOT EXISTS description TEXT;
ALTER TABLE review_issues ADD COLUMN IF NOT EXISTS suggestion TEXT;

CREATE TABLE IF NOT EXISTS eval_samples (
    id SERIAL PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    issues_judged INTEGER NOT NULL DEFAULT 0,
    issues_valid INTEGER NOT NULL DEFAULT 0,
    details JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per offline eval run against the golden dataset
-- (eval/run_offline_eval.py --save). Not repo-scoped: it grades the agent.
CREATE TABLE IF NOT EXISTS eval_runs (
    id SERIAL PRIMARY KEY,
    model TEXT,
    recall DOUBLE PRECISION NOT NULL,
    false_positive_rate DOUBLE PRECISION NOT NULL,
    expected_total INTEGER NOT NULL,
    caught_total INTEGER NOT NULL,
    reported_total INTEGER NOT NULL,
    false_positive_total INTEGER NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    passed BOOLEAN NOT NULL,
    cases JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_created_at ON eval_runs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_reviews_repo ON reviews (repo_full_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_reviews_created_at ON reviews (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_issues_review ON review_issues (review_id);
CREATE INDEX IF NOT EXISTS idx_eval_samples_review ON eval_samples (review_id);
