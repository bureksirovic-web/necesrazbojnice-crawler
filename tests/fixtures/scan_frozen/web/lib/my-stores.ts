// Device store preferences (hr#1413, A1-STORES#1) — client-side state
// persisted in localStorage. Imported ONLY by client components. No server
// usage (localStorage).
//
// Two keys, versioned:
//   * "cjena.my-stores.v1" — per-store preferences: {[storeId]: 'star'|'hidden'}
//   * "cjena.scope.v1"     — the active scope: 'mine'|'nearby'|'town'|'croatia'
//
// Patterns mirror lib/basket.ts: isBrowser guards, a cached referentially
// stable snapshot for useSyncExternalStore, a custom change event plus real
// cross-tab "storage" events, try/catch on EVERY storage access (private-mode
// / quota-full writes keep the in-memory state — #325 behavior). Following
// the #1153 lesson from lib/watch.ts, the snapshot is VERIFIED against
// localStorage on every read (raw-string comparison) so a missed storage
// event can never serve stale state; referential stability is kept (the same
// reference is returned until the raw storage string diverges).
//
// Malformed JSON never throws: a broken prefs value reads as {} and a broken
// scope value reads as null (getScope), per the ticket's tolerance rule.

/** Per-store preference value: starred ("mine" scope) or hidden. */
export type StorePref = "star" | "hidden";

/** The full per-store preference map. Missing entries = no preference. */
export type StorePrefs = Record<string, StorePref>;

/** Search scope values (epic #1372 scope chips). */
export type Scope = "mine" | "nearby" | "town" | "croatia";

const PREFS_KEY = "cjena.my-stores.v1";
const SCOPE_KEY = "cjena.scope.v1";
export const MY_STORES_EVENT = "cjena-my-stores-changed";

const SCOPES: readonly Scope[] = ["mine", "nearby", "town", "croatia"];

function isBrowser(): boolean {
  if (typeof window === "undefined") return false;
  try {
    // In restricted browser contexts (sandboxed iframe / blocked third-party
    // cookies) merely ACCESSING the localStorage global can throw
    // SecurityError — guard the access itself, not just the method calls
    // (Luna review, PR #1598 round 6). Unavailable storage is treated as
    // non-persistent: every function falls back to in-memory state.
    return typeof localStorage !== "undefined" && localStorage !== null;
  } catch {
    return false;
  }
}

/** The scope values this module accepts (exported for consumers/UI wiring). */
export const ALL_SCOPES: readonly Scope[] = SCOPES;

function isStorePref(value: unknown): value is StorePref {
  return value === "star" || value === "hidden";
}

function isScope(value: unknown): value is Scope {
  return typeof value === "string" && (SCOPES as readonly string[]).includes(value);
}

/**
 * Parse the prefs raw string. Malformed JSON, wrong shape, or non-conforming
 * values are tolerated: the result is only the valid entries ({} when
 * nothing is valid). Never throws.
 */
function parsePrefs(raw: string | null): StorePrefs {
  if (!raw) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {};
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return {};
  }
  // Build the result with a NULL PROTOTYPE (Luna review, PR #1598 round 9,
  // finding 1): a parsed store ID such as "__proto__" must become a real
  // own entry, not hit Object.prototype's __proto__ setter (which would
  // silently drop the entry or mutate the prototype).
  const out = Object.create(null) as StorePrefs;
  for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
    if (isStorePref(v)) out[k] = v;
  }
  return out;
}

// Snapshot state. `cacheRaw` mirrors the raw storage string the cache was
// last VERIFIED against (#1153 self-healing read): if storage diverges
// without an event, the next read re-parses and returns a FRESH reference.
// On a failed write cacheRaw keeps its PREVIOUS value (watch.ts pattern), so
// the next read sees no divergence and keeps serving the in-memory state.
// `cacheNewerThanStorage` (Luna review, PR #1598 round 3, finding 1) tracks
// separately whether the cache is NEWER than storage: true after a FAILED
// write or when persistence is UNAVAILABLE (round 9, finding 2) — the
// in-memory state did not persist. After a SUCCESSFUL
// write an observed empty/missing store is authoritative — a later external
// clear must drop the stale cache, not keep it.
let cache: StorePrefs | null = null;
let cacheRaw: string | null = null;
let cacheNewerThanStorage = false;

// ONE stable empty snapshot for the server / empty cache (Luna review, PR
// #1598 round 10, finding 1): useSyncExternalStore needs a referentially
// stable snapshot, so returning a fresh {} per call would loop React.
const EMPTY_PREFS = Object.create(null) as StorePrefs;

/**
 * Snapshot for useSyncExternalStore: referentially identical BETWEEN changes
 * (same object until storage diverges), so React never loops on it. Every
 * mutation stores a NEW object, so a change always produces a FRESH reference.
 */
