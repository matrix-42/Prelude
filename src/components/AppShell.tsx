'use client';

/**
 * AppShell — mounts the persistent sidebar and the main content column
 * (Phase A). The QuotaBanner lives at the top of the main column so it
 * never changes the sidebar's height.
 */
import React, { Suspense } from 'react';

import AppSidebar from '@/components/AppSidebar';
import ContextsProvider from '@/components/ContextsProvider';
import ContextSidebarProvider from '@/components/sidebar/ContextSidebarProvider';
import { AddContextProvider } from '@/components/onboarding/AddContextProvider';
import { QuotaBanner } from '@/components/jobs/QuotaBanner';
import { SidebarInset, SidebarProvider } from '@/components/ui/sidebar';

export default function AppShell({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <ContextsProvider>
      {/* B3: the repo page registers its context-mode model here; the
          sidebar reads it. Mounted outside AppSidebar and the page so it
          survives navigation within the shell. */}
      <ContextSidebarProvider>
        {/* Step M: shell-level onboarding — owns the Add-context dialog and
            the accepted-job handoff the repo page consumes after navigating. */}
        <AddContextProvider>
          <SidebarProvider>
            {/* AppSidebar reads useSearchParams (active-context identity);
                prerender requires a Suspense boundary around it. */}
            <Suspense fallback={null}>
              <AppSidebar />
            </Suspense>
            <SidebarInset>
              <QuotaBanner />
              {children}
            </SidebarInset>
          </SidebarProvider>
        </AddContextProvider>
      </ContextSidebarProvider>
    </ContextsProvider>
  );
}
