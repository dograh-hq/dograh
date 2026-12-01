import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import GetServiceKeyPage from './page';

const state = vi.hoisted(() => ({
    user: null as null | { primaryEmail: string; primaryEmailVerified: boolean; selectedTeam: { displayName: string } | null },
    provider: 'stack',
    loading: false,
    sendEmail: vi.fn(),
    signInWithCode: vi.fn(),
    createKey: vi.fn(),
    getAccessToken: vi.fn(),
}));
vi.mock('@stackframe/stack', () => ({
    useStackApp: () => ({ sendMagicLinkEmail: state.sendEmail, signInWithMagicLink: state.signInWithCode }),
    useUser: () => state.user,
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ provider: state.provider, loading: state.loading, isAuthenticated: Boolean(state.user), getAccessToken: state.getAccessToken }) }));
vi.mock('@/client/sdk.gen', () => ({ createServiceKeyApiV1UserServiceKeysPost: state.createKey }));

beforeEach(() => {
    vi.clearAllMocks();
    state.user = null;
    state.provider = 'stack';
    state.loading = false;
    state.sendEmail.mockResolvedValue({ status: 'ok', data: { nonce: 'nonce' } });
    state.signInWithCode.mockResolvedValue({ status: 'ok', data: undefined });
    state.createKey.mockResolvedValue({ data: { service_key: 'mps_sk_test' } });
    state.getAccessToken.mockResolvedValue('stack-access-token');
});

function verifiedUser() {
    state.user = { primaryEmail: 'verified@example.com', primaryEmailVerified: true, selectedTeam: { displayName: 'My team' } };
}

