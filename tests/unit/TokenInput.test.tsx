import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';

// TokenInput calls useLanguage() for its labels. The context provider does a
// network fetch of locale messages on mount (LanguageContext.tsx) — irrelevant
// to this component's logic — so we stub the hook to return empty messages,
// which drives TokenInput through its English fallback strings.
vi.mock('@/contexts/LanguageContext', () => ({
  useLanguage: () => ({ messages: {} }),
}));

import TokenInput from '@/components/TokenInput';

afterEach(cleanup);

const baseProps = {
  selectedPlatform: 'github' as const,
  setSelectedPlatform: () => {},
  accessToken: '',
  setAccessToken: () => {},
};

describe('TokenInput', () => {
  it('renders extraSection when provided and omits it otherwise (D5 by construction)', () => {
    const { rerender } = render(
      <TokenInput {...baseProps} extraSection={<div data-testid="extra">SLOT</div>} />,
    );
    expect(screen.getByTestId('extra')).toBeInTheDocument();

    // Absent: the home onboarding modal passes nothing → no slot rendered.
    rerender(<TokenInput {...baseProps} />);
    expect(screen.queryByTestId('extra')).not.toBeInTheDocument();
  });

  it('Show/Hide toggle flips the input type between password and text', async () => {
    const user = userEvent.setup();
    render(<TokenInput {...baseProps} />);
    const input = screen.getByLabelText(/Personal Access Token/i) as HTMLInputElement;
    expect(input).toHaveAttribute('type', 'password'); // pole: hidden by default

    await user.click(screen.getByRole('button', { name: /show token/i }));
    expect(input).toHaveAttribute('type', 'text'); // pole: revealed

    await user.click(screen.getByRole('button', { name: /hide token/i }));
    expect(input).toHaveAttribute('type', 'password');
  });

  it('Clear button renders only when a token is stored (and onClearStoredToken is wired)', async () => {
    const onClear = vi.fn();
    const { rerender } = render(<TokenInput {...baseProps} />);
    expect(screen.queryByRole('button', { name: /clear stored token/i })).not.toBeInTheDocument();

    rerender(<TokenInput {...baseProps} hasStoredToken onClearStoredToken={onClear} />);
    const clearBtn = screen.getByRole('button', { name: /clear stored token/i });
    expect(clearBtn).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(clearBtn);
    expect(onClear).toHaveBeenCalledOnce();
  });

  it('hasStoredToken switches the placeholder + note to the "stored" copy', () => {
    render(<TokenInput {...baseProps} hasStoredToken />);
    const input = screen.getByLabelText(/Personal Access Token/i);
    expect(input).toHaveAttribute('placeholder', expect.stringContaining('stored'));
    expect(screen.getByText(/stored encrypted on the server/i)).toBeInTheDocument();
  });
});

// ─── negative poles: the collapsed / gated-off configurations ─────────────────
describe('TokenInput — negative poles', () => {
  it('showTokenSection=false collapses the box: no token input, no platform buttons', () => {
    // The toggle stays (it is what re-opens the box) but the whole
    // token panel below it is gated behind showTokenSection.
    render(
      <TokenInput {...baseProps} showTokenSection={false} onToggleTokenSection={() => {}} />,
    );
    expect(screen.getByRole('button', { name: /access tokens/i })).toBeInTheDocument();
    expect(screen.queryByLabelText(/Personal Access Token/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /show token/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'GitHub' })).not.toBeInTheDocument();
  });

  it('no onToggleTokenSection ⇒ no toggle button (the home/regen shape keeps the box always-open)', () => {
    render(<TokenInput {...baseProps} />);
    expect(screen.queryByRole('button', { name: /access tokens/i })).not.toBeInTheDocument();
    // Panel itself still renders (showTokenSection defaults to true).
    expect(screen.getByLabelText(/Personal Access Token/i)).toBeInTheDocument();
  });

  it('allowPlatformChange=false hides the platform selector (GenerationModal shape)', () => {
    render(<TokenInput {...baseProps} allowPlatformChange={false} />);
    expect(screen.queryByRole('button', { name: 'GitHub' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'GitLab' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Bitbucket' })).not.toBeInTheDocument();
    // The token input is still there — only the platform switch is gone.
    expect(screen.getByLabelText(/Personal Access Token/i)).toBeInTheDocument();
  });

  it('Clear button needs BOTH hasStoredToken AND onClearStoredToken — stored alone is not enough', () => {
    // hasStoredToken true but no handler wired (line: `hasStoredToken &&
    // onClearStoredToken`) → the Clear affordance must not appear.
    render(<TokenInput {...baseProps} hasStoredToken />);
    expect(screen.queryByRole('button', { name: /clear stored token/i })).not.toBeInTheDocument();
  });
});
