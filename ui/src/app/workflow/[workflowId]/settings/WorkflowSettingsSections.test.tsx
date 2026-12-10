import { fireEvent, render, screen } from '@testing-library/react';
import { beforeAll, expect, it, vi } from 'vitest';

import { UnsavedChangesProvider } from '@/context/UnsavedChangesContext';
import { resolveWorkflowConfigurations } from '@/types/workflow-configurations';

import { WorkflowSettingsSections } from './WorkflowSettingsSections';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));

beforeAll(() => {
    vi.stubGlobal('IntersectionObserver', class { observe() { /* not needed */ } disconnect() { /* not needed */ } });
});

const OTHERS = ['general', 'models', 'variables', 'prompt-caching', 'voicemail', 'deployment', 'report', 'identity'];
const sections = (dictionary: string, key: number) => <UnsavedChangesProvider>
    <WorkflowSettingsSections
        workflowId={12} workflowName="Agent" hide={OTHERS} formKey={() => key}
        workflowConfigurations={resolveWorkflowConfigurations({ dictionary })} dictionary={dictionary}
        defaultCallDispositions={[]} defaultAnswerClassifierPrompt="" textChatInactivityTimeoutConstraints={null} widgetTextDefaults={null}
        templateContextVariables={{}} saveWorkflowConfigurations={vi.fn()} saveTemplateContextVariables={vi.fn()} saveDictionary={vi.fn()}
    />
</UnsavedChangesProvider>;

it('keeps what was typed in a form until its key changes, then takes the saved value', () => {
    const view = render(sections('', 0));
    const words = () => screen.getByPlaceholderText(/Enter words separated by comma/) as HTMLTextAreaElement;
    fireEvent.change(words(), { target: { value: 'Dograh, Twilio' } });

    // Saved values change under a form whose key is held: the edit stays.
    view.rerender(sections('Vonage', 0));
    expect(words().value).toBe('Dograh, Twilio');

    // A new key mounts the form again, from what is saved now.
    view.rerender(sections('Vonage', 1));
    expect(words().value).toBe('Vonage');
});