describe('verified email service key onboarding', () => {
    it('emails through the existing Stack handler and does not mint a key', async () => {
        render(<GetServiceKeyPage />);
        fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'user@example.com' } });
        fireEvent.click(screen.getByRole('button', { name: 'Email me a sign-in code' }));
        await screen.findByRole('status');
        expect(screen.getByLabelText('Code from the email')).toBeDefined();
        expect(state.sendEmail).toHaveBeenCalledWith('user@example.com', {
            callbackUrl: `${window.location.origin}/handler/magic-link-callback?after_auth_return_to=%2Fget-service-key`,
        });
        expect(state.createKey).not.toHaveBeenCalled();
    });

    async function emailSent() {
        const view = render(<GetServiceKeyPage />);
        fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'user@example.com' } });
        fireEvent.click(screen.getByRole('button', { name: 'Email me a sign-in code' }));
        await screen.findByLabelText('Code from the email');
        return view;
    }

    it('signs in with the email code and only issues a key after the verified user explicitly requests it', async () => {
        const view = await emailSent();
        const input = screen.getByLabelText('Code from the email') as HTMLInputElement;
        fireEvent.change(input, { target: { value: ' ab3-x9q ' } });
        expect(input.value).toBe('AB3X9Q');
        await waitFor(() => expect(state.signInWithCode).toHaveBeenCalledWith('AB3X9Qnonce', { noRedirect: true }));
        expect(state.signInWithCode).toHaveBeenCalledOnce();
        expect(state.createKey).not.toHaveBeenCalled();

        verifiedUser();
        view.rerender(<GetServiceKeyPage />);
        expect(screen.queryByLabelText('Code from the email')).toBeNull();
        expect(state.createKey).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: 'Create service key' }));
        await screen.findByLabelText('Your service key');
        expect(state.createKey).toHaveBeenCalledOnce();
    });

    it('waits for a complete code and rejects duplicate submissions while verification is pending', async () => {
        let finishSignIn!: (value: { status: 'ok' }) => void;
        state.signInWithCode.mockReturnValueOnce(new Promise(resolve => { finishSignIn = resolve; }));
        await emailSent();
        const input = screen.getByLabelText('Code from the email') as HTMLInputElement;
        fireEvent.change(input, { target: { value: 'AB3' } });
        expect(state.signInWithCode).not.toHaveBeenCalled();
        expect((screen.getByRole('button', { name: 'Sign in' }) as HTMLButtonElement).disabled).toBe(true);

        fireEvent.change(input, { target: { value: 'AB3X9Q' } });
        fireEvent.submit(input.closest('form')!);
        expect(state.signInWithCode).toHaveBeenCalledOnce();
        expect((screen.getByRole('button', { name: 'Use a different email' }) as HTMLButtonElement).disabled).toBe(true);
        await act(async () => finishSignIn({ status: 'ok' }));
        fireEvent.submit(input.closest('form')!);
        expect(state.signInWithCode).toHaveBeenCalledOnce();
        expect(state.createKey).not.toHaveBeenCalled();
    });

    it.each(['invalid', 'network'])('keeps key creation unavailable after %s verification errors and allows retry', async kind => {
        if (kind === 'network') state.signInWithCode.mockRejectedValueOnce(new TypeError('Failed to fetch'));
        else state.signInWithCode.mockResolvedValueOnce({ status: 'error', error: new Error('Invalid code') });
        await emailSent();
        const input = screen.getByLabelText('Code from the email') as HTMLInputElement;
        fireEvent.change(input, { target: { value: 'WRONG1' } });
        expect((await screen.findByRole('alert')).textContent).toContain("That code didn't work");
        expect(input.value).toBe('');
        expect(screen.queryByRole('button', { name: 'Create service key' })).toBeNull();
        expect(state.createKey).not.toHaveBeenCalled();
        fireEvent.change(input, { target: { value: 'AB3X9Q' } });
        await waitFor(() => expect(state.signInWithCode).toHaveBeenCalledTimes(2));
        expect(state.signInWithCode).toHaveBeenLastCalledWith('AB3X9Qnonce', { noRedirect: true });
    });

    it('uses the new email nonce after returning to the email form and requesting another code', async () => {
        await emailSent();
        fireEvent.click(screen.getByRole('button', { name: 'Use a different email' }));
        state.sendEmail.mockResolvedValueOnce({ status: 'ok', data: { nonce: 'new-nonce' } });
        fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'another@example.com' } });
        fireEvent.click(screen.getByRole('button', { name: 'Email me a sign-in code' }));
        fireEvent.change(await screen.findByLabelText('Code from the email'), { target: { value: 'AB3X9Q' } });
        await waitFor(() => expect(state.signInWithCode).toHaveBeenCalledWith('AB3X9Qnew-nonce', { noRedirect: true }));
        expect(screen.getByRole('status').textContent).toContain('another@example.com');
    });

    it('keeps the email form available after sending fails', async () => {
        state.sendEmail.mockResolvedValueOnce({ status: 'error', error: new Error('Unable to send') });
        render(<GetServiceKeyPage />);
        fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'user@example.com' } });
        fireEvent.click(screen.getByRole('button', { name: 'Email me a sign-in code' }));
        expect((await screen.findByRole('alert')).textContent).toContain('Unable to send');
        expect(screen.queryByLabelText('Code from the email')).toBeNull();
        expect(screen.getByLabelText('Email')).toBeDefined();
        expect(state.signInWithCode).not.toHaveBeenCalled();
    });

    it('requires verified email before offering key issuance', () => {
        verifiedUser();
        state.user!.primaryEmailVerified = false;
        render(<GetServiceKeyPage />);
        expect(screen.queryByRole('button', { name: 'Create service key' })).toBeNull();
        expect(screen.getByRole('link', { name: 'Verify email in account settings' }).getAttribute('href')).toBe('/handler/account-settings');
        expect(state.createKey).not.toHaveBeenCalled();
    });

    it('creates once on explicit click and displays the key for copying', async () => {
        verifiedUser();
        render(<GetServiceKeyPage />);
        expect(state.createKey).not.toHaveBeenCalled();
        const button = screen.getByRole('button', { name: 'Create service key' });
        fireEvent.click(button);
        fireEvent.click(button);
        await screen.findByLabelText('Your service key');
        expect(state.createKey).toHaveBeenCalledTimes(1);
        expect(state.createKey).toHaveBeenCalledWith({ body: { name: 'OSS Dograh provider' }, headers: { Authorization: 'Bearer stack-access-token' } });
        expect(screen.queryByRole('button', { name: 'Create service key' })).toBeNull();
        expect((screen.getByLabelText('Your service key') as HTMLInputElement).value).toBe('mps_sk_test');
    });

    it('renders API validation errors without revealing a key', async () => {
        verifiedUser();
        state.createKey.mockResolvedValue({ error: { detail: [{ msg: 'Verify your email' }] } });
        render(<GetServiceKeyPage />);
        fireEvent.click(screen.getByRole('button', { name: 'Create service key' }));
        await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('Verify your email'));
        expect(screen.queryByLabelText('Your service key')).toBeNull();
    });

    it('sends OSS users to hosted onboarding without authenticating or minting', () => {
        state.provider = 'local';
        render(<GetServiceKeyPage />);
        expect(screen.getByRole('link', { name: 'Continue to Dograh' }).getAttribute('href')).toBe('https://app.dograh.com/get-service-key');
        expect(state.sendEmail).not.toHaveBeenCalled();
        expect(state.createKey).not.toHaveBeenCalled();
    });
});
