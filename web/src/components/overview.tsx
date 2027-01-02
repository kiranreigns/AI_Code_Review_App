"use client";

import { SEVERITIES } from "@/components/badges";
import { CountUp } from "@/components/count-up";
import type { Schemas } from "@/lib/api/client";
import { useUsage } from "@/lib/api/hooks";

function Stat({ label, value, note }: { label: string; value: number | undefined; note: string }) {
  return (
    <div className="bg-background px-4 py-4 sm:px-6">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1 h-9 text-3xl font-semibold tracking-tight tabular-nums">
        {value === undefined ? <span className="text-muted-foreground">–</span> : <CountUp value={value} />}
      </p>
      <p className="text-xs text-muted-foreground">{note}</p>
    </div>
  );
}

/** What has happened on this account lately, above its repositories. */
export function Overview({ accountId, repos }: { accountId: number; repos: Schemas["RepositoryOut"][] }) {
  const usage = useUsage(accountId, 30);
  const findings = usage.data && SEVERITIES.reduce((n, s) => n + (usage.data.findings[s] ?? 0), 0);
  const urgent = usage.data && (usage.data.findings.critical ?? 0) + (usage.data.findings.major ?? 0);
  return (
    <div className="grid grid-cols-2 gap-px border-b bg-border lg:grid-cols-4">
      <Stat label="Reviews" value={usage.data?.reviews} note="last 30 days" />
      <Stat label="Files reviewed" value={usage.data?.files_reviewed} note="last 30 days" />
      <Stat label="Findings" value={findings} note={urgent === undefined ? "last 30 days" : `${urgent} critical or major`} />
      <Stat label="Watching" value={repos.filter((r) => r.auto_review).length} note={`of ${repos.length} repositories`} />
    </div>
  );
}
