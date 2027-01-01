import type { Metadata } from "next";
import { buttonVariants } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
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
    <main className="flex min-h-screen items-center justify-center p-6">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <CardTitle className="text-xl">AI Code Review</CardTitle>
          <CardDescription>Sign in to see the reviews of your pull requests.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {message && (
            <p role="alert" className="rounded-lg bg-red-100 px-3 py-2 text-sm text-red-800 dark:bg-red-950 dark:text-red-300">
              {message}
            </p>
          )}
          {/* A plain link: the sign-in starts on the server and leaves for GitHub. */}
          <a href="/auth/login" className={cn(buttonVariants({ size: "lg" }), "w-full")}>
            Sign in with GitHub
          </a>
          <p className="text-xs text-muted-foreground">
            You will see only the repositories you can open on GitHub.
          </p>
        </CardContent>
      </Card>
    </main>
  );
}
