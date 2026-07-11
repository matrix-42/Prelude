import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import React from 'react';

// next/link needs an App Router context that jsdom has no provider for; the
// anchor is all these tests care about, so stub it to a plain <a>.
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

import ProcessedProjects from '@/components/ProcessedProjects';

afterEach(cleanup);
beforeEach(() => vi.unstubAllGlobals());

type Project = Record<string, unknown>;

function baseProject(over: Project = {}): Project {
  return {
    id: 'local__alice__myrepo__en',
    owner: 'alice',
    repo: 'myrepo',
    name: 'alice/myrepo',
    repo_type: 'github',
    submittedAt: Date.UTC(2026, 0, 1),
    language: 'en',
    ...over,
  };
}

/** Stub GET /api/wiki/projects with a single project, render, and wait for the
 *  card (its heading) to land so token-badge assertions run post-load. */
async function renderWithProject(project: Project) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true,
    statusText: 'OK',
    json: async () => [project],
  }));
  render(<ProcessedProjects />);
  await screen.findByText('alice/myrepo');
}

// ─── token badge — the copy variants (card view is the default) ──────────────
describe('ProcessedProjects — token-health badge copy', () => {
  it('expired → "Token expired" badge', async () => {
    await renderWithProject(baseProject({ token_state: 'expired' }));
    expect(screen.getByTestId('project-token-badge')).toHaveTextContent(/token expired/i);
  });

  it('expiring with days_left → "Token expires in Nd"', async () => {
    await renderWithProject(baseProject({ token_state: 'expiring', token_days_left: 3 }));
    expect(screen.getByTestId('project-token-badge')).toHaveTextContent(/token expires in 3d/i);
  });

  it('expiring WITHOUT days_left → "Token expiring soon" (null-days pole)', async () => {
    await renderWithProject(baseProject({ token_state: 'expiring', token_days_left: null }));
    expect(screen.getByTestId('project-token-badge')).toHaveTextContent(/token expiring soon/i);
  });

  it('auth_failing → simple "Token auth failing", no count/jargon/digits', async () => {
    await renderWithProject(baseProject({ token_state: 'auth_failing' }));
    const badge = screen.getByTestId('project-token-badge');
    expect(badge).toHaveTextContent(/token auth failing/i);
    expect(badge).not.toHaveTextContent(/consecutive/i);
    expect(badge).not.toHaveTextContent(/three in a row/i);
    expect(badge).not.toHaveTextContent(/\d/);
  });
});

// ─── negative pole: healthy / absent state renders NO badge ──────────────────
describe('ProcessedProjects — healthy token renders no badge', () => {
  it('state=ok → NO token badge', async () => {
    await renderWithProject(baseProject({ token_state: 'ok', token_days_left: 200 }));
    expect(screen.queryByTestId('project-token-badge')).not.toBeInTheDocument();
  });

  it('no token_state at all → NO token badge (old payloads render unchanged)', async () => {
    await renderWithProject(baseProject());
    expect(screen.queryByTestId('project-token-badge')).not.toBeInTheDocument();
  });
});
