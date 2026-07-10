/**
 * repoPageModel — a PARALLEL, pure encoding of the repo page's state-transition
 * semantics.
 *
 * HONESTY NOTES (codex fidelity audit, 2026-07-10):
 * - LOADER_TAIL_GATE models ONLY the loader's final pending-generate gate
 *   (page.tsx ~1600-1632). Real loader runs can exit EARLIER (cache hit,
 *   incomplete cache, active-job attach) WITHOUT consuming the pending
 *   intent — that survival window is a registered product finding, not
 *   covered here.
 * - GUIDANCE_SAVE models the successful-POST path only; the page also has
 *   a silent-skip branch (scoped fresh onboard, unresolved branch) that
 *   this model does not encode.
 * - These are SPEC tests for the model, not protection for page.tsx,
 *   until the helpers are extracted and imported by the page (next slice).
 *
 * This is NOT wired into src/. It is a hand-derived model of what
 * `src/app/[owner]/[repo]/page.tsx` does *today*, extracted so the tricky
 * ordering/staleness/one-shot rules (all of which were real bugs) can be
 * pinned by fast table tests. Its contract is: "matches page.tsx as of this
 * commit". Every transition cites the page.tsx line range it mirrors so the
 * two can be diffed by hand when page.tsx changes.
 *
 * Scope-string conventions copied verbatim from page.tsx:
 *  - The loader / pending-generate / scope-reset machinery joins
 *    (branch, subfolder) with a NUL byte: `${branch}\x00${subfolder}`
 *    (page.tsx:645, 1332, 1623, 1239). The model treats these as opaque
 *    strings and only compares equality.
 *  - The canonical-resolve gate (`scopeResolvePending`) joins with a SPACE:
 *    `${branch} ${subfolder}` (page.tsx:463-464, 510). Different separator,
 *    different concern — kept as its own opaque string here.
 *  - Guidance identity keys are `owner\x00repo\x00type\x00branch?\x00subfolder`
 *    (page.tsx:638-642 `guidanceIdentityKey`, 1710 `loadKey`). Opaque here.
 */

// ─── State ──────────────────────────────────────────────────────────────────

export interface RepoPageState {
  // ── Fresh-onboard modal auto-open (page.tsx:604-615, 1316-1319) ──
  /** Identity of the repo the page currently reflects (owner\x00repo\x00type).
   *  A change re-arms the one-shot auto-open (page.tsx:612-615). */
  repoIdentity: string;
  /** Mirror of autoOpenedOnboardModalRef.current (page.tsx:612). */
  autoOpenedOnboardModal: boolean;
  /** Whether the Generate Context modal is currently open. */
  modalOpen: boolean;
  /** How many times the fresh-onboard arm has actually auto-opened the modal.
   *  Proves "exactly once per identity" without inspecting refs. */
  autoOpenCount: number;

  // ── pendingGenerate intent + epoch staleness (page.tsx:562-678, 1600-1632) ──
  /** pendingGenerateRef.current — the NUL scope a Generate click is bound to,
   *  or null (page.tsx:604, 1239, 1625). */
  pendingGenerate: string | null;
  /** loadedForScopeRef.current — the NUL scope the loader last ran for, or null
   *  (page.tsx:584, 1332). */
  loadedScope: string | null;
  /** scopeEpochRef.current — bumped on every scope change (page.tsx:574, 664). */
  scopeEpoch: number;
  /** Output signal: did the most recent LOADER_TAIL_GATE start generation? */
  generationStarted: boolean;

  // ── scopeResolvePending gate (page.tsx:462-464, 505-511) ──
  /** Live requested scope, SPACE-joined (page.tsx:463-464). */
  requestedScope: string;
  /** resolvedScope state — the scope the canonical key was resolved for, or
   *  null (page.tsx:462, 510). */
  resolvedScope: string | null;

