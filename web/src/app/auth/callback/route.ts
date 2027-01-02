import { timingSafeEqual } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { parseApiTime } from "@/lib/time";
import { SESSION_COOKIE, STATE_COOKIE, apiFetch, cookieOptions, publicOrigin } from "@/lib/server";

function sameValue(a: string, b: string): boolean {
  const x = Buffer.from(a);
  const y = Buffer.from(b);
  return x.length === y.length && timingSafeEqual(x, y);
}

type Exchange = { token: string; expires_at: string };

// Step 2: GitHub sends the person back here with a one-time code.
export async function GET(request: NextRequest) {
  const origin = publicOrigin(request);
  const fail = (error: string) => {
    const response = NextResponse.redirect(`${origin}/login?error=${error}`);
    response.cookies.delete(STATE_COOKIE);
    return response;
  };

  const params = request.nextUrl.searchParams;
  const state = params.get("state");
  const code = params.get("code");
  const expected = request.cookies.get(STATE_COOKIE)?.value;
  // Coming from GitHub's install page. People also get there from GitHub itself, without a state
  // from us. Its code and installation_id are then not trusted: sign in again from the start, which
  // GitHub answers at once for someone who already approved the App.
  const installed = params.has("installation_id") || params.has("setup_action");
  // The state must be the one this browser was given. Otherwise someone else
  // started this sign-in, and finishing it would sign this browser in as them.
  if (!state || !expected || !sameValue(state, expected)) {
    return installed ? NextResponse.redirect(`${origin}/auth/login`) : fail("state");
  }
  if (params.get("error") || !code) return fail("denied");

  let session: Exchange;
  try {
    const response = await apiFetch("/auth/github/exchange", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (response.status === 400) return fail("rejected");
    if (!response.ok) return fail("unavailable");
    session = (await response.json()) as Exchange;
  } catch {
    return fail("unavailable");
  }

  const lifetime = (parseApiTime(session.expires_at).getTime() - Date.now()) / 1000;
  const response = NextResponse.redirect(`${origin}/`);
  response.cookies.set(SESSION_COOKIE, session.token, cookieOptions(origin, lifetime));
  response.cookies.delete(STATE_COOKIE);
  return response;
}
