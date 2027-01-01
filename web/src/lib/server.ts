// Server-only helpers: where the API is, and how the session cookies are set.
import "server-only";

export { publicOrigin } from "@/lib/origin";

export const SESSION_COOKIE = "cr_session";
export const STATE_COOKIE = "cr_oauth_state";

/** The FastAPI server, as this server reaches it (not the browser). */
export function apiUrl(): string {
  return (process.env.API_URL ?? "http://localhost:8000").replace(/\/+$/, "");
}

export function cookieOptions(origin: string, maxAgeSeconds: number) {
  return {
    httpOnly: true,
    sameSite: "lax" as const, // sent when GitHub sends the person back, not on other sites' requests
    secure: origin.startsWith("https://"),
    path: "/",
    maxAge: Math.max(0, Math.floor(maxAgeSeconds)),
  };
}

export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  return fetch(`${apiUrl()}${path}`, {
    ...init,
    cache: "no-store",
    redirect: "manual",
    signal: AbortSignal.timeout(15_000),
  });
}
