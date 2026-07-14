'use client';

import React from 'react';

export interface GitInfo {
  branch?: string | null;
  commit_sha?: string | null;
  commit_short?: string | null;
  commit_subject?: string | null;
  commit_author?: string | null;
  commit_date?: string | null;   // ISO 8601
  dirty?: boolean;
  remote_url?: string | null;
  generated_at?: string | null;  // ISO 8601
  generator_version?: string | null;
}

interface Props {
  git?: GitInfo | null;
  /** 'compact' for list cards, 'full' for viewer header */
  variant?: 'compact' | 'full';
  className?: string;
}

function formatDate(iso?: string | null, relative = false): string | null {
  if (!iso) return null;
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return null;
    if (relative) {
      const diffMs = Date.now() - d.getTime();
      const diffH = Math.round(diffMs / 3_600_000);
      if (diffH < 1) return 'just now';
      if (diffH < 24) return `${diffH}h ago`;
      const diffD = Math.round(diffH / 24);
      if (diffD < 30) return `${diffD}d ago`;
      const diffMo = Math.round(diffD / 30);
      if (diffMo < 12) return `${diffMo}mo ago`;
      return `${Math.round(diffMo / 12)}y ago`;
    }
    return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
  } catch {
    return null;
  }
}

export default function GitBanner({ git, variant = 'compact', className = '' }: Props) {
  if (!git) return null;

  const branch = git.branch || '(detached)';
  const short = git.commit_short || '(unknown)';
  const committedOn = formatDate(git.commit_date);
  const generatedOn = formatDate(git.generated_at);
  const generatedAgo = formatDate(git.generated_at, true);
  const author = git.commit_author;

  if (variant === 'compact') {
    // One-line source-identity summary for cards: branch @ commit, plus how
    // old the SOURCE is (commit date, relative). The wiki-freshness date
    // ("updated …") is owned by the card, kept distinct on purpose — the gap
    // between commit age and update age is how far the wiki trails source.
    const committedAgo = formatDate(git.commit_date, true);
    const parts = [
      `${branch} @ ${short}`,
      committedAgo ? `committed ${committedAgo}` : null,
    ].filter(Boolean);

    return (
      <div className={`flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[color:var(--text-muted)] font-mono ${className}`}>
        <span>{parts.join(' · ')}</span>
        {git.dirty && (
          <span className="px-1.5 py-0.5 rounded bg-[color:var(--danger-soft)]/15 text-[color:var(--danger-fg)] font-sans font-medium text-[10px] uppercase tracking-wide">
            dirty
          </span>
        )}
      </div>
    );
  }

  // Full variant — viewer header
  return (
    <div className={`flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[color:var(--text-muted)] font-mono ${className}`}>
      <span>
        <span className="text-[color:var(--text-default)]/80">branch</span>{' '}
        <span className="text-[color:var(--accent-fg)]">{branch}</span>
      </span>
      <span>·</span>
      <span>
        <span className="text-[color:var(--text-default)]/80">commit</span>{' '}
        <span className="text-[color:var(--accent-fg)]">{short}</span>
      </span>
      {author && committedOn && (
        <>
          <span>·</span>
          <span className="font-sans">committed {committedOn} by {author}</span>
        </>
      )}
      {generatedOn && (
        <>
          <span>·</span>
          <span className="font-sans">generated {generatedOn}{generatedAgo ? ` (${generatedAgo})` : ''}</span>
        </>
      )}
      {git.dirty && (
        <span className="ml-1 px-1.5 py-0.5 rounded bg-[color:var(--danger-soft)]/15 text-[color:var(--danger-fg)] font-sans font-medium text-[10px] uppercase tracking-wide">
          dirty
        </span>
      )}
      {git.commit_subject && (
        <div className="w-full text-[color:var(--text-muted)]/80 italic font-sans truncate mt-0.5" title={git.commit_subject}>
          &ldquo;{git.commit_subject}&rdquo;
        </div>
      )}
    </div>
  );
}
