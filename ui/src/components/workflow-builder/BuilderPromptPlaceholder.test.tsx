import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { BUILDER_STARTERS, BuilderPromptPlaceholder } from './BuilderPromptPlaceholder';

function mockReduceMotion(reduce: boolean) {
    vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
        matches: reduce, media: query,
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
        addListener: vi.fn(), removeListener: vi.fn(), onchange: null, dispatchEvent: vi.fn(),
    })));
}

beforeEach(() => mockReduceMotion(true));
afterEach(() => vi.unstubAllGlobals());

it('renders nothing when inactive', () => {
    const { container } = render(<BuilderPromptPlaceholder examples={BUILDER_STARTERS} active={false} />);
    expect(container.firstChild).toBeNull();
});

it('shows a single static example under reduce-motion', () => {
    render(<BuilderPromptPlaceholder examples={BUILDER_STARTERS} active />);
    expect(BUILDER_STARTERS.some(example => screen.queryByText(example) !== null)).toBe(true);
});
