"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { FindingCounts, StatusBadge } from "@/components/badges";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import type { Schemas } from "@/lib/api/client";
import { useRepository, useReviews, useSetAutoReview } from "@/lib/api/hooks";
import { timeAgo } from "@/lib/time";

function ReviewRow({ review }: { review: Schemas["ReviewSummaryOut"] }) {
  return (
    <Card>
      <CardContent className="flex flex-wrap items-center justify-between gap-3 py-4">
        <div className="min-w-0 space-y-1">
          <Link href={`/reviews/${review.id}`} className="font-medium hover:underline">
            #{review.pr_number} {review.pr_title}
          </Link>
          <p className="text-xs text-muted-foreground">
            <span className="font-mono">{review.head_sha?.slice(0, 7)}</span>
            {review.sender && <> · by {review.sender}</>} · {timeAgo(review.received_at)}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {review.base_sha && <Badge variant="outline">Incremental</Badge>}
          <FindingCounts counts={review.findings} />
          <StatusBadge status={review.status} />
        </div>
      </CardContent>
    </Card>
  );
}

export default function RepositoryPage() {
  const id = Number(useParams<{ id: string }>().id);
  const repo = useRepository(id);
  const reviews = useReviews(id);
  const setAutoReview = useSetAutoReview();

  if (repo.isPending) return <LoadingRows />;
  if (repo.isError) return <ErrorBox error={repo.error} retry={() => repo.refetch()} />;

  const items = reviews.data?.pages.flat() ?? [];
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-sm text-muted-foreground">
            <Link href="/" className="hover:underline">
              Repositories
            </Link>{" "}
            /
          </p>
          <h1 className="text-2xl font-semibold">{repo.data.full_name}</h1>
        </div>
        <label className="flex items-center gap-2 text-sm">
          Automatic reviews
          <Switch
            checked={repo.data.auto_review}
            disabled={!repo.data.can_admin || setAutoReview.isPending}
            onCheckedChange={(checked) => setAutoReview.mutate({ id, autoReview: checked })}
          />
        </label>
      </div>
      {setAutoReview.isError && (
        <p role="alert" className="text-sm text-red-600">
          {setAutoReview.error.message}
        </p>
      )}
      {!repo.data.auto_review && (
        <p className="rounded-lg bg-amber-100 px-3 py-2 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">
          Automatic reviews are off. New pull requests in this repository are not reviewed.
        </p>
      )}

      {reviews.isPending ? (
        <LoadingRows />
      ) : reviews.isError ? (
        <ErrorBox error={reviews.error} retry={() => reviews.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState title="No reviews yet">Open a pull request in this repository and its review will appear here.</EmptyState>
      ) : (
        <div className="space-y-3">
          {items.map((review) => (
            <ReviewRow key={review.id} review={review} />
          ))}
          {reviews.hasNextPage && (
            <Button variant="outline" onClick={() => reviews.fetchNextPage()} disabled={reviews.isFetchingNextPage}>
              {reviews.isFetchingNextPage ? "Loading…" : "Show older reviews"}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
