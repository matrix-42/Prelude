import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';

// Controllable hook state (hoisted so the vi.mock factories can read it).
const state = vi.hoisted(() => ({ schedules: [] as unknown[], jobs: [] as unknown[] }));

vi.mock('@/hooks/useSchedules', () => ({
  useSchedules: () => ({ data: state.schedules, refresh: () => {} }),
  updateSchedule: vi.fn().mockResolvedValue({ ok: true }),
  deleteSchedule: vi.fn().mockResolvedValue(true),
}));
vi.mock('@/hooks/useJobs', () => ({
  useJobs: () => ({ data: state.jobs, refresh: () => {} }),
}));

import { AutoUpdateCard } from '@/components/jobs/AutoUpdateCard';
import { updateSchedule } from '@/hooks/useSchedules';

const KEY = 'local__alice__myrepo__b-abc123__en';

afterEach(cleanup);
beforeEach(() => { state.schedules = []; state.jobs = []; vi.clearAllMocks(); });

// The sidebar auto-update control redesign (2026-07-10): collapsed behind a
// single trigger, status carried by the clock's colour (no separate dot), and
// the cadence form moved into a modal.

describe('AutoUpdateCard — collapsed trigger', () => {
  it('off state: trigger reads "Auto-update · off" and the panel is collapsed', () => {
    render(<AutoUpdateCard repoKey={KEY} />);
    const trigger = screen.getByTestId('auto-update-toggle');
    expect(trigger).toHaveTextContent(/Auto-update · off/);
    // Collapsed: the panel (and its actions) are not mounted yet.
    expect(screen.queryByTestId('auto-update-card')).not.toBeInTheDocument();
    expect(screen.queryByTestId('enable-auto-update')).not.toBeInTheDocument();
  });

  it('active state: trigger shows the cadence', () => {
    state.schedules = [{ job_type: 'STALE_UPDATE', repo_key: KEY, cron: '40 12 * * *', enabled: true }];
    render(<AutoUpdateCard repoKey={KEY} />);
    expect(screen.getByTestId('auto-update-toggle')).toHaveTextContent(/Auto-update · Daily at 12:40/);
  });
});

describe('AutoUpdateCard — expand + modal', () => {
  it('off: expanding reveals the Enable flow; Enable opens the editor modal', () => {
    render(<AutoUpdateCard repoKey={KEY} />);
    fireEvent.click(screen.getByTestId('auto-update-toggle'));
    // Panel now mounted, no editor yet.
    expect(screen.getByTestId('auto-update-card')).toBeInTheDocument();
    expect(screen.queryByTestId('schedule-editor')).not.toBeInTheDocument();
    // No duplicate "Auto-update is off" status line (the trigger already says it).
    expect(screen.queryByText(/Auto-update is/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('enable-auto-update'));
    // The editor now lives in a modal dialog.
    expect(screen.getByTestId('schedule-editor')).toBeInTheDocument();
    expect(screen.getByText('Update schedule')).toBeInTheDocument();
  });

  it('active: expanding shows the four actions; Edit opens the modal', () => {
    state.schedules = [{ job_type: 'STALE_UPDATE', repo_key: KEY, cron: '40 12 * * *', enabled: true }];
    render(<AutoUpdateCard repoKey={KEY} />);
    fireEvent.click(screen.getByTestId('auto-update-toggle'));
    for (const id of ['edit-schedule', 'run-now', 'pause-schedule', 'delete-schedule']) {
      expect(screen.getByTestId(id)).toBeInTheDocument();
    }
    // Delete names its object (never the wiki).
    expect(screen.getByTestId('delete-schedule')).toHaveTextContent('Delete schedule');

    fireEvent.click(screen.getByTestId('edit-schedule'));
    expect(screen.getByTestId('schedule-editor')).toBeInTheDocument();
  });

  it('modal closes on the close button', () => {
    render(<AutoUpdateCard repoKey={KEY} />);
    fireEvent.click(screen.getByTestId('auto-update-toggle'));
    fireEvent.click(screen.getByTestId('enable-auto-update'));
    expect(screen.getByTestId('schedule-editor')).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText('Close'));
    expect(screen.queryByTestId('schedule-editor')).not.toBeInTheDocument();
  });
});

// Modal prefill + discard semantics — absorbed from the deleted
// schedule_modal.golden.spec.ts (edit reopens PREFILLED; Cancel/Escape/backdrop
// close WITHOUT persisting; Save persists). Server-side persistence itself is
// owned by the golden_flow schedule step + the API schedule CRUD tests.
describe('AutoUpdateCard — modal prefill + discard semantics', () => {
  const ACTIVE = [{ job_type: 'STALE_UPDATE', repo_key: KEY, cron: '40 12 * * *', enabled: true }];

  function openEditor() {
    fireEvent.click(screen.getByTestId('auto-update-toggle'));
    fireEvent.click(screen.getByTestId('edit-schedule'));
    return screen.getByTestId('schedule-editor');
  }

  it('Edit reopens the modal PREFILLED from the saved cron (40 12 * * * -> 12:40)', () => {
    state.schedules = ACTIVE;
    render(<AutoUpdateCard repoKey={KEY} />);
    openEditor();
    expect(screen.getByTestId('daily-time')).toHaveValue('12:40');
  });

  it('Cancel/close discards — closes and never calls updateSchedule', () => {
    state.schedules = ACTIVE;
    render(<AutoUpdateCard repoKey={KEY} />);
    openEditor();
    fireEvent.change(screen.getByTestId('daily-time'), { target: { value: '09:15' } });
    fireEvent.click(screen.getByLabelText('Close'));
    expect(screen.queryByTestId('schedule-editor')).not.toBeInTheDocument();
    expect(updateSchedule).not.toHaveBeenCalled();
  });

  it('Escape discards — closes and never calls updateSchedule', () => {
    state.schedules = ACTIVE;
    render(<AutoUpdateCard repoKey={KEY} />);
    openEditor();
    fireEvent.change(screen.getByTestId('daily-time'), { target: { value: '09:15' } });
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByTestId('schedule-editor')).not.toBeInTheDocument();
    expect(updateSchedule).not.toHaveBeenCalled();
  });

  it('backdrop click discards — closes and never calls updateSchedule', () => {
    state.schedules = ACTIVE;
    render(<AutoUpdateCard repoKey={KEY} />);
    openEditor();
    fireEvent.change(screen.getByTestId('daily-time'), { target: { value: '09:15' } });
    fireEvent.click(screen.getByRole('dialog').parentElement!);
    expect(screen.queryByTestId('schedule-editor')).not.toBeInTheDocument();
    expect(updateSchedule).not.toHaveBeenCalled();
  });

  it('Save persists — calls updateSchedule with the edited daily cron', async () => {
    state.schedules = ACTIVE;
    render(<AutoUpdateCard repoKey={KEY} />);
    openEditor();
    fireEvent.change(screen.getByTestId('daily-time'), { target: { value: '09:15' } });
    fireEvent.click(screen.getByTestId('schedule-save'));
    await vi.waitFor(() => expect(updateSchedule).toHaveBeenCalled());
    expect(updateSchedule).toHaveBeenCalledWith(
      'STALE_UPDATE', KEY,
      expect.objectContaining({ cron: '15 9 * * *', enabled: true }),
    );
  });
});
