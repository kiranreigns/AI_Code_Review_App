import type { Metadata } from "next";
import Link from "next/link";
import { AccountChooser } from "@/components/account-chooser";

export const metadata: Metadata = { title: "Choose an account" };

export default async function SetupPage({ searchParams }: PageProps<"/setup">) {
  const { error } = await searchParams;
  return (
    <main className="relative isolate min-h-screen px-4 py-10 sm:py-16">
      <div aria-hidden="true" className="pixel-glow absolute inset-x-0 top-0 -z-10 h-80" />
      <div className="mx-auto max-w-xl space-y-6">
        <AccountChooser failed={error !== undefined} />
        <p className="text-center text-sm">
          <Link href="/" className="text-muted-foreground underline-offset-2 hover:text-foreground hover:underline">
            Back to repositories
          </Link>
        </p>
      </div>
    </main>
  );
}
