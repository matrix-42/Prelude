# Onboarding — the wiki-generation onboarding flow (FE) + subfolder scoping

This doc is for developers touching **how a repo gets onboarded and a wiki gets
generated** — the home page → Generate Context modal → repo page state machine
in `src/app/page.tsx` and `src/app/[owner]/[repo]/page.tsx`. It captures a real
user's requirement and the **non-obvious gotchas** that have bitten us, so you
don't re-introduce the bugs we just fixed.

Read `README.md` for the backend pipeline and `CLAUDE.md` for repo conventions
first. This file is specifically about the **onboarding FE flow + wiki identity**.

---

## 1. The user's requirement (the scenario that drives all of this)

A single Git repo can have **multiple wikis** that are separate identities:

- **Whole-repo wiki** — the entire repo.
- **Subfolder-scoped wiki** — only files under `<repo>/<subfolder>` (e.g.
  `fortincm`). A different subfolder = a different wiki.
- **Different branch** — a different wiki.

Concrete real case (FortiNAC): the repo already had a **`subfolder=fortincm`**
wiki on branch `Dev_ncm_8.0`. The user then wanted a **whole-repo** wiki of the
**same repo + same branch** that **excludes** `fortincm` (Subfolder blank +
`fortincm` in *Excluded directories*). Both wikis must coexist and stay
completely independent.

**Identity model.** The 5-part repo key is
`{type}__{owner}__{repo}__b-<hash>__{lang}` where `b-<hash>` = `scope_id(branch,
subfolder)` — it folds **both** branch and subfolder into one unreversible hash.
Whole-repo uses `branch_id(branch)` (subfolder `""`). **Invariant: whole-repo
(empty subfolder) must be byte-identical to the pre-subfolder-feature flow.**

**Design principle to preserve:** a subfolder is an **onboard-only identity
dimension**. The Subfolder field is EDITABLE on a fresh onboard, READ-ONLY at
regen (like Branch). Empty subfolder ⇒ **no `subfolder` key** reaches any
URL/request body.

---

## 2. The FE onboarding state machine — the parts that trip people up

Files: `src/app/[owner]/[repo]/page.tsx` (the repo page) + `GenerationModal.tsx`.

The flow is: home page → `?onboard=1` navigation → repo page opens the **Generate
Context modal** → user sets Branch / Subfolder / Token / filters → clicks
**Generate** → `confirmRefresh` → (maybe navigate) → `loadData` → `startBackendGeneration`
→ `POST /api/wiki/generate`.

Key state, and why each exists:

- **`branch` / `subfolder`** — derived from the **URL** query (`?branch=`,
  `?subfolder=`). This is the *committed* scope.
- **`branchOverride` / `subfolderOverride`** — the **live modal-editable** intent
  (`useState(branch)` / `useState(subfolder)`, resynced from the URL). The
  effective value everywhere is `(subfolderOverride ?? subfolder)`.
- **`pendingGenerateRef`** — set `true` by `confirmRefresh` right before it
  `router.push`es a new-scope URL, to signal "the user explicitly clicked
  Generate." The **post-navigation `loadData` consumes it** to start generation
  instead of re-opening the modal.
- **`loadedForScopeRef`** — the `(branch, subfolder)` scope the last `loadData`
  actually ran for. `null` until the first real `loadData` runs.
- **`scopeEpochRef`** — bumped on every scope change so in-flight async work
  (cache load, poll, guidance) drops stale results.
- **`effectRan` + `reloadNonce`** — the one-shot loader guard; the scope-reset
  effect flips `effectRan=false` and bumps `reloadNonce` to re-run `loadData`.

