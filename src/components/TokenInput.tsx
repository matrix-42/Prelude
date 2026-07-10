'use client';

import React from 'react';
import { useLanguage } from '@/contexts/LanguageContext';

interface TokenInputProps {
  selectedPlatform: 'github' | 'gitlab' | 'bitbucket';
  setSelectedPlatform: (value: 'github' | 'gitlab' | 'bitbucket') => void;
  accessToken: string;
  setAccessToken: (value: string) => void;
  showTokenSection?: boolean;
  onToggleTokenSection?: () => void;
  allowPlatformChange?: boolean;
  /** Phase 2: a token is already stored encrypted on the server for this
   *  repo. The browser never receives it; we just show a masked sentinel
   *  so the user knows a token is in effect. They can type a new one to
   *  replace it; leaving blank reuses the stored one. */
  hasStoredToken?: boolean;
  /** Called when the user requests to clear the server-stored token. */
  onClearStoredToken?: () => void;
  /** Ref to the raw <input> so the caller can read the DOM value at submit
   *  time. Chrome's password-manager can PASSIVELY autofill this field (the
   *  token is visible / revealable) without dispatching an `input` event, so
   *  the controlled `accessToken` state stays empty and the token would be
   *  dropped. Reading `inputRef.current.value` at submit captures the
   *  autofilled value regardless of whether onChange ever fired. */
  inputRef?: React.Ref<HTMLInputElement>;
  /** Extra content rendered inside the token box, below the input row.
   *  Pure slot — this shared component stays logic-free (danger zone D5):
   *  the repo-page GenerationModal passes its save-token controls here;
   *  the home onboarding modal passes nothing and renders as before. */
  extraSection?: React.ReactNode;
}

export default function TokenInput({
  selectedPlatform,
  setSelectedPlatform,
  // `accessToken` is intentionally not consumed: the input is uncontrolled
  // (see the <input> below) so its value lives in the DOM, not this prop.
  setAccessToken,
  showTokenSection = true,
  onToggleTokenSection,
  allowPlatformChange = true,
  hasStoredToken = false,
  onClearStoredToken,
  inputRef,
  extraSection,
}: TokenInputProps) {
  const [revealToken, setRevealToken] = React.useState(false);
  const { messages: t } = useLanguage();

  const platformName = selectedPlatform.charAt(0).toUpperCase() + selectedPlatform.slice(1);

  return (
    <div className="mb-4">
      {onToggleTokenSection && (
        <button
          type="button"
          onClick={onToggleTokenSection}
          className="text-sm text-[var(--accent-primary)] hover:text-[var(--highlight)] flex items-center transition-colors border-b border-[var(--border-color)] hover:border-[var(--accent-primary)] pb-0.5 mb-2"
        >
          {showTokenSection ? t.form?.hideTokens || 'Hide Access Tokens' : t.form?.addTokens || 'Add Access Tokens for Private Repositories'}
        </button>
      )}

      {showTokenSection && (
        <div className="mt-2 p-4 bg-[var(--background)]/50 rounded-md border border-[var(--border-color)]">
          {allowPlatformChange && (
            <div className="mb-3">
              <label className="block text-xs font-medium text-[var(--foreground)] mb-2">
                {t.form?.selectPlatform || 'Select Platform'}
              </label>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setSelectedPlatform('github')}
                  className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-md border transition-all ${selectedPlatform === 'github'
                    ? 'bg-[var(--accent-primary)]/10 border-[var(--accent-primary)] text-[var(--accent-primary)] shadow-sm'
                    : 'border-[var(--border-color)] text-[var(--foreground)] hover:bg-[var(--background)]'
                    }`}
                >
                  <span className="text-sm">GitHub</span>
                </button>
                <button
                  type="button"
                  onClick={() => setSelectedPlatform('gitlab')}
                  className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-md border transition-all ${selectedPlatform === 'gitlab'
                    ? 'bg-[var(--accent-primary)]/10 border-[var(--accent-primary)] text-[var(--accent-primary)] shadow-sm'
                    : 'border-[var(--border-color)] text-[var(--foreground)] hover:bg-[var(--background)]'
                    }`}
                >
                  <span className="text-sm">GitLab</span>
                </button>
                <button
                  type="button"
                  onClick={() => setSelectedPlatform('bitbucket')}
                  className={`flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-md border transition-all ${selectedPlatform === 'bitbucket'
                    ? 'bg-[var(--accent-primary)]/10 border-[var(--accent-primary)] text-[var(--accent-primary)] shadow-sm'
                    : 'border-[var(--border-color)] text-[var(--foreground)] hover:bg-[var(--background)]'
                    }`}
                >
                  <span className="text-sm">Bitbucket</span>
                </button>
              </div>
            </div>
          )}

          <div>
            <label htmlFor="access-token" className="block text-xs font-medium text-[var(--foreground)] mb-2">
              {(t.form?.personalAccessToken || 'Personal Access Token').replace('{platform}', platformName)}
            </label>
            <div className="flex gap-2 items-stretch">
              <input
                id="access-token"
                ref={inputRef}
                type={revealToken ? 'text' : 'password'}
                // UNCONTROLLED (defaultValue, not value): a controlled input
                // reconciles its DOM value back to `accessToken` on every
                // re-render, which WIPES a Chrome password-manager autofill the
                // moment any other field changes (localToken stays '' because
                // passive autofill fires no onChange). Uncontrolled + ref lets
                // the autofilled value persist; the modal reads it at submit.
                // The modal unmounts this subtree when closed (returns null), so
                // each open starts from an empty field — no stale prefill.
                defaultValue=""
                onChange={(e) => setAccessToken(e.target.value)}
                placeholder={
                  hasStoredToken
                    ? '•••• stored — leave blank to reuse, or type to replace'
                    : (t.form?.tokenPlaceholder || 'Enter your access token').replace('{platform}', platformName)
                }
                className="input-japanese block w-full px-3 py-2 rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] text-sm"
              />
              <button
                type="button"
                onClick={() => setRevealToken(v => !v)}
                aria-label={revealToken ? 'Hide token' : 'Show token'}
                className="px-3 text-xs rounded-md border border-[var(--border-color)] text-[var(--foreground)] hover:bg-[var(--background)]/40"
              >
                {revealToken ? 'Hide' : 'Show'}
              </button>
              {hasStoredToken && onClearStoredToken && (
                <button
                  type="button"
                  onClick={onClearStoredToken}
                  aria-label="Clear stored token"
                  className="px-3 text-xs rounded-md border border-[var(--border-color)] text-[var(--foreground)] hover:bg-[var(--background)]/40"
                >
                  Clear
                </button>
              )}
            </div>
            <div className="flex items-center mt-2 text-xs text-[var(--muted)]">
              <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4 mr-1 text-[var(--muted)]"
                fill="none" viewBox="0 0 24 24" stroke="currentColor">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                  d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
              </svg>
              {hasStoredToken
                ? 'A token is stored encrypted on the server for this repo.'
                : (t.form?.tokenSecurityNote || 'Your token is stored locally and never sent to our servers.')}
            </div>
          </div>
          {extraSection}
        </div>
      )}
    </div>
  );
} 