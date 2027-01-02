"use client";

import { Check, GitPullRequestArrow } from "lucide-react";
import { useRef } from "react";
import { Logo } from "@/components/logo";
import { gsap, MOTION, useGSAP } from "./gsap";

/**
 * What happens to a pull request, in order. On a wide screen the section holds still while scrolling
 * moves through the steps. Otherwise, and with reduced motion, the four are simply listed.
 */
const STEPS = [
  { title: "You open a pull request", text: "Or push to one. A review is queued without anyone asking.", panel: <Opened /> },
  { title: "It reads what changed", text: "Each file in the diff, with the code around it and your repository's rules.", panel: <Reading /> },
  { title: "It comments on the lines", text: "Findings land where the problem is, most with a fix you can apply.", panel: <Commented /> },
  { title: "It sums up in a check", text: "One summary and one check run, counting what it found.", panel: <Summed /> },
];

export function Flow() {
  const root = useRef<HTMLElement>(null);

  useGSAP(
    () => {
      gsap.matchMedia().add(`${MOTION} and (min-width: 1024px) and (min-height: 640px)`, () => {
        const section = root.current!;
        section.dataset.pinned = "true";
        const q = gsap.utils.selector(section);
        const texts = q("[data-step]");
        const panels = q("[data-panel]");
        gsap.set(texts.slice(1), { opacity: 0.3 });
        gsap.set(panels.slice(1), { autoAlpha: 0, y: 40 });

        const timeline = gsap.timeline({
          scrollTrigger: { trigger: section, start: "top top+=64", end: "+=1800", pin: true, scrub: 0.5 },
        });
        timeline.fromTo(q("[data-progress]"), { scaleY: 0 }, { scaleY: 1, ease: "none", duration: 4, transformOrigin: "top" }, 0);
        for (let i = 1; i < STEPS.length; i++) {
          timeline
            .to(texts[i - 1], { opacity: 0.3, duration: 0.3 }, i - 0.15)
            .to(panels[i - 1], { autoAlpha: 0, y: -40, duration: 0.3 }, i - 0.15)
            .to(texts[i], { opacity: 1, duration: 0.3 }, i)
            .to(panels[i], { autoAlpha: 1, y: 0, duration: 0.3 }, i);
        }
        return () => {
          delete section.dataset.pinned;
        };
      });
    },
    { scope: root },
  );

  return (
    <section ref={root} id="how" className="group/flow mx-auto max-w-6xl scroll-mt-20 px-5 py-24">
      <h2 className="mb-12 max-w-xl text-3xl leading-tight font-medium sm:text-5xl">From push to verdict, without a nudge.</h2>
      <div className="relative">
        <span aria-hidden="true" data-progress className="absolute top-0 bottom-0 left-0 hidden w-0.5 bg-brand group-data-pinned/flow:block" />
        <ol className="space-y-12 group-data-pinned/flow:relative group-data-pinned/flow:min-h-[24rem] group-data-pinned/flow:space-y-8 group-data-pinned/flow:pl-8">
          {STEPS.map((step) => (
            <li key={step.title} className="grid grid-cols-[minmax(0,1fr)] gap-4 group-data-pinned/flow:block">
              <div data-step className="group-data-pinned/flow:max-w-sm">
                <h3 className="text-xl font-medium">{step.title}</h3>
                <p className="mt-1.5 text-muted-foreground">{step.text}</p>
              </div>
              <div data-panel className="rounded-xl border bg-card p-5 group-data-pinned/flow:absolute group-data-pinned/flow:top-0 group-data-pinned/flow:right-0 group-data-pinned/flow:h-full group-data-pinned/flow:w-[55%]">
                <div className="flex h-full flex-col justify-center">{step.panel}</div>
              </div>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}

function Opened() {
  return (
    <div className="space-y-4">
      <p className="flex items-center gap-3 text-lg font-medium">
        <GitPullRequestArrow className="size-5 text-added" aria-hidden="true" />
        Add the export endpoint
      </p>
      <p className="font-mono text-xs text-muted-foreground">feature/export into main, 3 files changed</p>
      <ul className="divide-y rounded-lg border bg-background font-mono text-xs">
        {[["app/export.py", "+42"], ["app/routes.py", "+6"], ["tests/test_export.py", "+31"]].map(([file, lines]) => (
          <li key={file} className="flex justify-between px-3 py-2.5">
            {file}
            <span className="text-added">{lines}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Reading() {
  return (
    <pre className="overflow-x-auto rounded-lg border bg-background py-3 font-mono text-xs leading-7">
      <span className="block px-3">def export(request):</span>
      <span className="block bg-added-background px-3">{'+   table = request.args["table"]'}</span>
      <span className="block bg-brand/20 px-3 shadow-[inset_2px_0_var(--brand)]">{'+   query = f"SELECT * FROM {table}"'}</span>
      <span className="block bg-added-background px-3">{"+   rows = db.execute(query)"}</span>
      <span className="block px-3">{"    return to_csv(rows)"}</span>
    </pre>
  );
}

function Commented() {
  return (
    <div className="overflow-hidden rounded-lg border bg-background">
      <p className="flex items-center gap-2 border-b px-3 py-2 text-xs">
        <Logo className="size-5" />
        <span className="font-semibold">CodeHorse</span>
        <span className="text-muted-foreground">on line 13</span>
      </p>
      <div className="space-y-2 p-3 text-sm">
        <p className="flex items-center gap-2 font-semibold">
          <span className="size-2 rounded-full bg-severity-critical" aria-hidden="true" />
          Table name comes straight from the request
        </p>
        <p className="text-muted-foreground">Check the name against a list of allowed ones.</p>
        <p className="rounded-md border bg-added-background px-3 py-1.5 font-mono text-xs text-added">+ if table not in EXPORTABLE: abort(400)</p>
      </div>
    </div>
  );
}

function Summed() {
  return (
    <div className="space-y-3">
      <p className="flex items-center gap-3 rounded-lg border bg-background px-3 py-3 text-sm">
        <Check className="size-4 text-severity-major" aria-hidden="true" />
        <span className="font-medium">CodeHorse</span>
        <span className="text-muted-foreground">neutral: 1 critical, 1 minor</span>
      </p>
      <div className="rounded-lg border bg-background p-3 text-sm">
        <p className="font-medium">Summary</p>
        <p className="mt-1 text-muted-foreground">Adds a CSV export. The table name is not checked; the rest is covered by the new tests.</p>
      </div>
    </div>
  );
}
