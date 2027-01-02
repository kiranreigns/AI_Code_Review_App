"use client";

import { useRouter, useSearchParams } from "next/navigation";
import type { Schemas } from "@/lib/api/client";

/** Which GitHub account is shown, kept in the URL (?account=ID) so a page can be shared. */
export function useSelectedAccount(accounts: Schemas["AccountOut"][] | undefined) {
  const params = useSearchParams();
  const wanted = Number(params.get("account"));
  return accounts?.find((a) => a.id === wanted) ?? accounts?.[0];
}

export function AccountPicker({
  accounts,
  selected,
}: {
  accounts: Schemas["AccountOut"][];
  selected: Schemas["AccountOut"] | undefined;
}) {
  const router = useRouter();
  const params = useSearchParams();
  if (accounts.length < 2) return null;
  return (
    <label className="flex min-w-36 items-center text-sm md:w-full">
      <span className="sr-only">Account</span>
      <select
        className="h-9 w-full rounded-md border bg-card px-2 text-sm font-medium"
        value={selected?.id}
        onChange={(event) => {
          const next = new URLSearchParams(params.toString());
          next.set("account", event.target.value);
          router.replace(`?${next.toString()}`);
        }}
      >
        {accounts.map((a) => (
          <option key={a.id} value={a.id}>
            {a.login}
          </option>
        ))}
      </select>
    </label>
  );
}

export function installUrl(): string | undefined {
  return process.env.NEXT_PUBLIC_GITHUB_APP_URL || undefined;
}
