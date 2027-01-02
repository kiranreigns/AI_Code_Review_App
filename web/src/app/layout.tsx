import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import { Providers } from "@/components/providers";
import "./globals.css";

const body = Geist({ variable: "--font-body", subsets: ["latin"] });
const code = Geist_Mono({ variable: "--font-code", subsets: ["latin"] });

export const metadata: Metadata = {
  title: { default: "CodeHorse", template: "%s · CodeHorse" },
  description: "Reviews of your pull requests, with findings tied to the lines they are about.",
};

// Dark unless this person chose light. Applied before the first paint, so the page doesn't flash.
const THEME_SCRIPT = `document.documentElement.classList.add("js"); try { if (localStorage.getItem("theme") !== "light") document.documentElement.classList.add("dark"); } catch { document.documentElement.classList.add("dark"); }`;

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" suppressHydrationWarning className={`${body.variable} ${code.variable} h-full antialiased`}>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body className="min-h-full bg-background text-foreground">
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
