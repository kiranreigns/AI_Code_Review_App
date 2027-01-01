"use client";

import { useState, Suspense } from "react";
import { SEVERITIES, SeverityBadge } from "@/components/badges";
import { AccountPicker, useSelectedAccount } from "@/components/account-picker";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useAccounts, useUsage } from "@/lib/api/hooks";

const PERIODS = [7, 30, 90] as const;

function Tile({ label, value }: { label: string; value: number }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm font-normal text-muted-foreground">{label}</CardTitle>
      </CardHeader>
      <CardContent>
        <p className="text-3xl font-semibold tabular-nums" data-testid={`tile-${label.toLowerCase().replaceAll(" ", "-")}`}>
          {value}
        </p>
      </CardContent>
    </Card>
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
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">Usage</h1>
        <div className="flex flex-wrap items-center gap-4">
          <AccountPicker accounts={accounts.data} selected={account} />
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted-foreground">Period</span>
            <select
              className="h-8 rounded-lg border bg-background px-2 text-sm"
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
        </div>
      </div>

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
          <div className="flex flex-wrap gap-2">
            {SEVERITIES.map((s) => (
              <SeverityBadge key={s} severity={s} count={usage.data.findings[s] ?? 0} />
            ))}
          </div>
          {usage.data.repositories.length > 0 && (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Repository</TableHead>
                  <TableHead className="text-right">Reviews</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {usage.data.repositories.map((r) => (
                  <TableRow key={r.repository_id}>
                    <TableCell>{r.full_name}</TableCell>
                    <TableCell className="text-right tabular-nums">{r.reviews}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          <p className="text-xs text-muted-foreground">
            Counts cover the repositories you can open. Token use and cost are not measured yet.
          </p>
        </>
      )}
    </div>
  );
}

export default function Page() {
  return (
    <Suspense fallback={<LoadingRows />}>
      <Usage />
    </Suspense>
  );
}
