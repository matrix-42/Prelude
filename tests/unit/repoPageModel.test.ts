import { describe, it, expect } from 'vitest';
import {
  initialState,
  transition,
  run,
  shouldAutoOpenModal,
  canApplyAsyncResult,
  shouldStartGeneration,
  scopeResolvePending,
  saveTokenGateOpen,
  guidanceTextAfterLoad,
  guidanceStatus,
  type RepoPageState,
} from './repoPageModel';

// Every assertion below pins one of the repo-page bugs (or its guard). The
// model itself cites page.tsx line ranges per transition; the describe titles
// name the behavior.

// ─── 1. Fresh-onboard modal auto-opens exactly ONCE per repo identity ─────────
// page.tsx:604-615, 1316-1319.
describe('fresh-onboard modal auto-open (one-shot per identity)', () => {
  it('opens on first arrival, and a re-fire of the same arrival does NOT reopen', () => {
    let s = initialState({ repoIdentity: 'o\x00r\x00github' });
    expect(shouldAutoOpenModal(s)).toBe(true); // pole: armed

    s = transition(s, { type: 'FRESH_ONBOARD_ARRIVAL' });
    expect(s.modalOpen).toBe(true);
    expect(s.autoOpenCount).toBe(1);
    expect(shouldAutoOpenModal(s)).toBe(false); // pole: disarmed

    // Re-fire (function-dep churn from an in-modal guidance/filter save).
    s = { ...s, modalOpen: false }; // pretend the user closed it
    s = transition(s, { type: 'FRESH_ONBOARD_ARRIVAL' });
    expect(s.modalOpen).toBe(false); // stayed closed — the bug this guards
    expect(s.autoOpenCount).toBe(1); // still exactly one auto-open
  });

  it('re-arms after a real repo identity change', () => {
    let s = initialState({ repoIdentity: 'o\x00r1\x00github' });
    s = transition(s, { type: 'FRESH_ONBOARD_ARRIVAL' });
    expect(s.autoOpenCount).toBe(1);

    // Same identity change is a no-op (does not re-arm).
    s = transition(s, { type: 'REPO_IDENTITY_CHANGE', identity: 'o\x00r1\x00github' });
    expect(shouldAutoOpenModal(s)).toBe(false);

    // Different identity re-arms.
    s = transition(s, { type: 'REPO_IDENTITY_CHANGE', identity: 'o\x00r2\x00github' });
    expect(shouldAutoOpenModal(s)).toBe(true);
    s = transition(s, { type: 'FRESH_ONBOARD_ARRIVAL' });
    expect(s.autoOpenCount).toBe(2);
  });
});

// ─── 2. pendingGenerate intent: consumed once, scope-bound ────────────────────
// page.tsx:604, 1239, 1600-1632.
describe('pendingGenerate intent (scope-bound, one-shot)', () => {
  const TARGET = 'main\x00svc';

  it('starts generation only when the loaded scope MATCHES the target, and consumes the intent', () => {
    let s = initialState();
    s = transition(s, { type: 'SET_PENDING_GENERATE', targetScope: TARGET });
    expect(s.pendingGenerate).toBe(TARGET);

    s = transition(s, { type: 'LOADER_TAIL_GATE', loadedScope: TARGET, epochAtStart: 0 });
    expect(s.generationStarted).toBe(true);
    expect(s.pendingGenerate).toBeNull(); // consumed

    // Consumed exactly once: a second identical loader run does not re-generate.
    s = transition(s, { type: 'LOADER_TAIL_GATE', loadedScope: TARGET, epochAtStart: 0 });
    expect(s.generationStarted).toBe(false);
  });

  it('drops a mismatched-scope intent WITHOUT generating', () => {
    let s = initialState();
    s = transition(s, { type: 'SET_PENDING_GENERATE', targetScope: TARGET });
    s = transition(s, { type: 'LOADER_TAIL_GATE', loadedScope: 'dev\x00svc', epochAtStart: 0 });
    expect(s.generationStarted).toBe(false); // never generated for a scope the user didn't ask for
    expect(s.pendingGenerate).toBeNull();    // but still dropped (not replayed later)
  });

  it('a null intent never generates', () => {
    const s = transition(initialState(), { type: 'LOADER_TAIL_GATE', loadedScope: TARGET, epochAtStart: 0 });
    expect(s.generationStarted).toBe(false);
    expect(s.pendingGenerate).toBeNull();
  });

  // Table over both poles of (intent present?) × (scope matches?).
  it.each([
    { pending: TARGET, loaded: TARGET, epoch: 0, expected: true, label: 'present + match' },
    { pending: TARGET, loaded: 'x\x00y', epoch: 0, expected: false, label: 'present + mismatch' },
    { pending: null, loaded: TARGET, epoch: 0, expected: false, label: 'absent' },
    { pending: TARGET, loaded: TARGET, epoch: 1, expected: false, label: 'present + match but STALE epoch' },
  ])('shouldStartGeneration: $label -> $expected', ({ pending, loaded, epoch, expected }) => {
    const s = initialState({ pendingGenerate: pending, scopeEpoch: 0 });
    expect(shouldStartGeneration(s, loaded, epoch)).toBe(expected);
  });
});

