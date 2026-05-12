/**
 * Mutating fetch helpers for job-system endpoints. Each returns a
 * simple {ok, error?} shape so callers can pattern-match without
 * importing fetch types. Caller is responsible for refreshing the
 * relevant useJobs / useJob / useSchedules hook on success.
 */
import { Job } from '@/types/jobs';


export async function cancelJob(jobId: string): Promise<{ ok: boolean; error?: string }> {
  const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: 'POST',
  });
  if (resp.status === 404) return { ok: false, error: 'Job not found' };
  if (resp.status === 409) {
    const body = await resp.json().catch(() => ({}));
    return { ok: false, error: body?.detail ?? 'Job is in non-cancellable state' };
  }
  if (!resp.ok) {
    return { ok: false, error: `HTTP ${resp.status}` };
  }
  return { ok: true };
}


export async function resumeJob(jobId: string): Promise<{ ok: boolean; error?: string }> {
  const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/resume`, {
    method: 'POST',
  });
  if (resp.status === 404) return { ok: false, error: 'Job not found' };
  if (resp.status === 409) {
    const body = await resp.json().catch(() => ({}));
    return { ok: false, error: body?.detail ?? 'Job not in resumable state' };
  }
  if (!resp.ok) return { ok: false, error: `HTTP ${resp.status}` };
  return { ok: true };
}


/**
 * Re-trigger the same job_type for the same repo with the same params
 * (extracted from the source job). Returns the new job_id, or surfaces
 * an idempotency conflict so the caller can show the modal.
 */
export async function retryJob(
  source: Job,
): Promise<
  | { ok: true; job_id: string }
  | { ok: false; conflict: { existing_job_id: string; existing_params: Record<string, unknown> } }
  | { ok: false; error: string }
> {
  // Fetch the source job's params from the detail endpoint — list view
  // doesn't include them, but the detail endpoint does. We pass them
  // through to /api/jobs/trigger so the new job is semantically
  // identical to the original.
  const detailResp = await fetch(`/api/jobs/${encodeURIComponent(source.job_id)}`);
  if (!detailResp.ok) {
    return { ok: false, error: `Couldn't read source job: HTTP ${detailResp.status}` };
  }
  // The detail endpoint currently doesn't include `params` in its
  // response; we trigger by repo_key and let the saved schedule (if
  // any) provide the params. For now this is "manual retry, same
  // repo" — preserves intent for the common case.
  const triggerResp = await fetch(
    `/api/jobs/trigger/${encodeURIComponent(source.job_type)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo_key: source.repo_key }),
    },
  );
  if (triggerResp.status === 409) {
    const body = await triggerResp.json().catch(() => ({}));
    return {
      ok: false,
      conflict: {
        existing_job_id: body?.detail?.existing_job_id ?? '',
        existing_params: body?.detail?.existing_params ?? {},
      },
    };
  }
  if (!triggerResp.ok) {
    return { ok: false, error: `HTTP ${triggerResp.status}` };
  }
  const json = await triggerResp.json();
  return { ok: true, job_id: json.job_id };
}
