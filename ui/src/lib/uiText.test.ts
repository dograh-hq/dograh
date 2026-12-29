import { afterEach, expect, it, vi } from 'vitest';

import messages from './vi.json';

afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
});

it('defaults to Vietnamese and leaves unknown API errors untouched', async () => {
    vi.stubEnv('NEXT_PUBLIC_UI_LANGUAGE', undefined);
    const { uiLanguage, uiText } = await import('./uiText');
    const { detailFromError } = await import('./apiError');
    expect(uiLanguage).toBe('vi');
    expect(uiText('Sign in')).toBe('Đăng nhập');
    expect(uiText('Create Campaign')).toBe('Tạo chiến dịch');
    expect(uiText('Voice Agents')).toBe('Trợ lý giọng nói');
    expect(uiText('End Call')).toBe('Kết thúc cuộc gọi');
    expect(detailFromError({ detail: 'Invalid email or password' })).toBe('Email hoặc mật khẩu không đúng.');
    expect(detailFromError({ detail: 'Provider XYZ' })).toBe('Provider XYZ');
    expect(uiText('constructor')).toBe('constructor');
    expect(Object.values(messages).every(value => value.trim().length > 0)).toBe(true);
});

it('supports an English build', async () => {
    vi.stubEnv('NEXT_PUBLIC_UI_LANGUAGE', 'en');
    const { uiText } = await import('./uiText');
    expect(uiText('Sign in')).toBe('Sign in');
});