// ─── 3. Scope change bumps the epoch; stale async results don't apply ─────────
// page.tsx:574, 644-678, 1354/1602/1725.
describe('scope epoch (stale-async guard)', () => {
  it('SCOPE_CHANGE bumps the epoch so an async that captured the OLD epoch is dropped', () => {
    // loadedScope set → the scope-reset guard (page.tsx:658-659) lets the reset through.
    let s = initialState({ loadedScope: 'main\x00', scopeEpoch: 0 });
    const staleEpoch = s.scopeEpoch;

    s = transition(s, { type: 'SCOPE_CHANGE', newScope: 'dev\x00' });
    expect(s.scopeEpoch).toBe(1);

    expect(canApplyAsyncResult(s, staleEpoch)).toBe(false); // pole: old result dropped
    expect(canApplyAsyncResult(s, s.scopeEpoch)).toBe(true); // pole: current result applies
  });

  it('a LOADER_TAIL_GATE carrying a stale epoch never starts generation even on a scope match', () => {
    let s = initialState({ loadedScope: 'main\x00', scopeEpoch: 0 });
    s = transition(s, { type: 'SET_PENDING_GENERATE', targetScope: 'dev\x00' });
    s = transition(s, { type: 'SCOPE_CHANGE', newScope: 'dev\x00' }); // epoch -> 1
    // Loader started under the OLD epoch (0) but reaches its gate after the bump.
    s = transition(s, { type: 'LOADER_TAIL_GATE', loadedScope: 'dev\x00', epochAtStart: 0 });
    expect(s.generationStarted).toBe(false); // stale epoch gate (page.tsx:1602)
    expect(s.pendingGenerate).toBe('dev\x00'); // intent NOT consumed by a stale run
  });

  it('does NOT bump on initial mount (loader never ran, no pending intent) — page.tsx:658', () => {
    const s = transition(initialState(), { type: 'SCOPE_CHANGE', newScope: 'x\x00' });
    expect(s.scopeEpoch).toBe(0); // pole: bail path, no bump
  });

  it('DOES bump when a Generate is pending even though the loader never ran (first-click fix) — page.tsx:658-659', () => {
    // The first-Generate-click regression: bailing on loadedScope===null used
    // to make the click a silent no-op.
    let s = initialState({ pendingGenerate: 'main\x00svc' });
    s = transition(s, { type: 'SCOPE_CHANGE', newScope: 'main\x00svc' });
    expect(s.scopeEpoch).toBe(1);
  });

  it('does NOT bump when the new scope equals the loaded scope — page.tsx:659', () => {
    const s = transition(
      initialState({ loadedScope: 'main\x00', scopeEpoch: 3 }),
      { type: 'SCOPE_CHANGE', newScope: 'main\x00' },
    );
    expect(s.scopeEpoch).toBe(3); // pole: unchanged scope, no bump
  });

  it('SCOPE_CHANGE preserves the pending-generate intent across the navigation — page.tsx:596-597', () => {
    let s = initialState({ loadedScope: 'main\x00', pendingGenerate: 'dev\x00' });
    s = transition(s, { type: 'SCOPE_CHANGE', newScope: 'dev\x00' });
    expect(s.pendingGenerate).toBe('dev\x00'); // survives the one navigation it bridges
  });
});

