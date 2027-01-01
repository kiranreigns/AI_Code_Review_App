"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { useMe } from "@/lib/api/hooks";
import { cn } from "@/lib/utils";

const NAV = [
  { href: "/", label: "Repositories" },
  { href: "/usage", label: "Usage" },
];

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const me = useMe();
  return (
    <div className="min-h-screen">
      <header className="border-b">
        <div className="mx-auto flex h-14 max-w-5xl items-center gap-6 px-4">
          <Link href="/" className="font-semibold">
            AI Code Review
          </Link>
          <nav className="flex gap-4 text-sm" aria-label="Main">
            {NAV.map((item) => {
              const active = item.href === "/" ? pathname === "/" || pathname.startsWith("/repos") : pathname.startsWith(item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? "page" : undefined}
                  className={cn("py-1", active ? "font-medium" : "text-muted-foreground hover:text-foreground")}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
          <div className="ml-auto flex items-center gap-3">
            {me.data && (
              <span className="flex items-center gap-2 text-sm">
                <Avatar size="sm">
                  {me.data.avatar_url && <AvatarImage src={me.data.avatar_url} alt="" />}
                  <AvatarFallback>{me.data.login.slice(0, 2).toUpperCase()}</AvatarFallback>
                </Avatar>
                <span data-testid="user-login">{me.data.login}</span>
              </span>
            )}
            <form action="/auth/logout" method="post">
              <Button type="submit" variant="outline" size="sm">
                Sign out
              </Button>
            </form>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-5xl px-4 py-8">{children}</main>
    </div>
  );
}
