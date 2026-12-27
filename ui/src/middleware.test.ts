// @vitest-environment node
import { NextRequest } from 'next/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { OSS_TOKEN_COOKIE } from '@/lib/auth/cookies';
import { publicOrigin } from '@/lib/publicOrigin';

import { middleware } from './middleware';

function request(path: string, headers: Record<string, string> = {}) {
  // What Next hands the middleware behind a proxy: its own listen address.
  return new NextRequest(`http://localhost:3000${path}`, { headers });
}

describe('publicOrigin', () => {
  it('uses the host and scheme the proxy forwarded', () => {
    expect(
      publicOrigin(request('/', { host: 'voice.example.com', 'x-forwarded-proto': 'https' })),
    ).toBe('https://voice.example.com');
  });

  it('prefers x-forwarded-host over host, and the first of a list', () => {
    expect(
      publicOrigin(
        request('/', {
          host: '127.0.0.1:3000',
          'x-forwarded-host': 'voice.example.com, internal-lb',
          'x-forwarded-proto': 'https, http',
        }),
      ),
    ).toBe('https://voice.example.com');
  });

  it('keeps a port and falls back to the request scheme', () => {
    expect(publicOrigin(request('/', { host: '192.168.1.20:3010' }))).toBe(
      'http://192.168.1.20:3010',
    );
  });

  it.each(['[::1]', '[2001:db8::10]:8443'])('accepts the public IPv6 host %s', (host) => {
    const req = request('/', { 'x-forwarded-host': host, 'x-forwarded-proto': 'https' });
    expect(publicOrigin(req)).toBe(`https://${host}`);
  });

  it('ignores a host that is not a plain hostname', () => {
    for (const host of ['evil.example/path', 'a b', 'user@evil.example', '[::1]@evil.test', '[1::2::3]', '[::1]:65536', '']) {
      expect(publicOrigin(request('/', { 'x-forwarded-host': host }))).toBe(
        'http://localhost:3000',
      );
    }
  });
});

describe('middleware (local auth)', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ auth_provider: 'local' }))),
    );
  });

  it('sends a signed-out visitor to login on the host they used', async () => {
    const response = await middleware(
      request('/workflow', { host: 'voice.example.com', 'x-forwarded-proto': 'https' }),
    );
    expect(response.status).toBe(307);
    expect(response.headers.get('location')).toBe('https://voice.example.com/auth/login');
  });

  it('lets an invitation link through without a session', async () => {
    const response = await middleware(request('/invite/some-token'));
    expect(response.headers.get('location')).toBeNull();
  });

  it.each(['/share/sample', '/a/card_token'])('allows a public link %s without a session', async (path) => {
    const response = await middleware(request(path));
    expect(response.status).toBe(200);
    expect(response.headers.get('location')).toBeNull();
    expect((await middleware(request('/share-admin'))).status).toBe(307);
  });

  it('does not treat a sibling of a public path as public', async () => {
    const response = await middleware(request('/invite-admin'));
    expect(response.status).toBe(307);
  });

  it('lets a signed-in visitor through', async () => {
    const response = await middleware(
      request('/workflow', { cookie: `${OSS_TOKEN_COOKIE}=token` }),
    );
    expect(response.headers.get('location')).toBeNull();
  });
});
