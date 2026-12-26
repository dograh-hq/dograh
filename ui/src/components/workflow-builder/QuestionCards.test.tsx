import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { QuestionCards } from './QuestionCards';

describe('builder question cards', () => {
    it('submits multiple selections and a custom answer against the pending interrupt', () => {
        const submit = vi.fn();
        render(<QuestionCards disabled={false} onSubmit={submit} pending={[{ id: 'pending-1', kind: 'questions', questions: [{ id: 'fields', title: 'What should it collect?', kind: 'multiple', options: ['Name', 'Email'], allow_custom: true }] }]} />);
        expect((screen.getByText('Continue') as HTMLButtonElement).disabled).toBe(true);
        fireEvent.click(screen.getByText('Name'));
        fireEvent.click(screen.getByText('Email'));
        fireEvent.change(screen.getByLabelText('Custom answer: What should it collect?'), { target: { value: 'Appointment time\nTreatment interest\nName' } });
        fireEvent.click(screen.getByText('Continue'));
        expect(submit).toHaveBeenCalledWith({ 'pending-1': { fields: ['Name', 'Email', 'Appointment time', 'Treatment interest'] } });
    });

    it('replaces a single choice when the user types a custom answer', () => {
        const submit = vi.fn();
        render(<QuestionCards disabled={false} onSubmit={submit} pending={[{ id: 'pending-2', kind: 'questions', questions: [{ id: 'structure', title: 'How should it work?', kind: 'single', options: ['One prompt', 'Separate stages'], allow_custom: true }] }]} />);
        fireEvent.click(screen.getByText('One prompt'));
        fireEvent.change(screen.getByLabelText('Custom answer: How should it work?'), { target: { value: 'Choose for me' } });
        fireEvent.click(screen.getByText('Continue'));
        expect(submit).toHaveBeenCalledWith({ 'pending-2': { structure: ['Choose for me'] } });
    });
});

it('blocks more than twenty answers and recovers when corrected', () => {
    const submit = vi.fn();
    render(<QuestionCards disabled={false} onSubmit={submit} pending={[{ id: 'pending', kind: 'questions', questions: [{ id: 'fields', title: 'Fields?', kind: 'multiple', options: ['Name'], allow_custom: true }] }]} />);
    const answers = Array.from({ length: 21 }, (_, i) => `Field ${i}`);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: answers.join('\n') } });
    expect(screen.getByRole('alert').textContent).toContain('at most 20');
    fireEvent.click(screen.getByText('Continue'));
    expect(submit).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: answers.slice(0, 20).join('\n') } });
    fireEvent.click(screen.getByText('Continue'));
    expect(submit).toHaveBeenCalledOnce();
});

it('offers to skip only a skippable card and never sends partial answers', () => {
    const submit = vi.fn();
    const skip = vi.fn();
    const question = { id: 'hours', title: 'Opening hours?', kind: 'text' as const, options: [], allow_custom: true };
    const { rerender } = render(<QuestionCards disabled={false} onSubmit={submit} onSkip={skip} skipLabel="Build with these assumptions" pending={[{ id: 'pending', kind: 'questions', questions: [question] }]} />);
    expect(screen.queryByRole('button', { name: 'Build with these assumptions' })).toBeNull();
    rerender(<QuestionCards disabled={false} onSubmit={submit} onSkip={skip} skipLabel="Build with these assumptions" pending={[{ id: 'pending', kind: 'questions', skippable: true, questions: [question] }]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Build with these assumptions' }));
    expect(skip).toHaveBeenCalledOnce();
    expect(submit).not.toHaveBeenCalled();
});
