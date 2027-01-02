import type { Metadata } from "next";
import { connection } from "next/server";
import { Check, FileText, GitCommitHorizontal, MessageSquareCode } from "lucide-react";
import { GitHubMark } from "@/components/github-mark";
import { Logo } from "@/components/logo";
import { Flow } from "@/components/landing/flow";
import { LandingMotion } from "@/components/landing/motion";
import { PixelHorse } from "@/components/landing/pixel-horse";
import { PrThread } from "@/components/landing/pr-thread";
import { Surfaces } from "@/components/landing/surfaces";
import { ThemeToggle } from "@/components/theme-toggle";
import { buttonVariants } from "@/components/ui/button";
import { appSlug } from "@/lib/github-app";
import { cn } from "@/lib/utils";

export const metadata: Metadata = { title: { absolute: "CodeHorse: AI code review for pull requests" } };

const POINTS = [
  { icon: MessageSquareCode, title: "Comments on the line.", text: "Each finding sits where the problem is, with a severity and, where it can, the replacement code." },
  { icon: FileText, title: "A summary and a check.", text: "The pull request gets a per-file summary and a check run that counts findings by severity." },
  { icon: GitCommitHorizontal, title: "Only what changed.", text: "After a new push it reads the new commits and does not repeat what it already told you." },
];

