"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { SEVERITIES, FindingCounts, SeverityBadge, StatusBadge, type Severity } from "@/components/badges";
import { ErrorBox, LoadingRows } from "@/components/states";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { Schemas } from "@/lib/api/client";
import { useReview } from "@/lib/api/hooks";
import { cn } from "@/lib/utils";
import { timeAgo } from "@/lib/time";

type Finding = Schemas["FindingOut"];

function where(f: Finding): string {
  if (f.line == null) return "whole file";
  if (f.end_line && f.end_line !== f.line) return `lines ${f.line}–${f.end_line}`;
  return `line ${f.line}`;
}

function FindingCard({ finding }: { finding: Finding }) {
  return (
    <li className="space-y-2 rounded-lg border p-3" data-testid="finding">
      <div className="flex flex-wrap items-center gap-2">
        <SeverityBadge severity={finding.severity} />
        <span className="text-xs text-muted-foreground">
          {finding.category} · {where(finding)}
        </span>
      </div>
      <p className="font-medium">{finding.title}</p>
      {/* The model's text is shown as plain text, never as HTML or Markdown. */}
      {finding.body && <p className="whitespace-pre-wrap text-sm text-muted-foreground">{finding.body}</p>}
      {finding.suggestion != null && (
        <div>
          <p className="mb-1 text-xs text-muted-foreground">Suggested change</p>
          <pre className="overflow-x-auto rounded-md bg-muted p-3 font-mono text-xs">
            <code>{finding.suggestion}</code>
          </pre>
        </div>
      )}
    </li>
  );
}

function FileSection({ file, filter }: { file: Schemas["ReviewFileOut"]; filter: Severity | "all" }) {
  const findings = file.findings.filter((f) => filter === "all" || f.severity === filter);
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2 font-mono text-sm">
          {file.path}
          {file.status !== "completed" && <Badge variant="outline">{file.status}</Badge>}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {file.summary && <p className="text-sm">{file.summary}</p>}
        {file.error && <p className="text-sm text-muted-foreground">{file.error}</p>}
        {findings.length > 0 ? (
          <ul className="space-y-3">
            {findings.map((finding, i) => (
              <FindingCard key={i} finding={finding} />
            ))}
          </ul>
        ) : (
          file.status === "completed" && (
            <p className="text-sm text-muted-foreground">
              {file.findings.length === 0 ? "No findings in this file." : "No findings match this filter."}
            </p>
          )
        )}
      </CardContent>
    </Card>
  );
}

export default function ReviewPage() {
  const id = Number(useParams<{ id: string }>().id);
  const review = useReview(id);
  const [filter, setFilter] = useState<Severity | "all">("all");

  if (review.isPending) return <LoadingRows />;
  if (review.isError) return <ErrorBox error={review.error} retry={() => review.refetch()} />;

  const data = review.data;
  const total = SEVERITIES.reduce((n, s) => n + (data.findings[s] ?? 0), 0);
  return (
    <div className="space-y-6">
      <div className="space-y-2">
        <p className="text-sm text-muted-foreground">
          <Link href="/" className="hover:underline">
            Repositories
          </Link>{" "}
          /{" "}
          <Link href={`/repos/${data.repository_id}`} className="hover:underline">
            {data.repository}
          </Link>{" "}
          /
        </p>
        <h1 className="text-2xl font-semibold">
          #{data.pr_number} {data.pr_title}
        </h1>
        <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
          <StatusBadge status={data.status} />
          {data.base_sha && <Badge variant="outline">Incremental</Badge>}
          <span className="font-mono">{data.head_sha?.slice(0, 7)}</span>
          <span>· {timeAgo(data.received_at)}</span>
          {data.review_url && (
            <a className="underline" href={data.review_url} target="_blank" rel="noreferrer">
              View on GitHub
            </a>
          )}
        </div>
        {data.error && (
          <p role="alert" className="text-sm text-red-600">
            {data.error}
          </p>
        )}
        {data.notes && <p className="text-sm text-muted-foreground">{data.notes}</p>}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <FindingCounts counts={data.findings} />
        {total > 0 && (
          <div className="ml-auto flex gap-1" role="group" aria-label="Filter by severity">
            {(["all", ...SEVERITIES] as const).map((option) => (
              <button
                key={option}
                type="button"
                aria-pressed={filter === option}
                onClick={() => setFilter(option)}
                className={cn(
                  "rounded-full border px-3 py-1 text-xs capitalize",
                  filter === option ? "bg-primary text-primary-foreground" : "hover:bg-muted",
                )}
              >
                {option}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="space-y-4">
        {data.files.length === 0 ? (
          <p className="text-sm text-muted-foreground">No files were reviewed.</p>
        ) : (
          data.files.map((file) => <FileSection key={file.id} file={file} filter={filter} />)
        )}
      </div>
    </div>
  );
}
