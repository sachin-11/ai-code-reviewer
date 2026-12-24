import type { ReportedStatus, Severity, Verdict } from "@/lib/api";

export function formatPercent(v: number): string {
  return `${(v * 100).toFixed(1)}%`;
}

export type AccuracyTone = "good" | "warning" | "critical";

// Higher is better. Same cut-offs as the dashboard's eval-quality tile.
export function accuracyTone(rate: number): AccuracyTone {
  if (rate >= 0.85) return "good";
  if (rate >= 0.7) return "warning";
  return "critical";
}

const TONE_FILL: Record<AccuracyTone, string> = {
  good: "bg-status-good",
  warning: "bg-status-warning",
  critical: "bg-status-critical",
};

/** valid/judged as a number plus a thin meter. Not judged reads as "—". */
export function AccuracyMeter({
  valid,
  judged,
  wide = false,
}: {
  valid: number | null;
  judged: number | null;
  wide?: boolean;
}) {
  if (judged === null || valid === null || judged === 0) {
    return (
      <span className="text-xs text-ink-muted" title="The LLM judge has not graded this review">
        not judged
      </span>
    );
  }
  const rate = valid / judged;
  const tone = accuracyTone(rate);
  return (
    <div className={`flex items-center gap-2 ${wide ? "w-full" : ""}`} title={`${valid} of ${judged} findings judged valid`}>
      <div
        className={`h-1.5 overflow-hidden rounded-full bg-grid ${wide ? "flex-1" : "w-14"}`}
        role="meter"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(rate * 100)}
        aria-label="Accuracy"
      >
        <div className={`h-full rounded-full ${TONE_FILL[tone]}`} style={{ width: `${Math.max(rate * 100, 4)}%` }} />
      </div>
      <span className="font-mono-data tabular text-xs font-medium text-ink-primary">
        {Math.round(rate * 100)}%
      </span>
      <span className="font-mono-data tabular text-xs text-ink-muted">
        {valid}/{judged}
      </span>
    </div>
  );
}

function CheckGlyph() {
  return (
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 6 9 17l-5-5" />
    </svg>
  );
}

function CrossGlyph() {
  return (
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" aria-hidden="true">
      <path d="M18 6 6 18M6 6l12 12" />
    </svg>
  );
}

function DashGlyph() {
  return (
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" aria-hidden="true">
      <path d="M6 12h12" />
    </svg>
  );
}

type ChipKind = "good" | "critical" | "neutral";

// Tinted surface + status-colored glyph; the label stays in a text ink so
// it keeps text contrast (status hues are too light for small text).
const CHIP_STYLE: Record<ChipKind, string> = {
  good: "chip-good",
  critical: "chip-critical",
  neutral: "border-border bg-plane",
};

const GLYPH_STYLE: Record<ChipKind, string> = {
  good: "text-status-good",
  critical: "text-status-critical",
  neutral: "text-ink-muted",
};

function Chip({ kind, label, title }: { kind: ChipKind; label: string; title?: string }) {
  const glyph = kind === "good" ? <CheckGlyph /> : kind === "critical" ? <CrossGlyph /> : <DashGlyph />;
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-semibold whitespace-nowrap text-ink-primary ${CHIP_STYLE[kind]}`}
    >
      <span className={GLYPH_STYLE[kind]}>{glyph}</span>
      {label}
    </span>
  );
}

/** The online judge's call on one finding. Icon + label, never color alone. */
export function VerdictChip({ verdict, reason }: { verdict: Verdict | null; reason?: string | null }) {
  if (verdict === "valid") return <Chip kind="good" label="Valid" title={reason ?? undefined} />;
  if (verdict === "false_positive") return <Chip kind="critical" label="False positive" title={reason ?? undefined} />;
  return <Chip kind="neutral" label="Not judged" />;
}

export function ExpectedChip({ caught }: { caught: boolean }) {
  return caught ? <Chip kind="good" label="Caught" /> : <Chip kind="critical" label="Missed" />;
}

export function ResultChip({ ok, okLabel, badLabel }: { ok: boolean; okLabel: string; badLabel: string }) {
  return ok ? <Chip kind="good" label={okLabel} /> : <Chip kind="critical" label={badLabel} />;
}

export function ReportedChip({ status }: { status: ReportedStatus }) {
  if (status === "matches_expected") return <Chip kind="good" label="Expected" />;
  if (status === "valid_extra") return <Chip kind="good" label="Valid extra" />;
  return <Chip kind="critical" label="False positive" />;
}

const SEVERITY_STYLE: Record<Severity, { dot: string; label: string }> = {
  critical: { dot: "bg-status-critical", label: "Critical" },
  high: { dot: "bg-status-serious", label: "High" },
  medium: { dot: "bg-status-warning", label: "Medium" },
  low: { dot: "bg-status-good", label: "Low" },
};

export function SeverityPill({ severity }: { severity: Severity }) {
  const style = SEVERITY_STYLE[severity] ?? SEVERITY_STYLE.low;
  return (
    <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-ink-primary">
      <span className={`h-2 w-2 shrink-0 rounded-full ${style.dot}`} aria-hidden="true" />
      {style.label}
    </span>
  );
}

/** Model confidence: a magnitude, so one series hue, not a status color. */
export function ConfidenceBar({ value }: { value: number }) {
  return (
    <div className="flex items-center gap-2" title={`Model confidence ${Math.round(value * 100)}%`}>
      <div className="h-1 w-16 overflow-hidden rounded-full bg-grid">
        <div className="h-full rounded-full bg-series-1" style={{ width: `${Math.round(value * 100)}%` }} />
      </div>
      <span className="font-mono-data tabular text-xs text-ink-secondary">{Math.round(value * 100)}%</span>
    </div>
  );
}
