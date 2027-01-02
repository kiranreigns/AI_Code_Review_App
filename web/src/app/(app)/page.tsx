"use client";

import { Plus, Search } from "lucide-react";
import Link from "next/link";
import { Suspense, useState } from "react";
import { AccountChooser } from "@/components/account-chooser";
import { useSelectedAccount } from "@/components/account-picker";
import { Overview } from "@/components/overview";
import { PageHeader } from "@/components/page-header";
import { EmptyState, ErrorBox, LoadingRows } from "@/components/states";
import { buttonVariants } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { Schemas } from "@/lib/api/client";
import { useAccounts, useRepositories, useSetAutoReview } from "@/lib/api/hooks";
import { timeAgo } from "@/lib/time";

function RepositoryRow({ repo }: { repo: Schemas["RepositoryOut"] }) {
  const setAutoReview = useSetAutoReview();
  return (
    <TableRow className="group relative">
      <TableCell className="py-3 pl-4 sm:pl-6">
        {/* The link covers the row, so the whole row opens the repository. */}
        <Link href={`/repos/${repo.id}`} className="font-medium after:absolute after:inset-0 group-hover:underline">
          {repo.full_name}
        </Link>
      </TableCell>
      <TableCell className="text-muted-foreground max-md:hidden">{repo.private ? "Private" : "Public"}</TableCell>
      <TableCell className="text-right tabular-nums">{repo.review_count}</TableCell>
      <TableCell className="text-muted-foreground max-sm:hidden">{timeAgo(repo.last_review_at)}</TableCell>
      <TableCell className="pr-4 text-right sm:pr-6">
        <div className="relative z-10 inline-block">
          <Switch
            aria-label={`Review pull requests in ${repo.full_name} automatically`}
            checked={repo.auto_review}
            disabled={!repo.can_admin || setAutoReview.isPending}
            onCheckedChange={(checked) => setAutoReview.mutate({ id: repo.id, autoReview: checked })}
          />
        </div>
        {setAutoReview.isError && (
          <p role="alert" className="mt-1 text-xs text-destructive">
            {setAutoReview.error.message}
          </p>
        )}
      </TableCell>
    </TableRow>
  );
}

/** What someone may see is read from GitHub at sign-in, so signing in again brings it up to date. */
function RefreshLink() {
  return (
    <a href="/auth/login" className="text-foreground underline underline-offset-2">
      Refresh from GitHub
    </a>
  );
}

function Repositories() {
  const accounts = useAccounts();
  const account = useSelectedAccount(accounts.data);
  const repos = useRepositories(account?.id);
  const [search, setSearch] = useState("");

  if (accounts.isPending)
    return (
      <div className="p-6">
        <LoadingRows />
      </div>
    );
  if (accounts.isError) return <ErrorBox error={accounts.error} retry={() => accounts.refetch()} />;
  if (accounts.data.length === 0) {
    return (
      <div className="mx-auto max-w-xl space-y-6 px-4 py-10">
        <AccountChooser />
        <p className="text-center text-sm text-muted-foreground">
          Already did this? <RefreshLink />
        </p>
      </div>
    );
  }

  return (
    <>
      <PageHeader
        actions={
          <div className="flex items-center gap-2">
            <label className="relative">
              <span className="sr-only">Find a repository</span>
              <Search className="pointer-events-none absolute top-2 left-2.5 size-4 text-muted-foreground" aria-hidden="true" />
              <input
                type="search"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="Find a repository"
                className="h-8 w-36 rounded-md border bg-card pr-3 pl-8 text-sm sm:w-56"
              />
            </label>
            <Link href="/setup" className={buttonVariants()}>
              <Plus aria-hidden="true" />
              <span className="max-sm:sr-only">Add repository</span>
            </Link>
          </div>
        }
      >
        <h1 className="text-base font-semibold">Repositories</h1>
      </PageHeader>
      {repos.isPending ? (
        <div className="p-6">
          <LoadingRows />
        </div>
      ) : repos.isError ? (
        <div className="p-6">
          <ErrorBox error={repos.error} retry={() => repos.refetch()} />
        </div>
      ) : (
        <>
          {account && <Overview accountId={account.id} repos={repos.data} />}
          <RepositoryList repos={repos.data} search={search} />
        </>
      )}
    </>
  );
}

function RepositoryList({ repos, search }: { repos: Schemas["RepositoryOut"][]; search: string }) {
  const wanted = search.trim().toLowerCase();
  const shown = repos.filter((r) => r.full_name.toLowerCase().includes(wanted));
  if (shown.length === 0) {
    return (
      <div className="p-6">
        <EmptyState title="No matching repositories">Try a shorter part of the name.</EmptyState>
      </div>
    );
  }
  return (
    <div className="animate-appear">
      <Table>
        <TableHeader>
          <TableRow className="text-xs hover:bg-transparent">
            <TableHead className="pl-4 sm:pl-6">Repository</TableHead>
            <TableHead className="max-md:hidden">Visibility</TableHead>
            <TableHead className="text-right">Reviews</TableHead>
            <TableHead className="max-sm:hidden">Last review</TableHead>
            <TableHead className="pr-4 text-right sm:pr-6">Automatic reviews</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody className="border-b">
          {shown.map((repo) => (
            <RepositoryRow key={repo.id} repo={repo} />
          ))}
        </TableBody>
      </Table>
      <p className="px-4 py-3 text-xs text-muted-foreground sm:px-6">
        Only people with admin access to a repository on GitHub can change its automatic reviews. Missing one?{" "}
        <RefreshLink />
      </p>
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