  // ── Guidance clobber guard (page.tsx:624-642, 1738-1746, 1807-1811) ──
  /** guidanceEditorKeyRef.current — the identity the editor text reflects, or
   *  null (page.tsx:634). */
  guidanceEditorKey: string | null;
  /** guidanceFileText / guidanceFileTextRef — on-disk baseline (page.tsx:635). */
  guidanceFileText: string;
  /** guidanceText — the editor's live text (page.tsx state). */
  guidanceText: string;
}

export function initialState(overrides: Partial<RepoPageState> = {}): RepoPageState {
  return {
    repoIdentity: '',
    autoOpenedOnboardModal: false,
    modalOpen: false,
    autoOpenCount: 0,
    pendingGenerate: null,
    loadedScope: null,
    scopeEpoch: 0,
    generationStarted: false,
    requestedScope: '',
    resolvedScope: null,
    guidanceEditorKey: null,
    guidanceFileText: '',
    guidanceText: '',
    ...overrides,
  };
}

// ─── Events ─────────────────────────────────────────────────────────────────

export type RepoPageEvent =
  /** Loader effect's fresh-onboard arm fires: isFreshOnboard && no branch yet
   *  (page.tsx:1301-1321). */
  | { type: 'FRESH_ONBOARD_ARRIVAL' }
  /** effectiveRepoInfo owner/repo/type changed → re-arm auto-open
   *  (page.tsx:613-615). */
  | { type: 'REPO_IDENTITY_CHANGE'; identity: string }
  /** confirmRefresh, scope-changing branch: bind the Generate click to its
   *  target scope and (if the editor already has an identity) promote the
   *  guidance editor key to the resolved scope (page.tsx:1239, 1245-1246). */
  | { type: 'SET_PENDING_GENERATE'; targetScope: string; promoteGuidanceToKey?: string }
  /** Scope-reset effect on a real (branch, subfolder) change (page.tsx:644-678).
   *  Bumps the epoch; does NOT clear pendingGenerate; does NOT set loadedScope. */
  | { type: 'SCOPE_CHANGE'; newScope: string }
  /** The loader reaching its final pending-generate gate for a given loaded
   *  scope, having captured `epochAtStart` when it began (page.tsx:1335,
   *  1600-1632). */
  | { type: 'LOADER_TAIL_GATE'; loadedScope: string; epochAtStart: number }
  /** Live branch/subfolder edit that feeds scopeResolvePending (page.tsx:463). */
  | { type: 'REQUEST_SCOPE_CHANGE'; requestedScope: string }
  /** Canonical resolve succeeded for a scope (page.tsx:505-511). */
  | { type: 'RESOLVE_SUCCESS'; scope: string }
  /** User typed in the guidance editor via the wrapped setter (page.tsx:2163-2166). */
  | { type: 'GUIDANCE_USER_EDIT'; text: string; identityKey: string }
  /** A guidance-file GET landed and applies the clobber guard (page.tsx:1738-1746).
   *  `epochAtStart` was captured when the fetch began (page.tsx:1718). */
  | { type: 'GUIDANCE_LOAD'; loadKey: string; loadedText: string; epochAtStart: number }
  /** A successful guidance save (page.tsx:1807-1811). */
  | { type: 'GUIDANCE_SAVE'; identityKey: string };

// ─── Derived predicates (exported for direct table testing) ──────────────────

/** page.tsx:1316 — the fresh-onboard arm opens the modal only if it hasn't
 *  already auto-opened for this repo identity. */
export function shouldAutoOpenModal(s: RepoPageState): boolean {
  return !s.autoOpenedOnboardModal;
}

/** page.tsx:1354/1358/1602/1725… — every async flow drops its result unless the
 *  epoch it captured at start still matches. */
export function canApplyAsyncResult(s: RepoPageState, epochAtStart: number): boolean {
  return epochAtStart === s.scopeEpoch;
}

/** page.tsx:1602 + 1617-1626 — a loader run starts generation iff its epoch is
 *  still current, an intent is pending, and the loaded scope IS the scope the
 *  user clicked Generate for. */
