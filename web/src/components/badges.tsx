import { Badge } from "@/components/ui/badge";
import type { Schemas } from "@/lib/api/client";
import { cn } from "@/lib/utils";

export const SEVERITIES = ["critical", "major", "minor", "nit"] as const;
export type Severity = (typeof SEVERITIES)[number];

export const SEVERITY_FILL: Record<Severity, string> = {
  critical: "bg-severity-critical",
  major: "bg-severity-major",
  minor: "bg-severity-minor",
  nit: "bg-severity-nit",
};

export function SeverityBadge({ severity, count }: { severity: Severity; count?: number }) {
  return (
    <Badge variant="outline" className="gap-1.5 rounded-md capitalize">
      <span aria-hidden="true" className={cn("size-1.5 rounded-full", SEVERITY_FILL[severity])} />
      {count !== undefined ? `${count} ${severity}` : severity}
    </Badge>
  );
}

/** The findings of a review as small badges: only the severities that have any. */
export function FindingCounts({ counts }: { counts: Schemas["ReviewSummaryOut"]["findings"] }) {
  const present = SEVERITIES.filter((s) => (counts[s] ?? 0) > 0);
  if (present.length === 0) return <span className="text-sm text-muted-foreground">No findings</span>;
  return (
    <span className="flex flex-wrap gap-1">
      {present.map((s) => (
        <SeverityBadge key={s} severity={s} count={counts[s]} />
      ))}
    </span>
  );
}

const STATUS: Record<string, { label: string; dot: string }> = {
  completed: { label: "Reviewed", dot: "bg-added" },
  partial: { label: "Partly reviewed", dot: "bg-severity-minor" },
  failed: { label: "Failed", dot: "bg-severity-critical" },
  pending: { label: "Queued", dot: "bg-muted-foreground" },
  running: { label: "In progress", dot: "bg-severity-major animate-pulse" },
  cancelled: { label: "Cancelled", dot: "bg-muted-foreground" },
};

export function StatusBadge({ status }: { status: string }) {
  const known = STATUS[status] ?? { label: status, dot: STATUS.cancelled.dot };
  return (
    <span className="inline-flex items-center gap-2 text-sm whitespace-nowrap">
      <span aria-hidden="true" className={cn("size-2 rounded-full", known.dot)} />
      {known.label}
    </span>
  );
}
