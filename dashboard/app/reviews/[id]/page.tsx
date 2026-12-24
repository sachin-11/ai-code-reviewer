import type { ReactNode } from "react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { getReviewDetail, type ReviewDetail, type ReviewIssue } from "@/lib/api";
import { StatTile } from "@/components/StatTile";
import { AvgIcon, CostIcon, EvalQualityIcon, ExternalLinkIcon, ReviewsIcon } from "@/components/icons";
import { SeverityBadges } from "@/components/SeverityBadges";
import {
  AccuracyMeter,
  accuracyTone,
  ConfidenceBar,
  formatPercent,
  SeverityPill,
  VerdictChip,
} from "@/components/EvalBits";

// The graph's own order, so the breakdown reads like the pipeline.
const NODE_ORDER = ["fetch", "analyze", "fix", "verify", "publish"];

function formatDateTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatSeconds(v: number | null): string {
  if (v === null) return "—";
  return v < 60 ? `${v.toFixed(1)}s` : `${(v / 60).toFixed(1)}m`;
}

function ExternalLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      className="inline-flex items-center gap-1 rounded-md border border-border px-2.5 py-1 text-xs font-medium text-ink-secondary transition-colors hover:border-series-1 hover:text-series-1"
    >
      {children}
      <ExternalLinkIcon />
    </a>
  );
}

function SectionLabel({ children }: { children: string }) {
  return (
    <h2 className="font-display text-[0.7rem] font-bold tracking-[0.14em] text-ink-muted uppercase">{children}</h2>
  );
}

