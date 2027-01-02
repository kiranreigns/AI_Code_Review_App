import type { Metadata } from "next";
import { buttonVariants } from "@/components/ui/button";
import { GitHubMark } from "@/components/github-mark";
import { Logo } from "@/components/logo";
import { SampleReview } from "@/components/sample-review";
import { cn } from "@/lib/utils";

export const metadata: Metadata = { title: "Sign in" };

const MESSAGES: Record<string, string> = {
  state: "That sign-in did not start in this browser, so it was stopped. Please try again.",
  denied: "GitHub did not give access. Please try again.",
  rejected: "GitHub did not accept the sign-in. Please try again.",
  unavailable: "The server could not complete the sign-in. Please try again shortly.",
  not_configured: "Sign-in is not set up on this server yet.",
};

export default async function LoginPage({ searchParams }: PageProps<"/login">) {
  const { error } = await searchParams;
  const message = typeof error === "string" ? (MESSAGES[error] ?? MESSAGES.unavailable) : undefined;
  return (
    <main className="grid min-h-screen lg:grid-cols-[minmax(0,1fr)_26rem]">
      <div className="relative isolate flex flex-col items-center justify-center gap-10 p-8 max-lg:hidden">
        <div aria-hidden="true" className="pixel-glow absolute inset-0 -z-10" />
        <h2 className="max-w-2xl text-center text-4xl leading-tight font-semibold xl:text-5xl">Catch it in review, before it ships.</h2>
        <SampleReview />
      </div>
      <div className="flex flex-col items-center justify-center gap-6 bg-sidebar px-8 py-12 text-center lg:border-l">
        <a href="/welcome" aria-label="About CodeHorse">
          <Logo className="size-14" />
        </a>
        <div className="space-y-1.5">
          <h1 className="text-xl font-semibold">Sign in to CodeHorse</h1>
          <p className="text-sm text-muted-foreground">See the reviews of your pull requests.</p>
        </div>
        {message && (
          <p role="alert" className="animate-appear w-full max-w-xs rounded-md border border-destructive/60 px-3 py-2 text-sm">
            {message}
          </p>
        )}
        {/* A plain link: the sign-in starts on the server and leaves for GitHub. */}
        <a href="/auth/login" className={cn(buttonVariants({ size: "lg" }), "h-10 w-full max-w-xs gap-2")}>
          <GitHubMark />
          Sign in with GitHub
        </a>
        <p className="max-w-xs text-xs text-muted-foreground">You will see only the repositories you can open on GitHub.</p>
      </div>
    </main>
  );
}
