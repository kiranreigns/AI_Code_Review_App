"use client";

import Link from "next/link";
import { Suspense } from "react";
import { AccountPicker, installUrl, useSelectedAccount } from "@/components/account-picker";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { Schemas } from "@/lib/api/client";
import { useAccounts, useRepositories, useSetAutoReview } from "@/lib/api/hooks";
import { timeAgo } from "@/lib/time";

function RepositoryRow({ repo }: { repo: Schemas["RepositoryOut"] }) {
  const setAutoReview = useSetAutoReview();
  return (
    <TableRow>
      <TableCell>
        <Link href={`/repos/${repo.id}`} className="font-medium hover:underline">
          {repo.full_name}
        </Link>
        {repo.private && <span className="ml-2 text-xs text-muted-foreground">private</span>}
      </TableCell>
      <TableCell className="tabular-nums">{repo.review_count}</TableCell>
      <TableCell className="text-muted-foreground">{timeAgo(repo.last_review_at)}</TableCell>
      <TableCell className="text-right">
        <Switch
          aria-label={`Review pull requests in ${repo.full_name} automatically`}
          checked={repo.auto_review}
          disabled={!repo.can_admin || setAutoReview.isPending}
          onCheckedChange={(checked) => setAutoReview.mutate({ id: repo.id, autoReview: checked })}
        />
        {setAutoReview.isError && (
          <p role="alert" className="mt-1 text-xs text-red-600">
            {setAutoReview.error.message}
          </p>
        )}
      </TableCell>
    </TableRow>
  );
}

function Repositories() {
  const accounts = useAccounts();
  const account = useSelectedAccount(accounts.data);
  const repos = useRepositories(account?.id);

  if (accounts.isPending) return <LoadingRows />;
  if (accounts.isError) return <ErrorBox error={accounts.error} retry={() => accounts.refetch()} />;
  if (accounts.data.length === 0) {
    const url = installUrl();
    return (
      <EmptyState title="No repositories yet">
        Install the GitHub App on an account to start getting reviews.
        {url && (
          <>
            {" "}
            <a className="underline" href={url}>
              Install the app
            </a>
            .
          </>
        )}
        <br />
        You will see only the repositories you can open on GitHub, and what you see is refreshed each time you sign in.
      </EmptyState>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">Repositories</h1>
        <AccountPicker accounts={accounts.data} selected={account} />
      </div>
      {repos.isPending ? (
        <LoadingRows />
      ) : repos.isError ? (
        <ErrorBox error={repos.error} retry={() => repos.refetch()} />
      ) : (
        <>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Repository</TableHead>
                <TableHead>Reviews</TableHead>
                <TableHead>Last review</TableHead>
                <TableHead className="text-right">Automatic reviews</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {repos.data.map((repo) => (
                <RepositoryRow key={repo.id} repo={repo} />
              ))}
            </TableBody>
          </Table>
          <p className="text-xs text-muted-foreground">
            Only people with admin access to a repository on GitHub can change its automatic reviews.
          </p>
        </>
      )}
    </div>
  );
}

export default function Page() {
  return (
    <Suspense fallback={<LoadingRows />}>
      <Repositories />
    </Suspense>
  );
}
