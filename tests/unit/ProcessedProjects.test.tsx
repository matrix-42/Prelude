import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import React from 'react';

// next/link needs an App Router context that jsdom has no provider for; the
// anchor is all these tests care about, so stub it to a plain <a>.
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

import ProcessedProjects from '@/components/ProcessedProjects';
// CR-003/CR-101 (sidebar-shell A): the component now consumes the shared
// ContextsProvider instead of fetching on its own, so tests must render
// inside the provider (the fetch stub feeds the provider's single GET).
import ContextsProvider from '@/components/ContextsProvider';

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
  render(
    <ContextsProvider>
      <ProcessedProjects />
    </ContextsProvider>,
  );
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

// ─── card redesign (2026-07-10): platform from real URL, merged stats +
//     freshness line, cadence chip, and removal of the old date/toggle ───────
describe('ProcessedProjects — redesigned card contract', () => {
  it('platform chip reflects the REAL remote URL, not the historical key', async () => {
    // repo_type is 'github' (historical) but the remote is an internal GitLab.
    await renderWithProject(baseProject({
      repo_type: 'github',
      repo_url: 'https://dops-git106.fortinet-us.com/fortinac/FortiNAC.git',
    }));
    expect(screen.getByText('GitLab')).toBeInTheDocument();
    expect(screen.queryByText('github')).not.toBeInTheDocument();
  });

  it('local repo shows the local chip', async () => {
    await renderWithProject(baseProject({ repo_type: 'local', local_path: '/x/y' }));
    expect(screen.getByText('local')).toBeInTheDocument();
  });

  it('stats + freshness share one line; "updated" sits with the counts', async () => {
    await renderWithProject(baseProject({
      page_count: 12, module_count: 3, faq_count: 2,
      git: { branch: 'main', commit_short: 'abc1234',
             commit_date: '2026-01-01T00:00:00Z',
             generated_at: '2026-01-05T00:00:00Z' },
    }));
    const line = screen.getByText(/12 pages/);
    expect(line).toHaveTextContent(/12 pages · 3 modules · 2 FAQs · updated/);
  });

  it('single-module wiki hides the module count', async () => {
    await renderWithProject(baseProject({
      page_count: 8, module_count: null, faq_count: 0,
      git: { branch: 'main', commit_short: 'abc1234', generated_at: '2026-01-05T00:00:00Z' },
    }));
    const line = screen.getByText(/8 pages/);
    expect(line).toHaveTextContent(/8 pages · 0 FAQs · updated/);
    expect(line).not.toHaveTextContent(/module/);
  });

  it('auto-update chip shows the cadence, not a date', async () => {
    await renderWithProject(baseProject({
      auto_update: { enabled: true, cron: '40 12 * * *', last_run_at: '2026-01-05T00:00:00Z' },
    }));
    expect(screen.getByText(/Auto: ON · daily 12:40/)).toBeInTheDocument();
  });

  it('paused/off auto-update chip reads "Auto: OFF"', async () => {
    await renderWithProject(baseProject({ auto_update: { enabled: false, cron: '40 12 * * *' } }));
    expect(screen.getByText('Auto: OFF')).toBeInTheDocument();
  });

  it('removed clutter: no "Processed on" date and no inline enable/disable toggle', async () => {
    await renderWithProject(baseProject({
      page_count: 5,
      git: { branch: 'main', commit_short: 'abc1234', generated_at: '2026-01-05T00:00:00Z' },
    }));
    expect(screen.queryByText(/processed on/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/disable auto-update/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/enable auto-update/i)).not.toBeInTheDocument();
  });
});

// ─── list view parity (platform chip + freshness, no onboard date) ──────────
describe('ProcessedProjects — list view parity', () => {
  it('list rows show the platform chip and drop the onboard date', async () => {
    await renderWithProject(baseProject({
      repo_type: 'github',
      repo_url: 'https://dops-git106.fortinet-us.com/fortinac/FortiNAC.git',
      git: { branch: 'main', commit_short: 'abc1234', generated_at: '2026-01-05T00:00:00Z' },
    }));
    fireEvent.click(screen.getByTitle('List View'));
    // Platform derived from the real URL (github-typed but internal GitLab).
    expect(screen.getByText('GitLab')).toBeInTheDocument();
    // The row leads with language + wiki freshness…
    expect(screen.getByText(/updated/)).toBeInTheDocument();
    // …and the onboard date is gone entirely — not just its "Processed on"
    // label (codex: assert the DATE value is absent, not only the label).
    const onboardDate = new Date(Date.UTC(2026, 0, 1)).toLocaleDateString();
    expect(screen.queryByText(/processed on/i)).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain(onboardDate);
  });
});
