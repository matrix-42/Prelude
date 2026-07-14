'use client';

import React from 'react';
import ProcessedProjects from '@/components/ProcessedProjects';
import { useLanguage } from '@/contexts/LanguageContext';

export default function WikiProjectsPage() {
  const { messages } = useLanguage();

  return (
    /* The inset pane is overflow-hidden — this route owns its scroll. */
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="container mx-auto p-4">
        <ProcessedProjects
          showHeader={true}
          messages={messages}
          className=""
        />
      </div>
    </div>
  );
}