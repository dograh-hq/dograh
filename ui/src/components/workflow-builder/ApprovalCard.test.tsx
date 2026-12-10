import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import type { BuilderInterrupt } from '@/client/types.gen';

import { ApprovalCard } from './ApprovalCard';

const tool: BuilderInterrupt = {
    id: 'interrupt-1', kind: 'approval', action: 'create_tool', title: 'Create the tool “Lookup order”',
    plain_language: 'Looks up an order by number when the caller asks about delivery.',
    tool: { name: 'Lookup order', definition: { type: 'http_api', config: { url: 'https://example.test' } } },
};

it('approves a new tool exactly as shown, with no feedback', () => {
    const onSubmit = vi.fn();
    render(<ApprovalCard interrupt={tool} disabled={false} onSubmit={onSubmit} />);
    expect(screen.getByText('Create the tool “Lookup order”')).toBeTruthy();
    expect(screen.getByText('API call')).toBeTruthy();
    expect(screen.getByText(/Looks up an order by number/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Approve & create' }));
    expect(onSubmit).toHaveBeenCalledWith({ interrupt_id: 'interrupt-1', decision: 'approve', feedback: '' });
});

it('sends the reason when a change is rejected', () => {
    const onSubmit = vi.fn();
    render(<ApprovalCard interrupt={{ ...tool, action: 'update_tool', warning: 'This tool is shared. The change affects every agent that uses it.', tool_uuid: 'uuid-1' }} disabled={false} onSubmit={onSubmit} />);
    expect(screen.getByText(/affects every agent/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    fireEvent.change(screen.getByLabelText('What should change? (optional)'), { target: { value: ' Make a separate tool ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send feedback' }));
    expect(onSubmit).toHaveBeenCalledWith({ interrupt_id: 'interrupt-1', decision: 'deny', feedback: 'Make a separate tool' });
});

it('shows a settings change as old and new values', () => {
    render(<ApprovalCard disabled={false} onSubmit={vi.fn()} interrupt={{
        id: 'interrupt-2', kind: 'approval', action: 'update_agent_settings', title: 'Change voice and model settings',
        plain_language: 'Switches to the Aria voice.', details: [{ label: 'Voice', before: 'luna', after: 'aria' }, { label: 'Language', before: null, after: 'en' }],
        warning: 'Aria speaks English only.',
    }} />);
    expect(screen.getByText('luna')).toBeTruthy();
    expect(screen.getByText('aria')).toBeTruthy();
    expect(screen.getByText('Not set')).toBeTruthy();
    expect(screen.getByText('Aria speaks English only.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Approve change' })).toBeTruthy();
    expect(screen.queryByText('Tool definition')).toBeNull();
});

it('names the consequence when replacing a saved agent and can be disabled', () => {
    render(<ApprovalCard disabled onSubmit={vi.fn()} interrupt={{
        id: 'interrupt-3', kind: 'approval', action: 'replace_agent', title: 'Replace this agent?',
        plain_language: 'You asked for a pizza ordering agent.', warning: 'This replaces every step and prompt of the saved agent.',
    }} />);
    const approve = screen.getByRole('button', { name: 'Replace this agent' }) as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    expect(screen.getByText(/replaces every step/)).toBeTruthy();
});
