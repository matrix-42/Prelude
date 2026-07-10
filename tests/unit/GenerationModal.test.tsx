import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import React from 'react';

// Heavy children mocked so the suite stays fast and free of ESM-only deps:
//  - Markdown pulls react-markdown + react-syntax-highlighter + Mermaid
//    (mermaid, svg-pan-zoom). It only renders on the Preview tab (default is
//    Edit), so a stub is behaviourally faithful for these tests.
vi.mock('@/components/Markdown', () => ({
  default: ({ content }: { content: string }) => <div data-testid="markdown">{content}</div>,
}));
//  - TokenInput calls useLanguage(), whose provider fetches locale messages on
//    mount. Stub the hook so the real (logic-bearing) TokenInput still renders,
//    driven through its English fallback strings.
vi.mock('@/contexts/LanguageContext', () => ({
  useLanguage: () => ({ messages: {} }),
}));

import { GenerationModal, type StoredTokenState } from '@/components/jobs/GenerationModal';

afterEach(cleanup);

type Props = React.ComponentProps<typeof GenerationModal>;

function makeProps(overrides: Partial<Props> = {}): Props {
  return {
    isOpen: true,
    onClose: vi.fn(),
    isRegen: false,
    excludedDirs: '', setExcludedDirs: vi.fn(),
    excludedFiles: '', setExcludedFiles: vi.fn(),
    includedDirs: '', setIncludedDirs: vi.fn(),
    includedFiles: '', setIncludedFiles: vi.fn(),
    guidanceText: '', setGuidanceText: vi.fn(),
    guidanceFileText: '', guidanceUsed: null, guidancePath: '',
    guidanceBusy: false, onSaveGuidance: vi.fn().mockResolvedValue(undefined),
    showTokenInput: false,
    authRequired: false, authCode: '', setAuthCode: vi.fn(), isAuthLoading: false,
    onGenerate: vi.fn(),
    ...overrides,
  };
}

const tokenState = (over: Partial<StoredTokenState> = {}): StoredTokenState => ({
  stored: true,
  expires_at: null, verified_at: null, probe_error: null, days_left: null,
  state: 'ok', siblings: [],
  ...over,
});

// ─── (a) fresh-onboard vs regen shape ─────────────────────────────────────────
describe('GenerationModal — fresh-onboard vs regen shape', () => {
  it('fresh onboard: no Save-to-file button; branch + subfolder inputs enabled', () => {
    render(<GenerationModal {...makeProps({ isRegen: false })} />);
    expect(screen.queryByTestId('guidance-save-button')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Branch')).not.toBeDisabled();
    expect(screen.getByTestId('gen-subfolder')).not.toBeDisabled();
  });

  it('regen: Save-to-file button present; branch + subfolder inputs disabled (fixed identity)', () => {
    render(<GenerationModal {...makeProps({ isRegen: true })} />);
    expect(screen.getByTestId('guidance-save-button')).toBeInTheDocument();
    expect(screen.getByLabelText('Branch')).toBeDisabled();
    expect(screen.getByTestId('gen-subfolder')).toBeDisabled();
  });
});

// ─── (b) save-token section — D5 gating, expiry variants, siblings ────────────
describe('GenerationModal — token save section (D5)', () => {
  it('renders the save-token section only when repoKey is present', () => {
    const { rerender } = render(
      <GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState() })} />,
    );
    expect(screen.getByTestId('token-save-section')).toBeInTheDocument();

    // Absent repoKey = the home onboarding modal shape → no save UI.
    rerender(<GenerationModal {...makeProps({ showTokenInput: true })} />);
    expect(screen.queryByTestId('token-save-section')).not.toBeInTheDocument();
  });

  it('auth_failing renders the authentication-error expiry line', () => {
    render(
      <GenerationModal
        {...makeProps({
          showTokenInput: true, repoKey: 'rk',
          tokenState: tokenState({ state: 'auth_failing', auth_fail_count: 3 }),
        })}
      />,
    );
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/authentication errors/i);
    // The failure COUNT is deliberately NOT in user-facing copy (user
    // feedback 2026-07-10: the action is the same regardless of count —
    // diagnostic detail stays in the API/stats, not the banner).
    expect(line).not.toHaveTextContent(/×/);
  });

  it('sibling checkbox appears only when siblings are non-empty', () => {
    const { rerender } = render(
      <GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState({ siblings: [] }) })} />,
    );
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();

    rerender(
      <GenerationModal
        {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState({ siblings: ['a', 'b'] }) })}
      />,
    );
    expect(screen.getByRole('checkbox')).toBeChecked(); // default: apply to siblings
  });

  it('unticking siblings flips apply_to_siblings=false in the PUT', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ recovery_status: 'created' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(
      <GenerationModal
        {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState({ siblings: ['sib1'] }) })}
      />,
    );

    // Uncontrolled token input — set its DOM value by typing.
    await user.type(screen.getByLabelText(/Personal Access Token/i), 'ghp_new');
    await user.click(screen.getByRole('checkbox')); // untick
    await user.click(screen.getByTestId('token-save-button'));

    await screen.findByTestId('token-save-result'); // wait for the async PUT to resolve
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/secrets/token');
    expect(init.method).toBe('PUT');
    const body = JSON.parse(init.body);
    expect(body).toMatchObject({ repo_key: 'rk', token: 'ghp_new', apply_to_siblings: false });
  });
});

// ─── (c) handleGenerate: flush filters + submit the DOM token value ──────────
describe('GenerationModal — handleGenerate', () => {
  it('calls onGenerate with the typed (uncontrolled) token and the flushed filters', async () => {
    const onGenerate = vi.fn();
    const user = userEvent.setup();
    render(
      <GenerationModal
        {...makeProps({
          showTokenInput: true, onGenerate,
          excludedDirs: 'node_modules', excludedFiles: '*.test.ts',
          includedDirs: 'src', includedFiles: '*.ts',
        })}
      />,
    );

    await user.type(screen.getByLabelText(/Personal Access Token/i), 'ghp_typed');
    await user.click(screen.getByTestId('generation-confirm'));

    expect(onGenerate).toHaveBeenCalledTimes(1);
    const [token, filters] = onGenerate.mock.calls[0];
    expect(token).toBe('ghp_typed');
    expect(filters).toEqual({
      excludedDirs: 'node_modules', excludedFiles: '*.test.ts',
      includedDirs: 'src', includedFiles: '*.ts',
    });
  });

  it('passes token=undefined when the field is left blank (public repo)', async () => {
    const onGenerate = vi.fn();
    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true, onGenerate })} />);
    await user.click(screen.getByTestId('generation-confirm'));
    expect(onGenerate).toHaveBeenCalledWith(undefined, expect.any(Object));
  });
});

// ─── (d) status chip — computeStatus, all four states ────────────────────────
describe('GenerationModal — guidance status chip', () => {
  it.each([
    { label: 'Empty', props: { guidanceText: '', guidanceFileText: '', guidanceUsed: null } },
    { label: 'Unsaved changes', props: { guidanceText: 'x', guidanceFileText: 'y', guidanceUsed: null } },
    { label: 'In effect', props: { guidanceText: 'x', guidanceFileText: 'x', guidanceUsed: 'x' } },
    { label: 'Saved — not yet applied', props: { guidanceText: 'x', guidanceFileText: 'x', guidanceUsed: 'old' } },
  ])('shows "$label"', ({ label, props }) => {
    render(<GenerationModal {...makeProps(props)} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });
});

beforeEach(() => {
  vi.unstubAllGlobals();
});
