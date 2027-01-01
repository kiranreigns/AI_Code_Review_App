/**
 * The address people use to reach this app. Behind Docker or a proxy,
 * request.url holds the internal address, so prefer WEB_PUBLIC_URL, then the
 * forwarded headers.
 */
export function publicOrigin(request: Request): string {
  const configured = process.env.WEB_PUBLIC_URL?.trim();
  if (configured) return configured.replace(/\/+$/, "");
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  if (!host) return new URL(request.url).origin;
  const proto = request.headers.get("x-forwarded-proto") ?? new URL(request.url).protocol.replace(":", "");
  return `${proto}://${host}`;
}
