import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { publicOrigin } from "@/lib/origin";

// A quick check that sends people without a session to the sign-in page.
// It is not the security boundary: the API checks the token on every call.
export function proxy(request: NextRequest) {
  if (!request.cookies.has("cr_session")) {
    return NextResponse.redirect(`${publicOrigin(request)}/login`);
  }
  return NextResponse.next();
}

export const config = {
  // Everything except the sign-in page, the auth and API routes, and static files.
  matcher: ["/((?!login|auth|api|_next/static|_next/image|favicon.ico).*)"],
};
