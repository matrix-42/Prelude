'use client';

import React, { useState } from 'react';
import { useLanguage } from '@/contexts/LanguageContext';
import TokenInput from './TokenInput';

interface ConfigurationModalProps {
  isOpen: boolean;
  onClose: () => void;

  // Repository input
  repositoryInput: string;

  // Language selection
  selectedLanguage: string;
  setSelectedLanguage: (value: string) => void;
  supportedLanguages: Record<string, string>;

  // Platform selection
  selectedPlatform: 'github' | 'gitlab' | 'bitbucket';
  setSelectedPlatform: (value: 'github' | 'gitlab' | 'bitbucket') => void;

  // Branch (optional — leave empty for remote default)
  branch: string;
  setBranch: (value: string) => void;

  // Subfolder (optional) — ONBOARD-ONLY identity dimension. Display-only
  // here: the actual value is owned by the home-page form state and is
  // threaded into the generate flow by `handleGenerateWiki`. Empty/omitted
  // ⇒ whole repo, and nothing subfolder-related renders (no-op).
  subfolder?: string;

  // Access token
  accessToken: string;
  setAccessToken: (value: string) => void;

  // File filter options
  excludedDirs: string;
  setExcludedDirs: (value: string) => void;
  excludedFiles: string;
  setExcludedFiles: (value: string) => void;
  includedDirs: string;
  setIncludedDirs: (value: string) => void;
  includedFiles: string;
  setIncludedFiles: (value: string) => void;

  // Repository-specific guidance (appended to every LLM prompt)
  guidance: string;
  setGuidance: (value: string) => void;

  // Form submission
  onSubmit: () => void;
  isSubmitting: boolean;

  // Authentication
  authRequired?: boolean;
  authCode?: string;
  setAuthCode?: (code: string) => void;
  isAuthLoading?: boolean;
}

