"use client";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap, type Schemas } from "./client";

export const REVIEWS_PAGE_SIZE = 20;

export const keys = {
  me: ["me"] as const,
  accounts: ["accounts"] as const,
  installationTargets: ["installation-targets"] as const,
  repositories: (accountId: number) => ["repositories", "account", accountId] as const,
  repository: (id: number) => ["repositories", "one", id] as const,
  reviews: (repositoryId: number) => ["reviews", "repository", repositoryId] as const,
  review: (id: number) => ["reviews", "one", id] as const,
  usage: (accountId: number, days: number) => ["usage", accountId, days] as const,
};

export function useMe() {
  return useQuery({ queryKey: keys.me, queryFn: () => unwrap(api.GET("/me")), staleTime: 5 * 60_000 });
}

export function useAccounts() {
  return useQuery({ queryKey: keys.accounts, queryFn: () => unwrap(api.GET("/accounts")) });
}

export function useInstallationTargets() {
  return useQuery({ queryKey: keys.installationTargets, queryFn: () => unwrap(api.GET("/installation-targets")) });
}

export function useRepositories(accountId: number | undefined) {
  return useQuery({
    queryKey: keys.repositories(accountId ?? 0),
    queryFn: () =>
      unwrap(
        api.GET("/accounts/{account_id}/repositories", {
          params: { path: { account_id: accountId! }, query: { limit: 500 } },
        }),
      ),
    enabled: accountId !== undefined,
  });
}

export function useRepository(id: number) {
  return useQuery({
    queryKey: keys.repository(id),
    queryFn: () => unwrap(api.GET("/repositories/{repository_id}", { params: { path: { repository_id: id } } })),
  });
}

export function useReviews(repositoryId: number) {
  return useInfiniteQuery({
    queryKey: keys.reviews(repositoryId),
    initialPageParam: 0,
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET("/repositories/{repository_id}/reviews", {
          params: {
            path: { repository_id: repositoryId },
            query: { limit: REVIEWS_PAGE_SIZE, offset: pageParam },
          },
        }),
      ),
    getNextPageParam: (lastPage, pages) =>
      lastPage.length === REVIEWS_PAGE_SIZE ? pages.length * REVIEWS_PAGE_SIZE : undefined,
  });
}

export function useReview(id: number) {
  return useQuery({
    queryKey: keys.review(id),
    queryFn: () => unwrap(api.GET("/reviews/{review_id}", { params: { path: { review_id: id } } })),
  });
}

export function useUsage(accountId: number | undefined, days: number) {
  return useQuery({
    queryKey: keys.usage(accountId ?? 0, days),
    queryFn: () =>
      unwrap(
        api.GET("/accounts/{account_id}/usage", {
          params: { path: { account_id: accountId! }, query: { days } },
        }),
      ),
    enabled: accountId !== undefined,
  });
}

/** Turn automatic reviews on or off. The switch moves at once and goes back if the API refuses. */
export function useSetAutoReview() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, autoReview }: { id: number; autoReview: boolean }) =>
      unwrap(
        api.PATCH("/repositories/{repository_id}", {
          params: { path: { repository_id: id } },
          body: { auto_review: autoReview },
        }),
      ),
    onMutate: async ({ id, autoReview }) => {
      await queryClient.cancelQueries({ queryKey: ["repositories"] });
      const before = queryClient.getQueriesData<Schemas["RepositoryOut"] | Schemas["RepositoryOut"][]>({
        queryKey: ["repositories"],
      });
      const apply = (repo: Schemas["RepositoryOut"]) => (repo.id === id ? { ...repo, auto_review: autoReview } : repo);
      queryClient.setQueriesData<Schemas["RepositoryOut"] | Schemas["RepositoryOut"][]>(
        { queryKey: ["repositories"] },
        (old) => (Array.isArray(old) ? old.map(apply) : old ? apply(old) : old),
      );
      return { before };
    },
    onError: (_error, _vars, context) => {
      context?.before.forEach(([key, value]) => queryClient.setQueryData(key, value));
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["repositories"] }),
  });
}
