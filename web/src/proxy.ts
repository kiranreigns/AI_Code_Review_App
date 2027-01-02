import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { publicOrigin } from "@/lib/origin";

// A quick check that shows people without a session the product page at "/",
// and sends them to sign in for anything else.
// It is not the security boundary: the API checks the token on every call.
export function proxy(request: NextRequest) {
  if (!request.cookies.has("cr_session")) {
    if (request.nextUrl.pathname === "/") return NextResponse.rewrite(new URL("/welcome", request.url));
    return NextResponse.redirect(`${publicOrigin(request)}/login`);
  }
  return NextResponse.next();
}

export const config = {
  // Everything except the product and sign-in pages, the auth and API routes, and static files.
  matcher: ["/((?!welcome|login|auth|api|_next/static|_next/image|favicon.ico).*)"],
};
