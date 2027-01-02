"use client";

import { useState, Suspense } from "react";
import { SEVERITIES, SEVERITY_FILL } from "@/components/badges";
import { CountUp } from "@/components/count-up";
import { PageHeader } from "@/components/page-header";
import { useSelectedAccount } from "@/components/account-picker";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { useAccounts, useUsage } from "@/lib/api/hooks";

const PERIODS = [7, 30, 90] as const;

function Tile({ label, value }: { label: string; value: number }) {
  return (
    <div className="rounded-lg border bg-card p-4">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p
        className="mt-2 text-3xl font-semibold tracking-tight tabular-nums"
        data-testid={`tile-${label.toLowerCase().replaceAll(" ", "-")}`}
      >
        <CountUp value={value} />
      </p>
    </div>
  );
}

/** A table row's share of the largest value. The number is always written beside it. */
function Share({ value, of, className }: { value: number; of: number; className: string }) {
  return (
    <div aria-hidden="true" className="h-1.5 rounded-full bg-muted">
      <div className={`animate-grow h-full rounded-full ${className}`} style={{ width: `${(value / Math.max(1, of)) * 100}%` }} />
    </div>
  );
}

function Usage() {
  const accounts = useAccounts();
  const account = useSelectedAccount(accounts.data);
  const [days, setDays] = useState<number>(30);
  const usage = useUsage(account?.id, days);

  if (accounts.isPending) return <LoadingRows />;
  if (accounts.isError) return <ErrorBox error={accounts.error} retry={() => accounts.refetch()} />;
  if (accounts.data.length === 0) return <EmptyState title="No usage yet">Usage appears once the app has reviewed a pull request.</EmptyState>;

  const totalFindings = usage.data ? SEVERITIES.reduce((n, s) => n + (usage.data.findings[s] ?? 0), 0) : 0;
  return (
    <>
      <PageHeader
        actions={
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted-foreground">Period</span>
            <select
              className="h-8 rounded-md border bg-card px-2 text-sm"
              value={days}
              onChange={(event) => setDays(Number(event.target.value))}
            >
              {PERIODS.map((p) => (
                <option key={p} value={p}>
                  Last {p} days
                </option>
              ))}
            </select>
          </label>
        }
      >
        <h1 className="text-base font-semibold">Usage</h1>
      </PageHeader>

      <div className="max-w-5xl space-y-4 p-4 sm:p-6">
        {usage.isPending ? (
          <LoadingRows />
        ) : usage.isError ? (
          <ErrorBox error={usage.error} retry={() => usage.refetch()} />
        ) : (
          <>
            <div className="grid gap-4 sm:grid-cols-3">
              <Tile label="Reviews" value={usage.data.reviews} />
              <Tile label="Files reviewed" value={usage.data.files_reviewed} />
              <Tile label="Findings" value={totalFindings} />
            </div>
            <div className="grid items-start gap-4 lg:grid-cols-2">
              <section className="rounded-lg border bg-card">
                <h2 className="border-b px-4 py-2.5 text-sm font-medium">Findings by severity</h2>
                <ul className="divide-y" key={days}>
                  {SEVERITIES.map((s) => (
                    <li key={s} className="grid grid-cols-[6rem_1fr_2.5rem] items-center gap-3 px-4 py-2.5 text-sm">
                      <span className="capitalize">{s}</span>
                      <Share
                        value={usage.data.findings[s] ?? 0}
                        of={Math.max(...SEVERITIES.map((x) => usage.data.findings[x] ?? 0))}
                        className={SEVERITY_FILL[s]}
                      />
                      <span className="text-right tabular-nums">{usage.data.findings[s] ?? 0}</span>
                    </li>
                  ))}
                </ul>
              </section>
              {usage.data.repositories.length > 0 && (
                <section className="rounded-lg border bg-card">
                  <h2 className="border-b px-4 py-2.5 text-sm font-medium">Reviews by repository</h2>
                  <ul className="divide-y" key={days}>
                    {usage.data.repositories.map((r) => (
                      <li key={r.repository_id} className="grid grid-cols-[minmax(0,10rem)_1fr_2.5rem] items-center gap-3 px-4 py-2.5 text-sm">
                        <span className="truncate">{r.full_name}</span>
                        <Share value={r.reviews} of={Math.max(...usage.data.repositories.map((x) => x.reviews))} className="bg-foreground" />
                        <span className="text-right tabular-nums">{r.reviews}</span>
                      </li>
                    ))}
                  </ul>
                </section>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              Counts cover the repositories you can open. Token use and cost are not measured yet.
            </p>
          </>
        )}
      </div>
    </>
  );
}

export default function Page() {
  return (
    <Suspense fallback={<LoadingRows />}>
      <Usage />
    </Suspense>
  );
}