**The subtle part:** `loadData` is NOT keyed directly on `[branch, subfolder]`.
It re-runs via `reloadNonce`, which is bumped by the **scope-reset effect** (keyed
on `[branch, subfolder]`). And on a **fresh onboard the mount effect opens the
modal and returns WITHOUT running `loadData`** (branch isn't resolved yet), so
`loadedForScopeRef` stays `null`. Keep this whole chain in your head when you
change anything in this area.

---

## 3. Gotchas / bugs we fixed here — DO NOT regress these

### 3a. First Generate click silently no-op'd (fresh onboard + branch resolve)
On a fresh onboard, `loadedForScopeRef` is `null` (see above). Clicking Generate
makes `confirmRefresh` navigate (branch empty→resolved) + set
`pendingGenerateRef`. The scope-reset effect that fires on that branch change
**used to bail at `if (loadedForScopeRef === null) return`** → never bumped
`reloadNonce` → `loadData` never re-ran → the pending intent was dropped → **the
first click did nothing; the second click worked** (branch already set → no
navigation → direct POST). Fix: only bail when there's no pending generate:
`loadedForScopeRef === null && !pendingGenerateRef.current`. If you touch the
scope-reset guard, preserve this.

### 3b. Generate silently reopened the modal (empty / autofilled token)
`loadData` used to check `canAutoGenerate` (which requires a token for non-local
repos) **before** consuming `pendingGenerateRef`. A public repo (no token) or a
Chrome-autofilled-but-not-captured token → `canAutoGenerate` false → modal
silently reopened, no POST. Fix: **honor an explicit `pendingGenerateRef` click
BEFORE the token gate.** Explicit clicks are always honored; the backend decides
if a token is truly needed (public succeeds; private-without-token fails at clone
with a clear error, not a silent flash).

### 3c. Chrome autofill wiped the token (controlled input)
The token `<input>` was controlled (`value={accessToken}`). Chrome's password
manager **passively autofills** it without firing React's `onChange`, so state
stayed empty; then any re-render (e.g. editing Excluded dirs) reconciled the DOM
value back to `''` and **wiped the autofilled token** → POST went out tokenless.
Fix: the token input is **uncontrolled** (`defaultValue` + ref); the modal reads
the DOM value at submit, so a typed OR Chrome-autofilled token is captured. It
unmounts on close so each open starts empty (no stale prefill).

### 3d. Chrome autofilled a stale Subfolder value (browser-side)
Chrome's password manager can save `{username: <subfolder>, password: <token>}`
when you first onboard a subfolder wiki, then autofill the **Subfolder** field
with a stale value on the next onboard. This is **browser-side, not an app bug**
(the app keeps the field empty; verify in headless Playwright — no autofill there
→ field is empty). Mitigation: `autoComplete="off"` (+ `data-1p-ignore`,
`data-lpignore`) on the **Branch/Subfolder** identity inputs; the **Token** field
intentionally keeps autofill. If a user reports a prefilled Subfolder, first
confirm it's a real value vs the placeholder (`"e.g. fortincm — leave blank…"`).

### 3e. Scope disambiguation on the backend (subfolder vs whole-repo)
A whole-repo wiki and a subfolder wiki of the **same repo+branch** used to both
match `find_key_by_repo_branch(repo, branch)` → 409 ambiguous, breaking the
skill's keyless re-resolve and the conflict-report fallback. Fix: thread an
optional `subfolder` (`None`=any/legacy, `""`=whole-repo strict, `"x"`=that
subfolder) through `/api/wiki/lookup/resolve` and `POST /api/wiki/conflicts`,
and carry `PRELUDE_SUBFOLDER` in the skill's `config.env`/`sync.sh`. Conflict
*resolution* (`conflict_reconcile._wiki_context`) is fail-closed per-scope — a
subfolder conflict edits only its own wiki, never the whole-repo twin.

### 3f. STALE_UPDATE "instantly complete" is often CORRECT for scoped wikis
A subfolder wiki's stale-update pulls the whole clone but diffs **scope-relative**
(`changed_files_since(scope_root, --relative)`). If the new commits only touched
files **outside** the subfolder, the scoped diff is empty → nothing to
regenerate → it completes fast AND advances the baseline. That is intended, not a
bug. Confirm with `git rev-parse <old>:<subfolder>` vs `<new>:<subfolder>` — if
the subtree object hashes match, the subfolder is genuinely unchanged.

---

## 4. How to test the onboarding flow (this is the only reliable way)

- **Headless Playwright against the running dev server (`:3000`)** driving the
  real home→modal→Generate flow, intercepting `POST /api/wiki/generate` with
  `page.route(...)` to capture the request body **without** creating real jobs.
  Assert the **first** click POSTs (`postCount === 1`) and the body's
  `branch`/`subfolder`/`token` are correct. Scripts must live **inside the repo**
  (ESM resolves `@playwright/test` from the importing file's dir).
- **Chrome autofill cannot be reproduced in headless Playwright** (no saved
  passwords). To reason about autofill, simulate it by setting the input's DOM
  value + dispatching an `input` event, and remember real Chrome behavior differs.
  For a genuine autofill repro you need a real Chrome (the browser extension).
- Seed an "existing wiki" for a scope with `wiki_storage.ensure_storage_dir` +
  `save_manifest` + writing the page file at `_resolve_multi_page_path(sd, pid)`
  (NOT `save_page` — it sanitizes `__repo__x` to `repo__x.md`; multi-module pages
  live at `pages/<stem>.md`) + `update_generation_yaml_safe` with `init.subfolder`.
- Clean leftover wikis between tests (`rm -rf ~/.prelude/wikicache/<key>*`) — a
  stale wiki makes `loadData` load it instead of onboarding, masking the bug.
- Deployment is validated through **Docker + Jenkins** (`prelude-deploy`), not
  local dev — see `CLAUDE.local.md`. A `docker build` from a **clean git clone**
  catches checkout-only bugs local dev hides.

---

## 5. Mental model to keep

- Source code is ground truth; the wiki is a pure function of (source, guidance).
- Whole-repo (empty subfolder) must stay byte-identical to pre-feature.
- An explicit user "Generate" click must NEVER be silently dropped — if it can't
  proceed, surface a clear error; never flash-and-do-nothing.
- When something "onboarding-ish" misbehaves, first ask: is `loadData` running
  for the right scope? Is `pendingGenerateRef` being consumed? Is it Chrome
  autofill (browser) vs app state? Reproduce in headless before theorizing.