export function shouldStartGeneration(
  s: RepoPageState,
  loadedScope: string,
  epochAtStart: number,
): boolean {
  if (!canApplyAsyncResult(s, epochAtStart)) return false; // page.tsx:1602
  if (s.pendingGenerate === null) return false;            // page.tsx:1617
  return s.pendingGenerate === loadedScope;                // page.tsx:1624
}

/** page.tsx:463-464 — the canonical key is stale while the requested scope
 *  differs from the scope it was resolved for. */
export function scopeResolvePending(s: RepoPageState): boolean {
  return s.resolvedScope !== s.requestedScope;
}

/** page.tsx:2182 — the modal's standalone Save-token flow is only enabled once
 *  the scope is resolved AND a canonical key exists. */
export function saveTokenGateOpen(s: RepoPageState, hasKey: boolean): boolean {
  return !scopeResolvePending(s) && hasKey;
}

/** page.tsx:1738-1745 — the clobber guard: a same-identity load over a dirty
 *  editor keeps the user's text; anything else adopts the loaded baseline. */
export function guidanceTextAfterLoad(
  s: RepoPageState,
  loadKey: string,
  loadedText: string,
): string {
  const oldBaseline = s.guidanceFileText;                       // page.tsx:1738
  const sameIdentity = s.guidanceEditorKey === loadKey;          // page.tsx:1740
  const dirty = s.guidanceText !== oldBaseline;                  // page.tsx:1745
  return sameIdentity && dirty ? s.guidanceText : loadedText;    // page.tsx:1744-1745
}

export type GuidanceStatus =
  | 'Unsaved changes'
  | 'Empty'
  | 'In effect'
  | 'Saved — not yet applied';

/** Mirror of GenerationModal.computeStatus (GenerationModal.tsx:14-19) — the
 *  status chip the guidance editor shows. `used` = guidanceUsed (frozen-in-
 *  context guidance), page.tsx:730/2168. */
export function guidanceStatus(s: RepoPageState, used: string | null): GuidanceStatus {
  if (s.guidanceText !== s.guidanceFileText) return 'Unsaved changes';
  if (!s.guidanceText.trim()) return 'Empty';
  if ((used ?? '') === s.guidanceText) return 'In effect';
  return 'Saved — not yet applied';
}

// ─── Transition ──────────────────────────────────────────────────────────────