export function getStorePrefs(): StorePrefs {
  // Server / no storage: ONE stable empty snapshot, never a fresh {} per
  // call (Luna review, PR #1598 round 10, finding 1).
  if (!isBrowser()) return cache ?? EMPTY_PREFS;
  let raw: string | null;
  try {
    raw = localStorage.getItem(PREFS_KEY);
  } catch {
    // Storage access itself threw (private mode): keep whatever the cache
    // holds; never throw at the UI boundary. The cache stays in-memory only;
    // cacheNewerThanStorage is untouched — we cannot verify anything.
    if (cache === null) cache = EMPTY_PREFS;
    return cache;
  }
  if (cache !== null && raw === cacheRaw) return cache;
  // Storage readable but EMPTY while we hold in-memory state: keep the cache
  // ONLY when it is newer than storage — i.e. the latest write FAILED to
  // persist (#325), so the in-memory state is the only copy. After a
  // SUCCESSFUL write the observed empty store is authoritative: a later
  // external clear must drop the stale cache instead (Luna review, PR #1598
  // round 3, finding 1). An external clear in another tab arrives as a
  // storage event, which drops the cache regardless.
  if (raw === null && cache !== null && cacheNewerThanStorage) {
    cacheRaw = null;
    return cache;
  }
  cache = parsePrefs(raw);
  cacheRaw = raw;
  // Re-synced from storage: the cache now equals storage, so it is no longer
  // "newer" — a later empty read must not keep it.
  cacheNewerThanStorage = false;
  return cache;
}

/** Current scope, or null when unset / malformed / non-browser. */
export function getScope(): Scope | null {
  if (!isBrowser()) return scopeCache;
  let raw: string | null;
  try {
    raw = localStorage.getItem(SCOPE_KEY);
  } catch {
    // Storage access threw (private mode / restricted context): the in-memory
    // mirror is all we have (Luna review, PR #1598 round 7).
    return scopeCache;
  }
  // Reconcile against storage on EVERY read (Luna review, PR #1598 round 7):
  // when the latest write FAILED and storage has not diverged from the raw
  // value this mirror was last verified against, the mirror is newer than
  // storage — keep it (round-2 #325 behavior). Any divergence means storage
  // changed without an event we saw, so storage is authoritative.
  if (!scopeWriteOk && scopeCache !== null && raw === scopeRawVerified) {
    return scopeCache;
  }
  scopeRawVerified = raw;
  if (raw === null) {
    // Storage readable but EMPTY: the mirror is stale (key removed externally
    // without an event) or never set — reconcile to null and drop the mirror
    // so a later read failure cannot resurrect it (Luna review, PR #1598
    // round 3, finding 2).
    scopeCache = null;
    return null;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    // Readable but malformed: CLEAR the mirror so a later read failure cannot
    // resurrect the old scope (Luna review, PR #1598 finding 2).
    scopeCache = null;
    return null;
  }
  if (!isScope(parsed)) {
    // Readable but unrecognized: same rule — clear the mirror.
    scopeCache = null;
    return null;
  }
  // Valid stored scope: refresh the mirror so a later storage-read failure
  // falls back to the FRESHEST known value, not an older one (Luna review,
  // PR #1598 round 4).
  scopeCache = parsed;
  return parsed;
}

/**
 * Default scope for a prefs map: 'mine' when at least one store is starred,
 * else 'town' (ticket hr#1413 rule). Pure function — no storage access.
 */
export function defaultScope(prefs: StorePrefs): Scope {
  for (const value of Object.values(prefs)) {
    if (value === "star") return "mine";
  }
  return "town";
}

function emit() {
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
    window.dispatchEvent(new Event(MY_STORES_EVENT));
  }
  // Other tabs get a real "storage" event from the browser — no synthetic one.
}

/**
 * Set (or clear, with null) one store's preference. Persists to localStorage
 * and emits the change event. A failed write (private mode / quota) keeps the
 * in-memory state so this tab still works — basket.ts #325 pattern.
 */
export function setStorePref(storeId: string, pref: StorePref | null): void {
  if (!storeId) return;
  // Runtime callers may pass anything (Luna review, PR #1598 round 8):
  // reject invalid values BEFORE updating the cache or writing, so an
  // invalid pref is never persisted and never appears in the snapshot.
  // null remains the valid "clear" value.
  if (pref !== null && !isStorePref(pref)) return;
  // Build the updated map with a NULL PROTOTYPE (Luna review, PR #1598
  // round 10, finding 2): assigning a store ID such as "__proto__" through
  // a normal object hits Object.prototype's setter and silently drops the
  // entry (round 10 fixed the PARSE side; this is the WRITE side).
  const prefs = Object.create(null) as StorePrefs;
  for (const [k, v] of Object.entries(getStorePrefs())) prefs[k] = v;
  if (pref === null) {
    delete prefs[storeId];
  } else {
    prefs[storeId] = pref;
  }
  // Immutable update: a NEW object, so the snapshot reference changes.
  cache = prefs;
  const serialized = JSON.stringify(prefs);
  if (isBrowser()) {
    try {
      localStorage.setItem(PREFS_KEY, serialized);
      // Only mark the cache as storage-verified when the write SUCCEEDED
      // (watch.ts pattern): a failed write keeps cacheRaw's PREVIOUS value so
      // the next read serves the in-memory state instead of re-reading stale
      // storage over a write that never landed (#325). The cache is newer
      // than storage only while the latest write failed (Luna review, PR
      // #1598 round 3, finding 1).
      cacheRaw = serialized;
      cacheNewerThanStorage = false;
    } catch {
      // Private mode / quota-full: keep the in-memory cache so this tab still
      // works; it just will not persist and is now NEWER than storage. Same
      // pattern as lib/basket.ts (#325).
      cacheNewerThanStorage = true;
    }
  } else {
    // Persistence UNAVAILABLE (Luna review, PR #1598 round 9, finding 2):
    // the write could not even be attempted, so the in-memory state is the
    // only copy and is NEWER than storage — a later readable empty store
    // must not clobber it.
    cacheNewerThanStorage = true;
  }
  emit();
}

