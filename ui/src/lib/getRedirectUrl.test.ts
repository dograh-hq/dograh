import { beforeEach, describe, expect, it, vi } from 'vitest';

import { getRedirectUrl } from './utils';

const { hostedLandingPage, getAccessContextMock, getWorkflowCountMock } = vi.hoisted(() => ({
    hostedLandingPage: vi.fn(),
    getAccessContextMock: vi.fn(),
    getWorkflowCountMock: vi.fn(),
}));

vi.mock('@/hosted', () => ({ hostedLandingPage }));

vi.mock('@/client/sdk.gen', () => ({
    getAccessContextApiV1UserAccessGet: getAccessContextMock,
    getWorkflowCountApiV1WorkflowCountGet: getWorkflowCountMock,
}));

const VIEWER = ['workflows.read', 'calls.read', 'campaigns.read', 'settings.read', 'members.read'];
const EDITOR = [...VIEWER, 'calls.content.read', 'workflows.write', 'workflows.publish'];

function access(permissions: string[], workspace: object | null = { id: 1, name: 'Acme', role: 'x' }) {
    return { data: { workspace, permissions } };
}

describe('getRedirectUrl', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        vi.spyOn(console, 'error').mockImplementation(() => {});
        hostedLandingPage.mockResolvedValue(null);
        getWorkflowCountMock.mockResolvedValue({ data: { total: 0, active: 0 } });
    });

    it('honours a landing page supplied by the hosted build', async () => {
        hostedLandingPage.mockResolvedValue('/hosted');

        expect(await getRedirectUrl('t')).toBe('/hosted');
        expect(getAccessContextMock).not.toHaveBeenCalled();
    });

    it('still chooses a workspace landing page if the hosted lookup rejects', async () => {
        hostedLandingPage.mockRejectedValueOnce(new TypeError('fetch failed'));
        getAccessContextMock.mockResolvedValue(access([], null));

        expect(await getRedirectUrl('t')).toBe('/workspace');
        expect(getAccessContextMock).toHaveBeenCalledWith({ headers: { Authorization: 'Bearer t' } });
    });

    it('sends a member who can build agents to the agent list when they have agents', async () => {
        getAccessContextMock.mockResolvedValue(access(EDITOR));
        getWorkflowCountMock.mockResolvedValue({ data: { total: 3, active: 2 } });

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });

    it('sends a member who can build agents to agent creation when they have none', async () => {
        getAccessContextMock.mockResolvedValue(access(EDITOR));

        expect(await getRedirectUrl('t')).toBe('/workflow/create');
    });

    it('sends a read-only member to the agent list even when there are no agents', async () => {
        getAccessContextMock.mockResolvedValue(access(VIEWER));

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });

    it('sends a user without a workspace to the workspace page', async () => {
        getAccessContextMock.mockResolvedValue(access([], null));

        expect(await getRedirectUrl('t')).toBe('/workspace');
        expect(getWorkflowCountMock).not.toHaveBeenCalled();
    });

    it('sends a role that cannot see agents to the workspace page', async () => {
        getAccessContextMock.mockResolvedValue(access(['members.read']));

        expect(await getRedirectUrl('t')).toBe('/workspace');
    });

    it('falls back to the agent list when the access context cannot be loaded', async () => {
        getAccessContextMock.mockResolvedValue({ error: { detail: 'boom' } });

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });

    it('falls back to the agent list when the access request rejects', async () => {
        getAccessContextMock.mockRejectedValue(new TypeError('fetch failed'));

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });

    it('falls back to the agent list when agents cannot be counted', async () => {
        getAccessContextMock.mockResolvedValue(access(EDITOR));
        getWorkflowCountMock.mockResolvedValue({ error: { detail: 'boom' } });

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });

    it('falls back to the agent list when the count request rejects', async () => {
        getAccessContextMock.mockResolvedValue(access(EDITOR));
        getWorkflowCountMock.mockRejectedValue(new TypeError('fetch failed'));

        expect(await getRedirectUrl('t')).toBe('/workflow');
    });
});
