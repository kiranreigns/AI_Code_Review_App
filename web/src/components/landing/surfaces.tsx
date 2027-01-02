"use client";

import { Check } from "lucide-react";
import { useRef } from "react";
import { Logo } from "@/components/logo";
import { gsap, MOTION, useGSAP } from "./gsap";

const COMMAND = "python main.py review --last 3";

/**
 * The three places a review can be read, each playing out what happens there. A scene loops only
 * while it is on screen. The markup is each scene's finished state, which is what reduced motion sees.
 */
export function Surfaces() {
  const root = useRef<HTMLElement>(null);

  useGSAP(
    () => {
      gsap.matchMedia().add(MOTION, () => {
        const scene = (name: string) => {
          const node = root.current!.querySelector<HTMLElement>(`[data-scene=${name}]`)!;
          const q = gsap.utils.selector(node);
          const timeline = gsap.timeline({
            repeat: -1,
            repeatDelay: 0.4,
            defaults: { duration: 0.4, ease: "power3.out" },
            scrollTrigger: { trigger: node, start: "top 85%", end: "bottom 10%", toggleActions: "play pause resume pause" },
          });
          return { q, timeline };
        };
        const hidden = { autoAlpha: 0, y: 10 };
        const shown = { autoAlpha: 1, y: 0 };

        // The pull request: a line is flagged, the comment arrives, its suggestion is committed.
        const pr = scene("pr");
        pr.timeline
          .set(pr.q("[data-fixed], [data-done]"), { autoAlpha: 0 })
          .set(pr.q("[data-flag], [data-open], [data-button]"), { autoAlpha: 1 })
          .fromTo(pr.q("[data-flag]"), { scaleX: 0 }, { scaleX: 1, transformOrigin: "left", duration: 0.6 }, 0.5)
          .fromTo(pr.q("[data-comment-card]"), { ...hidden, scale: 0.94 }, { ...shown, scale: 1, ease: "back.out(1.7)" }, 1.1)
          .to(pr.q("[data-button]"), { scale: 0.92, duration: 0.12, yoyo: true, repeat: 1 }, 2.7)
          .to(pr.q("[data-flag], [data-open], [data-button]"), { autoAlpha: 0, duration: 0.25 }, 3.0)
          .to(pr.q("[data-fixed], [data-done]"), { autoAlpha: 1 }, 3.15)
          .to({}, { duration: 2 });

        // The dashboard: numbers fill in, then the list is narrowed to critical findings and back.
        const dash = scene("dash");
        dash.timeline
          .fromTo(dash.q("[data-count]"), { textContent: 0 }, { textContent: (_: number, el: HTMLElement) => el.dataset.count, snap: { textContent: 1 }, duration: 1 }, 0.2)
          .fromTo(dash.q("[data-share]"), { scaleX: 0 }, { scaleX: 1, transformOrigin: "left", duration: 0.9, stagger: 0.08 }, 0.2)
          .fromTo(dash.q("[data-row]"), hidden, { ...shown, stagger: 0.12 }, 0.6)
          .fromTo(dash.q("[data-chip]"), { xPercent: 0 }, { xPercent: 100, ease: "power2.inOut" }, 2.2)
          .to(dash.q("[data-row=other]"), { autoAlpha: 0.15, duration: 0.3 }, 2.4)
          .to(dash.q("[data-chip]"), { xPercent: 0, ease: "power2.inOut" }, 4.2)
          .to(dash.q("[data-row=other]"), { autoAlpha: 1, duration: 0.3 }, 4.4)
          .to({}, { duration: 1 });

        // The terminal: the command is typed, then its progress and result are printed.
        const term = scene("term");
        const typed = term.q("[data-typed]")[0] as HTMLElement;
        const progress = { chars: 0 };
        term.timeline
          .fromTo(progress, { chars: 0 }, {
            chars: COMMAND.length,
            duration: 1.5,
            ease: "none",
            onUpdate: () => {
              typed.textContent = COMMAND.slice(0, Math.round(progress.chars));
            },
          }, 0.3)
          .fromTo(term.q("[data-out]"), { autoAlpha: 0 }, { autoAlpha: 1, duration: 0.05, stagger: 0.45 }, 2.1)
          .to({}, { duration: 2.5 });

        gsap.to(term.q("[data-cursor]"), { autoAlpha: 0, duration: 0.5, repeat: -1, yoyo: true, ease: "steps(1)" });

        return () => {
          typed.textContent = COMMAND;
        };
      });
    },
    { scope: root },
  );

  return (
    <section ref={root} className="mx-auto max-w-6xl px-5 py-24">
      <h2 className="max-w-xl text-3xl leading-tight font-medium sm:text-5xl">Read it where you work.</h2>
      <div className="relative mt-14">
        <div aria-hidden="true" className="absolute inset-x-0 top-40 h-px overflow-hidden bg-border max-lg:hidden">
          <span data-wire className="block h-px w-1/4 bg-gradient-to-r from-transparent via-brand to-transparent motion-reduce:hidden" />
        </div>
        <ul className="relative grid grid-cols-[minmax(0,1fr)] gap-10 lg:grid-cols-3 lg:gap-6">
          <Surface scene="pr" title="On the pull request" text="Comments sit on the line, and a suggestion is one click to commit.">
            <PullRequest />
          </Surface>
          <Surface scene="dash" title="In the dashboard" text="Every review in one place, narrowed to the severity you care about.">
            <Dashboard />
          </Surface>
          <Surface scene="term" title="In your terminal" text="Review your latest commits on your own machine.">
            <Terminal />
          </Surface>
        </ul>
      </div>
    </section>
  );
}

