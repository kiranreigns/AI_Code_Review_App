import { Badge } from "@/components/ui/badge";
import type { Schemas } from "@/lib/api/client";
import { cn } from "@/lib/utils";

export const SEVERITIES = ["critical", "major", "minor", "nit"] as const;
export type Severity = (typeof SEVERITIES)[number];

const SEVERITY_STYLE: Record<Severity, string> = {
  critical: "bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300",
  major: "bg-orange-100 text-orange-800 dark:bg-orange-950 dark:text-orange-300",
  minor: "bg-yellow-100 text-yellow-800 dark:bg-yellow-950 dark:text-yellow-300",
  nit: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
};

export function SeverityBadge({ severity, count }: { severity: Severity; count?: number }) {
  return (
    <Badge variant="secondary" className={cn("border-transparent capitalize", SEVERITY_STYLE[severity])}>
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

const STATUS: Record<string, { label: string; style: string }> = {
  completed: { label: "Reviewed", style: "bg-green-100 text-green-800 dark:bg-green-950 dark:text-green-300" },
  partial: { label: "Partly reviewed", style: "bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300" },
  failed: { label: "Failed", style: "bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300" },
  pending: { label: "Queued", style: "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300" },
  running: { label: "In progress", style: "bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300" },
  cancelled: { label: "Cancelled", style: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300" },
};

export function StatusBadge({ status }: { status: string }) {
  const known = STATUS[status] ?? { label: status, style: STATUS.cancelled.style };
  return (
    <Badge variant="secondary" className={cn("border-transparent", known.style)}>
      {known.label}
    </Badge>
  );
}
