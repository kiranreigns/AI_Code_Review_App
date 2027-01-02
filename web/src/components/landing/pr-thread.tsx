import { Logo } from "@/components/logo";
import { cn } from "@/lib/utils";

/** A pull request conversation arriving one comment at a time: found, asked about, resolved. */
export function PrThread({ bot }: { bot: string }) {
  return (
    <figure className="overflow-hidden rounded-xl border bg-background/95 text-left shadow-2xl shadow-black/40">
      <figcaption className="flex items-center justify-between border-b bg-card px-4 py-2.5 font-mono text-xs text-muted-foreground">
        <span>acme/platform #482</span>
        <span>Example</span>
      </figcaption>
      <ol className="relative space-y-3 p-3 before:absolute before:inset-y-0 before:left-[1.7rem] before:w-px before:bg-border sm:p-5 sm:before:left-[2.2rem]">
        <Comment who="CodeHorse" meta="reviewed app/export.py line 13">
          <p className="flex items-center gap-2 text-sm font-semibold">
            <span className="size-2 shrink-0 rounded-full bg-severity-critical" aria-hidden="true" />
            Table name comes straight from the request
          </p>
          <p className="text-sm text-muted-foreground">Anyone can read any table through this export.</p>
          <div className="overflow-x-auto rounded-md border font-mono text-xs leading-6 whitespace-pre">
            <p data-diff className="bg-severity-critical/15 px-3 text-severity-critical">{'- query = f"SELECT * FROM {table}"'}</p>
            <p data-diff className="bg-added-background px-3 text-added">{"+ query = select_from(EXPORTABLE[table])"}</p>
          </div>
        </Comment>
        <Comment who="alice" meta="replied">
          <p className="text-sm">
            <span className="font-mono text-brand">@{bot}</span> is this reachable without signing in?
          </p>
        </Comment>
        <Comment who="CodeHorse" meta="replied">
          <p className="text-sm">
            Nothing in this diff checks the user before <code className="font-mono text-brand">export</code> runs. If the route has no login guard elsewhere, then yes.
          </p>
        </Comment>
      </ol>
    </figure>
  );
}

function Comment({ who, meta, children }: { who: string; meta: string; children: React.ReactNode }) {
  const bot = who === "CodeHorse";
  return (
    <li data-comment className="relative flex gap-3">
      {bot ? (
        <Logo className="size-8 shrink-0" />
      ) : (
        <span aria-hidden="true" className="flex size-8 shrink-0 items-center justify-center rounded-md border bg-secondary text-xs font-medium uppercase">
          {who.slice(0, 2)}
        </span>
      )}
      <div className="min-w-0 flex-1 overflow-hidden rounded-lg border bg-card">
        <p className="flex flex-wrap items-center gap-x-2 border-b bg-muted/40 px-3 py-1.5 text-xs">
          <span className="font-semibold">{who}</span>
          {bot && <span className={cn("rounded border px-1.5 font-mono text-muted-foreground")}>bot</span>}
          <span className="text-muted-foreground">{meta}</span>
        </p>
        <div className="space-y-2 p-3">{children}</div>
      </div>
    </li>
  );
}
