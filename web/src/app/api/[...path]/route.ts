import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE, apiFetch } from "@/lib/server";

// The browser talks to the API only through here. This adds the session token,
// which lives in an httpOnly cookie and never reaches the page's JavaScript.

const ID = "[1-9][0-9]{0,9}";
const ALLOWED: { pattern: RegExp; methods: string[] }[] = [
  { pattern: /^me$/, methods: ["GET"] },
  { pattern: /^accounts$/, methods: ["GET"] },
  { pattern: /^installation-targets$/, methods: ["GET"] },
  { pattern: new RegExp(`^accounts/${ID}/(repositories|usage)$`), methods: ["GET"] },
  { pattern: new RegExp(`^repositories/${ID}$`), methods: ["GET", "PATCH"] },
  { pattern: new RegExp(`^repositories/${ID}/reviews$`), methods: ["GET"] },
  { pattern: new RegExp(`^reviews/${ID}$`), methods: ["GET"] },
];

function json(body: unknown, status: number) {
  return NextResponse.json(body, { status, headers: { "cache-control": "no-store" } });
}

async function forward(request: NextRequest, ctx: RouteContext<"/api/[...path]">) {
  const { path } = await ctx.params;
  const target = path.join("/");
  const rule = ALLOWED.find((r) => r.pattern.test(target));
  if (!rule) return json({ detail: "Not found" }, 404);
  if (!rule.methods.includes(request.method)) return json({ detail: "Method not allowed" }, 405);

  if (request.method !== "GET") {
    // Defence in depth on top of SameSite=Lax: refuse a write that another site started.
    const origin = request.headers.get("origin");
    if (origin && new URL(origin).host !== request.headers.get("host")) {
      return json({ detail: "Cross-site request refused" }, 403);
    }
  }

  const token = request.cookies.get(SESSION_COOKIE)?.value;
  if (!token) return json({ detail: "Not signed in" }, 401);

  const headers: Record<string, string> = { authorization: `Bearer ${token}`, accept: "application/json" };
  const init: RequestInit = { method: request.method, headers };
  if (request.method !== "GET") {
    headers["content-type"] = "application/json";
    init.body = await request.text();
  }

  try {
    const upstream = await apiFetch(`/${target}${request.nextUrl.search}`, init);
    return new NextResponse(upstream.status === 204 ? null : await upstream.text(), {
      status: upstream.status,
      headers: { "content-type": upstream.headers.get("content-type") ?? "application/json", "cache-control": "no-store" },
    });
  } catch {
    return json({ detail: "The API is not reachable" }, 502);
  }
}

export { forward as GET, forward as PATCH };
