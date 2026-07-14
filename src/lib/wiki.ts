/**
 * Shared wiki structure types (Phase B1 of the sidebar-shell redesign).
 * Extracted verbatim from the byte-identical duplicate declarations in
 * src/app/[owner]/[repo]/page.tsx and src/components/WikiTreeView.tsx —
 * one source of truth ahead of the ContextSidebarPanel work, which needs
 * these types outside the page component.
 */

export interface WikiPage {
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

export interface WikiSection {
  id: string;
  title: string;
  pages: string[];
  subsections?: string[];
}

export interface WikiStructure {
  id: string;
  title: string;
  description: string;
  pages: WikiPage[];
  sections: WikiSection[];
  rootSections: string[];
}
