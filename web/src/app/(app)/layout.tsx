"use client";

import { BarChart3, BookMarked, LogOut } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Suspense } from "react";
import { CommandMenu } from "@/components/command-menu";
import { AccountPicker, useSelectedAccount } from "@/components/account-picker";
import { Logo } from "@/components/logo";
import { ThemeToggle } from "@/components/theme-toggle";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { useAccounts, useMe } from "@/lib/api/hooks";
import { cn } from "@/lib/utils";

const NAV = [
  { href: "/", label: "Repositories", icon: BookMarked },
  { href: "/usage", label: "Usage", icon: BarChart3 },
];

/** The sidebar's account switcher, on the pages that show one account's data. */
function Accounts() {
  const accounts = useAccounts();
  const selected = useSelectedAccount(accounts.data);
  const pathname = usePathname();
  if (!accounts.data || (pathname !== "/" && pathname !== "/usage")) return null;
  return <AccountPicker accounts={accounts.data} selected={selected} />;
}

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const me = useMe();
  return (
    <div className="min-h-screen md:grid md:grid-cols-[15rem_minmax(0,1fr)]">
      <aside className="flex flex-wrap items-center gap-3 border-b bg-sidebar p-3 md:sticky md:top-0 md:h-screen md:flex-col md:flex-nowrap md:items-stretch md:border-r md:border-b-0">
        <Link href="/" className="flex items-center gap-2.5 rounded-sm px-2 py-1 text-sm font-semibold">
          <Logo className="size-7" />
          <span className="text-base tracking-tight max-md:sr-only">CodeHorse</span>
        </Link>
        <Suspense>
          <Accounts />
        </Suspense>
        <Suspense>
          <CommandMenu />
        </Suspense>
        <nav className="flex gap-1 md:mt-2 md:flex-col" aria-label="Main">
          {NAV.map(({ href, label, icon: Icon }) => {
            const active =
              href === "/" ? pathname === "/" || pathname.startsWith("/repos") || pathname.startsWith("/reviews") : pathname.startsWith(href);
            return (
              <Link
                key={href}
                href={href}
                aria-current={active ? "page" : undefined}
                className={cn(
                  "relative flex items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm transition-colors [&_svg]:transition-colors",
                  active
                    ? "bg-muted font-medium before:absolute before:inset-y-1.5 before:left-0 before:w-0.5 before:rounded-full before:bg-brand [&_svg]:text-brand"
                    : "text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                )}
              >
                <Icon className="size-4" aria-hidden="true" />
                {label}
              </Link>
            );
          })}
        </nav>
        <div className="ml-auto flex items-center gap-2 md:mt-auto md:ml-0 md:border-t md:pt-3">
          {me.data && (
            <span className="flex min-w-0 items-center gap-2 px-1 text-sm">
              <Avatar size="sm">
                {me.data.avatar_url && <AvatarImage src={me.data.avatar_url} alt="" />}
                <AvatarFallback>{me.data.login.slice(0, 2).toUpperCase()}</AvatarFallback>
              </Avatar>
              <span data-testid="user-login" className="truncate max-sm:hidden">
                {me.data.login}
              </span>
            </span>
          )}
          <span className="ml-auto flex">
            <ThemeToggle />
            <form action="/auth/logout" method="post">
              <Button type="submit" variant="ghost" size="icon-sm" aria-label="Sign out" title="Sign out">
                <LogOut aria-hidden="true" />
              </Button>
            </form>
          </span>
        </div>
      </aside>
      <main className="min-w-0">{children}</main>
    </div>
  );
}
