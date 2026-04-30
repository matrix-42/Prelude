'use client';

import React, { useState } from 'react';
import { Job } from '@/types/jobs';
import { JobsTable } from '@/components/jobs/JobsTable';
import { useJobs } from '@/hooks/useJobs';


export default function JobsPage() {
  const { data, isLoading, error } = useJobs({ limit: 200 });
  const [, setSelectedJobId] = useState<string | null>(null);

  // Drawer wiring lands in slice 13c. For now, clicking a row stores
  // the id; a follow-up commit hooks the JobDetailDrawer in.
  const onRowClick = (job: Job) => setSelectedJobId(job.job_id);

  return (
    <div className="max-w-screen-xl mx-auto px-4 py-6 space-y-4">
      <header className="flex items-baseline justify-between">
        <h1 className="text-xl font-semibold text-gray-800 dark:text-gray-100">
          Jobs
        </h1>
        <span className="text-xs text-gray-500">
          {isLoading
            ? 'Loading...'
            : data
              ? `${data.length} job${data.length === 1 ? '' : 's'}`
              : ''}
        </span>
      </header>

      {error && (
        <div
          data-testid="jobs-error-banner"
          className="rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 px-3 py-2 text-sm text-red-700 dark:text-red-300"
        >
          Couldn&apos;t load jobs: {error}. Retrying automatically…
        </div>
      )}

      {data && data.length === 0 && !isLoading ? (
        <div
          data-testid="jobs-empty-state"
          className="rounded border border-dashed border-gray-300 dark:border-gray-700 px-6 py-12 text-center text-sm text-gray-500"
        >
          No jobs yet — generate a wiki to start.
        </div>
      ) : (
        <JobsTable jobs={data ?? []} onRowClick={onRowClick} />
      )}
    </div>
  );
}
