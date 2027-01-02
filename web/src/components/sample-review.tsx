import { Check } from "lucide-react";
import { Logo } from "@/components/logo";

/** A review playing out once: the code is read, a line is flagged, then the comment and its fix arrive. */
const LINES = [
  { n: 11, sign: " ", text: "def export(request):" },
  { n: 12, sign: "+", text: '    table = request.args["table"]' },
  { n: 13, sign: "+", text: '    query = f"SELECT * FROM {table}"', flagged: true },
  { n: 14, sign: "+", text: "    rows = db.execute(query)" },
  { n: 15, sign: " ", text: "    return to_csv(rows)" },
];

const after = (ms: number) => ({ animationDelay: `${ms}ms` });

export function SampleReview() {
  return (
    <figure className="w-full max-w-2xl">
      <div className="overflow-hidden rounded-xl border bg-card text-left shadow-2xl shadow-black/30">
        <p className="flex items-center gap-2 border-b px-4 py-2.5 font-mono text-xs text-muted-foreground">
          app/export.py
          <span className="ml-auto text-added">+3</span>
        </p>
        <div className="relative overflow-x-auto py-2 font-mono text-xs leading-7">
          <span aria-hidden="true" className="animate-scan pointer-events-none absolute inset-x-0 h-px bg-brand shadow-[0_0_16px_3px_var(--brand)]" />
          {LINES.map((line) => (
            <div key={line.n} className={line.sign === "+" ? "bg-added-background" : undefined}>
              <div className={line.flagged ? "animate-flag flex" : "flex"} style={line.flagged ? after(1200) : undefined}>
                <span className="w-11 shrink-0 pr-3 text-right text-muted-foreground select-none">{line.n}</span>
                <span className="w-4 shrink-0 text-added select-none">{line.sign}</span>
                <span className="pr-4 whitespace-pre">{line.text}</span>
              </div>
            </div>
          ))}
        </div>
        <div className="animate-note border-t" style={after(1600)}>
          <p className="flex items-center gap-2 border-b bg-muted/50 px-4 py-2 text-xs">
            <Logo className="size-5" />
            <span className="font-medium">CodeHorse</span>
            <span className="text-muted-foreground">on line 13</span>
            <span className="ml-auto flex items-center gap-1.5">
              <span className="size-1.5 rounded-full bg-severity-critical" aria-hidden="true" />
              Critical
            </span>
          </p>
          <div className="space-y-2 p-4">
            <p className="animate-appear text-sm font-semibold" style={after(1900)}>
              Table name comes straight from the request
            </p>
            <p className="animate-appear text-sm text-muted-foreground" style={after(2150)}>
              Anyone can read any table. Check the name against a list of allowed ones.
            </p>
            <div className="animate-appear overflow-x-auto rounded-md border bg-added-background py-1.5 font-mono text-xs leading-5" style={after(2500)}>
              <p className="flex px-3 whitespace-pre">
                <span className="w-4 shrink-0 text-added select-none">+</span>if table not in EXPORTABLE:
              </p>
              <p className="flex px-3 whitespace-pre">
                <span className="w-4 shrink-0 text-added select-none">+</span>
                {'    abort(400, "Unknown table")'}
              </p>
            </div>
          </div>
        </div>
      </div>
      <figcaption className="animate-appear mt-3 flex items-center justify-center gap-1.5 text-xs text-muted-foreground" style={after(2900)}>
        <Check className="size-3.5 text-added" aria-hidden="true" />
        An example of what lands on your pull request
      </figcaption>
    </figure>
  );
}
