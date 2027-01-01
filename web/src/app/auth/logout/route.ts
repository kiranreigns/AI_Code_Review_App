import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE, apiFetch, publicOrigin } from "@/lib/server";

// POST only: a link or an image on another site can't sign someone out.
export async function POST(request: NextRequest) {
  const origin = publicOrigin(request);
  const token = request.cookies.get(SESSION_COOKIE)?.value;
  if (token) {
    try {
      await apiFetch("/auth/logout", { method: "POST", headers: { authorization: `Bearer ${token}` } });
    } catch {
      // The cookie is removed either way. A session that couldn't be ended here expires by itself.
    }
  }
  const response = NextResponse.redirect(`${origin}/login`, 303);
  response.cookies.delete(SESSION_COOKIE);
  return response;
}
