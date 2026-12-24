const API_BASE_URL = process.env.API_BASE_URL || "http://localhost:8000";

export type Severity = "critical" | "high" | "medium" | "low";

export interface Review {
  id: number;
  repo_full_name: string;
  pr_number: number;
  head_sha: string;
  base_sha: string;
  issue_count: number;
  verified_patch_count: number;
  fix_pr_url: string | null;
  summary: string | null;
  cost_usd: number;
  trace_url: string | null;
  latency_seconds: number | null;
  iteration_count: number | null;
  hit_max_iterations: boolean;
  node_latencies: Record<string, number> | null;
  created_at: string;
  severity_breakdown: Partial<Record<Severity, number>>;
  // Online LLM-judge result; null when this review was never sampled.
  eval_judged: number | null;
  eval_valid: number | null;
}

export type Verdict = "valid" | "false_positive";

export interface ReviewIssue {
  id: number;
  file: string;
  line_start: number | null;
  category: string;
  severity: Severity;
  title: string;
  description: string | null;
  suggestion: string | null;
  confidence: number;
  fixable: boolean;
  dismissed: boolean;
  verdict: Verdict | null;
  verdict_reason: string | null;
}

export interface ReviewDetail extends Review {
  hit_cost_cap: boolean;
  issues: ReviewIssue[];
  eval_judged_at: string | null;
}

export type ExpectedStatus = "caught" | "missed";
export type ReportedStatus = "matches_expected" | "valid_extra" | "false_positive";

export interface OfflineEvalCase {
  name: string;
  file?: string;
  issues_found: number;
  caught: number;
  missed: number;
  valid_extra: number;
  false_positives: number;
  cost_usd: number;
  iterations: number;
  tool_calls: number;
  tools: string;
  trajectory_ok: boolean;
  failed_checks: string[];
  expected?: { description: string; status: ExpectedStatus }[];
  reported?: { title: string; severity: Severity; category: string; status: ReportedStatus }[];
}

export interface OfflineEvalRun {
  id: number;
  model: string | null;
  recall: number;
  false_positive_rate: number;
  expected_total: number;
  caught_total: number;
  reported_total: number;
  false_positive_total: number;
  cost_usd: number;
  passed: boolean;
  created_at: string;
  cases?: OfflineEvalCase[];
}

export interface CostSummary {
  review_count: number;
  total_cost_usd: number;
  avg_cost_per_pr_usd: number;
}

export interface FalsePositiveStats {
  total: number;
  dismissed: number;
  false_positive_rate: number;
}

export interface EvalQualitySummary {
  sample_count: number;
  total_judged: number;
  valid_rate: number | null;
}

export interface LatencySummary {
  review_count: number;
  avg_latency_seconds: number | null;
  max_latency_seconds: number | null;
  avg_iteration_count: number | null;
  max_iteration_count: number | null;
  hit_max_iterations_count: number;
  hit_max_iterations_rate: number | null;
}

async function fetchJson<T>(path: string): Promise<T> {
  const res = await fetch(`${API_BASE_URL}${path}`, { cache: "no-store" });
  if (!res.ok) {
    throw new Error(`API error ${res.status}: ${await res.text()}`);
  }
  return res.json() as Promise<T>;
}

export function getReviewHistory(repo: string, limit = 20): Promise<{ reviews: Review[] }> {
  return fetchJson(`/api/reviews?repo=${encodeURIComponent(repo)}&limit=${limit}`);
}

export function getReviewStats(repo: string): Promise<FalsePositiveStats> {
  return fetchJson(`/api/reviews/stats?repo=${encodeURIComponent(repo)}`);
}

export function getCostSummary(repo: string): Promise<CostSummary> {
  return fetchJson(`/api/reviews/cost?repo=${encodeURIComponent(repo)}`);
}

export function getKnownRepos(): Promise<{ repos: string[] }> {
  return fetchJson(`/api/reviews/repos`);
}

export function getEvalSummary(repo: string): Promise<EvalQualitySummary> {
  return fetchJson(`/api/reviews/eval?repo=${encodeURIComponent(repo)}`);
}

export function getLatencySummary(repo: string): Promise<LatencySummary> {
  return fetchJson(`/api/reviews/latency?repo=${encodeURIComponent(repo)}`);
}

export function getReviewDetail(id: string): Promise<ReviewDetail> {
  return fetchJson(`/api/reviews/${encodeURIComponent(id)}`);
}

// Null when the API has no benchmark endpoint or no run yet: the dashboard
// still renders, the benchmark parts just say so.
export async function getOfflineEvalRuns(limit = 10): Promise<OfflineEvalRun[] | null> {
  try {
    const data = await fetchJson<{ runs: OfflineEvalRun[] }>(`/api/eval/offline?limit=${limit}`);
    return data.runs;
  } catch {
    return null;
  }
}
