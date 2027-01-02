import Link from "next/link";

export function Crumbs({ items }: { items: { href: string; label: string }[] }) {
  return (
    <nav aria-label="Breadcrumb" className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
      {items.map((item) => (
        <span key={item.href} className="flex items-center gap-2">
          <Link href={item.href} className="rounded-sm transition-colors hover:text-foreground">
            {item.label}
          </Link>
          <span aria-hidden="true">/</span>
        </span>
      ))}
    </nav>
  );
}