export function transition(s: RepoPageState, e: RepoPageEvent): RepoPageState {
  switch (e.type) {
    // page.tsx:1308-1320 — fresh-onboard arm. Auto-open at most once; a
    // re-fire (function-dep churn from guidance/filter saves) is a no-op.
    case 'FRESH_ONBOARD_ARRIVAL': {
      if (!shouldAutoOpenModal(s)) {
        return { ...s, generationStarted: false }; // page.tsx:1316 guard: no reopen
      }
      return {
        ...s,
        autoOpenedOnboardModal: true, // page.tsx:1317
        modalOpen: true,              // page.tsx:1318
        autoOpenCount: s.autoOpenCount + 1,
        generationStarted: false,
      };
    }

    // page.tsx:613-615 — a real repo identity change re-arms the one-shot.
    case 'REPO_IDENTITY_CHANGE': {
      if (e.identity === s.repoIdentity) return s;
      return {
        ...s,
        repoIdentity: e.identity,
        autoOpenedOnboardModal: false, // page.tsx:614
      };
    }

    // page.tsx:1239 (+ 1245-1246 guidance promotion). Bind the click to its
    // target scope; promote the editor key only when it was already set
    // (guidanceEditorKeyRef.current !== null).
    case 'SET_PENDING_GENERATE': {
      const promote =
        e.promoteGuidanceToKey !== undefined && s.guidanceEditorKey !== null; // page.tsx:1245
      return {
        ...s,
        pendingGenerate: e.targetScope, // page.tsx:1239
        guidanceEditorKey: promote ? e.promoteGuidanceToKey! : s.guidanceEditorKey, // page.tsx:1246
      };
    }

    // page.tsx:644-678 — scope-reset effect. Guard, then bump the epoch.
    // Deliberately does NOT clear pendingGenerate (page.tsx:596-597) and does
    // NOT touch loadedScope (the loader owns that, page.tsx:1332).
    case 'SCOPE_CHANGE': {
      // page.tsx:658 — the initial-mount / fresh-onboard bail: loader never ran
      // AND no explicit Generate is pending → no reset.
      if (s.loadedScope === null && s.pendingGenerate === null) {
        return { ...s, requestedScope: s.requestedScope };
      }
      // page.tsx:659 — scope unchanged from what the loader last ran for.
      if (s.loadedScope === e.newScope) return s;
      return {
        ...s,
        scopeEpoch: s.scopeEpoch + 1, // page.tsx:664
      };
    }

    // page.tsx:1332 (loadedScope stamp) + 1600-1632 (final epoch gate + pending
    // gate). Consume the intent exactly once; start only on a scope match.
    case 'LOADER_TAIL_GATE': {
      const base: RepoPageState = { ...s, loadedScope: e.loadedScope }; // page.tsx:1332
      if (!canApplyAsyncResult(s, e.epochAtStart)) {
        // page.tsx:1602 — stale epoch: return before touching pendingGenerate.
        return { ...base, generationStarted: false };
      }
      if (s.pendingGenerate === null) {
        // page.tsx:1617 — no intent: this gate starts nothing.
        return { ...base, generationStarted: false };
      }
      // page.tsx:1624-1631 — intent is consumed (set null) regardless; it only
      // starts generation when the loaded scope matches.
      const matches = s.pendingGenerate === e.loadedScope; // page.tsx:1624
      return {
        ...base,
        pendingGenerate: null,          // page.tsx:1625
        generationStarted: matches,     // page.tsx:1626-1631
      };
    }

    // page.tsx:463 — live scope edit feeding the resolve gate.
    case 'REQUEST_SCOPE_CHANGE':
      return { ...s, requestedScope: e.requestedScope };

    // page.tsx:505-511 — canonical resolve landed for a scope.
    case 'RESOLVE_SUCCESS':
      return { ...s, resolvedScope: e.scope }; // page.tsx:510

    // page.tsx:2163-2166 — user edit stamps the editor identity, then sets text.
    case 'GUIDANCE_USER_EDIT':
      return {
        ...s,
        guidanceEditorKey: e.identityKey, // page.tsx:2164
        guidanceText: e.text,             // page.tsx:2165
      };

    // page.tsx:1725/1738-1746 — guidance-file GET applies the clobber guard.
    case 'GUIDANCE_LOAD': {
      // page.tsx:1725/1728 — dropped (and un-pinned) if scope changed mid-flight.
      if (!canApplyAsyncResult(s, e.epochAtStart)) return s;
      const nextText = guidanceTextAfterLoad(s, e.loadKey, e.loadedText); // page.tsx:1744-1745
      return {
        ...s,
        guidanceFileText: e.loadedText,   // page.tsx:1741-1742 (baseline always updated)
        guidanceText: nextText,
        guidanceEditorKey: e.loadKey,     // page.tsx:1746
      };
    }

    // page.tsx:1807-1811 — successful save advances the baseline + stamps identity.
    case 'GUIDANCE_SAVE':
      return {
        ...s,
        guidanceFileText: s.guidanceText,  // page.tsx:1807/1810
        guidanceEditorKey: e.identityKey,  // page.tsx:1811
      };

    default: {
      // Exhaustiveness guard.
      const _never: never = e;
      return _never;
    }
  }
}

/** Convenience: fold a sequence of events. */
export function run(s: RepoPageState, events: RepoPageEvent[]): RepoPageState {
  return events.reduce(transition, s);
}