export default function ConfigurationModal({
  isOpen,
  onClose,
  repositoryInput,
  selectedLanguage,
  setSelectedLanguage,
  supportedLanguages,
  selectedPlatform,
  setSelectedPlatform,
  branch,
  setBranch,
  subfolder,
  accessToken,
  setAccessToken,
  excludedDirs,
  setExcludedDirs,
  excludedFiles,
  setExcludedFiles,
  includedDirs,
  setIncludedDirs,
  includedFiles,
  setIncludedFiles,
  guidance,
  setGuidance,
  onSubmit,
  isSubmitting,
  authRequired,
  authCode,
  setAuthCode,
  isAuthLoading
}: ConfigurationModalProps) {
  const { messages: t } = useLanguage();

  const [showTokenSection, setShowTokenSection] = useState(false);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 overflow-y-auto">
      <div className="flex min-h-screen items-center justify-center p-4 text-center bg-black/50">
        <div className="relative transform overflow-hidden rounded-lg bg-[var(--card-bg)] text-left shadow-xl transition-all sm:my-8 sm:max-w-2xl sm:w-full">
          {/* Modal header with close button */}
          <div className="flex items-center justify-between px-6 py-4 border-b border-[var(--border-color)]">
            <h3 className="text-lg font-medium text-[var(--accent-primary)]">
              <span className="text-[var(--accent-primary)]">{t.form?.configureWiki || 'Configure Context'}</span>
            </h3>
            <button
              type="button"
              onClick={onClose}
              className="text-[var(--muted)] hover:text-[var(--foreground)] focus:outline-none transition-colors"
            >
              <svg className="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
              </svg>
            </button>
          </div>

          {/* Modal body */}
          <div className="p-6 max-h-[70vh] overflow-y-auto">
            {/* Repository info */}
            <div className="mb-4">
              <label className="block text-sm font-medium text-[var(--foreground)] mb-2">
                {t.form?.repository || 'Repository'}
              </label>
              <div className="bg-[var(--background)]/70 p-3 rounded-md border border-[var(--border-color)] text-sm text-[var(--foreground)]">
                {repositoryInput}
              </div>
            </div>

            {/* Subfolder scope (read-only) — only shown when onboarding a
                subfolder-scoped wiki; absent ⇒ whole repo (nothing rendered). */}
            {subfolder && subfolder.trim() && (
              <div className="mb-4">
                <label className="block text-sm font-medium text-[var(--foreground)] mb-2">
                  Subfolder
                </label>
                <div className="bg-[var(--background)]/70 p-3 rounded-md border border-[var(--border-color)] text-sm text-[var(--foreground)] font-mono">
                  {subfolder.trim()}
                </div>
              </div>
            )}

            {/* Language selection */}
            <div className="mb-4">
              <label htmlFor="language-select" className="block text-sm font-medium text-[var(--foreground)] mb-2">
                {t.form?.wikiLanguage || 'Output Language'}
              </label>
              <select
                id="language-select"
                value={selectedLanguage}
                onChange={(e) => setSelectedLanguage(e.target.value)}
                className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
              >
                {Object.entries(supportedLanguages).map(([key, value]) => (
                  <option key={key} value={key}>{value}</option>
                ))}
              </select>
            </div>

            {/* File filter inputs */}
            <div className="mb-4 space-y-3">
              <div>
                <label htmlFor="cfg-excludedDirs" className="block text-sm font-medium text-[var(--foreground)] mb-1">
                  Excluded directories
                </label>
                <textarea
                  id="cfg-excludedDirs"
                  value={excludedDirs}
                  onChange={(e) => setExcludedDirs(e.target.value)}
                  rows={2}
                  placeholder="One path per line"
                  className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label htmlFor="cfg-excludedFiles" className="block text-sm font-medium text-[var(--foreground)] mb-1">
                  Excluded files
                </label>
                <textarea
                  id="cfg-excludedFiles"
                  value={excludedFiles}
                  onChange={(e) => setExcludedFiles(e.target.value)}
                  rows={2}
                  placeholder="One path per line"
                  className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label htmlFor="cfg-includedDirs" className="block text-sm font-medium text-[var(--foreground)] mb-1">
                  Included directories
                </label>
                <textarea
                  id="cfg-includedDirs"
                  value={includedDirs}
                  onChange={(e) => setIncludedDirs(e.target.value)}
                  rows={2}
                  placeholder="One path per line"
                  className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div>
                <label htmlFor="cfg-includedFiles" className="block text-sm font-medium text-[var(--foreground)] mb-1">
                  Included files
                </label>
                <textarea
                  id="cfg-includedFiles"
                  value={includedFiles}
                  onChange={(e) => setIncludedFiles(e.target.value)}
                  rows={2}
                  placeholder="One path per line"
                  className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
            </div>

            {/* Repository guidance — appended to every LLM prompt */}
            <div className="mb-4">
              <label htmlFor="cfg-guidance" className="block text-sm font-medium text-[var(--foreground)] mb-1">
                Repository Guidance <span className="text-[var(--muted)] font-normal">(optional)</span>
              </label>
              <textarea
                id="cfg-guidance"
                value={guidance}
                onChange={(e) => setGuidance(e.target.value)}
                rows={6}
                autoComplete="off"
                placeholder="Structural hints, architectural facts, banned vocabulary — appended to every LLM prompt. Usually committed to <repo>/.prelude/guidance.md; anything you type here overrides the file for this run."
                className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono"
              />
              <p className="mt-1 text-xs text-[var(--muted)]">
                Leave empty to fall back to the repository&apos;s <code>.prelude/guidance.md</code> file (if present).
              </p>
            </div>

            {/* Branch */}
            <div className="mb-4">
              <label htmlFor="branch" className="block text-sm font-medium text-[var(--foreground)] mb-2">
                Branch <span className="text-[var(--muted)] font-normal">(optional)</span>
              </label>
              <input
                id="branch"
                type="text"
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
                placeholder="main"
                className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono"
              />
              <p className="mt-1 text-xs text-[var(--muted)]">
                Leave empty to use the repository&apos;s default branch.
              </p>
            </div>

            {/* Access token section using TokenInput component */}
            <TokenInput
              selectedPlatform={selectedPlatform}
              setSelectedPlatform={setSelectedPlatform}
              accessToken={accessToken}
              setAccessToken={setAccessToken}
              showTokenSection={showTokenSection}
              onToggleTokenSection={() => setShowTokenSection(!showTokenSection)}
              allowPlatformChange={true}
            />

            {/* Authorization Code Input */}
            {isAuthLoading && (
              <div className="mb-4 p-3 bg-[var(--background)]/50 rounded-md border border-[var(--border-color)] text-sm text-[var(--muted)]">
                Loading authentication status...
              </div>
            )}
            {!isAuthLoading && authRequired && (
              <div className="mb-4 p-4 bg-[var(--background)]/50 rounded-md border border-[var(--border-color)]">
                <label htmlFor="authCode" className="block text-sm font-medium text-[var(--foreground)] mb-2">
                  {t.form?.authorizationCode || 'Authorization Code'}
                </label>
                <input
                  type="password"
                  id="authCode"
                  value={authCode || ''}
                  onChange={(e) => setAuthCode?.(e.target.value)}
                  className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                  placeholder="Enter your authorization code"
                />
                <div className="flex items-center mt-2 text-xs text-[var(--muted)]">
                  <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4 mr-1 text-[var(--muted)]"
                    fill="none" viewBox="0 0 24 24" stroke="currentColor">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                      d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
                  </svg>
                  {t.form?.authorizationRequired || 'Authentication is required to generate the wiki.'}
                </div>
              </div>
            )}
          </div>

          {/* Modal footer */}
          <div className="flex items-center justify-end gap-2 px-6 py-4 border-t border-[var(--border-color)]">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-sm font-medium rounded-md border border-[var(--border-color)]/50 text-[var(--muted)] bg-transparent hover:bg-[var(--background)] hover:text-[var(--foreground)] transition-colors"
            >
              {t.common?.cancel || 'Cancel'}
            </button>
            <button
              type="button"
              onClick={onSubmit}
              disabled={isSubmitting}
              className="px-4 py-2 text-sm font-medium rounded-md border border-transparent bg-[var(--accent-primary)]/90 text-white hover:bg-[var(--accent-primary)] transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {isSubmitting ? (t.common?.processing || 'Processing...') : (t.common?.generateWiki || 'Generate Context')}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
