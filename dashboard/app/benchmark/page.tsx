import Link from "next/link";
import { getOfflineEvalRuns, type OfflineEvalCase, type OfflineEvalRun } from "@/lib/api";
import { StatTile, type StatTone } from "@/components/StatTile";
import { CostIcon, EvalQualityIcon, FalsePositiveIcon, LoopLimitIcon } from "@/components/icons";
import { ExpectedChip, formatPercent, ReportedChip, ResultChip, SeverityPill } from "@/components/EvalBits";

// Same bar the CI eval gates on (eval/run_offline_eval.py PASS_THRESHOLD).
const PASS_THRESHOLD = 0.7;

function recallTone(recall: number): StatTone {
  if (recall >= 0.85) return "good";
  if (recall >= PASS_THRESHOLD) return "warning";
  return "critical";
}

// Lower is better.
function fpTone(rate: number): StatTone {
  if (rate < 0.1) return "good";
  if (rate < 0.25) return "warning";
  return "critical";
}

function formatDate(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

const ACRONYMS: Record<string, string> = { sql: "SQL", xss: "XSS", api: "API", fstring: "f-string" };

function humanize(name: string): string {
  const words = name
    .replace(/n_plus_one/g, "N+1")
    .split("_")
    .map((w) => ACRONYMS[w] ?? w);
  const text = words.join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function SectionLabel({ children }: { children: string }) {
  return (
    <h2 className="font-display text-[0.7rem] font-bold tracking-[0.14em] text-ink-muted uppercase">{children}</h2>
  );
}

function CaseRow({ c }: { c: OfflineEvalCase }) {
  const expectedTotal = c.caught + c.missed;
  const clean = expectedTotal === 0;
  const allCaught = c.missed === 0;

  return (
    <details className="group rounded-xl border border-border bg-surface shadow-card open:shadow-lifted">
      <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-6 gap-y-2 px-4 py-3 [&::-webkit-details-marker]:hidden">
        <span className="text-ink-muted transition-transform group-open:rotate-90" aria-hidden="true">
          ›
        </span>
        <div className="min-w-[12rem] flex-1">
          <p className="text-sm font-bold text-ink-primary">{humanize(c.name)}</p>
          {c.file && <p className="font-mono-data text-xs text-ink-muted">{c.file}</p>}
        </div>
        <div className="w-32 text-xs text-ink-secondary">
          {clean ? (
            <span title="A clean file: the right answer is no findings">clean code case</span>
          ) : (
            <>
              <span className="font-mono-data tabular font-semibold text-ink-primary">
                {c.caught}/{expectedTotal}
              </span>{" "}
              caught
            </>
          )}
        </div>
        <div className="w-28 text-xs text-ink-secondary">
          <span className="font-mono-data tabular font-semibold text-ink-primary">{c.false_positives}</span> false pos.
        </div>
        <div className="w-24">
          {clean ? (
            <ResultChip ok={c.false_positives === 0} okLabel="Correct" badLabel="Flagged" />
          ) : (
            <ResultChip ok={allCaught} okLabel="All caught" badLabel={`${c.missed} missed`} />
          )}
        </div>
      </summary>

      <div className="grid gap-4 border-t border-grid px-4 py-4 md:grid-cols-2">
        <div>
          <p className="text-[0.7rem] font-bold tracking-wide text-ink-muted uppercase">Planted bugs (expected)</p>
          {c.expected && c.expected.length > 0 ? (
            <ul className="mt-2 space-y-2">
              {c.expected.map((e, i) => (
                <li key={i} className="flex items-start justify-between gap-3 text-sm text-ink-primary">
                  <span>{e.description}</span>
                  <ExpectedChip caught={e.status === "caught"} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-2 text-sm text-ink-secondary">
              {clean ? "None: this file has no bug, so any finding is a false positive." : "Not recorded for this run."}
            </p>
          )}
        </div>
        <div>
          <p className="text-[0.7rem] font-bold tracking-wide text-ink-muted uppercase">What the reviewer reported</p>
          {c.reported && c.reported.length > 0 ? (
            <ul className="mt-2 space-y-2">
              {c.reported.map((r, i) => (
                <li key={i} className="flex items-start justify-between gap-3 text-sm text-ink-primary">
                  <span className="flex items-start gap-2">
                    <SeverityPill severity={r.severity} />
                    <span>{r.title}</span>
                  </span>
                  <ReportedChip status={r.status} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-2 text-sm text-ink-secondary">{c.issues_found === 0 ? "Nothing." : "Not recorded for this run."}</p>
          )}
        </div>
        <p className="text-xs text-ink-muted md:col-span-2">
          {c.iterations} iteration{c.iterations === 1 ? "" : "s"} · {c.tool_calls} tool call{c.tool_calls === 1 ? "" : "s"}
          {c.tools ? ` (${c.tools})` : ""} · ${c.cost_usd.toFixed(4)} · trajectory{" "}
          {c.trajectory_ok ? "ok" : `failed: ${c.failed_checks.join("; ")}`}
        </p>
      </div>
    </details>
  );
}

function EmptyState() {
  return (
    <div className="mt-6 rounded-xl border border-dashed border-border bg-surface p-10 text-center shadow-card">
      <p className="text-sm font-medium text-ink-primary">No benchmark run saved yet</p>
      <p className="mx-auto mt-2 max-w-xl text-xs leading-relaxed text-ink-muted">
        Run <code className="font-mono-data">python -m eval.run_offline_eval --save</code> with{" "}
        <code className="font-mono-data">DATABASE_URL</code> pointing at this service&apos;s Postgres, or add it as the{" "}
        <code className="font-mono-data">EVAL_DATABASE_URL</code> repository secret so the weekly CI eval saves every run.
      </p>
    </div>
  );
}

export default async function BenchmarkPage({ searchParams }: { searchParams: Promise<{ repo?: string }> }) {
  const repo = (await searchParams).repo?.trim() ?? "";
  const runs = await getOfflineEvalRuns(20);
  const latest: OfflineEvalRun | undefined = runs?.[0];
  const trend = (runs ?? []).map((r) => r.recall).reverse();

  return (
    <main className="mx-auto max-w-5xl px-6 py-8">
      <Link
        href={repo ? `/?repo=${encodeURIComponent(repo)}` : "/"}
        className="text-xs font-medium text-ink-secondary hover:text-series-1"
      >
        ← {repo ? `Back to ${repo}` : "Dashboard"}
      </Link>
      <div className="mt-3 flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="font-display text-2xl font-extrabold tracking-tight text-ink-primary">Benchmark</h1>
          <p className="mt-1 max-w-2xl text-sm leading-relaxed text-ink-secondary">
            Hand-written files with known, planted bugs (plus clean files that should get no findings). The reviewer
            reviews each one; an LLM judge then marks every planted bug caught or missed, and every extra finding valid
            or a false positive.
          </p>
        </div>
        {latest && (
          <div className="text-right text-xs text-ink-muted">
            <p>
              Run #{latest.id} · {formatDate(latest.created_at)}
            </p>
            {latest.model && <p className="font-mono-data">{latest.model}</p>}
            <p className="mt-1">
              <ResultChip ok={latest.passed} okLabel="Passed" badLabel="Failed" />{" "}
              <span className="ml-1">the {Math.round(PASS_THRESHOLD * 100)}% recall gate</span>
            </p>
          </div>
        )}
      </div>

      {!latest ? (
        <EmptyState />
      ) : (
        <>
          <section className="mt-6 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <StatTile
              label="Recall"
              value={formatPercent(latest.recall)}
              icon={<EvalQualityIcon />}
              tone={recallTone(latest.recall)}
              hint={`${latest.caught_total} of ${latest.expected_total} planted bugs caught`}
              sparklineValues={trend}
            />
            <StatTile
              label="False positive rate"
              value={formatPercent(latest.false_positive_rate)}
              icon={<FalsePositiveIcon />}
              tone={fpTone(latest.false_positive_rate)}
              hint={`${latest.false_positive_total} of ${latest.reported_total} findings wrong`}
            />
            <StatTile
              label="Cases"
              value={String(latest.cases?.length ?? 0)}
              icon={<LoopLimitIcon />}
              hint={`${latest.cases?.filter((c) => c.missed === 0 && c.false_positives === 0).length ?? 0} fully correct`}
            />
            <StatTile
              label="Run cost"
              value={`$${latest.cost_usd.toFixed(3)}`}
              icon={<CostIcon />}
              hint={runs && runs.length > 1 ? `${runs.length} runs recorded` : "First recorded run"}
            />
          </section>

          <section className="mt-8">
            <SectionLabel>Per case</SectionLabel>
            <p className="mt-1 text-xs text-ink-muted">Open a case to see each planted bug and what the reviewer said.</p>
            <div className="mt-3 space-y-2">
              {(latest.cases ?? []).map((c) => (
                <CaseRow key={c.name} c={c} />
              ))}
            </div>
          </section>

          {runs && runs.length > 1 && (
            <section className="mt-8">
              <SectionLabel>Run history</SectionLabel>
              <div className="mt-3 overflow-x-auto rounded-xl border border-border bg-surface shadow-card">
                <table className="w-full text-left text-sm">
                  <thead>
                    <tr className="border-b border-grid text-ink-muted">
                      {["Run", "Date", "Model", "Recall", "False pos.", "Result"].map((h) => (
                        <th key={h} className="font-display px-4 py-3 text-xs font-semibold uppercase tracking-wide">
                          {h}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {runs.map((r) => (
                      <tr key={r.id} className="border-b border-grid last:border-0">
                        <td className="font-mono-data px-4 py-2.5 text-ink-primary">#{r.id}</td>
                        <td className="px-4 py-2.5 text-ink-secondary">{formatDate(r.created_at)}</td>
                        <td className="font-mono-data px-4 py-2.5 text-xs text-ink-secondary">{r.model ?? "—"}</td>
                        <td className="font-mono-data tabular px-4 py-2.5 text-ink-primary">{formatPercent(r.recall)}</td>
                        <td className="font-mono-data tabular px-4 py-2.5 text-ink-primary">
                          {formatPercent(r.false_positive_rate)}
                        </td>
                        <td className="px-4 py-2.5">
                          <ResultChip ok={r.passed} okLabel="Passed" badLabel="Failed" />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      )}
    </main>
  );
}
