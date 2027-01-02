"use client";

import { BarChart3, BookMarked, Search } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useSelectedAccount } from "@/components/account-picker";
import { useAccounts, useRepositories } from "@/lib/api/hooks";
import { cn } from "@/lib/utils";

/** ⌘K or Ctrl+K: type a few letters and jump to a repository or page. */
export function CommandMenu() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.metaKey || event.ctrlKey)) {
        event.preventDefault();
        setOpen((was) => !was);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="flex items-center gap-2.5 rounded-md border bg-card px-2.5 py-1.5 text-sm text-muted-foreground transition-colors hover:border-brand/50 hover:text-foreground md:w-full"
      >
        <Search className="size-4" aria-hidden="true" />
        <span className="max-sm:sr-only">Jump to</span>
        <kbd className="ml-auto rounded border bg-muted px-1.5 font-sans text-[11px] max-md:hidden">⌘K</kbd>
      </button>
      {/* Only rendered while open, so its entries aren't duplicated in the page the rest of the time. */}
      {open && <Palette close={() => setOpen(false)} />}
    </>
  );
}

function Palette({ close }: { close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const router = useRouter();
  const accounts = useAccounts();
  const account = useSelectedAccount(accounts.data);
  const repos = useRepositories(account?.id);
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);

  useEffect(() => dialog.current?.showModal(), []);

  const entries = [
    ...(repos.data ?? []).map((r) => ({ href: `/repos/${r.id}`, label: r.full_name, icon: BookMarked })),
    { href: "/", label: "All repositories", icon: BookMarked },
    { href: "/usage", label: "Usage", icon: BarChart3 },
  ].filter((e) => e.label.toLowerCase().includes(query.trim().toLowerCase()));

  function go(href: string) {
    close();
    router.push(href);
  }

  return (
    <dialog
      ref={dialog}
      onClose={close}
      onClick={(event) => event.target === dialog.current && close()}
      aria-label="Jump to"
      className="animate-appear mx-auto mt-[12vh] w-[min(34rem,calc(100vw-2rem))] overflow-hidden rounded-xl border bg-popover p-0 text-popover-foreground shadow-2xl backdrop:bg-black/60 backdrop:backdrop-blur-sm"
    >
      <input
        autoFocus
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
          setIndex(0);
        }}
        onKeyDown={(event) => {
          if (event.key === "ArrowDown") setIndex((i) => Math.min(i + 1, entries.length - 1));
          else if (event.key === "ArrowUp") setIndex((i) => Math.max(i - 1, 0));
          else if (event.key === "Enter" && entries[index]) go(entries[index].href);
          else return;
          event.preventDefault();
        }}
        aria-label="Search repositories and pages"
        placeholder="Search repositories and pages"
        className="w-full border-b bg-transparent px-4 py-3.5 text-sm outline-none"
      />
      <ul className="max-h-80 overflow-y-auto p-1.5">
        {entries.map(({ href, label, icon: Icon }, i) => (
          <li key={href}>
            <button
              type="button"
              onClick={() => go(href)}
              onMouseMove={() => setIndex(i)}
              aria-current={i === index}
              className={cn("flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left text-sm", i === index && "bg-muted")}
            >
              <Icon className={cn("size-4", i === index ? "text-brand" : "text-muted-foreground")} aria-hidden="true" />
              {label}
            </button>
          </li>
        ))}
        {entries.length === 0 && <li className="px-3 py-6 text-center text-sm text-muted-foreground">Nothing matches.</li>}
      </ul>
    </dialog>
  );
}