export default async function WelcomePage() {
  await connection(); // the App's name is read when the page is asked for, not when it is built
  const bot = appSlug() ?? "codehorse";
  return (
    <LandingMotion>
      <header className="sticky top-0 z-20 border-b border-transparent bg-background/85 backdrop-blur">
        <nav className="mx-auto flex h-16 max-w-6xl items-center gap-6 px-5">
          <a href="/welcome" className="flex items-center gap-2.5 text-lg font-semibold">
            <Logo className="size-7" />
            CodeHorse
          </a>
          <a href="#how" className="ml-6 text-sm text-muted-foreground hover:text-foreground max-md:hidden">How it works</a>
          <a href="#rules" className="text-sm text-muted-foreground hover:text-foreground max-md:hidden">Your rules</a>
          <div className="ml-auto flex items-center gap-2">
            <ThemeToggle />
            <a href="/auth/login" className={buttonVariants()}>Sign in</a>
          </div>
        </nav>
      </header>

      <main>
        <section className="relative isolate">
          <div aria-hidden="true" data-glow className="pixel-glow absolute inset-x-0 top-0 -z-10 h-[34rem]" />
          <div className="mx-auto grid max-w-6xl grid-cols-[minmax(0,1fr)] items-center gap-12 px-5 pt-16 pb-24 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.05fr)] lg:pt-24">
            <div className="space-y-6">
              <h1 data-hero="title" data-intro className="text-4xl leading-[1.08] font-medium sm:text-5xl lg:text-6xl">The first review arrives before your team does.</h1>
              <p data-hero="text" data-intro className="max-w-md text-lg text-muted-foreground">CodeHorse reads every pull request, comments on the lines that matter and answers when you ask why.</p>
              <div data-hero="text" data-intro className="flex flex-wrap gap-3">
                <SignIn />
              </div>
            </div>
            <div data-hero="thread" data-intro>
              <PrThread bot={bot} />
            </div>
          </div>
        </section>

        <SeverityRule />

        <Flow />

        <section id="reviews" className="mx-auto grid max-w-6xl scroll-mt-20 grid-cols-[minmax(0,1fr)] gap-12 px-5 py-24 lg:grid-cols-2">
          <h2 className="max-w-md text-3xl leading-tight font-medium sm:text-5xl">A first pass on every pull request.</h2>
          <ul data-reveal className="space-y-6">
            {POINTS.map(({ icon: Icon, title, text }) => (
              <li data-item key={title} className="flex gap-4">
                <span className="flex size-9 shrink-0 items-center justify-center rounded-md border bg-card">
                  <Icon className="size-4 text-brand" aria-hidden="true" />
                </span>
                <p className="text-muted-foreground">
                  <strong className="font-medium text-foreground">{title}</strong> {text}
                </p>
              </li>
            ))}
          </ul>
        </section>

        <section id="rules" className="mx-auto grid max-w-6xl scroll-mt-20 grid-cols-[minmax(0,1fr)] gap-4 px-5 pb-24 md:grid-cols-6">
          <Panel className="md:col-span-3" title="Set the rules in your repository" text="A .ai-review.yaml on the default branch picks the paths, the instructions and the lowest severity worth posting.">
            <pre className="overflow-x-auto font-mono text-xs leading-6">
              <span data-item className="block"><Key>paths</Key>:</span>
              <span data-item className="block">{"  "}<Key>exclude</Key>{': ["*.lock", "docs/"]'}</span>
              <span data-item className="block"><Key>instructions</Key>: Check every migration can be undone.</span>
              <span data-item className="block"><Key>min_severity</Key>: minor</span>
            </pre>
          </Panel>
          <Panel className="md:col-span-3" title="Tell it once" text="Ask it to remember a preference and later reviews of that repository take it into account.">
            <div className="space-y-3 text-sm">
              <p data-item className="rounded-md border bg-card px-3 py-2">
                <span className="font-mono text-brand">@{bot}</span> remember we log with structlog, not print
              </p>
              <p data-item className="flex items-center gap-2 text-muted-foreground">
                <Check className="size-4 text-added" aria-hidden="true" />
                Kept for later reviews of this repository
              </p>
            </div>
          </Panel>
          <Panel className="md:col-span-4" title="Talk to it in the thread" text="Ask about a finding, or type a command.">
            <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-[max-content_1fr]">
              {[
                ["review", "Review the current commit"],
                ["pause", "Stop reviews of this pull request until you resume"],
                ["resolve", "Mark one of its threads resolved"],
                ["help", "List everything it understands"],
              ].map(([command, does]) => (
                <div key={command} className="contents">
                  <dt data-item className="font-mono text-brand">@{bot} {command}</dt>
                  <dd className="text-muted-foreground max-sm:-mt-2">{does}</dd>
                </div>
              ))}
            </dl>
          </Panel>
          <Panel className="md:col-span-2" title="See it all in one place" text="The dashboard keeps each pull request's reviews, filtered by severity, with usage per account.">
            <ul className="space-y-2 text-sm">
              {[
                ["bg-severity-critical", "Critical", "1"],
                ["bg-severity-major", "Major", "2"],
                ["bg-severity-minor", "Minor", "4"],
                ["bg-severity-nit", "Nit", "3"],
              ].map(([dot, name, count]) => (
                <li data-item key={name} className="flex items-center gap-2">
                  <span className={cn("size-2 rounded-full", dot)} aria-hidden="true" />
                  {name}
                  <span className="ml-auto tabular-nums text-muted-foreground">{count}</span>
                </li>
              ))}
            </ul>
          </Panel>
        </section>

        <Surfaces />

        <section className="mx-auto max-w-6xl px-5 pb-24">
          <div className="overflow-hidden rounded-xl border bg-card">
            <div className="flex flex-wrap items-center justify-between gap-8 p-8 sm:p-12">
              <div className="space-y-8">
              <h2 className="max-w-lg text-3xl leading-tight font-medium sm:text-4xl">Put a reviewer on your next pull request.</h2>
                <SignIn />
              </div>
              <PixelHorse className="aspect-square w-56 text-brand max-md:mx-auto md:w-72" />
            </div>
            <SeverityRule />
          </div>
        </section>
      </main>

      <footer className="mx-auto flex max-w-6xl items-center gap-2.5 px-5 pb-10 text-sm text-muted-foreground">
        <Logo className="size-5" />
        CodeHorse
      </footer>
    </LandingMotion>
  );
}

function SignIn() {
  return (
    // A plain link: the sign-in starts on the server and leaves for GitHub.
    <a href="/auth/login" className={cn(buttonVariants({ size: "lg" }), "h-11 gap-2 px-5")}>
      <GitHubMark />
      Sign in with GitHub
    </a>
  );
}

/** The four severities in their own colours, as a divider. */
function SeverityRule() {
  return (
    <div aria-hidden="true" className="flex h-1">
      <span className="flex-1 bg-severity-critical" />
      <span className="flex-2 bg-severity-major" />
      <span className="flex-3 bg-severity-minor" />
      <span className="flex-6 bg-border" />
    </div>
  );
}

function Panel({ title, text, className, children }: { title: string; text: string; className?: string; children: React.ReactNode }) {
  return (
    <article data-reveal className={cn("flex flex-col gap-6 rounded-xl border bg-card p-6 sm:p-8", className)}>
      <div className="space-y-2">
        <h3 className="text-xl font-medium">{title}</h3>
        <p className="text-muted-foreground">{text}</p>
      </div>
      <div className="mt-auto rounded-lg border bg-background p-4">{children}</div>
    </article>
  );
}

function Key({ children }: { children: string }) {
  return <span className="text-brand">{children}</span>;
}
