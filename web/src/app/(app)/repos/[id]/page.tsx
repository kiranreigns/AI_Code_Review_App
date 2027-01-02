"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { FindingCounts, StatusBadge } from "@/components/badges";
import { Crumbs } from "@/components/crumbs";
import { PageHeader } from "@/components/page-header";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { Schemas } from "@/lib/api/client";
import { useRepository, useReviews, useSetAutoReview } from "@/lib/api/hooks";
import { timeAgo } from "@/lib/time";

function ReviewRow({ review }: { review: Schemas["ReviewSummaryOut"] }) {
  return (
    <TableRow className="group relative">
      <TableCell className="w-full max-w-0 py-3 pl-4 sm:pl-6">
        <div className="flex items-center gap-2">
          <Link href={`/reviews/${review.id}`} className="truncate font-medium after:absolute after:inset-0 group-hover:underline">
            #{review.pr_number} {review.pr_title}
          </Link>
          {review.base_sha && (
            <Badge variant="outline" className="rounded-md">
              Incremental
            </Badge>
          )}
        </div>
        <p className="mt-0.5 flex gap-3 text-xs text-muted-foreground">
          <span className="font-mono">{review.head_sha?.slice(0, 7)}</span>
          {review.sender && <span>{review.sender}</span>}
        </p>
      </TableCell>
      <TableCell className="max-md:hidden">
        <div className="w-max">
          <FindingCounts counts={review.findings} />
        </div>
      </TableCell>
      <TableCell>
        <StatusBadge status={review.status} />
      </TableCell>
      <TableCell className="pr-4 text-right whitespace-nowrap text-muted-foreground max-sm:hidden sm:pr-6">
        {timeAgo(review.received_at)}
      </TableCell>
    </TableRow>
  );
}

export default function RepositoryPage() {
  const id = Number(useParams<{ id: string }>().id);
  const repo = useRepository(id);
  const reviews = useReviews(id);
  const setAutoReview = useSetAutoReview();

  if (repo.isPending || repo.isError)
    return (
      <div className="p-6">
        {repo.isPending ? <LoadingRows /> : <ErrorBox error={repo.error} retry={() => repo.refetch()} />}
      </div>
    );

  const items = reviews.data?.pages.flat() ?? [];
  return (
    <>
      <PageHeader
        actions={
          <label className="flex items-center gap-3 text-sm">
            Automatic reviews
            <Switch
              checked={repo.data.auto_review}
              disabled={!repo.data.can_admin || setAutoReview.isPending}
              onCheckedChange={(checked) => setAutoReview.mutate({ id, autoReview: checked })}
            />
          </label>
        }
      >
        <div className="flex flex-wrap items-center gap-2">
          <Crumbs items={[{ href: "/", label: "Repositories" }]} />
          <h1 className="text-base font-semibold break-all">{repo.data.full_name}</h1>
        </div>
      </PageHeader>
      {setAutoReview.isError && (
        <p role="alert" className="border-b px-4 py-2 text-sm text-destructive sm:px-6">
          {setAutoReview.error.message}
        </p>
      )}
      {!repo.data.auto_review && (
        <p className="animate-appear border-b bg-muted px-4 py-2 text-sm sm:px-6">
          Automatic reviews are off. New pull requests in this repository are not reviewed.
        </p>
      )}

      {reviews.isPending ? (
        <div className="p-6">
          <LoadingRows />
        </div>
      ) : reviews.isError ? (
        <div className="p-6">
          <ErrorBox error={reviews.error} retry={() => reviews.refetch()} />
        </div>
      ) : items.length === 0 ? (
        <div className="p-6">
          <EmptyState title="No reviews yet">Open a pull request in this repository and its review will appear here.</EmptyState>
        </div>
      ) : (
        <div className="animate-appear">
          <Table>
            <TableHeader>
              <TableRow className="text-xs hover:bg-transparent">
                <TableHead className="pl-4 sm:pl-6">Pull request</TableHead>
                <TableHead className="max-md:hidden">Findings</TableHead>
                <TableHead>Status</TableHead>
                <TableHead className="pr-4 text-right max-sm:hidden sm:pr-6">Received</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody className="border-b">
              {items.map((review) => (
                <ReviewRow key={review.id} review={review} />
              ))}
            </TableBody>
          </Table>
          {reviews.hasNextPage && (
            <div className="px-4 py-3 sm:px-6">
              <Button variant="outline" size="sm" onClick={() => reviews.fetchNextPage()} disabled={reviews.isFetchingNextPage}>
                {reviews.isFetchingNextPage ? "Loading…" : "Show older reviews"}
              </Button>
            </div>
          )}
        </div>
      )}
    </>
  );
}
