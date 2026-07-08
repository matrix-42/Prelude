'use client';

import React, { useState } from 'react';
import { FaChevronRight, FaChevronDown } from 'react-icons/fa';

// Import interfaces from the page component
interface WikiPage {
  id: string;
  title: string;
  content: string;
  filePaths: string[];
  importance: 'high' | 'medium' | 'low';
  relatedPages: string[];
  parentId?: string;
  isSection?: boolean;
  children?: string[];
}

interface WikiSection {
  id: string;
  title: string;
  pages: string[];
  subsections?: string[];
}

interface WikiStructure {
  id: string;
  title: string;
  description: string;
  pages: WikiPage[];
  sections: WikiSection[];
  rootSections: string[];
}

interface WikiTreeViewProps {
  wikiStructure: WikiStructure;
  currentPageId: string | undefined;
  onPageSelect: (pageId: string) => void;
  messages?: {
    pages?: string;
    [key: string]: string | undefined;
  };
}

const ORPHAN_SECTION_ID = '__cross_cutting__';

const WikiTreeView: React.FC<WikiTreeViewProps> = ({
  wikiStructure,
  currentPageId,
  onPageSelect,
}) => {
  // Any page not claimed by any declared section → grouped under an auto
  // "Cross-cutting" section at the bottom. Covers Phase-5 synthesis pages
  // (Architecture Overview / API Reference / Business Flows / Data
  // Aggregation Patterns) that are appended to pages[] without a section.
  const orphanPages = React.useMemo(() => {
    const claimed = new Set<string>();
    for (const s of wikiStructure.sections || []) {
      for (const pid of s.pages || []) claimed.add(pid);
    }
    return (wikiStructure.pages || [])
      .filter(p => !claimed.has(p.id))
      .map(p => p.id);
  }, [wikiStructure.sections, wikiStructure.pages]);

  const effectiveSections = React.useMemo(() => {
    if (orphanPages.length === 0) return wikiStructure.sections;
    const extra: WikiSection = {
      id: ORPHAN_SECTION_ID,
      title: 'Cross-cutting',
      pages: orphanPages,
    };
    return [extra, ...(wikiStructure.sections || [])];
  }, [wikiStructure.sections, orphanPages]);

  const effectiveRootSections = React.useMemo(() => {
    if (orphanPages.length === 0) return wikiStructure.rootSections;
    return [ORPHAN_SECTION_ID, ...(wikiStructure.rootSections || [])];
  }, [wikiStructure.rootSections, orphanPages]);

  // FAQ section starts collapsed (user request) — it can be long and is a
  // lookup surface, not reading material. Deep links still auto-expand it
  // via the active-page effect below.
  const [expandedSections, setExpandedSections] = useState<Set<string>>(
    new Set((effectiveRootSections || []).filter(id => id !== 'prelude-faq'))
  );

  // Auto-expand any section (including subsections) that contains the active page
  React.useEffect(() => {
    if (!currentPageId) return;
    const toExpand = new Set<string>();
    const findAncestors = (sectionId: string): boolean => {
      const sec = effectiveSections?.find(s => s.id === sectionId);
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
      setExpandedSections(prev => new Set([...prev, ...toExpand]));
    }
  }, [currentPageId, effectiveSections, effectiveRootSections]);

  const toggleSection = (sectionId: string, event: React.MouseEvent) => {
    event.stopPropagation();
    setExpandedSections(prev => {
      const newSet = new Set(prev);
      if (newSet.has(sectionId)) {
        newSet.delete(sectionId);
      } else {
        newSet.add(sectionId);
      }
      return newSet;
    });
  };

  const renderSection = (sectionId: string, level = 0) => {
    const section = effectiveSections?.find(s => s.id === sectionId);
    if (!section) return null;

    const isExpanded = expandedSections.has(sectionId);

    return (
      <div key={sectionId} className="mb-2">
        <button
          className={`flex items-center w-full text-left px-2 py-1.5 rounded-md text-sm font-medium text-[var(--foreground)] hover:bg-[var(--background)]/70 transition-colors ${
            level === 0 ? 'bg-[var(--background)]/50' : ''
          }`}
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
          <div className={`ml-4 mt-1 space-y-1 ${level > 0 ? 'pl-2 border-l border-[var(--border-color)]/30' : ''}`}>
            {/* Render pages in this section */}
            {section.pages.map(pageId => {
              const page = wikiStructure.pages.find(p => p.id === pageId);
              if (!page) return null;

              return (
                <button
                  key={pageId}
                  className={`w-full text-left px-3 py-1.5 rounded-md text-sm transition-colors ${
                    currentPageId === pageId
                      ? 'bg-[var(--accent-primary)]/20 text-[var(--accent-primary)] border border-[var(--accent-primary)]/30'
                      : 'text-[var(--foreground)] hover:bg-[var(--background)] border border-transparent'
                  }`}
                  onClick={() => onPageSelect(pageId)}
                >
                  <div className="flex items-center">
                    <div
                      className={`w-2 h-2 rounded-full mr-2 flex-shrink-0 ${
                        page.importance === 'high'
                          ? 'bg-[#9b7cb9]'
                          : page.importance === 'medium'
                          ? 'bg-[#d7c4bb]'
                          : 'bg-[#e8927c]'
                      }`}
                    ></div>
                    <span className="truncate">{page.title}</span>
                  </div>
                </button>
              );
            })}

            {/* Render subsections recursively */}
            {section.subsections?.map(subsectionId =>
              renderSection(subsectionId, level + 1)
            )}
          </div>
        )}
      </div>
    );
  };

  // If there are no sections defined yet, or if sections/rootSections are empty arrays, fall back to the flat list view
  if (!effectiveSections || effectiveSections.length === 0 || !effectiveRootSections || effectiveRootSections.length === 0) {
    console.log("WikiTreeView: Falling back to flat list view due to missing or empty sections/rootSections");
    return (
      <ul className="space-y-2">
        {wikiStructure.pages.map(page => (
          <li key={page.id}>
            <button
              className={`w-full text-left px-3 py-2 rounded-md text-sm transition-colors ${
                currentPageId === page.id
                  ? 'bg-[var(--accent-primary)]/20 text-[var(--accent-primary)] border border-[var(--accent-primary)]/30'
                  : 'text-[var(--foreground)] hover:bg-[var(--background)] border border-transparent'
              }`}
              onClick={() => onPageSelect(page.id)}
            >
              <div className="flex items-center">
                <div
                  className={`w-2 h-2 rounded-full mr-2 flex-shrink-0 ${
                    page.importance === 'high'
                      ? 'bg-[#9b7cb9]'
                      : page.importance === 'medium'
                      ? 'bg-[#d7c4bb]'
                      : 'bg-[#e8927c]'
                  }`}
                ></div>
                <span className="truncate">{page.title}</span>
              </div>
            </button>
          </li>
        ))}
      </ul>
    );
  }

  return (
    <div className="space-y-1">
      {effectiveRootSections.map(sectionId => {
        const section = effectiveSections.find(s => s.id === sectionId);
        if (!section) return null;
        return renderSection(sectionId);
      })}
    </div>
  );
};

export default WikiTreeView;