// ─── 4. scopeResolvePending: token save gated until resolve catches up ────────
// page.tsx:462-464, 505-511, 2182.
describe('scopeResolvePending (token-save gate)', () => {
  it('gates the save while requested != resolved, and opens once they match', () => {
    // Requested a scoped wiki; resolve has only landed for the whole repo.
    let s = initialState({ requestedScope: 'main svc', resolvedScope: 'main' });
    expect(scopeResolvePending(s)).toBe(true);
    expect(saveTokenGateOpen(s, /* hasKey */ true)).toBe(false); // pole: gated

    s = transition(s, { type: 'RESOLVE_SUCCESS', scope: 'main svc' });
    expect(scopeResolvePending(s)).toBe(false);
    expect(saveTokenGateOpen(s, true)).toBe(true); // pole: open
  });

  it('a fresh scope edit re-closes the gate until the next resolve', () => {
    let s = initialState({ requestedScope: 'main', resolvedScope: 'main' });
    expect(saveTokenGateOpen(s, true)).toBe(true);
    s = transition(s, { type: 'REQUEST_SCOPE_CHANGE', requestedScope: 'main other' });
    expect(scopeResolvePending(s)).toBe(true);
    expect(saveTokenGateOpen(s, true)).toBe(false);
  });

  it('the gate stays closed without a canonical key even when resolved (page.tsx:2182 && effectiveRepoKey)', () => {
    const s = initialState({ requestedScope: 'main', resolvedScope: 'main' });
    expect(scopeResolvePending(s)).toBe(false);
    expect(saveTokenGateOpen(s, /* hasKey */ false)).toBe(false); // pole: no key
  });
});

