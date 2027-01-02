import "server-only";

/** The App's URL name (github.com/apps/<slug>), which people type to talk to it. Read on each request. */
export function appSlug(): string | undefined {
  const slug = process.env.GITHUB_APP_SLUG?.trim().replace(/^@/, "").toLowerCase();
  return slug && /^[a-z0-9-]+$/.test(slug) ? slug : undefined;
}
