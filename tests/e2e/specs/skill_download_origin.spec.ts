/**
 * S4 (docs/SINGLE_INGRESS_IMPL.md): the Download-Skill modal must prefill
 * the FRONTEND ORIGIN the browser already reached — never a build-time
 * backend port (which is wrong on any port-remapped deployment). The
 * download href must embed that same origin so the packaged config.env
 * points the skill back through the single ingress.
 *
 * Runs against a project the dev stack already has; skipped if none is
 * present (keeps CI green on a fresh store — S7 covers the seeded case).
 */
import { test, expect } from '@playwright/test';

test('skill download prefills the frontend origin', async ({ page, baseURL }) => {
  const origin = (baseURL || 'http://localhost:3000').replace(/\/$/, '');
  const res = await page.request.get(`${origin}/api/processed_projects`);
  test.skip(!res.ok(), 'backend not reachable');
  const projects = await res.json();
  const list = Array.isArray(projects) ? projects : (projects.projects || []);
  const p = list.find((x: any) => x.owner && x.repo);
  test.skip(!p, 'no generated project available on this stack');

  const qs = new URLSearchParams({ type: p.repo_type || 'local',
    language: p.language || 'en' });
  if (p.branch) qs.set('branch', p.branch);
  if (p.local_path) qs.set('local_path', p.local_path);
  await page.goto(`${origin}/${p.owner}/${p.repo}?${qs}`,
    { waitUntil: 'networkidle' });

  // The repo-page skill button was renamed to "Download Bound Skill"
  // (commit 8106e6c: home page keeps the default "Download Skill", the repo
  // page's is "Download Bound Skill" — page.tsx:1970/2127). Pre-existing
  // selector drift; the download-origin behavior under test is unchanged.
  const btn = page.getByRole('button', { name: /Download Bound Skill/i });
  await btn.waitFor({ timeout: 20_000 });
  await btn.click();
  const input = page.locator('input[value^="http"]').first();
  await expect(input).toHaveValue(origin);
  const href = await page.locator('a[href*="skill-package"]').first()
    .getAttribute('href');
  expect(href).toContain(encodeURIComponent(origin));
});