// ─── 5. Guidance clobber guard ────────────────────────────────────────────────
// page.tsx:624-642, 1738-1746, 1807-1811, 2163-2166, 1245-1246.
describe('guidance clobber guard', () => {
  it('same identity + DIRTY editor: late load keeps user text and updates baseline (status Unsaved)', () => {
    let s = initialState();
    s = transition(s, { type: 'GUIDANCE_USER_EDIT', text: 'my draft', identityKey: 'K' });
    expect(guidanceStatus(s, null)).toBe('Unsaved changes'); // dirty vs '' baseline

    // A guidance GET that started earlier lands now with the on-disk text.
    s = transition(s, { type: 'GUIDANCE_LOAD', loadKey: 'K', loadedText: 'on disk', epochAtStart: 0 });
    expect(s.guidanceText).toBe('my draft');     // user text preserved
    expect(s.guidanceFileText).toBe('on disk');  // baseline advanced
    expect(guidanceStatus(s, null)).toBe('Unsaved changes'); // now dirty vs the new baseline
  });

  it('same identity + CLEAN editor: late load adopts the loaded text', () => {
    let s = initialState({ guidanceEditorKey: 'K', guidanceText: 'base', guidanceFileText: 'base' });
    s = transition(s, { type: 'GUIDANCE_LOAD', loadKey: 'K', loadedText: 'refreshed', epochAtStart: 0 });
    expect(s.guidanceText).toBe('refreshed'); // adopted (was clean)
    expect(s.guidanceFileText).toBe('refreshed');
  });

  it.each([
    { dirty: true, typed: 'my draft', loaded: 'foreign', label: 'dirty' },
    { dirty: false, typed: 'base', loaded: 'foreign', label: 'clean' },
    { dirty: true, typed: 'my draft', loaded: '', label: 'dirty, loaded empty (clears)' },
  ])('DIFFERENT identity adopts/clears regardless of dirty ($label) — cross-repo leak protection', ({ typed, loaded }) => {
    const base = typed === 'base' ? 'base' : '';
    const s = initialState({ guidanceEditorKey: 'K_other', guidanceText: typed, guidanceFileText: base });
    const next = transition(s, { type: 'GUIDANCE_LOAD', loadKey: 'K_this', loadedText: loaded, epochAtStart: 0 });
    expect(next.guidanceText).toBe(loaded); // never keeps the other repo's text
    expect(next.guidanceEditorKey).toBe('K_this');
  });

  it('guidanceTextAfterLoad predicate — both poles directly', () => {
    const dirtySame: RepoPageState = initialState({ guidanceEditorKey: 'K', guidanceText: 'typed', guidanceFileText: 'old' });
    expect(guidanceTextAfterLoad(dirtySame, 'K', 'disk')).toBe('typed'); // keep
    const cleanSame: RepoPageState = initialState({ guidanceEditorKey: 'K', guidanceText: 'x', guidanceFileText: 'x' });
    expect(guidanceTextAfterLoad(cleanSame, 'K', 'disk')).toBe('disk'); // adopt
    const diff: RepoPageState = initialState({ guidanceEditorKey: 'K1', guidanceText: 'typed', guidanceFileText: '' });
    expect(guidanceTextAfterLoad(diff, 'K2', 'disk')).toBe('disk'); // adopt (leak protection)
  });

  it('a stale-epoch guidance load is dropped entirely (no baseline change) — page.tsx:1725', () => {
    const s = initialState({ scopeEpoch: 2, guidanceText: 'keep', guidanceFileText: 'keepBase', guidanceEditorKey: 'K' });
    const next = transition(s, { type: 'GUIDANCE_LOAD', loadKey: 'K', loadedText: 'wrong-scope', epochAtStart: 1 });
    expect(next).toEqual(s); // untouched
  });

  it('save advances the baseline and stamps the editor identity', () => {
    let s = initialState({ guidanceText: 'final', guidanceFileText: 'old', guidanceEditorKey: null });
    s = transition(s, { type: 'GUIDANCE_SAVE', identityKey: 'Ksaved' });
    expect(s.guidanceFileText).toBe('final');    // baseline == editor
    expect(s.guidanceEditorKey).toBe('Ksaved');  // identity stamped
    expect(guidanceStatus(s, 'final')).toBe('In effect');
    expect(guidanceStatus(s, 'stale-used')).toBe('Saved — not yet applied');
  });

  it('scope-handoff promotion keeps typed scoped guidance across the resolve', () => {
    // Fresh scoped onboard: user types guidance under the UNRESOLVED-branch key,
    // clicks Generate (promotes the editor key to the resolved scope), then the
    // post-navigation guidance load runs under the resolved key.
    const withPromotion = run(initialState(), [
      { type: 'GUIDANCE_USER_EDIT', text: 'scoped draft', identityKey: 'K_unresolved' },
      { type: 'SET_PENDING_GENERATE', targetScope: 'main\x00svc', promoteGuidanceToKey: 'K_resolved' },
      { type: 'GUIDANCE_LOAD', loadKey: 'K_resolved', loadedText: '', epochAtStart: 0 },
    ]);
    expect(withPromotion.guidanceText).toBe('scoped draft'); // survived the resolve

    // Guard the guard: WITHOUT the promotion the resolved-key load looks foreign
    // and wipes the user's text — proving the promotion is load-bearing.
    const withoutPromotion = run(initialState(), [
      { type: 'GUIDANCE_USER_EDIT', text: 'scoped draft', identityKey: 'K_unresolved' },
      { type: 'SET_PENDING_GENERATE', targetScope: 'main\x00svc' }, // no promote key
      { type: 'GUIDANCE_LOAD', loadKey: 'K_resolved', loadedText: '', epochAtStart: 0 },
    ]);
    expect(withoutPromotion.guidanceText).toBe(''); // wiped

    // Promotion only fires when the editor already has an identity (page.tsx:1245):
    // a user who never typed has nothing to promote.
    const nothingTyped = transition(initialState(), {
      type: 'SET_PENDING_GENERATE', targetScope: 'main\x00svc', promoteGuidanceToKey: 'K_resolved',
    });
    expect(nothingTyped.guidanceEditorKey).toBeNull();
  });
});
