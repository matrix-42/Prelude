import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import GitBanner, { GitInfo } from '@/components/GitBanner';
import WikiTreeView from '@/components/WikiTreeView';

afterEach(cleanup);

// ── GitBanner (full variant — the repo-page header) ─────────────────────────

const FULL: GitInfo = {
  branch: 'Dev_ncm_8.0',
  commit_short: '9e454417',
  commit_author: 'Dancheng Sun',
  commit_date: '2026-07-08T00:00:00Z',
  generated_at: '2026-07-10T00:00:00Z',
  dirty: false,
  commit_subject: 'Merge branch Dev_ncm_8.0_auth_b',
};

describe('GitBanner (full variant)', () => {
  it('renders branch, commit, committed-by, generated, and the subject', () => {
    render(<GitBanner git={FULL} variant="full" />);
    expect(screen.getByText('Dev_ncm_8.0')).toBeInTheDocument();
    expect(screen.getByText('9e454417')).toBeInTheDocument();
    expect(screen.getByText(/committed .* by Dancheng Sun/)).toBeInTheDocument();
    expect(screen.getByText(/generated /)).toBeInTheDocument();
    expect(screen.getByText(/Merge branch Dev_ncm_8.0_auth_b/)).toBeInTheDocument();
  });

  it('shows the dirty badge only when dirty', () => {
    const { rerender } = render(<GitBanner git={FULL} variant="full" />);
    expect(screen.queryByText(/^dirty$/i)).not.toBeInTheDocument();
    rerender(<GitBanner git={{ ...FULL, dirty: true }} variant="full" />);
    expect(screen.getByText(/^dirty$/i)).toBeInTheDocument();
  });

  it('omits the committed-by line when author/date are absent', () => {
    render(<GitBanner git={{ branch: 'main', commit_short: 'abc1234' }} variant="full" />);
    expect(screen.getByText('main')).toBeInTheDocument();
    expect(screen.getByText('abc1234')).toBeInTheDocument();
    expect(screen.queryByText(/committed/)).not.toBeInTheDocument();
    expect(screen.queryByText(/generated/)).not.toBeInTheDocument();
  });

  it('renders nothing when git is null', () => {
    const { container } = render(<GitBanner git={null} variant="full" />);
    expect(container).toBeEmptyDOMElement();
  });
});

// ── WikiTreeView (page list + selection) ────────────────────────────────────

function page(id: string, title: string) {
  return {
    id, title, content: '', filePaths: [], importance: 'medium' as const,
    relatedPages: [],
  };
}

const STRUCTURE = {
  id: 'root',
  title: 'Faqdemo',
  description: '',
  pages: [page('overview', 'Overview'), page('api', 'API Reference')],
  sections: [
    { id: 's1', title: 'Guide', pages: ['overview', 'api'] },
  ],
  rootSections: ['s1'],
};

describe('WikiTreeView', () => {
  it('lists the page titles', () => {
    render(<WikiTreeView wikiStructure={STRUCTURE} currentPageId={undefined} onPageSelect={() => {}} />);
    expect(screen.getByText('Overview')).toBeInTheDocument();
    expect(screen.getByText('API Reference')).toBeInTheDocument();
  });

  it('selecting a page calls onPageSelect with its id', () => {
    const onSelect = vi.fn();
    render(<WikiTreeView wikiStructure={STRUCTURE} currentPageId="overview" onPageSelect={onSelect} />);
    fireEvent.click(screen.getByText('API Reference'));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith('api');
  });

  it('groups pages not claimed by any section under a cross-cutting fallback', () => {
    const orphan = {
      ...STRUCTURE,
      pages: [...STRUCTURE.pages, page('loose', 'Loose Page')],
      // 'loose' is in no section → must still be reachable/rendered.
    };
    const onSelect = vi.fn();
    render(<WikiTreeView wikiStructure={orphan} currentPageId={undefined} onPageSelect={onSelect} />);
    // The unsectioned page is GROUPED under the auto "Cross-cutting" section
    // (not just rendered flat) — assert the fallback header exists, then that
    // the page under it selects correctly.
    expect(screen.getByText('Cross-cutting')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Loose Page'));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith('loose');
  });
});
