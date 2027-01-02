"use client";

import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { ArrowRight } from "lucide-react";
import { useRef } from "react";
import { GitHubMark } from "@/components/github-mark";
import { Logo } from "@/components/logo";
import { ErrorBox, LoadingRows } from "@/components/states";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { useInstallationTargets } from "@/lib/api/hooks";

gsap.registerPlugin(useGSAP);

/** Step one of adding repositories: whose they are. Step two, which ones, is GitHub's own page. */
export function AccountChooser({ failed = false }: { failed?: boolean }) {
  const targets = useInstallationTargets();
  const first = targets.data?.find((t) => !t.installed) ?? targets.data?.[0];
  return (
    <div>
      <ol className="mb-6 grid grid-cols-2 gap-3 text-sm">
        <li aria-current="step" className="border-t-2 border-brand pt-3 font-medium">
          Choose an account
        </li>
        <li className="border-t-2 pt-3 text-muted-foreground">Choose repositories on GitHub</li>
      </ol>
      {/* A plain form, so the choice is in the address and needs no script to send. */}
      <form action="/auth/install" className="rounded-xl border bg-card p-5 sm:p-8">
        <Connection />
        <h1 className="mt-6 text-center text-2xl font-medium">Where are your repositories?</h1>
        <p className="mx-auto mt-2 max-w-sm text-center text-sm text-muted-foreground">
          Pick an account. GitHub then asks which of its repositories CodeHorse may read.
        </p>
        {failed && (
          <p role="alert" className="mt-5 rounded-md border border-destructive/60 px-3 py-2 text-sm">
            GitHub&apos;s page could not be opened. Check that the GitHub App is set up on the server, then try again.
          </p>
        )}
        <div className="mt-6">
          {targets.isPending ? (
            <LoadingRows rows={2} />
          ) : targets.isError ? (
            <ErrorBox error={targets.error} retry={() => targets.refetch()} />
          ) : (
            <fieldset className="max-h-80 space-y-2 overflow-y-auto p-0.5">
              <legend className="sr-only">Account</legend>
              {targets.data.map((target) => (
                <label
                  key={target.github_id}
                  className="flex cursor-pointer items-center gap-3 rounded-lg border bg-background p-3 transition-colors hover:border-muted-foreground/50 has-checked:border-brand has-checked:bg-brand/10 has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-ring"
                >
                  <Avatar>
                    {target.avatar_url && <AvatarImage src={target.avatar_url} alt="" />}
                    <AvatarFallback>{target.login.slice(0, 2).toUpperCase()}</AvatarFallback>
                  </Avatar>
                  <span className="min-w-0">
                    <span className="block truncate font-medium">{target.login}</span>
                    <span className="block text-xs text-muted-foreground">
                      {target.type === "User" ? "Your account" : "Organization"}
                      {target.installed && ", already connected"}
                    </span>
                  </span>
                  <input
                    type="radio"
                    name="target"
                    value={target.github_id}
                    defaultChecked={target === first}
                    className="ml-auto size-4 shrink-0 accent-brand outline-none"
                  />
                </label>
              ))}
            </fieldset>
          )}
        </div>
        <div className="mt-6 flex flex-wrap items-center justify-between gap-4">
          <a href="/auth/install" className="text-sm text-muted-foreground underline underline-offset-2 hover:text-foreground">
            Find another organization on GitHub
          </a>
          <Button type="submit" size="lg" disabled={!targets.data}>
            Continue
            <ArrowRight aria-hidden="true" />
          </Button>
        </div>
      </form>
    </div>
  );
}

/** CodeHorse and GitHub, with a signal passing between them. */
function Connection() {
  const root = useRef<HTMLDivElement>(null);
  useGSAP(
    () => {
      gsap.matchMedia().add("(prefers-reduced-motion: no-preference)", () => {
        gsap
          .timeline({ repeat: -1, repeatDelay: 0.8 })
          .to("[data-dot]", { opacity: 1, scale: 1.6, duration: 0.25, stagger: 0.09 })
          .to("[data-dot]", { opacity: 0.35, scale: 1, duration: 0.35, stagger: 0.09 }, 0.25);
        gsap.from("[data-end]", { scale: 0.7, autoAlpha: 0, duration: 0.5, stagger: 0.12, ease: "back.out(1.8)" });
      });
    },
    { scope: root },
  );
  return (
    <div ref={root} aria-hidden="true" className="flex items-center justify-center gap-4">
      <span data-end>
        <Logo className="size-12" />
      </span>
      <span className="flex gap-2">
        {Array.from({ length: 9 }, (_, i) => (
          <span key={i} data-dot className="size-1 rounded-full bg-brand opacity-35" />
        ))}
      </span>
      <span data-end className="flex size-12 items-center justify-center rounded-xl bg-foreground text-background [&_svg]:size-7">
        <GitHubMark />
      </span>
    </div>
  );
}
