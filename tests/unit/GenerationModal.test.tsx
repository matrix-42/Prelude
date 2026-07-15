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
  it('prefills all four filter inputs from props, including an empty value', () => {
    render(
      <GenerationModal
        {...makeProps({
          excludedDirs: 'node_modules\ndist',
          excludedFiles: '*.test.ts\n*.snap',
          includedDirs: 'src\napi',
          includedFiles: '',
        })}
      />,
    );

    expect(document.querySelector('#gen-excl-dirs')).toHaveValue('node_modules\ndist');
    expect(document.querySelector('#gen-excl-files')).toHaveValue('*.test.ts\n*.snap');
    expect(document.querySelector('#gen-incl-dirs')).toHaveValue('src\napi');
    expect(document.querySelector('#gen-incl-files')).toHaveValue('');
  });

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

  it('flushes all four edited filters, including empty-to-set and set-to-empty changes', async () => {
    const onGenerate = vi.fn();
    const user = userEvent.setup();
    render(
      <GenerationModal
        {...makeProps({
          onGenerate,
          excludedDirs: 'node_modules\ndist',
          excludedFiles: '*.test.ts\n*.snap',
          includedDirs: 'src\napi',
          includedFiles: '',
        })}
      />,
    );

    const excludedDirs = document.querySelector('#gen-excl-dirs') as HTMLTextAreaElement;
    const excludedFiles = document.querySelector('#gen-excl-files') as HTMLTextAreaElement;
    const includedDirs = document.querySelector('#gen-incl-dirs') as HTMLTextAreaElement;
    const includedFiles = document.querySelector('#gen-incl-files') as HTMLTextAreaElement;
    await user.clear(excludedDirs);
    await user.type(excludedDirs, 'node_modules\nbuild');
    await user.clear(excludedFiles); // set -> empty
    await user.clear(includedDirs);
    await user.type(includedDirs, 'src');
    await user.type(includedFiles, '*.py'); // empty -> set
    await user.click(screen.getByTestId('generation-confirm'));

    expect(onGenerate).toHaveBeenCalledTimes(1);
    expect(onGenerate).toHaveBeenCalledWith(undefined, {
      excludedDirs: 'node_modules\nbuild',
      excludedFiles: '',
      includedDirs: 'src',
      includedFiles: '*.py',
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

  // Negative-pole boundaries where computeStatus regressions would hide.
  it('whitespace-only guidance (equal to file) reads as "Empty", not "Unsaved changes"', () => {
    // text === fileText so it is NOT "Unsaved changes"; !text.trim() then
    // classifies whitespace as Empty rather than "Saved — not yet applied".
    render(<GenerationModal {...makeProps({ guidanceText: '   ', guidanceFileText: '   ', guidanceUsed: null })} />);
    expect(screen.getByText('Empty')).toBeInTheDocument();
    expect(screen.queryByText('Unsaved changes')).not.toBeInTheDocument();
    expect(screen.queryByText('Saved — not yet applied')).not.toBeInTheDocument();
  });

  it('saved-but-null-used reads as "Saved — not yet applied" (null used, not just stale used)', () => {
    render(<GenerationModal {...makeProps({ guidanceText: 'x', guidanceFileText: 'x', guidanceUsed: null })} />);
    expect(screen.getByText('Saved — not yet applied')).toBeInTheDocument();
    expect(screen.queryByText('In effect')).not.toBeInTheDocument();
  });
});

// ─── (e) token save — negative poles (empty / whitespace / failure) ──────────
describe('GenerationModal — token save negative poles', () => {
  it('empty field: Save token surfaces a validation message and fires NO request', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState() })} />);

    await user.click(screen.getByTestId('token-save-button'));

    const result = await screen.findByTestId('token-save-result');
    expect(result).toHaveTextContent(/enter a token to save/i);
    expect(result).not.toHaveTextContent(/token saved/i);
    expect(fetchMock).not.toHaveBeenCalled(); // negative pole: no PUT on empty
  });

  it('whitespace-only field trims to empty: validation message, NO request (proves .trim())', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState() })} />);

    await user.type(screen.getByLabelText(/Personal Access Token/i), '   ');
    await user.click(screen.getByTestId('token-save-button'));

    const result = await screen.findByTestId('token-save-result');
    expect(result).toHaveTextContent(/enter a token to save/i);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('non-2xx response: shows "Save failed", keeps the typed token, renders NO success', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false, status: 401, json: async () => ({ detail: 'bad credentials' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState() })} />);

    const input = screen.getByLabelText(/Personal Access Token/i) as HTMLInputElement;
    await user.type(input, 'ghp_bad');
    await user.click(screen.getByTestId('token-save-button'));

    const result = await screen.findByTestId('token-save-result');
    expect(result).toHaveTextContent(/save failed/i);
    expect(result).toHaveTextContent(/bad credentials/i);
    expect(result).not.toHaveTextContent(/token saved/i);
    expect(input.value).toBe('ghp_bad'); // NOT cleared — clearing is success-only
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][1].method).toBe('PUT');
  });

  it('fetch rejects (network error): shows "Save failed", renders NO success', async () => {
    const fetchMock = vi.fn().mockRejectedValue(new Error('network down'));
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState() })} />);

    await user.type(screen.getByLabelText(/Personal Access Token/i), 'ghp_x');
    await user.click(screen.getByTestId('token-save-button'));

    const result = await screen.findByTestId('token-save-result');
    expect(result).toHaveTextContent(/save failed/i);
    expect(result).toHaveTextContent(/network down/i);
    expect(result).not.toHaveTextContent(/token saved/i);
  });

  it('no tokenState (sibling list unknown): PUT forces apply_to_siblings=false, no checkbox shown', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true, json: async () => ({ recovery_status: 'created' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    // repoKey present (save section renders) but tokenState omitted entirely.
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk' })} />);

    // Undisclosed multi-wiki writes are forbidden ⇒ the checkbox never renders.
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();

    await user.type(screen.getByLabelText(/Personal Access Token/i), 'ghp_new');
    await user.click(screen.getByTestId('token-save-button'));

    await screen.findByTestId('token-save-result');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = JSON.parse(fetchMock.mock.calls[0][1].body);
    expect(body).toMatchObject({ repo_key: 'rk', token: 'ghp_new', apply_to_siblings: false });
  });
});

