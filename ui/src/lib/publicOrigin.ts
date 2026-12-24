import type { NextRequest } from 'next/server';

const HOST_PATTERN = /^[a-z0-9.-]+(:\d{1,5})?$/i;

/**
 * The origin the browser used to reach this deployment.
 *
 * Behind a reverse proxy `request.url` carries the address Next listens on
 * (e.g. localhost:3000), not the public host, so a redirect built from it
 * sends the user somewhere that does not exist for them. Middleware redirects
 * must be absolute, so rebuild the origin from the headers the proxy passes
 * on, falling back to `request.url` when they are missing or malformed.
 */
export function publicOrigin(request: NextRequest): string {
  const first = (name: string) =>
    request.headers.get(name)?.split(',')[0]?.trim() || null;

  const host = first('x-forwarded-host') ?? first('host');
  if (!host || !HOST_PATTERN.test(host)) {
    return request.nextUrl.origin;
  }
  const forwardedProto = first('x-forwarded-proto')?.toLowerCase();
  const proto =
    forwardedProto === 'https' || forwardedProto === 'http'
      ? forwardedProto
      : request.nextUrl.protocol.replace(':', '');
  try {
    // Rejects what the pattern lets through, such as an out-of-range port.
    return new URL(`${proto}://${host}`).origin;
  } catch {
    return request.nextUrl.origin;
  }
}
