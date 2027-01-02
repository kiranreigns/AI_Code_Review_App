"use client";

import { Check, Copy, ExternalLink, FileCode } from "lucide-react";
import { useParams } from "next/navigation";
import { useState } from "react";
import { Crumbs } from "@/components/crumbs";
import { Logo } from "@/components/logo";
import { PageHeader } from "@/components/page-header";
import { SEVERITIES, FindingCounts, SeverityBadge, StatusBadge, type Severity } from "@/components/badges";
import { ErrorBox, LoadingRows } from "@/components/states";
import { Badge } from "@/components/ui/badge";
import { buttonVariants } from "@/components/ui/button";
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

/** The replacement code, drawn as the added side of a diff. */
function Suggestion({ code, line }: { code: string; line: number | null | undefined }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="overflow-hidden rounded-md border">
      <div className="flex items-center justify-between border-b bg-muted px-3 py-1">
        <p className="text-xs font-medium">Suggested change</p>
        <button
          type="button"
          onClick={() => navigator.clipboard?.writeText(code).then(() => setCopied(true))}
          className="flex items-center gap-1.5 rounded-sm text-xs text-muted-foreground hover:text-foreground"
        >
          {copied ? <Check className="animate-appear size-3.5 text-added" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre className="overflow-x-auto bg-added-background py-1.5 font-mono text-xs leading-5">
        <code className="block w-max min-w-full">
          {code.split("\n").map((text, i) => (
            <span key={i} className="flex">
              <span aria-hidden="true" className="w-12 shrink-0 pr-3 text-right text-muted-foreground select-none">
                {line != null ? line + i : ""}
              </span>
              <span aria-hidden="true" className="w-4 shrink-0 text-added select-none">
                +
              </span>
              <span className="pr-4 whitespace-pre">{text}</span>
            </span>
          ))}
        </code>
      </pre>
    </div>
  );
}

function FindingCard({ finding }: { finding: Finding }) {
  return (
    <li className="animate-appear overflow-hidden rounded-lg border transition-[border-color,box-shadow] duration-200 hover:border-brand/40 hover:shadow-lg hover:shadow-black/10" data-testid="finding">
      <div className="flex flex-wrap items-center gap-2 border-b bg-muted/50 px-3 py-2 text-xs">
        <Logo className="size-4" />
        <span className="font-medium">CodeHorse</span>
        <span className="text-muted-foreground">on {where(finding)}</span>
        <span className="ml-auto flex items-center gap-2">
          <span className="text-muted-foreground capitalize">{finding.category}</span>
          <SeverityBadge severity={finding.severity} />
        </span>
      </div>
      <div className="space-y-2.5 p-3">
        <p className="text-sm font-semibold">{finding.title}</p>
        {/* The model's text is shown as plain text, never as HTML or Markdown. */}
        {finding.body && <p className="max-w-prose text-sm whitespace-pre-wrap text-muted-foreground">{finding.body}</p>}
        {finding.suggestion != null && <Suggestion code={finding.suggestion} line={finding.line} />}
      </div>
    </li>
  );
}

function FileSection({ file, filter }: { file: Schemas["ReviewFileOut"]; filter: Severity | "all" }) {
  const findings = file.findings.filter((f) => filter === "all" || f.severity === filter);
  return (
    <section id={`file-${file.id}`} className="scroll-mt-16 rounded-lg border bg-card">
      <div className="flex flex-wrap items-center gap-2 border-b px-4 py-2.5">
        <FileCode className="size-4 text-muted-foreground" aria-hidden="true" />
        <h2 className="font-mono text-xs font-medium tracking-normal break-all">{file.path}</h2>
        {file.status !== "completed" && (
          <Badge variant="outline" className="rounded-md">
            {file.status}
          </Badge>
        )}
      </div>
      <div className="space-y-3 p-4">
        {file.summary && <p className="text-sm">{file.summary}</p>}
        {file.error && <p className="text-sm text-muted-foreground">{file.error}</p>}
        {findings.length > 0 ? (
          <ul className="space-y-3">
            {findings.map((finding) => (
              <FindingCard key={`${finding.line}-${finding.title}`} finding={finding} />
            ))}
          </ul>
        ) : (
          file.status === "completed" && (
            <p className="text-sm text-muted-foreground">
              {file.findings.length === 0 ? "No findings in this file." : "No findings match this filter."}
            </p>
          )
        )}
      </div>
    </section>
  );
}