// ─── (f) token-health copy variants — the four states + the no-warning pole ──
// Copy lives OUTSIDE page.tsx (GenerationModal.expiryLine). Product rule
// (user 2026-07-10): messaging must be SIMPLE — no consecutive-failure jargon.
describe('GenerationModal — token-health copy variants', () => {
  const renderExpiry = (over: Parameters<typeof tokenState>[0]) =>
    render(<GenerationModal {...makeProps({ showTokenInput: true, repoKey: 'rk', tokenState: tokenState(over) })} />);

  it('no stored token: renders NO expiry line at all (nothing to warn about)', () => {
    renderExpiry({ stored: false });
    expect(screen.getByTestId('token-save-section')).toBeInTheDocument(); // section still there
    expect(screen.queryByTestId('token-expiry-line')).not.toBeInTheDocument();
  });

  it('healthy (state=ok): informational copy only — NO warning phrasing', () => {
    renderExpiry({ state: 'ok', expires_at: '2027-01-01', days_left: 120, verified_at: '2026-06-01T00:00:00Z' });
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/token expires 2027-01-01/i);
    expect(line).toHaveTextContent(/120 days left/i);
    // The healthy pole must NOT read as a warning.
    expect(line).not.toHaveTextContent(/save a replacement/i);
    expect(line).not.toHaveTextContent(/will fail/i);
    expect(line).not.toHaveTextContent(/authentication errors/i);
  });

  it('expiring-soon: warns to replace soon', () => {
    renderExpiry({ state: 'expiring', expires_at: '2026-07-20', days_left: 5 });
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/token expires 2026-07-20/i);
    expect(line).toHaveTextContent(/5 days left/i);
    expect(line).toHaveTextContent(/save a replacement soon/i);
  });

  it('expired: states updates will fail until replaced', () => {
    renderExpiry({ state: 'expired', expires_at: '2026-07-01' });
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/token expired 2026-07-01/i);
    expect(line).toHaveTextContent(/updates will fail until it is replaced/i);
  });

  it('auth-failing: simple copy — NO failure-count / consecutive jargon, NO digits', () => {
    renderExpiry({ state: 'auth_failing', auth_fail_count: 7 });
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/authentication errors/i);
    expect(line).toHaveTextContent(/likely expired or revoked/i);
    // Simplicity rule: none of the internal diagnostic vocabulary leaks.
    expect(line).not.toHaveTextContent(/three in a row/i);
    expect(line).not.toHaveTextContent(/consecutive/i);
    expect(line).not.toHaveTextContent(/count/i);
    expect(line).not.toHaveTextContent(/\d/); // the 7 fail-count must not appear
  });

  it('unknown provider expiry: states expiry is unknown', () => {
    renderExpiry({ state: 'unknown', probe_error: null });
    const line = screen.getByTestId('token-expiry-line');
    expect(line).toHaveTextContent(/token expiry unknown/i);
  });
});