// Scope mirror for the failed-write case (and SSR): getScope prefers storage,
// falls back to this mirror only when storage cannot be read. `scopeWriteOk`
// tracks whether the LATEST setScope write succeeded: after a FAILED write
// the mirror is newer than storage, so getScope prefers it (Luna review,
// PR #1598 — same rule as the prefs snapshot's #325 handling).
// `scopeRawVerified` (Luna review, PR #1598 round 7) is the raw storage value
// the mirror was last VERIFIED against — the cacheRaw/watch.ts pattern: it is
// updated on a successful write and on every successful storage read, and
// UNCHANGED on a failed write. getScope reconciles against it: while storage
// matches the baseline the mirror is newer (keep it); once storage diverges
// (an external change whose storage event was missed) storage is
// authoritative. The mirror is returned when storage access throws.
let scopeCache: Scope | null = null;
let scopeWriteOk = true;
let scopeRawVerified: string | null = null;

/** Set the active scope. Persists and emits; failed writes keep memory state. */
export function setScope(scope: Scope): void {
  // Runtime callers may pass anything (Luna review, PR #1598 round 5): reject
  // invalid values BEFORE changing the cache or writing, so an invalid scope
  // is never persisted and getScope() can never return null for it.
  if (!isScope(scope)) return;
  scopeCache = scope;
  scopeWriteOk = true;
  if (isBrowser()) {
    try {
      const serialized = JSON.stringify(scope);
      localStorage.setItem(SCOPE_KEY, serialized);
      // The write landed: the mirror now equals storage, so re-baseline the
      // verification (watch.ts pattern).
      scopeRawVerified = serialized;
    } catch {
      // Private mode / quota-full: the mirror above keeps this tab working,
      // and it is now NEWER than storage. The verification baseline stays at
      // its PREVIOUS value (#325 / watch.ts pattern), so getScope can tell
      // "storage unchanged since this failed write" (keep the mirror) from
      // "storage diverged externally" (storage authoritative) — Luna review,
      // PR #1598 round 7. Same pattern as lib/basket.ts (#325).
      scopeWriteOk = false;
    }
  } else {
    // Persistence UNAVAILABLE (Luna review, PR #1598 round 11): the write
    // could not even be attempted, so the mirror is the only copy and is
    // NEWER than storage — a later readable empty store must not clear it
    // (the prefs-side round-10 fix, applied to scope). The verification
    // baseline stays at its PREVIOUS value, same as the failed-write case.
    scopeWriteOk = false;
  }
  emit();
}

// Cross-tab invalidation + subscription plumbing. Guard addEventListener
// itself (#1184): the server-graph tests stub a partial `window = {}`, which
// passes a bare `typeof window` check but crashes on the missing method. In a
// real browser both checks pass and the listener registers exactly as before.
if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  window.addEventListener("storage", (event) => {
    const key = (event as StorageEvent | undefined)?.key ?? null;
    // Scoped to OUR keys (#1153): an unrelated storage write must not churn
    // the snapshot (useSyncExternalStore stability). key === null means the
    // whole store was cleared — could be ours, so drop the cache too.
    if (key === null || key === PREFS_KEY || key === SCOPE_KEY) {
      cache = null;
      cacheRaw = null;
      // Another tab's write is a successful persist: storage is authoritative
      // again, so the newer-than-storage flags no longer apply.
      cacheNewerThanStorage = false;
      scopeCache = null;
      scopeWriteOk = true;
      scopeRawVerified = null;
    }
  });
}

/**
 * Subscribe to my-stores changes (custom event + cross-tab storage events for
 * our own keys). Returns the unsubscribe function. SSR-safe: no-op on the
 * server.
 */
export function subscribeMyStores(fn: () => void): () => void {
  if (!isBrowser() || typeof window.addEventListener !== "function") {
    return () => {};
  }
  const handler = () => fn();
  const storageHandler = (event: Event) => {
    const key = (event as StorageEvent | undefined)?.key ?? null;
    if (key === null || key === PREFS_KEY || key === SCOPE_KEY) handler();
  };
  window.addEventListener(MY_STORES_EVENT, handler);
  window.addEventListener("storage", storageHandler);
  return () => {
    window.removeEventListener(MY_STORES_EVENT, handler);
    window.removeEventListener("storage", storageHandler);
  };
}