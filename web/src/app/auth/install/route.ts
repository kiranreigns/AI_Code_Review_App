import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE, apiFetch, publicOrigin } from "@/lib/server";

// Sends the person to GitHub's page for choosing repositories, for the account they picked.
// The API decides the address: it knows the App's name and what is installed already.
export async function GET(request: NextRequest) {
  const origin = publicOrigin(request);
  const token = request.cookies.get(SESSION_COOKIE)?.value;
  if (!token) return NextResponse.redirect(`${origin}/login`);

  const target = request.nextUrl.searchParams.get("target") ?? "";
  const query = /^[1-9][0-9]{0,15}$/.test(target) ? `?target=${target}` : "";
  try {
    const response = await apiFetch(`/installation-targets/url${query}`, { headers: { authorization: `Bearer ${token}` } });
    if (response.ok) return NextResponse.redirect(((await response.json()) as { url: string }).url);
    if (response.status === 401) return NextResponse.redirect(`${origin}/login`);
  } catch {
    // Not reachable: say so on the page they came from.
  }
  return NextResponse.redirect(`${origin}/setup?error=unavailable`);
}