function FindingCard({ issue, review }: { issue: ReviewIssue; review: ReviewDetail }) {
  const location = issue.line_start ? `${issue.file}:${issue.line_start}` : issue.file;
  const fileUrl =
    `https://github.com/${review.repo_full_name}/blob/${review.head_sha}/${issue.file}` +
    (issue.line_start ? `#L${issue.line_start}` : "");

  return (
    <article className="rounded-xl border border-border bg-surface p-4 shadow-card">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <SeverityPill severity={issue.severity} />
          <span className="rounded-md bg-plane px-1.5 py-0.5 text-xs font-medium text-ink-secondary capitalize">
            {issue.category}
          </span>
          <a
            href={fileUrl}
            target="_blank"
            rel="noreferrer"
            className="font-mono-data text-xs text-ink-secondary underline decoration-grid underline-offset-2 hover:text-series-1"
          >
            {location}
          </a>
        </div>
        <div className="flex items-center gap-1.5">
          {issue.dismissed && (
            <span className="rounded-full border border-border bg-plane px-2 py-0.5 text-xs font-semibold text-ink-secondary">
              Dismissed by reviewer
            </span>
          )}
          <VerdictChip verdict={issue.verdict} reason={issue.verdict_reason} />
        </div>
      </div>

      <h3 className="mt-2.5 text-[0.95rem] font-bold text-ink-primary">{issue.title}</h3>
      {issue.description && <p className="mt-1 text-sm leading-relaxed text-ink-secondary">{issue.description}</p>}
      {issue.suggestion && (
        <div className="mt-3 rounded-lg border border-grid bg-plane px-3 py-2">
          <p className="text-[0.7rem] font-bold tracking-wide text-ink-muted uppercase">Suggested fix</p>
          <p className="mt-0.5 text-sm text-ink-primary">{issue.suggestion}</p>
        </div>
      )}
      {issue.verdict_reason && (
        <p className="mt-3 text-xs text-ink-secondary">
          <span className="font-semibold text-ink-primary">Judge: </span>
          {issue.verdict_reason}
        </p>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-x-5 gap-y-1 border-t border-grid pt-3 text-xs text-ink-muted">
        <span className="flex items-center gap-2">
          Confidence <ConfidenceBar value={issue.confidence} />
        </span>
        <span>{issue.fixable ? "Auto-fixable" : "Needs a human fix"}</span>
      </div>
    </article>
  );
}

function NodeLatencies({ latencies }: { latencies: Record<string, number> }) {
  const rank = (node: string) => (NODE_ORDER.includes(node) ? NODE_ORDER.indexOf(node) : NODE_ORDER.length);
  const entries = Object.entries(latencies).sort(([a], [b]) => rank(a) - rank(b));
  const max = Math.max(...entries.map(([, s]) => s), 0.001);
  const total = entries.reduce((sum, [, s]) => sum + s, 0);

  return (
    <div className="rounded-xl border border-border bg-surface p-4 shadow-card">
      <ul className="space-y-2.5">
        {entries.map(([node, seconds]) => (
          <li
            key={node}
            className="grid grid-cols-[5.5rem_1fr_4rem] items-center gap-3"
            title={`${node}: ${seconds.toFixed(2)}s (${Math.round((seconds / total) * 100)}% of the run)`}
          >
            <span className="font-mono-data text-xs text-ink-secondary">{node}</span>
            <div className="h-2 rounded-full bg-grid">
              <div
                className="h-full rounded-full bg-series-1"
                style={{ width: `${Math.max((seconds / max) * 100, 1.5)}%` }}
              />
            </div>
            <span className="font-mono-data tabular text-right text-xs text-ink-primary">{formatSeconds(seconds)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export default async function ReviewDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (!/^\d+$/.test(id)) notFound();

  let review: ReviewDetail;
  try {
    review = await getReviewDetail(id);
  } catch (err) {
    if (err instanceof Error && err.message.startsWith("API error 404")) notFound();
    throw err;
  }

  const prUrl = `https://github.com/${review.repo_full_name}/pull/${review.pr_number}`;
  const judged = review.eval_judged !== null && review.eval_judged > 0;
  const rate = judged ? (review.eval_valid ?? 0) / (review.eval_judged ?? 1) : null;
  const falsePositives = review.issues.filter((i) => i.verdict === "false_positive").length;

  return (
    <main className="mx-auto max-w-5xl px-6 py-8">
      <Link
        href={`/?repo=${encodeURIComponent(review.repo_full_name)}`}
        className="text-xs font-medium text-ink-secondary hover:text-series-1"
      >
        ← Back to {review.repo_full_name}
      </Link>

      <div className="mt-3 flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="font-display text-2xl font-extrabold tracking-tight text-ink-primary">
            PR #{review.pr_number}
          </h1>
          <p className="mt-1 text-sm text-ink-secondary">
            Reviewed {formatDateTime(review.created_at)} ·{" "}
            <span className="font-mono-data text-xs">{review.head_sha.slice(0, 7)}</span>
          </p>
        </div>
        <div className="flex flex-wrap gap-1.5">
          <ExternalLink href={prUrl}>Pull request</ExternalLink>
          {review.fix_pr_url && <ExternalLink href={review.fix_pr_url}>Fix PR</ExternalLink>}
          {review.trace_url && <ExternalLink href={review.trace_url}>Trace</ExternalLink>}
        </div>
      </div>

      <section className="mt-6 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <StatTile
          label="Accuracy"
          value={rate === null ? "—" : formatPercent(rate)}
          icon={<EvalQualityIcon />}
          tone={rate === null ? "neutral" : accuracyTone(rate)}
          hint={
            judged
              ? `${review.eval_valid} of ${review.eval_judged} findings valid (LLM judge)`
              : "Not judged by the LLM judge yet"
          }
        />
        <StatTile
          label="Findings"
          value={String(review.issues.length)}
          icon={<ReviewsIcon />}
          hint={judged ? `${falsePositives} false positive${falsePositives === 1 ? "" : "s"}` : undefined}
        />
        <StatTile
          label="Verified fixes"
          value={String(review.verified_patch_count)}
          icon={<AvgIcon />}
          tone={review.verified_patch_count > 0 ? "good" : "neutral"}
          hint={review.fix_pr_url ? "Opened as a fix PR" : "No fix PR"}
        />
        <StatTile
          label="Cost · latency"
          value={`$${review.cost_usd.toFixed(3)}`}
          icon={<CostIcon />}
          hint={`${formatSeconds(review.latency_seconds)} · ${review.iteration_count ?? "?"} iterations${
            review.hit_max_iterations ? " (hit loop limit)" : ""
          }`}
        />
      </section>

      {judged && (
        <div className="mt-4 rounded-xl border border-border bg-surface px-4 py-3 shadow-card">
          <AccuracyMeter valid={review.eval_valid} judged={review.eval_judged} wide />
        </div>
      )}

      <section className="mt-8">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <SectionLabel>What it caught</SectionLabel>
          <SeverityBadges breakdown={review.severity_breakdown} />
        </div>
        {review.issues.length === 0 ? (
          <p className="mt-3 rounded-xl border border-dashed border-border bg-surface p-8 text-center text-sm text-ink-secondary">
            No issues found in this pull request.
          </p>
        ) : (
          <div className="mt-3 space-y-3">
            {review.issues.map((issue) => (
              <FindingCard key={issue.id} issue={issue} review={review} />
            ))}
          </div>
        )}
        {!judged && review.issues.length > 0 && (
          <p className="mt-3 text-xs text-ink-muted">
            Verdicts appear once the LLM judge grades this review: the worker samples{" "}
            <code className="font-mono-data">ONLINE_EVAL_SAMPLE_RATE</code> of reviews, and{" "}
            <code className="font-mono-data">python -m eval.backfill_online_eval --repo {review.repo_full_name}</code>{" "}
            grades the rest.
          </p>
        )}
      </section>

      {review.node_latencies && Object.keys(review.node_latencies).length > 0 && (
        <section className="mt-8">
          <SectionLabel>Where the time went</SectionLabel>
          <div className="mt-3">
            <NodeLatencies latencies={review.node_latencies} />
          </div>
        </section>
      )}
    </main>
  );
}
