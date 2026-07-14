'use client';

import React, { useMemo, useState } from 'react';
import { FaChevronRight, FaChevronDown } from 'react-icons/fa';

// B1: shared wiki types (previously duplicated here and in the page).
import type { WikiSection, WikiStructure } from '@/lib/wiki';

interface WikiTreeViewProps {
  wikiStructure: WikiStructure;
  currentPageId: string | undefined;
  onPageSelect: (pageId: string) => void;
  /**
   * B2/B4: when provided, pages render as real <a href> (bookmarkable,
   * middle-click / open-in-new-tab work); an unmodified click still calls
   * onPageSelect and preventDefaults. When absent, pages are <button>s
   * (legacy callers).
   */
  getPageHref?: (pageId: string) => string;
  messages?: {
    pages?: string;
    [key: string]: string | undefined;
  };
}

const ORPHAN_SECTION_ID = '__cross_cutting__';

// Importance dot colors — preserved exactly from the pre-reskin tree.
const DOT: Record<string, string> = {
  high: '#9b7cb9',
  medium: '#d7c4bb',
  low: '#e8927c',
};

const WikiTreeView: React.FC<WikiTreeViewProps> = ({
  wikiStructure,
  currentPageId,
  onPageSelect,
  getPageHref,
}) => {
  // B4 (codex): decide the flat fallback from the DECLARED structure,
  // BEFORE synthesizing Cross-cutting. Previously an empty section list
  // turned every page into an orphan, which silently defeated the
  // documented flat-list fallback.
  const hasDeclaredTree =
    (wikiStructure.sections?.length ?? 0) > 0 &&
    (wikiStructure.rootSections?.length ?? 0) > 0;

  // Any page not claimed by any declared section → grouped under an auto
  // "Cross-cutting" section (Phase-5 synthesis pages appended without a
  // section). Only relevant when a declared tree exists.
  const orphanPages = useMemo(() => {
    if (!hasDeclaredTree) return [];
    const claimed = new Set<string>();
    for (const s of wikiStructure.sections || []) {
      for (const pid of s.pages || []) claimed.add(pid);
    }
    return (wikiStructure.pages || [])
      .filter((p) => !claimed.has(p.id))
      .map((p) => p.id);
  }, [hasDeclaredTree, wikiStructure.sections, wikiStructure.pages]);

  const effectiveSections = useMemo(() => {
    if (orphanPages.length === 0) return wikiStructure.sections;
    const extra: WikiSection = {
      id: ORPHAN_SECTION_ID,
      title: 'Cross-cutting',
      pages: orphanPages,
    };
    return [extra, ...(wikiStructure.sections || [])];
  }, [wikiStructure.sections, orphanPages]);

  const effectiveRootSections = useMemo(() => {
    if (orphanPages.length === 0) return wikiStructure.rootSections;
    return [ORPHAN_SECTION_ID, ...(wikiStructure.rootSections || [])];
  }, [wikiStructure.rootSections, orphanPages]);

  const pageById = useMemo(() => {
    const m = new Map<string, (typeof wikiStructure.pages)[number]>();
    for (const p of wikiStructure.pages || []) m.set(p.id, p);
    return m;
  }, [wikiStructure.pages]);

  // FAQ starts collapsed (long, lookup-only); deep links still auto-expand
  // it via the active-page effect. USER-OWNED expansion state only.
  const [expandedSections, setExpandedSections] = useState<Set<string>>(
    () => new Set((effectiveRootSections || []).filter((id) => id !== 'prelude-faq')),
  );

  const [query, setQuery] = useState('');

  // Auto-expand ancestors of the active page (additive — never replaces).
  React.useEffect(() => {
    if (!currentPageId) return;
    const toExpand = new Set<string>();
    const findAncestors = (sectionId: string): boolean => {
      const sec = effectiveSections?.find((s) => s.id === sectionId);
      if (!sec) return false;
      if (sec.pages.includes(currentPageId)) {
        toExpand.add(sectionId);
        return true;
      }
      for (const subId of sec.subsections ?? []) {
        if (findAncestors(subId)) {
          toExpand.add(sectionId);
          return true;
        }
      }
      return false;
    };
    for (const sid of effectiveRootSections ?? []) findAncestors(sid);
    if (toExpand.size > 0) {
      setExpandedSections((prev) => new Set([...prev, ...toExpand]));
    }
  }, [currentPageId, effectiveSections, effectiveRootSections]);

  // B4: search is DERIVED, never stored in expandedSections — so clearing
  // the query restores the user's manual expansion exactly.
  const q = query.trim().toLowerCase();
  const search = useMemo(() => {
    if (!q) {
      return {
        visiblePages: null as Set<string> | null,
        forcedOpen: new Set<string>(),
        count: 0,
      };
    }
    const visiblePages = new Set<string>();
    const forcedOpen = new Set<string>();
    const walk = (sectionId: string, ancestors: string[]): void => {
      const sec = effectiveSections?.find((s) => s.id === sectionId);
      if (!sec) return;
      const path = [...ancestors, sectionId];
      const sectionMatches = sec.title.toLowerCase().includes(q);
      for (const pid of sec.pages) {
        const p = pageById.get(pid);
        if (!p) continue;
        if (sectionMatches || p.title.toLowerCase().includes(q)) {
          visiblePages.add(pid);
          for (const a of path) forcedOpen.add(a);
        }
      }
      for (const subId of sec.subsections ?? []) walk(subId, path);
    };
    for (const sid of effectiveRootSections ?? []) walk(sid, []);
    return { visiblePages, forcedOpen, count: visiblePages.size };
  }, [q, effectiveSections, effectiveRootSections, pageById]);

  // Effective (rendered) expansion = manual ∪ search-forced.
  const displayedExpanded = useMemo(
    () => new Set<string>([...expandedSections, ...search.forcedOpen]),
    [expandedSections, search.forcedOpen],
  );

  const toggleSection = (sectionId: string, event: React.MouseEvent) => {
    event.stopPropagation();
    setExpandedSections((prev) => {
      const next = new Set(prev);
      if (next.has(sectionId)) next.delete(sectionId);
      else next.add(sectionId);
      return next;
    });
  };

  const domId = (kind: string, id: string) =>
    `wiki-${kind}-${id.replace(/[^A-Za-z0-9_-]/g, '_')}`;

  const renderPageLink = (pageId: string) => {
    const page = pageById.get(pageId);
    if (!page) return null;
    // CR-003: search.visiblePages is populated only by walking declared
    // sections, so it is empty in flat-fallback mode. There the flat
    // branch already filters pages by title before calling this — applying
    // the visiblePages filter too would hide every flat-mode result.
    if (q && hasDeclaredTree && !search.visiblePages?.has(pageId)) return null;
    const active = currentPageId === pageId;
    const inner = (
      <span className="flex items-center gap-2">
        <span
          aria-hidden
          className="size-2 shrink-0 rounded-full"
          style={{ background: DOT[page.importance] ?? DOT.low }}
        />
        <span className="truncate">{page.title}</span>
      </span>
    );
    const cls =
      'block w-full rounded-md px-3 py-1.5 text-left text-sm transition-colors border ' +
      (active
        ? 'border-[color:var(--accent)]/30 bg-[color:var(--accent-soft)] text-[color:var(--accent-fg)]'
        : 'border-transparent text-[color:var(--text-default)] hover:bg-[color:var(--surface-hover)]');
    if (getPageHref) {
      return (
        <a
          key={pageId}
          href={getPageHref(pageId)}
          data-testid={`wiki-page-${pageId}`}
          aria-current={active ? 'page' : undefined}
          className={cls}
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
            e.preventDefault();
            onPageSelect(pageId);
          }}
        >
          {inner}
        </a>
      );
    }
    return (
      <button
        key={pageId}
        type="button"
        data-testid={`wiki-page-${pageId}`}
        aria-current={active ? 'page' : undefined}
        className={cls}
        onClick={() => onPageSelect(pageId)}
      >
        {inner}
      </button>
    );
  };

  const renderSection = (sectionId: string, level = 0): React.ReactNode => {
    const section = effectiveSections?.find((s) => s.id === sectionId);
    if (!section) return null;
    // Under an active search, hide sections with no visible descendants.
    if (q && !search.forcedOpen.has(sectionId)) return null;
    const isExpanded = displayedExpanded.has(sectionId);
    const controlsId = domId('sec-body', sectionId);

    return (
      <div key={sectionId} className="mb-2" data-testid={`wiki-section-${sectionId}`}>
        <button
          type="button"
          aria-expanded={isExpanded}
          aria-controls={controlsId}
          className={
            'flex w-full items-center rounded-md px-2 py-1.5 text-left text-sm font-medium text-[color:var(--text-strong)] transition-colors hover:bg-[color:var(--surface-hover)] ' +
            (level === 0 ? 'bg-[color:var(--surface-2)]' : '')
          }
          onClick={(e) => toggleSection(sectionId, e)}
        >
          {isExpanded ? (
            <FaChevronDown className="mr-2 text-xs" />
          ) : (
            <FaChevronRight className="mr-2 text-xs" />
          )}
          <span className="truncate">{section.title}</span>
        </button>

        {isExpanded && (
          <div
            id={controlsId}
            className={
              'mt-1 ml-4 space-y-1 ' +
              (level > 0 ? 'border-l border-[color:var(--border-subtle)] pl-2' : '')
            }
          >
            {section.pages.map((pageId) => renderPageLink(pageId))}
            {section.subsections?.map((subId) => renderSection(subId, level + 1))}
          </div>
        )}
      </div>
    );
  };

  const showSearch = (wikiStructure.pages?.length ?? 0) > 20;

  // CR-003: match count is tree-derived when a tree exists, else the flat
  // title filter — so the announcement is correct in both modes.
  const matchCount = hasDeclaredTree
    ? search.count
    : q
      ? (wikiStructure.pages || []).filter((p) =>
          p.title.toLowerCase().includes(q),
        ).length
      : 0;

  const searchBox = showSearch ? (
    <div className="mb-2 flex flex-col gap-1">
      <input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') setQuery('');
        }}
        placeholder="Search pages…"
        aria-label="Search pages"
        data-testid="wiki-page-search"
        className="h-8 w-full rounded-md border border-[color:var(--border-default)] bg-[color:var(--control-secondary-bg)] px-2.5 text-sm text-[color:var(--text-default)] outline-none focus-visible:border-[color:var(--focus-ring)]"
      />
      {q && (
        <span role="status" aria-live="polite" className="px-1 text-[11px] text-[color:var(--text-muted)]">
          {matchCount} {matchCount === 1 ? 'page' : 'pages'} match
          <button
            type="button"
            onClick={() => setQuery('')}
            className="ml-2 underline hover:text-[color:var(--text-strong)]"
          >
            Clear
          </button>
        </span>
      )}
    </div>
  ) : null;

  // Flat fallback (no declared tree). Search filters titles only.
  if (!hasDeclaredTree) {
    const pages = q
      ? (wikiStructure.pages || []).filter((p) => p.title.toLowerCase().includes(q))
      : wikiStructure.pages || [];
    return (
      <div data-testid="wiki-tree">
        {searchBox}
        <ul className="space-y-1">
          {pages.map((p) => (
            <li key={p.id}>{renderPageLink(p.id)}</li>
          ))}
        </ul>
      </div>
    );
  }

  return (
    <div className="space-y-1" data-testid="wiki-tree">
      {searchBox}
      {effectiveRootSections?.map((sectionId) => renderSection(sectionId))}
    </div>
  );
};

export default WikiTreeView;
