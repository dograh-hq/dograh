import { fireEvent, render, screen } from '@testing-library/react';
import { beforeAll, expect, it, vi } from 'vitest';

import { UnsavedChangesProvider } from '@/context/UnsavedChangesContext';
import { resolveWorkflowConfigurations } from '@/types/workflow-configurations';

import { WorkflowSettingsSections } from './WorkflowSettingsSections';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ user: { id: '1' }, loading: false }) }));
vi.mock('@/context/OrgConfigContext', () => ({ useOrgConfig: () => ({ config: null, loading: false }) }));

beforeAll(() => {
    vi.stubGlobal('IntersectionObserver', class { observe() { /* not needed */ } disconnect() { /* not needed */ } });
});

// The real forms, with one that copies saved values on each side of the
// dictionary. The rest need the API and are left out.
const HIDDEN = ['models', 'voicemail', 'deployment', 'report', 'identity'];
const sections = (saved: { dictionary: string; max_call_duration: number }, formKey: (section: string) => number) => <UnsavedChangesProvider>
    <WorkflowSettingsSections
        workflowId={12} workflowName="Agent" hide={HIDDEN} formKey={formKey}
        workflowConfigurations={resolveWorkflowConfigurations(saved)} dictionary={saved.dictionary}
        defaultCallDispositions={[]} defaultAnswerClassifierPrompt="" textChatInactivityTimeoutConstraints={null} widgetTextDefaults={null}
        templateContextVariables={{}} saveWorkflowConfigurations={vi.fn()} saveTemplateContextVariables={vi.fn()} saveDictionary={vi.fn()}
    />
</UnsavedChangesProvider>;
const words = () => screen.getByPlaceholderText(/Enter words separated by comma/) as HTMLTextAreaElement;
const duration = () => (screen.getByLabelText(/Max Call Duration/i) as HTMLInputElement).value;

it('mounts a form again when its key changes and keeps the one whose key is held', () => {
    const view = render(sections({ dictionary: '', max_call_duration: 300 }, () => 0));
    expect(duration()).toBe('300');
    fireEvent.change(words(), { target: { value: 'Dograh, Twilio' } });
    // A variable that is only half entered does not count as an unsaved edit.
    fireEvent.change(screen.getByPlaceholderText('Enter variable key'), { target: { value: 'first_name' } });

    // The forms around the dictionary start again; the dictionary is held.
    view.rerender(sections({ dictionary: 'Vonage', max_call_duration: 600 }, section => (section === 'dictionary' ? 0 : 1)));
    expect(duration()).toBe('600');
    expect(words().value).toBe('Dograh, Twilio');

    // Once its own key changes, it takes the saved value too.
    view.rerender(sections({ dictionary: 'Vonage', max_call_duration: 600 }, () => 2));
    expect(words().value).toBe('Vonage');
    // The variables form holds no copy of the settings, so it is never
    // mounted again and what was typed there stays.
    expect((screen.getByPlaceholderText('Enter variable key') as HTMLInputElement).value).toBe('first_name');
});