function Surface({ scene, title, text, children }: { scene: string; title: string; text: string; children: React.ReactNode }) {
  return (
    <li className="mx-auto w-full max-w-md">
      <div data-reveal>
        <div data-tilt data-scene={scene} aria-hidden="true" className="h-80 overflow-hidden rounded-xl border bg-card text-xs shadow-2xl shadow-black/30">
          {children}
        </div>
      </div>
      <h3 className="mt-5 text-xl font-medium">{title}</h3>
      <p className="mt-1 text-muted-foreground">{text}</p>
    </li>
  );
}

function PullRequest() {
  return (
    <>
      <p className="border-b px-4 py-2.5 font-mono text-muted-foreground">app/export.py</p>
      <div className="py-2 font-mono leading-7 whitespace-pre">
        <p className="px-4 text-muted-foreground">{'  table = request.args["table"]'}</p>
        <div className="grid">
          <div className="relative col-start-1 row-start-1">
            <span data-flag className="invisible absolute inset-0 bg-severity-critical/20" />
            <p data-open className="invisible relative px-4">{'+ query = f"… FROM {table}"'}</p>
          </div>
          <p data-fixed className="col-start-1 row-start-1 bg-added-background px-4 text-added">{"+ query = select_from(allowed)"}</p>
        </div>
        <p className="px-4 text-muted-foreground">{"  rows = db.execute(query)"}</p>
      </div>
      <div data-comment-card className="mx-3 mt-1 rounded-lg border bg-background">
        <p className="flex items-center gap-2 border-b px-3 py-2">
          <Logo className="size-5" />
          <span className="font-semibold">CodeHorse</span>
          <span className="ml-auto flex items-center gap-1.5">
            <span className="size-1.5 rounded-full bg-severity-critical" />
            Critical
          </span>
        </p>
        <div className="space-y-3 p-3">
          <p className="text-sm font-medium">Anyone can read any table</p>
          <div className="grid justify-items-start">
            <span data-button className="invisible col-start-1 row-start-1 rounded-md bg-primary px-3 py-1.5 font-medium text-primary-foreground">Commit suggestion</span>
            <span data-done className="col-start-1 row-start-1 flex items-center gap-1.5 py-1.5 text-added">
              <Check className="size-3.5" />
              Suggestion committed
            </span>
          </div>
        </div>
      </div>
    </>
  );
}

function Dashboard() {
  return (
    <>
      <p className="border-b px-4 py-2.5 font-medium">acme/web</p>
      <div className="space-y-3 p-4">
        <div className="grid grid-cols-2 gap-3">
          {[["Reviews", "25"], ["Findings", "10"]].map(([label, value]) => (
            <div key={label} className="rounded-lg border bg-background px-3 py-2">
              <p className="text-muted-foreground">{label}</p>
              <p data-count={value} className="text-2xl font-semibold tabular-nums">{value}</p>
            </div>
          ))}
        </div>
        <div className="flex h-1.5 gap-0.5">
          {["flex-1 bg-severity-critical", "flex-2 bg-severity-major", "flex-4 bg-severity-minor", "flex-3 bg-severity-nit"].map((share) => (
            <span data-share key={share} className={`rounded-full ${share}`} />
          ))}
        </div>
        <div className="relative grid grid-cols-2 rounded-md border bg-background p-0.5 text-center">
          <span data-chip className="absolute inset-y-0.5 left-0.5 w-[calc(50%-2px)] rounded bg-secondary" />
          <span className="relative py-1">All</span>
          <span className="relative py-1">Critical</span>
        </div>
        <ul className="divide-y rounded-lg border bg-background">
          {[
            ["bg-severity-critical", "Table name from request", "critical"],
            ["bg-severity-major", "Export has no row limit", "other"],
            ["bg-severity-minor", "File handle left open", "other"],
          ].map(([dot, title, kind]) => (
            <li data-row={kind} key={title} className="flex items-center gap-2 px-3 py-2">
              <span className={`size-1.5 rounded-full ${dot}`} />
              {title}
            </li>
          ))}
        </ul>
      </div>
    </>
  );
}

function Terminal() {
  return (
    <div className="h-full bg-background font-mono leading-6">
      <p className="flex gap-1.5 border-b bg-card px-4 py-3.5">
        {[0, 1, 2].map((dot) => (
          <span key={dot} className="size-2 rounded-full bg-muted-foreground/40" />
        ))}
      </p>
      <div className="p-4">
        <p className="break-words">
          <span className="text-added">$ </span>
          <span data-typed>{COMMAND}</span>
          <span data-cursor className="ml-0.5 inline-block h-3.5 w-1.5 translate-y-0.5 bg-foreground" />
        </p>
        <p data-out className="mt-2 text-muted-foreground">[1/3] app/export.py: ok</p>
        <p data-out className="text-muted-foreground">[2/3] app/routes.py: ok</p>
        <p data-out className="text-muted-foreground">[3/3] tests/test_export.py: ok</p>
        <p data-out className="mt-3 font-semibold">## Findings (1)</p>
        <p data-out className="mt-1">### 1. Table name from request</p>
        <p data-out>
          <span className="text-severity-critical">**critical**</span> · security · line 13
        </p>
      </div>
    </div>
  );
}
