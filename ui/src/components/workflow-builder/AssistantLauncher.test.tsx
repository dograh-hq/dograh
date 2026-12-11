import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

import { AGENT_SAVED_EVENT, assistantPage } from './assistantContext';
import { AssistantLauncher } from './AssistantLauncher';

const mocks = vi.hoisted(() => ({ pathname: '/tools', mounted: vi.fn(), props: {} as { onSaved?: () => Promise<void> } }));
vi.mock('next/navigation', () => ({ usePathname: () => mocks.pathname }));
vi.mock('@/components/workflow-builder/WorkflowBuilder', () => ({
    WorkflowBuilder: (props: Record<string, unknown>) => { mocks.mounted(); mocks.props = props; return <div data-testid="assistant">{JSON.stringify(props)}</div>; },
}));

beforeEach(() => { mocks.pathname = '/tools'; });

it('works out the section and the agent a page is about', () => {
    expect(assistantPage('/workflow/12/runs')).toEqual({ kind: 'calls', workflow_id: 12 });
    expect(assistantPage('/workflow/12/run/845')).toEqual({ kind: 'call', workflow_id: 12 });
    expect(assistantPage('/workflow/12/settings')).toEqual({ kind: 'settings', workflow_id: 12 });
    expect(assistantPage('/workflow')).toEqual({ kind: 'agents' });
    expect(assistantPage('/usage')).toEqual({ kind: 'calls' });
    expect(assistantPage('/telephony-configurations/3')).toEqual({ kind: 'telephony' });
    expect(assistantPage('/tools/abc')).toEqual({ kind: 'tools' });
    expect(assistantPage('/files')).toEqual({ kind: 'knowledge' });
    expect(assistantPage('/model-configurations')).toEqual({ kind: 'models' });
    expect(assistantPage('/billing')).toEqual({ kind: 'other' });
});

it('stays out of the pages that already hold the builder', () => {
    expect(assistantPage('/workflow/create')).toBeNull();
    expect(assistantPage('/workflow/12')).toBeNull();
    mocks.pathname = '/workflow/12';
    const { container } = render(<AssistantLauncher />);
    expect(container.innerHTML).toBe('');
});

it('opens the assistant for the page, on the agent the page is about', () => {
    mocks.pathname = '/workflow/12/runs';
    render(<AssistantLauncher />);
    expect(screen.queryByTestId('assistant')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Ask Dograh' }));
    expect(JSON.parse(screen.getByTestId('assistant').textContent ?? '')).toEqual({ surface: 'assistant', workflowId: 12 });
});

it('opens with no agent on a general page', () => {
    render(<AssistantLauncher />);
    fireEvent.click(screen.getByRole('button', { name: 'Ask Dograh' }));
    expect(JSON.parse(screen.getByTestId('assistant').textContent ?? '')).toEqual({ surface: 'assistant' });
});

it('starts the panel afresh when the page moves to another agent', () => {
    // The panel keeps what it was showing (an earlier conversation being read,
    // say), so it must not be carried from one agent to the next.
    mocks.pathname = '/workflow/12/runs';
    const view = render(<AssistantLauncher />);
    fireEvent.click(screen.getByRole('button', { name: 'Ask Dograh' }));
    expect(JSON.parse(screen.getByTestId('assistant').textContent ?? '').workflowId).toBe(12);
    const first = screen.getByTestId('assistant');
    mocks.pathname = '/workflow/13/runs';
    view.rerender(<AssistantLauncher />);
    const second = screen.getByTestId('assistant');
    expect(JSON.parse(second.textContent ?? '').workflowId).toBe(13);
    // A new element, not the old one updated in place.
    expect(second).not.toBe(first);
});

it('tells the page which agent the assistant saved a change to', async () => {
    mocks.pathname = '/workflow/12/settings';
    render(<AssistantLauncher />);
    fireEvent.click(screen.getByRole('button', { name: 'Ask Dograh' }));
    const heard = vi.fn();
    window.addEventListener(AGENT_SAVED_EVENT, heard);
    try {
        await mocks.props.onSaved?.();
        expect(heard).toHaveBeenCalledOnce();
        expect((heard.mock.calls[0][0] as CustomEvent<number>).detail).toBe(12);
    } finally { window.removeEventListener(AGENT_SAVED_EVENT, heard); }
});
