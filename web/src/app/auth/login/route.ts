import { randomBytes } from "node:crypto";
import { NextResponse } from "next/server";
import { STATE_COOKIE, apiFetch, cookieOptions, publicOrigin } from "@/lib/server";

// Step 1 of signing in: remember a random state, then send the person to GitHub.
export async function GET(request: Request) {
  const origin = publicOrigin(request);
  const state = randomBytes(32).toString("base64url");

  let url: string | undefined;
  try {
    const response = await apiFetch(`/auth/github/url?state=${state}`);
    if (response.ok) url = ((await response.json()) as { url?: string }).url;
    else if (response.status === 503) {
      return NextResponse.redirect(`${origin}/login?error=not_configured`);
    }
  } catch {
    return NextResponse.redirect(`${origin}/login?error=unavailable`);
  }
  if (!url) return NextResponse.redirect(`${origin}/login?error=unavailable`);

  const response = NextResponse.redirect(url);
  response.cookies.set(STATE_COOKIE, state, cookieOptions(origin, 10 * 60));
  return response;
}
