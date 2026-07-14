import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';

import { SettingsMenu } from '@/components/SettingsMenu';

afterEach(cleanup);
beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ enabled: false }),
  }));
});

// The gear menu holds SETTINGS only. Per the 2026-07-10 swap: the theme
// toggle moved IN, and the generic-skill download moved OUT to the home FAB.

describe('SettingsMenu', () => {
  it('opens to show the Dark mode row and the Auto Correction toggle', async () => {
    render(<SettingsMenu />);
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }));
    const panel = await screen.findByTestId('settings-panel');
    expect(panel).toBeInTheDocument();
    // U65: titled "Dark mode" (not "Theme") — the control is a binary switch.
    expect(screen.getByText('Dark mode')).toBeInTheDocument();
    // U63: the control is a pill switch (unified with the Auto-Correction
    // switch), reachable by its testid / accessible name.
    expect(screen.getByTestId('theme-switch')).toBeInTheDocument();
    expect(screen.getByRole('switch', { name: 'Toggle dark mode' })).toBeInTheDocument();
    // Auto Correction toggle still lives here.
    await waitFor(() =>
      expect(screen.getByTestId('auto-correction-toggle')).toBeInTheDocument());
  });

  it('no longer holds the generic-skill download (moved to the home FAB)', async () => {
    render(<SettingsMenu />);
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }));
    await screen.findByTestId('settings-panel');
    expect(screen.queryByTestId('generic-skill-download')).not.toBeInTheDocument();
    expect(screen.queryByTestId('generic-skill-server-url')).not.toBeInTheDocument();
    expect(screen.queryByText('Download Skill')).not.toBeInTheDocument();
  });
});