// ─── (g) modal-level negative poles: disabled/absent affordances ─────────────
describe('GenerationModal — disabled / absent affordances', () => {
  it('regen Save-to-file is disabled when guidance is not dirty, enabled once it differs', () => {
    const { rerender } = render(
      <GenerationModal {...makeProps({ isRegen: true, guidanceText: 'x', guidanceFileText: 'x' })} />,
    );
    expect(screen.getByTestId('guidance-save-button')).toBeDisabled(); // not dirty

    rerender(<GenerationModal {...makeProps({ isRegen: true, guidanceText: 'x', guidanceFileText: 'y' })} />);
    expect(screen.getByTestId('guidance-save-button')).not.toBeDisabled(); // dirty
  });

  it('"Revert to saved" is absent when not dirty and present once dirty', () => {
    const { rerender } = render(
      <GenerationModal {...makeProps({ guidanceText: 'x', guidanceFileText: 'x' })} />,
    );
    expect(screen.queryByRole('button', { name: /revert to saved/i })).not.toBeInTheDocument();

    rerender(<GenerationModal {...makeProps({ guidanceText: 'edited', guidanceFileText: 'x' })} />);
    expect(screen.getByRole('button', { name: /revert to saved/i })).toBeInTheDocument();
  });

  it('Generate is disabled while guidanceBusy', () => {
    render(<GenerationModal {...makeProps({ guidanceBusy: true })} />);
    expect(screen.getByTestId('generation-confirm')).toBeDisabled();
  });

  it('no token/auth flags: the whole Access section is absent (public/local shape)', () => {
    render(<GenerationModal {...makeProps({ showTokenInput: false, authRequired: false, isAuthLoading: false })} />);
    expect(screen.queryByLabelText(/Personal Access Token/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Access' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Authorization Code/i)).not.toBeInTheDocument();
  });

  it('isAuthLoading gates the auth-code input off; clearing it reveals the field', () => {
    const { rerender } = render(
      <GenerationModal {...makeProps({ authRequired: true, isAuthLoading: true })} />,
    );
    expect(screen.getByText(/loading authentication status/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Authorization Code/i)).not.toBeInTheDocument();

    rerender(<GenerationModal {...makeProps({ authRequired: true, isAuthLoading: false })} />);
    expect(screen.getByLabelText(/Authorization Code/i)).toBeInTheDocument();
  });

  it('token-required warning shows only while the field is empty, clears once a token is typed', async () => {
    const user = userEvent.setup();
    render(<GenerationModal {...makeProps({ showTokenInput: true })} />);
    expect(screen.getByText(/a personal access token is required/i)).toBeInTheDocument();

    await user.type(screen.getByLabelText(/Personal Access Token/i), 'ghp_typed');
    expect(screen.queryByText(/a personal access token is required/i)).not.toBeInTheDocument();
  });
});

beforeEach(() => {
  vi.unstubAllGlobals();
});
