/**
 * Phase A E2E — JobDetailDrawer — SCHEDULER_UI_TEST_PLAN.md §4 (E-A13..E-A20).
 *
 * Drawer slides in from the right when a row in the JobsTable is clicked.
 * Reads job summary + params (pretty JSON) + event timeline.
 * Action buttons: Cancel (RUNNING/PENDING/RATE_LIMITED), Resume (RATE_LIMITED only),
 * Retry (FAILED only).
 */
import { test, expect } from '@playwright/test';

const PHASE_A_PENDING =
    'awaiting Phase A impl — see docs/SCHEDULER_UI_TEST_PLAN.md §4';

test.describe('Phase A — JobDetailDrawer', () => {
    test.skip(true, PHASE_A_PENDING);

    test('E-A13: summary section shows full job_id and timestamps', async () => {
        // Seed job, open drawer.
        // Assert all five timestamps from /api/jobs/{id} are present:
        //   created_at, started_at, completed_at, retry_at (if set), updated_at.
        // job_id is the full UUID, not truncated (use .toContainText on full id).
    });

    test('E-A14: params block renders pretty JSON', async () => {
        // Drawer's params section is a <pre> block with JSON.stringify(params, null, 2)
        // Assert the <pre> exists and contains the expected keys sorted.
    });

    test('E-A15: event timeline shows transition events in order', async () => {
        // Drive a job through PENDING→RUNNING→COMPLETED via the test backend.
        // Open drawer; assert 3 events in the timeline with correct kinds.
        // Order: top-down chronological (per SCHEDULER_UI.md §6 EventTimeline).
    });

    test('E-A16: event timeline grouping by kind has color tags', async () => {
        // Mix of `transition`, `progress`, `rollback` events.
        // Assert each event row has the expected kind-color className.
    });

    test('E-A17: Cancel button calls DELETE and updates state', async () => {
        // Seed RUNNING job, open drawer, click Cancel.
        // Within 5s the row in the main JobsTable flips to CANCELLED.
        // Drawer's status badge also updates.
    });

    test('E-A18: Resume button only visible for RATE_LIMITED', async () => {
        // Open drawer for RUNNING — assert no Resume button.
        // Open drawer for COMPLETED — assert no Resume button.
        // Open drawer for RATE_LIMITED — assert Resume button visible.
    });

    test('E-A19: Resume calls POST /resume and triggers re-run', async () => {
        // RATE_LIMITED job, click Resume.
        // Assert the job's status moves PENDING → RUNNING within 5s
        // (executor picks it up; status visible in the drawer).
    });

    test('E-A20: Retry creates a new job with same params', async () => {
        // FAILED job, click Retry.
        // Assert a new row appears in the JobsTable with the same `repo_key`
        // and a different `job_id`. Old job stays FAILED.
    });
});