function FileNav({ files }: { files: Schemas["ReviewFileOut"][] }) {
  return (
    <nav aria-label="Files in this review" className="top-14 hidden self-start p-3 lg:sticky lg:block">
      <p className="px-2 pb-2 text-xs font-medium text-muted-foreground">
        {files.length} {files.length === 1 ? "file" : "files"}
      </p>
      <ul className="space-y-0.5">
        {files.map((file) => (
          <li key={file.id}>
            <a
              href={`#file-${file.id}`}
              title={file.path}
              className="flex items-center justify-between gap-2 rounded-md px-2 py-1.5 font-mono text-xs transition-colors hover:bg-muted"
            >
              <span className="truncate">{file.path.split("/").pop()}</span>
              <span className="text-muted-foreground tabular-nums">{file.findings.length || ""}</span>
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}

export default function ReviewPage() {
  const id = Number(useParams<{ id: string }>().id);
  const review = useReview(id);
  const [filter, setFilter] = useState<Severity | "all">("all");

  if (review.isPending || review.isError)
    return (
      <div className="p-6">
        {review.isPending ? <LoadingRows /> : <ErrorBox error={review.error} retry={() => review.refetch()} />}
      </div>
    );

  const data = review.data;
  const total = SEVERITIES.reduce((n, s) => n + (data.findings[s] ?? 0), 0);
  return (
    <>
      <PageHeader
        actions={
          data.review_url && (
            <a
              className={buttonVariants({ variant: "outline", size: "sm" })}
              href={data.review_url}
              target="_blank"
              rel="noreferrer"
            >
              View on GitHub
              <ExternalLink aria-hidden="true" />
            </a>
          )
        }
      >
        <Crumbs
          items={[
            { href: "/", label: "Repositories" },
            { href: `/repos/${data.repository_id}`, label: data.repository },
          ]}
        />
      </PageHeader>
      <div className="space-y-2 border-b px-4 py-4 sm:px-6">
        <h1 className="text-xl font-semibold">
          #{data.pr_number} {data.pr_title}
        </h1>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted-foreground">
          <StatusBadge status={data.status} />
          {data.base_sha && (
            <Badge variant="outline" className="rounded-md">
              Incremental
            </Badge>
          )}
          <span className="font-mono text-xs">{data.head_sha?.slice(0, 7)}</span>
          <span>{timeAgo(data.received_at)}</span>
        </div>
        {data.error && (
          <p role="alert" className="text-sm text-destructive">
            {data.error}
          </p>
        )}
        {data.notes && <p className="text-sm text-muted-foreground">{data.notes}</p>}
      </div>

      <div className="sticky top-0 z-10 flex min-h-12 flex-wrap items-center justify-between gap-3 border-b bg-background px-4 py-2 sm:px-6">
        <FindingCounts counts={data.findings} />
        {total > 0 && (
          <div className="flex flex-wrap rounded-md border p-0.5" role="group" aria-label="Filter by severity">
            {(["all", ...SEVERITIES] as const).map((option) => (
              <button
                key={option}
                type="button"
                aria-pressed={filter === option}
                onClick={() => setFilter(option)}
                className={cn(
                  "rounded-[5px] px-2.5 py-1 text-xs capitalize transition-colors",
                  filter === option ? "bg-muted font-medium" : "text-muted-foreground hover:text-foreground",
                )}
              >
                {option}
              </button>
            ))}
          </div>
        )}
      </div>

      {data.files.length === 0 ? (
        <p className="p-6 text-sm text-muted-foreground">No files were reviewed.</p>
      ) : (
        <div className="grid grid-cols-[minmax(0,1fr)] lg:grid-cols-[13rem_minmax(0,1fr)]">
          <FileNav files={data.files} />
          <div className="max-w-4xl space-y-4 p-4 sm:p-6 lg:border-l">
            {data.files.map((file) => (
              <FileSection key={file.id} file={file} filter={filter} />
            ))}
          </div>
        </div>
      )}
    </>
  );
}
