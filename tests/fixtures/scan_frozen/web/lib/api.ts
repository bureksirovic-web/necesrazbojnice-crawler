// ═══════════════════════════════════════════════════════════════════════════
//  lib/api.ts — THE DATA BOUNDARY (jedini modul za preuzimanje podataka)
//
//  EVERY fetch the UI makes goes through this file. Components never call
//  fetch() against the price API directly. Signatures and return types are
//  the contract.
//
//  CURRENT MODE: LIVE — the real v2 API (fork/service/routers/v2.py) against
//  live read-only cjena. Every response shape was verified field-by-field
//  against the running API on 2026-12-06 (see web-wire-report.md).
//
//  The fixture dataset (lib/fixtures.ts) is retained ONLY as a loud
//  degradation path: whenever a function serves fixture data, THAT response
//  carries mockMode:true and the UI says so (FreshnessBar banner on every
//  page + inline notices in kosarica / PriceChart). Never silently fake.
//
//  #314 (S1, FE3): mockMode is PER-RESPONSE, never shared module state.
//  Every function below reports on its OWN response whether THIS call served
//  fixtures; the old module-global `fallbackActive` Set is gone. A page's
//  DEMO PODACI indicator reflects only that page's fetch outcomes: a failing
//  fetch on user A can never show DEMO PODACI to user B on a healthy page,
//  and a stale flag can never stick across users/sessions. (The old global
//  set raced — FreshnessBar could snapshot it before a failing fetch
//  registered, hiding synthetic prices — and stayed poisoned for every other
//  user after a single failure.)
//
//  #284: fixtures are a DEV/TEST-ONLY degradation path (fixturesAllowed()).
//  A production build never serves them — an API failure there shows the
//  honest outage state instead of invented prices under real chain names.
//
//  Error classification:
//    ApiUnavailable — network error, timeout, 5xx, exhausted 429 retries
//                     → fixture fallback, LOUD (response mockMode:true).
//    ApiNotFound    — 400/404/422: the API answered; its answer is "nothing
//                     here" → honest empty shape, NO fixtures.
//    Prerender rejection (#256) — io()/fetch() reject with "During
//                     prerendering, … rejects when the prerender is complete"
//                     while Next prerenders. NOT a data failure: rethrown so
//                     the render defers to request time; NEVER flags the
//                     response mockMode (that false positive showed the DEMO
//                     PODACI banner on every page while the API was healthy).
//
//  Auth posture (#67, register-path contract frozen 2026-12-06): client-side
//  fetches attach `Authorization: Bearer <cjena_api_key>` from localStorage
//  when present; server-side fetches are key-less (every wired endpoint is
//  public). The key is never sent as a query param. No credential ever lives
//  in this file — the DB DSN is server-side, injected at runtime only.
//
//  The static town registry (lib/towns.ts + /api/towns route) is NOT part of
//  the price API and stays as-is — towns come from data/towns.csv.
// ═══════════════════════════════════════════════════════════════════════════

import {
  CHAINS,
  DEMO_TOWN_SLUGS,
  HISTORY_DATES,
  HISTORY_DAYS,
  PRODUCTS,
  STALE_DAYS,
  chainLastDate,
  chainLastIndex,
  chainSeries,
  isStale,
  isoDate,
  noonMs,
  parseIsoNoon,
  productByEan,
  storeCarries,
  storeFactor,
  storesInTown,
} from "./fixtures";
// Aliased: `cache` below is this module's TTL Map (see "short-TTL caches").
import { cache as reactCache } from "react";
import { io } from "next/cache";
import { ssrClientProof } from "#ssr-client-proof";
import { v2Url } from "./api-url";
import { isIsoCalendarDate } from "./price-provenance";
import { fold, matchScore, withinOneEdit } from "./diacritics";
import { searchPackEvidence } from "./product-groups";
import {
  expandQuerySynonyms,
  explicitMultipackFanOutQuery,
  isConfidentSearchMatch,
  textMatchesExplicitMultipack,
} from "./search-relevance";
import { dryPaperRollCount, parseRetailerQuantity } from "./one-result-mapper";
import type {
  BasketCell,
  BasketPrices,
  BasketStoreRow,
  Chain,
  ChainFreshness,
  ChainTownPrices,
  CanonicalPackRecord,
  CheapestOffer,
  DatasetFreshness,
  HistoryRange,
  HistorySeries,
  PriceHistory,
  Product,
  ProductDetail,
  ProductInfo,
  RadiusCoverage,
  RegisterResult,
  SearchHit,
  Store,
  TownInfo,
  TwoStorePlan,
  TwoStorePlanCoverage,
  TwoStorePlanSplitLine,
  TwoStorePlanStore,
  UnitCode,
} from "./types";

// ── live API plumbing ────────────────────────────────────────────────────────

/**
 * #1340: blanket fallback deadline for endpoints OUTSIDE the measured ladder.
 * The basket family (and the same-origin proxy's basket paths) use the
 * per-endpoint deadlines in BASKET_DEADLINE_MS below instead of this value.
 */
const FETCH_TIMEOUT_MS = 8_000;
// #1351 (RC5-T3): freshness is a page decoration — while /v2/freshness/ is
// down, every document render used to wait the full 8 s FETCH_TIMEOUT_MS
// (home p50 9.6 s, measured). The freshness fetch is bounded at 1.5 s and
// its honest empty shape is negatively cached for 60 s: at most ONE 1.5 s
// wait per minute; a later success replaces the stored shape.
const FRESHNESS_TIMEOUT_MS = 1_500;
const FRESHNESS_NEGATIVE_TTL_MS = 60_000;
// #324: 429 retry policy. INTERACTIVE (default) is what every user-facing
// page render uses: a page load must not stall for minutes behind
// rate-limit backoff — the old cap (2 retries × up to 15 s sleep, on top
// of 8 s fetch timeouts) allowed ~54 s per call, and chained calls
// (category.ts chains 4) exceeded 3 min. Interactive now: 1 retry, sleep
// capped at 3 s → worst case ~19 s per call (8 s timeout + 3 s sleep +
// 8 s timeout); a still-429 response throws ApiUnavailable and the loud
// fixture fallback takes over immediately. BATCH keeps the old generous
// cap — it serves the listProducts() full-catalog walk, where waiting out
// the rate limit is worth more than latency. (#603 made the sitemap static
// so robots/sitemap walks no longer trigger it; the walk itself is the
// pinned listProducts() contract — evidence/townpicker-324/api-429-324.)
const INTERACTIVE_MAX_429_RETRIES = 1;
const INTERACTIVE_MAX_429_SLEEP_MS = 3_000;
const BATCH_MAX_429_RETRIES = 2;
const BATCH_MAX_429_SLEEP_MS = 15_000;

// #1135: bounded IN-REQUEST retry for TRANSIENT upstream failures, extending
// the #979 opt-in policy pattern to the SEARCH endpoints and to network-level
// failures. Family trial S10-A (2026-12-10, issue #1135): one brief upstream
// hiccup (network timeout / 5xx) while a Zagreb replacement query ("mlijeko" →
// "kruh") was submitted rendered the hard "Veza s API-jem cijena nije
// dostupna." banner with zero bread results; an isolated replay ~13 min later
// returned 100 priced results for the SAME query. fetchV2 tolerated exactly
// one kind of hiccup on the search path (429 with Retry-After) and threw
// ApiUnavailable on the FIRST network error, timeout or 5xx — so a single
// transient failure became a user-visible "results unavailable" page with no
// recovery. The search policy below retries each class ONCE with a short
// backoff; a sustained outage still throws (the page keeps its honest banner +
// retry link, #947), and failures are never cached — the next call retries
// live (#921 self-healing). Endpoints that do not pass this policy keep the
// single-attempt behavior (same philosophy as #979: no latency added
// elsewhere).

/** Per-call override of the 429 retry policy (fetchV2/postV2). */
interface RetryPolicy {
  max429Retries: number;
  max429SleepMs: number;
  /**
   * #979: bounded retries on TRANSIENT gateway failures (502/503/504) before
   * the honest error is thrown. Absent/0 = no 5xx retry (the pre-#979
   * behavior: every endpoint except the basket comparison stays
   * single-attempt, so no latency is added elsewhere).
   */
  transient5xxRetries?: number;
  /**
   * #979: backoff schedule (ms) applied before each transient-5xx retry,
   * indexed by retry number. A missing index falls back to 1 s.
   */
  transient5xxBackoffMs?: readonly number[];
  /**
   * #1135: bounded retries on network-level transient failures (fetch
   * timeout, connection error — attempt() wraps those as ApiUnavailable)
   * before the honest error is thrown. Absent/0 = no network retry (the
   * pre-#1135 behavior: only the search endpoints opt in, so no latency is
   * added elsewhere). Mirrors transient5xxRetries: a hiccup on either class
   * must not become a user-visible outage page.
   */
  transientNetworkRetries?: number;
  /**
   * #1135: backoff schedule (ms) applied before each transient-network
   * retry, indexed by retry number. A missing index falls back to 500 ms.
   * #1340: the deadline-timeout retry below shares this schedule.
   */
  transientNetworkBackoffMs?: readonly number[];
  /**
   * #1340 (RC4-T1): bounded retries for DEADLINE TIMEOUTS specifically
   * (attempt aborted by the per-endpoint ladder, abortCause "timeout").
   * Separate from transientNetworkRetries (#1135, connection-level errors):
   * a refused connection is an instant, definitive reject — the basket
   * family keeps main's single-attempt behavior for those, and only the
   * measured deadline path retries (the fake-timer render tests pin that).
   */
  timeoutRetries?: number;
  /**
   * #1340 (RC4-T1): per-attempt deadline in ms, from the RC4-T0 measurement
   * (hr#1338 comment 7599878374) — never below the measured p99 of successful
   * responses. Undefined → the historical blanket FETCH_TIMEOUT_MS.
   */
  attemptDeadlineMs?: number;
  /**
   * #1340 (RC4-T1): overall budget in ms covering ALL attempts plus backoffs
   * of one logical call. A retry that would start after the budget elapsed is
   * not started; an attempt is capped at the remaining budget. Undefined →
   * unbounded (the per-attempt deadline alone bounds a single attempt).
   */
  totalBudgetMs?: number;
}

/**
 * #1340 (RC4-T1): WHY an attempt was aborted. Only "timeout" counts as a
 * failure (Astra amendment): a superseded/user abort is a cancellation — it
 * is rethrown as-is, never wrapped into ApiUnavailable and never retried.
 * "superseded" is reserved for a caller-driven replacement of an in-flight
 * attempt; with no caller-supplied signal yet, every external abort (e.g. a
 * component unmount) classifies as "user".
 */
export type AbortCause = "timeout" | "superseded" | "user";

const INTERACTIVE_429: RetryPolicy = {
  max429Retries: INTERACTIVE_MAX_429_RETRIES,
  max429SleepMs: INTERACTIVE_MAX_429_SLEEP_MS,
};
const BATCH_429: RetryPolicy = {
  max429Retries: BATCH_MAX_429_RETRIES,
  max429SleepMs: BATCH_MAX_429_SLEEP_MS,
};
/**
 * #1340 (RC4-T1): the ONE documented deadline ladder for the basket family,
 * derived from the RC4-T0 measurement (hr#1338 comment 7599878374) — every
 * per-attempt deadline is >= the measured p99 of successful responses, and
 * the conflicting blanket promises (8 s client / 13 s plan / 15 s lines) are
 * replaced by this single table (Astra amendment):
 *
 *   endpoint            measured p99   attempt deadline
 *   /v2/basket/         0.239 s       3 s
 *   /v2/basket/plan/    0.108 s       6 s   (optimizer: worst attempt)
 *   /v2/basket-lines/   0.193 s       3 s
 *   overall family budget: 15 s  (T0 arithmetic "6 + 1 + 6 + 2 = 15 s
 *   ceiling": worst attempt 6 s + 1 s backoff + 6 s retry + 2 s tail;
 *   per-endpoint worst totals: basket 3+1+3 = 7 s, plan 6+1+6 = 13 s)
 *
 * Retry shape: ONE retry per failure class on top of the interactive 429
 * policy — 5xx with a 1 s backoff; deadline-timeout and connection retries
 * share the transientNetworkBackoffMs schedule ([500], the #1230/#1231 lane
 * schedule). The server boundary is statement_timeout 2000 ms
 * per statement, so an attempt that has not answered within its deadline is
 * past the server's own bound — retrying is honest, waiting longer is not.
 * Scope note: the ONE retry covers deadline timeouts (timeoutRetries), 5xx
 * and 429. Connection-level failures (refused/reset — instant, definitive
 * rejects) keep main's single-attempt behavior for this family; the
 * #1135-style connection retry is a separate lane (#1289).
 * Supersedes the #979 shape (2 retries, 1 s then 2 s, ≈21 s worst case).
 *
 * #1230/#1231 (S2, lane #1289 — the "separate lane" the scope note above
 * reserves): the basket endpoints ALSO opt in to the #1135
 * transient-CONNECTION retry (transientNetworkRetries: 1, 500 ms backoff —
 * the schedule the #1230/#1231 tests pin), one retry on the connection
 * class on top of the ladder's deadline/5xx/429 retries. Root cause of both
 * issues: the browser-side abort raced the proxy's own timeout across the
 * basket endpoints; when the browser-side abort fired first, attempt()
 * wrapped it as ApiUnavailable(status 0) — a class this policy previously
 * did not retry — so ONE transient abort became the hard "Izračun košarice
 * trenutačno nije dostupan" outage (#1230) / "Usporedba je potrajala
 * predugo." (#1231) even though an isolated replay of the SAME input
 * returned 200. (The 8 s blanket timing quoted in the original #1230/#1231
 * analysis is superseded by the ladder above; the retry opt-in is what
 * this lane keeps.) Only on a genuine failure — a healthy API never enters
 * this path, and the honest per-line / total-outage behavior for sustained
 * failures is unchanged.
 */
export const BASKET_POLICY: RetryPolicy = {
  ...INTERACTIVE_429,
  attemptDeadlineMs: 3_000,
  totalBudgetMs: 15_000,
  timeoutRetries: 1,
  // #1230/#1231 (lane #1289): the connection-class retry main's scope note
  // reserves for this lane — ONE retry, 500 ms backoff (the schedule the
  // #1230/#1231 tests pin; also the deadline-retry backoff above).
  transientNetworkRetries: 1,
  transientNetworkBackoffMs: [500],
  transient5xxRetries: 1,
  transient5xxBackoffMs: [1_000],
};

/**
 * #1340 (RC4-T1): POST /basket/plan/ is the optimizer endpoint — the slowest
 * tail in the family (multiple statements under statement_timeout), so its
 * attempt deadline is the family worst case, 6 s (measured p99 0.108 s; the
 * deadline is a ceiling for the tail, not a prediction).
 */
const BASKET_PLAN_POLICY: RetryPolicy = {
  ...BASKET_POLICY,
  attemptDeadlineMs: 6_000,
};
// #1340 S3 fix: exported so the pin test can assert the plan policy agrees
// with BASKET_DEADLINE_MS["basket/plan"] — client and proxy can never drift.
export { BASKET_PLAN_POLICY };

/**
 * #1340 (RC4-T1): the same ladder, keyed the way the same-origin proxy
 * (app/api/v2/[...path]/route.ts) spells its validated relPath. Imported by
 * the proxy so client and proxy can NEVER drift into conflicting deadlines —
 * one table, two consumers. Keys carry no trailing slash (validatePath
 * output). Paths outside the table keep the proxy's historical 8 s.
 */
export const BASKET_DEADLINE_MS: Readonly<Record<string, number>> = {
  basket: 3_000, // GET  /v2/basket/       (p99 0.239 s)
  "basket/plan": 6_000, // POST /v2/basket/plan/  (p99 0.108 s, optimizer tail)
  "basket-lines": 3_000, // POST /v2/basket-lines/ (p99 0.193 s)
};
/**
 * #1135: the search endpoints (GET /v2/search/, town-scoped and the explicit
 * national retry) opt in to bounded transient retries on BOTH failure classes:
 * network-level hiccups (timeout / connection error) and transient gateway
 * failures (502/503/504), one retry each with a 500 ms backoff. Family trial
 * S10-A (issue #1135): a single brief upstream hiccup during a Zagreb
 * replacement search rendered the hard outage banner with zero results; an
 * isolated replay ~13 min later returned 100 priced results for the SAME
 * query. Worst-case added latency: 1 retry × (8 s timeout + 500 ms) ≈ 8.5 s
 * per class, and only on a genuine failure — a healthy API never enters this
 * path. Endpoints that do not pass this policy keep the single-attempt
 * behavior (same philosophy as #979).
 */
const SEARCH_TRANSIENT: RetryPolicy = {
  ...INTERACTIVE_429,
  transientNetworkRetries: 1,
  transientNetworkBackoffMs: [500],
  transient5xxRetries: 1,
  transient5xxBackoffMs: [500],
};

// #1251: the watch inbox is a client-side product-detail caller. A brief
// gateway/network failure used to collapse its valid current town offer into
// the generic outage row, while a direct product-page retry showed the offer.
// One bounded retry gives the refresh the same transient tolerance as search;
// a sustained failure still returns the existing honest outage state.
const PRODUCT_DETAIL_TRANSIENT: RetryPolicy = {
  ...INTERACTIVE_429,
  transientNetworkRetries: 1,
  transientNetworkBackoffMs: [500],
  transient5xxRetries: 1,
  transient5xxBackoffMs: [500],
};

/** Statuses treated as transient gateway failures for #979 retries. */
const TRANSIENT_5XX_STATUSES: readonly number[] = [502, 503, 504];

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** Network failure, timeout, 5xx, or exhausted 429s → serve fixtures, LOUD.
 *  #1340: when the failure came from an aborted attempt, `abortCause` records
 *  WHY (only "timeout" is a failure the retry ladder acts on). */
export class ApiUnavailable extends ApiError {
  constructor(
    status: number,
    message: string,
    public readonly abortCause?: AbortCause,
  ) {
    super(status, message);
    this.name = "ApiUnavailable";
  }
}

/** 400/404/422 — the API answered "nothing here" → honest empty, no fixtures. */
export class ApiNotFound extends ApiError {}

/**
 * #1341 (RC4-T2a): the call was CANCELLED by an external AbortSignal (a
 * caller-driven replacement of the in-flight attempt, or an unmount) — NOT
 * an outage and NOT a timeout. Callers treat it as "skip the state update":
 * no fixture fallback, no outage copy, no retry (the #1365 classifyAbortCause
 * semantics: only "timeout" is a failure the retry ladder acts on).
 * `abortCause` follows the AbortCause vocabulary above; a caller-supplied
 * signal cancels as "superseded" — the caller replaced the attempt.
 */
export class ApiCancelled extends ApiError {
  constructor(
    public readonly abortCause: Extract<AbortCause, "superseded" | "user">,
    message = "The request was cancelled.",
  ) {
    super(0, message);
    this.name = "ApiCancelled";
  }
}

/**
 * #1340 (RC4-T1): classify an aborted attempt. REAL abort exceptions are
 * DOMExceptions: our deadline abort raises "TimeoutError"; an external
 * AbortController (e.g. a component unmount — "superseded"/"user") raises
 * "AbortError". Only a genuine DOMException classifies — test seams that
 * reject with a plain Error carrying name "AbortError" (the #1135/#1214
 * convention for a simulated dead connection) stay on the legacy
 * wrap-and-retry path. Non-abort errors return null.
 */
function classifyAbortCause(e: unknown): AbortCause | null {
  if (!(e instanceof DOMException)) return null;
  if (e.name === "TimeoutError") return "timeout";
  if (e.name === "AbortError") return "user";
  return null;
}

function describeError(e: unknown): string {
  if (e instanceof DOMException && e.name === "TimeoutError") return "isteklo vrijeme";
  if (e instanceof Error) return e.message;
  return String(e);
}

/**
 * #256: Next.js 16 Cache Components hands out "hanging" promises for io() and
 * for fetch() during prerender; they REJECT when the prerender completes with
 * a HangingPromiseRejectionError (digest "HANGING_PROMISE_REJECTION",
 * next/dist/server/dynamic-rendering-utils.js): "During prerendering, io()/
 * fetch() rejects when the prerender is complete…". That rejection is NOT a
 * data failure — it is the framework's signal that the render must be deferred
 * to request time, and React/Next handle it when it propagates uncaught (the
 * bare `await io()` in getProductDetail/getPriceHistory/getBasketPrices rely
 * on exactly this; the prod build prerenders fine with it).
 *
 * Before this detector existed, getFreshness' catch treated the rejection as a
 * data failure: fallbackActive.add("getFreshness") ran during prerender, and
 * because fallbackActive is module-global, getFreshness.mockMode stayed true
 * and FreshnessBar rendered the "DEMO PODACI" banner on EVERY page even while
 * the API was healthy and serving live data (issue #256; runtime evidence in
 * evidence/demo-prod-build-c/prod-diag.log). fetchV2 also WRAPPED such
 * rejections into ApiUnavailable ("API nedostupna: … rejects when the
 * prerender is complete" — same log), so both channels are covered: the
 * detector unwraps at the fetch boundary AND guards every fixture fallback.
 */
const PRERENDER_REJECTION_MARKER = "rejects when the prerender is complete";
export function isPrerenderRejection(e: unknown): boolean {
  if (typeof e !== "object" || e === null) return false;
  if ((e as { digest?: unknown }).digest === "HANGING_PROMISE_REJECTION") return true;
  const message = (e as { message?: unknown }).message;
  return typeof message === "string" && message.includes(PRERENDER_REJECTION_MARKER);
}

function authHeaders(): Record<string, string> {
  const headers: Record<string, string> = { accept: "application/json" };
  // #67 header-only posture: Bearer key from localStorage, client-side only.
  if (typeof localStorage !== "undefined") {
    const key = localStorage.getItem("cjena_api_key");
    if (key) headers.authorization = `Bearer ${key}`;
  }
  return headers;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/**
 * #1341 (RC4-T2a): sleep that an EXTERNAL AbortSignal can cancel. When the
 * signal aborts during the wait, the sleep rejects with ApiCancelled and the
 * retry ladder skips its next attempt — a cancellation is never retried.
 * Without a signal this is the plain `sleep` (unchanged behavior for every
 * existing caller).
 */
function sleepCancelable(ms: number, external?: AbortSignal): Promise<void> {
  if (!external) return sleep(ms) as Promise<void>;
  if (external.aborted) return Promise.reject(new ApiCancelled("superseded"));
  return new Promise<void>((resolve, reject) => {
    // Object holder: the abort listener must clear the pending timer; a bare
    // `let` captured across the closure boundary trips prefer-const (and the
    // TS narrowing guard documented in fetchV2).
    const holder: { timer: ReturnType<typeof setTimeout> | null } = { timer: null };
    const onAbort = () => {
      if (holder.timer !== null) clearTimeout(holder.timer);
      reject(new ApiCancelled("superseded"));
    };
    holder.timer = setTimeout(() => {
      external.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    external.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * #1340 (RC4-T1): one attempt's deadline signal, driven by a plain
 * setTimeout so vitest fake timers control it (AbortSignal.timeout is a
 * native timer that fake timers do NOT advance — verified on this suite).
 * The abort REASON is a TimeoutError DOMException, which describeError maps
 * to the existing "isteklo vrijeme" outage wording and classifyAbortCause
 * reads back as cause "timeout".
 *
 * Coverage note: the deadline bounds the request until response headers;
 * the JSON body of a loopback v2 response follows headers immediately and
 * is consumed right after (res.json() below). The proxy route keeps
 * AbortSignal.timeout because it streams the body through.
 */
function attemptDeadline(ms: number): { signal: AbortSignal; dispose: () => void } {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort(new DOMException("The operation timed out.", "TimeoutError"));
  }, ms);
  return { signal: controller.signal, dispose: () => clearTimeout(timer) };
}

async function fetchV2(
  path: string,
  params?: Record<string, string | number>,
  policy: RetryPolicy = INTERACTIVE_429,
  // #1351: OPTIONAL per-call fetch timeout. The default keeps every existing
  // caller identical (8 s); only the freshness call passes the tighter bound.
  timeoutMs: number = FETCH_TIMEOUT_MS,
  /**
   * #1341 (RC4-T2a): OPTIONAL external cancellation signal. When it aborts,
   * the abort cancels (a) the in-flight fetch, (b) the response-body read and
   * (c) any retry backoff sleep — and the rejection is an ApiCancelled
   * (cause "superseded"), never a wrapped timeout and never retried. Omitted
   * → the pre-#1341 behavior, unchanged for every existing caller.
   */
  signal?: AbortSignal,
): Promise<unknown> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    query.set(key, String(value));
  }
  const url = v2Url(query.size ? `${path}?${query}` : path);
  const proof = await ssrClientProof();
  // #1340: overall budget bookkeeping (policy.totalBudgetMs; unbounded when
  // unset). Every retry gate below also checks the remaining budget, and an
  // attempt is capped at whatever budget is left — a logical call can never
  // outlive its documented total (15 s family ceiling for the basket ladder).
  const startedAt = Date.now();
  const totalBudgetMs = policy.totalBudgetMs ?? Number.POSITIVE_INFINITY;
  const budgetLeftMs = (): number => totalBudgetMs - (Date.now() - startedAt);
  // Fresh RequestInit per attempt: the deadline signal must not be reused
  // across retries (an already-aborted signal would kill the retry instantly).
  // Luna verdict (PR #1365, head c6b61bbc): the attempt deadline must stay
  // alive through BODY consumption — fetch() resolves at response headers,
  // and a stalled body would otherwise hang past the attempt and overall
  // budgets. The last successful attempt's deadline is kept (not disposed)
  // until the caller's res.json() settles; a stall then aborts with the
  // timeout cause and is wrapped as the honest outage error.
  // object holder: TS control-flow narrowing treats a captured `let` as
  // never-reassigned across the closure boundary (TS2349); a property read
  // resets the narrowing.
  const deadlineHolder: { dispose: (() => void) | null } = { dispose: null };
  const attempt = async (): Promise<Response> => {
    // #1341: an already-aborted external signal cancels BEFORE any attempt —
    // no fetch, no deadline timer, no retry.
    if (signal?.aborted) throw new ApiCancelled("superseded");
    deadlineHolder.dispose?.();
    deadlineHolder.dispose = null;
    const deadline = attemptDeadline(
      // #1340 ladder deadline AND #1351 per-call timeoutMs: the tighter bound
      // wins. Basket calls leave timeoutMs at the 8 s default, so their
      // attemptDeadlineMs (3/6/3 s) governs; the freshness call passes 1.5 s,
      // which governs there. budgetLeft caps both.
      Math.min(
        timeoutMs,
        policy.attemptDeadlineMs ?? FETCH_TIMEOUT_MS,
        Math.max(budgetLeftMs(), 0),
      ),
    );
    let headersReceived = false;
    try {
      const headers = authHeaders();
      if (proof) headers["x-cjena-ssr-client"] = proof;
      const res = await fetch(url, {
        cache: "no-store",
        // #1340: the ladder deadline signal (which now also honours the #1351
        // per-call timeoutMs via the min above) — NOT a bare AbortSignal.timeout.
        // #1341: when an external cancellation signal is present, the fetch is
        // bound to BOTH (AbortSignal.any): an external abort cancels the
        // in-flight request AND — because undici ties the response body to the
        // fetch signal — the body read below. The deadline timer stays alive
        // through body consumption exactly as before.
        signal: signal ? AbortSignal.any([deadline.signal, signal]) : deadline.signal,
        headers,
        redirect: proof ? "error" : undefined,
      });
      headersReceived = true;
      return res;
    } catch (e) {
      // #256: a prerender-boundary rejection is "defer to request time", not a
      // data failure — pass it through unwrapped so callers can tell.
      if (isPrerenderRejection(e)) throw e;
      // #1341: an abort that came from the EXTERNAL signal is a cancellation
      // ("superseded") whatever the reason object looks like — never wrapped
      // as a timeout, never retried. Checked BEFORE classifyAbortCause so a
      // caller-supplied abort reason (any shape) cancels cleanly.
      if (signal?.aborted) throw new ApiCancelled("superseded");
      // #1340: the abort cause is recorded. Only a TIMEOUT counts as a
      // failure (retryable, wrapped as ApiUnavailable status 0); a
      // superseded/user abort is a cancellation — rethrown as-is, never
      // wrapped, never retried (Astra amendment).
      const cause = classifyAbortCause(e);
      if (cause === "timeout") {
        throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
      }
      if (cause !== null) throw e;
      throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`);
    } finally {
      // Luna verdict: on success the deadline is NOT disposed here — the
      // signal must stay alive through body consumption (the caller's
      // res.json()); it is disposed by deadlineHolder after the body settles.
      if (headersReceived) deadlineHolder.dispose = deadline.dispose;
      else deadline.dispose();
    }
  };
  // #1135/#1340: network-level transient failures (attempt() wraps those as
  // ApiUnavailable WITH STATUS 0) are retried a bounded number of times with
  // backoff. TWO distinct classes, two bounded counters:
  //   - connection-level errors (no abort cause: refused/reset — the #1135
  //     class, opt-in via policy.transientNetworkRetries);
  //   - deadline timeouts (abortCause "timeout" — the #1340 ladder class,
  //     opt-in via policy.timeoutRetries, backoff from
  //     transientNetworkBackoffMs). A superseded/user abort is NEVER wrapped
  //     (attempt() rethrows it as-is), so it can never reach this loop.
  // Every retry also checks the remaining overall budget. Prerender
  // rejections are NOT ApiUnavailable and pass through unwrapped (#256).
  // Luna review (PR #1172): the retry is restricted to status 0 — an
  // ApiUnavailable carrying an HTTP status (e.g. a 429) belongs to the 429
  // policy below and must NEVER be retried by this loop, so the bounded 429
  // behavior stays exactly as #324 defined it. A second failure of either
  // class propagates: the honest outage path (page banner + retry link) still
  // fires for a genuinely down upstream.
  // Luna verdict (PR #1365, head b7ee41e1, round 5): the counters and the
  // separate-budget flag live at FUNCTION scope — the body-consumption tail
  // below shares the SAME per-class timeout budget, so a header-phase timeout
  // and a body-stall timeout together still consume exactly one timeout retry.
  let networkRetries = 0;
  let timeoutRetryCount = 0;
  // #1340 S2 fix (refuter finding on PR #1365): classes that do NOT set
  // timeoutRetries explicitly (SEARCH_TRANSIENT, PRODUCT_DETAIL_TRANSIENT)
  // share ONE retry budget — a deadline timeout consumes the same counter as
  // a connection-level error. This restores the pre-#1340 single-counter
  // ceiling so a mixed-class outage (connection error THEN deadline timeout)
  // can never exceed transientNetworkRetries retries → ≤2 attempts, honoring
  // the #1172 pin (worst-case search outage ~16.5 s, not ~24.5 s). Only
  // policies that set timeoutRetries explicitly (the basket family) get a
  // separate timeout budget on top of the network budget.
  const separateTimeoutBudget = policy.timeoutRetries !== undefined;
  let res: Response;
  {
    for (;;) {
      try {
        res = await attempt();
        break;
      } catch (e) {
        const isTimeout = e instanceof ApiUnavailable && e.abortCause === "timeout";
        const retriesLeft = isTimeout
          ? separateTimeoutBudget
            ? timeoutRetryCount < (policy.timeoutRetries ?? 0)
            : networkRetries < (policy.transientNetworkRetries ?? 0)
          : networkRetries < (policy.transientNetworkRetries ?? 0);
        if (
          !(e instanceof ApiUnavailable) ||
          e.status !== 0 ||
          !retriesLeft ||
          budgetLeftMs() <= 0
        ) {
          throw e;
        }
        if (isTimeout) {
          // Shared counter when no separate timeout budget: the timeout
          // consumes the same network-retry slot as a connection error.
          if (separateTimeoutBudget) timeoutRetryCount += 1;
          else networkRetries += 1;
          // #1341: the backoff is cancellable — an external abort during the
          // wait skips the next attempt (a cancellation is never retried).
          await sleepCancelable(
            Math.min(
              policy.transientNetworkBackoffMs?.[
                separateTimeoutBudget ? timeoutRetryCount - 1 : networkRetries - 1
              ] ?? 1_000,
              Math.max(budgetLeftMs(), 0),
            ),
            signal,
          );
        } else {
          networkRetries += 1;
          // #1341: the backoff is cancellable — an external abort during the
          // wait skips the next attempt (a cancellation is never retried).
          await sleepCancelable(
            Math.min(
              policy.transientNetworkBackoffMs?.[networkRetries - 1] ?? 500,
              Math.max(budgetLeftMs(), 0),
            ),
            signal,
          );
        }
      }
    }
  }
  // #979/#1340: transient gateway failures (502/503/504) are retried a bounded
  // number of times with backoff before the honest error is thrown. The
  // basket-comparison and search endpoints opt in (policy.transient5xxRetries
  // > 0); every other endpoint keeps the pre-#979 single-attempt behavior.
  // #1340: the overall budget also gates this loop.
  for (
    let i = 0;
    (policy.transient5xxRetries ?? 0) > i &&
    TRANSIENT_5XX_STATUSES.includes(res.status) &&
    budgetLeftMs() > 0;
    i++
  ) {
    // #1340 S3 fix: the backoff sleep is clamped to the remaining overall
    // budget, and no further attempt is started once the budget is spent —
    // total elapsed can never exceed totalBudgetMs (the refuter measured a
    // 15.9 s overshoot when a sleep ran past the 15 s ceiling).
    // #1341: the backoff is cancellable — an external abort during the wait
    // skips the next attempt (a cancellation is never retried).
    await sleepCancelable(
      Math.min(policy.transient5xxBackoffMs?.[i] ?? 1_000, Math.max(budgetLeftMs(), 0)),
      signal,
    );
    if (budgetLeftMs() <= 0) break;
    res = await attempt();
  }
  // 429: honour Retry-After (v2 sends integer seconds), bounded retries.
  // #324: the wait cap comes from `policy` — interactive calls (the default)
  // retry once with a 3 s ceiling; only the batch catalog walk passes
  // BATCH_429. #1340: Retry-After is honored when present, else 1 s — the
  // 120/min loopback budget answers 429s as instant rejects, so retrying
  // without the wait is wasteful.
  for (let i = 0; i < policy.max429Retries && res.status === 429 && budgetLeftMs() > 0; i++) {
    const ra = Number(res.headers.get("retry-after"));
    const waitMs =
      Number.isFinite(ra) && ra > 0
        ? Math.min(ra * 1000, policy.max429SleepMs)
        : Math.min(1_000, policy.max429SleepMs);
    // #1340 S3 fix: clamp the Retry-After wait to the remaining budget and do
    // not start another attempt once the budget is spent (keeps the honest 429).
    // #1341: the Retry-After wait is cancellable — an external abort during
    // the wait skips the next attempt (a cancellation is never retried).
    await sleepCancelable(Math.min(waitMs, Math.max(budgetLeftMs(), 0)), signal);
    if (budgetLeftMs() <= 0) break;
    res = await attempt();
  }
  // Luna verdict (PR #1365, head b7ee41e1, round 5): body consumption is a
  // failure surface of the SAME class as the header phase. A timeout while
  // res.json() consumes a stalled body is a TIMEOUT-class failure: it spends
  // the same per-class timeout-retry budget as a header-phase timeout (the
  // documented contract is ONE retry per failure class — api.ts:253), every
  // gate checks the remaining budget, and the backoff is clamped to it. The
  // retry re-runs attempt(), so the recovered body is read under a fresh
  // deadline. Status errors (429/400/404/422/!ok) and non-timeout exceptions
  // (invalid JSON, superseded/user aborts) throw as-is — the honest outage
  // path still fires for a genuinely down upstream.
  try {
    for (;;) {
      try {
        if (res.status === 429) {
          throw new ApiUnavailable(429, "API preopterećen (429) — pokušajte ponovno");
        }
        if (res.status === 400 || res.status === 404 || res.status === 422) {
          throw new ApiNotFound(res.status, `HTTP ${res.status} na ${path}`);
        }
        if (!res.ok) throw new ApiUnavailable(res.status, `HTTP ${res.status} na ${path}`);
        return await res.json();
      } catch (e) {
        // #1341: an abort that came from the EXTERNAL signal during the body
        // read is a cancellation ("superseded") — rethrown as-is, never
        // wrapped as a timeout, never retried.
        if (signal?.aborted) throw new ApiCancelled("superseded");
        const cause = classifyAbortCause(e);
        if (cause !== "timeout") throw e;
        const retriesLeft = separateTimeoutBudget
          ? timeoutRetryCount < (policy.timeoutRetries ?? 0)
          : networkRetries < (policy.transientNetworkRetries ?? 0);
        if (!retriesLeft || budgetLeftMs() <= 0) {
          throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
        }
        if (separateTimeoutBudget) timeoutRetryCount += 1;
        else networkRetries += 1;
        // #1341: the backoff is cancellable — an external abort during the
        // wait skips the next attempt (a cancellation is never retried).
        await sleepCancelable(
          Math.min(
            policy.transientNetworkBackoffMs?.[
              separateTimeoutBudget ? timeoutRetryCount - 1 : networkRetries - 1
            ] ?? 1_000,
            Math.max(budgetLeftMs(), 0),
          ),
          signal,
        );
        if (budgetLeftMs() <= 0) {
          throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
        }
        res = await attempt();
      }
    }
  } finally {
    deadlineHolder.dispose?.();
  }
}

/**
 * POST counterpart of fetchV2 with the SAME error semantics (429 → bounded
 * retries honouring Retry-After; 400/404/422 → ApiNotFound; network/5xx →
 * ApiUnavailable). Used by getTwoStorePlan (#120): the optimiser endpoint is
 * a POST with a JSON body, fetchV2 is GET-only.
 */
async function postV2(
  path: string,
  body: unknown,
  policy: RetryPolicy = INTERACTIVE_429,
): Promise<unknown> {
  const url = v2Url(path);
  const requestBody = JSON.stringify(body);
  // #1340: overall-budget bookkeeping, identical to fetchV2.
  const startedAt = Date.now();
  const totalBudgetMs = policy.totalBudgetMs ?? Number.POSITIVE_INFINITY;
  const budgetLeftMs = (): number => totalBudgetMs - (Date.now() - startedAt);
  // Luna verdict (PR #1365): keep the last attempt's deadline alive through
  // body consumption — see fetchV2 for the full rationale. Object holder for
  // the TS-narrowing reason documented in fetchV2.
  const deadlineHolder: { dispose: (() => void) | null } = { dispose: null };
  const attempt = async (): Promise<Response> => {
    deadlineHolder.dispose?.();
    deadlineHolder.dispose = null;
    const deadline = attemptDeadline(
      // #1340 ladder deadline AND #1351 per-call timeoutMs: the tighter bound
      // wins. Basket calls leave timeoutMs at the 8 s default, so their
      // attemptDeadlineMs (3/6/3 s) governs; the freshness call passes 1.5 s,
      // which governs there. budgetLeft caps both.
      Math.min(
        policy.attemptDeadlineMs ?? FETCH_TIMEOUT_MS,
        Math.max(budgetLeftMs(), 0),
      ),
    );
    let headersReceived = false;
    try {
      const res = await fetch(url, {
        method: "POST",
        cache: "no-store",
        signal: deadline.signal,
        headers: { ...authHeaders(), "content-type": "application/json" },
        body: requestBody,
      });
      headersReceived = true;
      return res;
    } catch (e) {
      // #256: prerender-boundary rejections defer to request time, not failures.
      if (isPrerenderRejection(e)) throw e;
      // #1340: abort causes are classified and recorded — only "timeout" is a
      // failure the retry ladder acts on; cancellations pass through untouched.
      const cause = classifyAbortCause(e);
      if (cause === "timeout") {
        throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
      }
      if (cause !== null) throw e;
      throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`);
    } finally {
      // Luna verdict: on success the deadline is NOT disposed here — the
      // signal must stay alive through body consumption (the caller's
      // res.json()); it is disposed by deadlineHolder after the body settles.
      if (headersReceived) deadlineHolder.dispose = deadline.dispose;
      else deadline.dispose();
    }
  };
  // #1135/#1340: same two-class bounded network retry as fetchV2 (connection
  // errors via transientNetworkRetries; deadline timeouts via timeoutRetries —
  // #1340 wires the latter for the basket family, whose POST /basket/plan/
  // shares the measured ladder). Prerender rejections are NOT ApiUnavailable
  // and pass through unwrapped (#256).
  // Luna verdict (PR #1365, head b7ee41e1, round 5): the counters and the
  // separate-budget flag live at FUNCTION scope — the body-consumption tail
  // below shares the SAME per-class timeout budget, so a header-phase timeout
  // and a body-stall timeout together still consume exactly one timeout retry.
  let networkRetries = 0;
  let timeoutRetryCount = 0;
  // #1340 S2 fix (refuter finding on PR #1365): classes that do NOT set
  // timeoutRetries explicitly (SEARCH_TRANSIENT, PRODUCT_DETAIL_TRANSIENT)
  // share ONE retry budget — a deadline timeout consumes the same counter as
  // a connection-level error. This restores the pre-#1340 single-counter
  // ceiling so a mixed-class outage (connection error THEN deadline timeout)
  // can never exceed transientNetworkRetries retries → ≤2 attempts, honoring
  // the #1172 pin (worst-case search outage ~16.5 s, not ~24.5 s). Only
  // policies that set timeoutRetries explicitly (the basket family) get a
  // separate timeout budget on top of the network budget.
  const separateTimeoutBudget = policy.timeoutRetries !== undefined;
  let res: Response;
  {
    // Luna finding (PR #1289, head 00159ebe): the status-0 retry IS here —
    // the loop is inherited from main's #1340 ladder and this diff leaves
    // its shape unchanged; the BASKET_POLICY opt-in above (transientNetworkRetries: 1)
    // is what enables the connection class for the basket family. Contract:
    // BOUNDED (finite attempts per the policy counters — one retry each for
    // the basket family), runs BEFORE the 5xx loop below, retries ONLY
    // network-level/status-0 failures (attempt() wraps exactly those as
    // ApiUnavailable status 0; an ApiUnavailable carrying an HTTP status is
    // never retried here — Luna/#1172), and prerender rejections (#256)
    // pass through unwrapped and are NEVER retried. Pinned by
    // lib/api-basket-plan-network-retry-1231.test.ts.
    for (;;) {
      try {
        res = await attempt();
        break;
      } catch (e) {
        const isTimeout = e instanceof ApiUnavailable && e.abortCause === "timeout";
        const retriesLeft = isTimeout
          ? separateTimeoutBudget
            ? timeoutRetryCount < (policy.timeoutRetries ?? 0)
            : networkRetries < (policy.transientNetworkRetries ?? 0)
          : networkRetries < (policy.transientNetworkRetries ?? 0);
        if (
          !(e instanceof ApiUnavailable) ||
          e.status !== 0 ||
          !retriesLeft ||
          budgetLeftMs() <= 0
        ) {
          throw e;
        }
        if (isTimeout) {
          // Shared counter when no separate timeout budget: the timeout
          // consumes the same network-retry slot as a connection error.
          if (separateTimeoutBudget) timeoutRetryCount += 1;
          else networkRetries += 1;
          await sleep(
            Math.min(
              policy.transientNetworkBackoffMs?.[
                separateTimeoutBudget ? timeoutRetryCount - 1 : networkRetries - 1
              ] ?? 1_000,
              Math.max(budgetLeftMs(), 0),
            ),
          );
        } else {
          networkRetries += 1;
          await sleep(
            Math.min(
              policy.transientNetworkBackoffMs?.[networkRetries - 1] ?? 500,
              Math.max(budgetLeftMs(), 0),
            ),
          );
        }
      }
    }
  }
  // #979/#1340: same transient-5xx retry as fetchV2 (opt-in via the policy);
  // the overall budget also gates this loop.
  for (
    let i = 0;
    (policy.transient5xxRetries ?? 0) > i &&
    TRANSIENT_5XX_STATUSES.includes(res.status) &&
    budgetLeftMs() > 0;
    i++
  ) {
    // #1340 S3 fix: clamp the backoff to the remaining budget; no attempt once spent.
    await sleep(
      Math.min(policy.transient5xxBackoffMs?.[i] ?? 1_000, Math.max(budgetLeftMs(), 0)),
    );
    if (budgetLeftMs() <= 0) break;
    res = await attempt();
  }
  // #324/#1340: same bounded-retry policy as fetchV2 (interactive default);
  // Retry-After honored when present, else 1 s.
  for (let i = 0; i < policy.max429Retries && res.status === 429 && budgetLeftMs() > 0; i++) {
    const ra = Number(res.headers.get("retry-after"));
    const waitMs =
      Number.isFinite(ra) && ra > 0
        ? Math.min(ra * 1000, policy.max429SleepMs)
        : Math.min(1_000, policy.max429SleepMs);
    // #1340 S3 fix: clamp the Retry-After wait to the remaining budget.
    await sleep(Math.min(waitMs, Math.max(budgetLeftMs(), 0)));
    if (budgetLeftMs() <= 0) break;
    res = await attempt();
  }
  // Luna verdict (PR #1365, head b7ee41e1, round 5): same body-consumption
  // timeout retry as fetchV2 — the counters and separate-budget flag are at
  // function scope (hoisted above the network loop), so a header-phase
  // timeout and a body-stall timeout share ONE timeout-retry budget. See
  // fetchV2 for the full rationale.
  try {
    for (;;) {
      try {
        if (res.status === 429) {
          throw new ApiUnavailable(429, "API preopterećen (429) — pokušajte ponovno");
        }
        if (res.status === 400 || res.status === 404 || res.status === 422) {
          throw new ApiNotFound(res.status, `HTTP ${res.status} na ${path}`);
        }
        if (!res.ok) throw new ApiUnavailable(res.status, `HTTP ${res.status} na ${path}`);
        return await res.json();
      } catch (e) {
        const cause = classifyAbortCause(e);
        if (cause !== "timeout") throw e;
        const retriesLeft = separateTimeoutBudget
          ? timeoutRetryCount < (policy.timeoutRetries ?? 0)
          : networkRetries < (policy.transientNetworkRetries ?? 0);
        if (!retriesLeft || budgetLeftMs() <= 0) {
          throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
        }
        if (separateTimeoutBudget) timeoutRetryCount += 1;
        else networkRetries += 1;
        await sleep(
          Math.min(
            policy.transientNetworkBackoffMs?.[
              separateTimeoutBudget ? timeoutRetryCount - 1 : networkRetries - 1
            ] ?? 1_000,
            Math.max(budgetLeftMs(), 0),
          ),
        );
        if (budgetLeftMs() <= 0) {
          throw new ApiUnavailable(0, `API nedostupna: ${describeError(e)}`, "timeout");
        }
        res = await attempt();
      }
    }
  } finally {
    deadlineHolder.dispose?.();
  }
}

// ── short-TTL caches (module state; resets per process / per tab) ────────────
// Freshness and town info change at most daily — a 60 s TTL keeps repeated
// page loads from hammering the API without serving meaningfully stale prices.
// FAILURES ARE NEVER CACHED: the next call retries live (self-healing).
// Concurrent reads share an in-flight request within the same rate-limit identity.
//
// #921: capacity raised 64 → 10_000 keys. The old cap thrashed under any
// realistic town×query workload: every distinct (town, query, limit) search
// is its own key (town-scoped — a cached Đakovo result must never be served
// for Zagreb), and 64 entries evicted hot keys within minutes of use. The
// cap is a ceiling, not a preallocation: Map entries materialise only for
// keys actually fetched, and the LRU-ish eviction below bounds the worst
// case. Prices change at most daily, so entries stay short-lived by TTL
// anyway; the larger cap only decides WHICH entries survive that window.
const MAX_CACHE_ENTRIES = 10_000;
/** Exported for the eviction test (launch-wiring.test.ts) so it stays correct
 *  if the cap changes again; not part of the public API surface. */
export const CACHE_CAPACITY = MAX_CACHE_ENTRIES;
const cache = new Map<string, { value: unknown; expires: number }>();
const inflight = new Map<string, Promise<unknown>>();

// `shouldCache` (default: cache everything) lets a caller keep an incomplete
// result out of the cache: #996/Luna — a degraded 200 (upstream timed out →
// partial results) must NOT occupy the key for the full TTL, or incomplete
// results keep being served after the upstream recovers. Failures already
// skip the cache (the rejection path below never stores); degraded 200s are
// the same story with a 200 status, so they skip it here too.
async function cached<T>(
  key: string,
  ttlMs: number,
  fn: () => Promise<T>,
  shouldCache: (value: T) => boolean = () => true,
  // #1351: OPTIONAL negative-cache window. When set, a FAILURE stores
  // `negativeValue` under this key for `negativeTtlMs` so repeat calls within
  // the window are served the honest empty shape instantly instead of
  // re-fetching and re-waiting the fetch timeout. A later SUCCESS overwrites
  // the entry (the success path below stores as usual), and an expired
  // negative flows through the stale-while-revalidate path below.
  negativeTtlMs?: number,
  negativeValue?: T,
): Promise<T> {
  // cacheComponents: the TTL check below reads the current time. `io()` marks
  // this as request-time I/O so prerendering creates a dynamic boundary here
  // instead of erroring on the unstable Date.now() read (and, in dev, breaking
  // client hydration). Resolves immediately on the client and in requests.
  // #256: during prerender `io()` REJECTS when the prerender completes (a
  // HangingPromiseRejectionError). That rejection must propagate — it is the
  // framework's "defer to request time" signal — so callers must NOT treat it
  // as a data failure (see isPrerenderRejection). Nothing is cached or
  // deduped on this path: io() is awaited before any cache/inflight state.
  await io();
  const inflightKey = JSON.stringify([key, await ssrClientProof()]);
  const hit = cache.get(key);
  let stale: { value: unknown } | undefined;
  if (hit) {
    cache.delete(key);
    cache.set(key, hit); // LRU touch; an expired entry stays as the stale copy
    if (hit.expires > Date.now()) {
      return hit.value as T;
    }
    stale = hit;
  }
  const pending = inflight.get(inflightKey) as Promise<T> | undefined;
  if (pending) return stale ? (stale.value as T) : pending;
  const p = fn().then(
    (value) => {
      // #996: a value the caller flags as incomplete (e.g. degraded) is
      // returned but NOT stored — the next call retries live instead of
      // serving it for the whole TTL.
      if (shouldCache(value)) {
        if (cache.size >= MAX_CACHE_ENTRIES) {
          const oldest = cache.keys().next().value;
          if (oldest !== undefined) cache.delete(oldest);
        }
        cache.set(key, { value, expires: Date.now() + ttlMs });
      }
      inflight.delete(inflightKey);
      return value;
    },
    (err: unknown) => {
      inflight.delete(inflightKey);
      // #1351: negative cache — when the caller asked for one, a FAILURE
      // stores the honest empty shape for a short window so repeat calls are
      // served instantly instead of re-fetching and re-waiting the fetch
      // timeout (while freshness is down, every document render used to pay
      // the full timeout). Two guards keep this strictly additive:
      //  - #256: a prerender-boundary rejection is "defer to request time",
      //    not a data failure — it is never stored (and rethrows below).
      //  - stale wins: an expired SUCCESS entry must never be replaced by an
      //    empty shape; stale-while-revalidate keeps serving the real data.
      if (
        negativeTtlMs !== undefined &&
        negativeValue !== undefined &&
        !stale &&
        !isPrerenderRejection(err)
      ) {
        if (cache.size >= MAX_CACHE_ENTRIES) {
          const oldest = cache.keys().next().value;
          if (oldest !== undefined) cache.delete(oldest);
        }
        cache.set(key, { value: negativeValue, expires: Date.now() + negativeTtlMs });
      }
      throw err;
    },
  );
  inflight.set(inflightKey, p);
  // Stale-while-revalidate (launch 08.12: /v2/freshness/ takes ~5 s, so a
  // plain TTL made one visitor per minute wait for it): an expired entry is
  // served at once while the refresh runs; a failed refresh keeps it.
  if (stale) {
    p.catch(() => undefined);
    return stale.value as T;
  }
  return p;
}

/**
 * #314: per-response degradation plumbing (replaces the module-global
 * `fallbackActive` Set). mockMode used to be shared module state: one user's
 * failed fetch poisoned the flag for everyone, and getFreshness could snapshot
 * it before a failing fetch registered (the race). Now EVERY response carries
 * its OWN verdict — true only when THIS call served fixture data, false when
 * it served live data or an honest empty shape. No shared state; self-healing
 * by construction (the next successful call reports false).
 */

/**
 * A list response that also carries the per-call degradation flag.
 * Source-compatible with T[] — every existing consumer (lib/category.ts, the
 * pages, sitemap.ts) compiles unchanged, and #192's race-proof FIXTURE_EANS
 * check in sitemap.ts is unaffected (it inspects the products themselves,
 * not any flag).
 */
export type WithMockMode<T> = T[] & { mockMode: boolean };

/**
 * #923: why a search answer is NOT a clean, complete, town-local result.
 *
 * - "api_timeout"        — the API answered 200 but flagged `degraded: true`
 *                          (its own internal statement_timeout, upstream
 *                          cjena-hr#822): the list may be incomplete, and an
 *                          empty list under this flag is a TIMEOUT, not "no
 *                          results" (#923 item 3).
 * - "town_unresolved"    — the town-scoped request 404'd (the API does not
 *                          know the town). The failure stays VISIBLE: an
 *                          honest empty list, never a silent national retry
 *                          (#923 item 2).
 * - "national_fallback"  — the caller EXPLICITLY opted in
 *                          (allowNationalFallback) after the town 404, so the
 *                          search was retried WITHOUT town; the prices are
 *                          national and the UI must say so (#923 item 2).
 * - "radius_widened"     — store_source is "town_radius": prices come from
 *                          stores within a ring around the town centre, not
 *                          from the town's own mapped stores (#923 items 1/4).
 * - "scope_unconfirmed"  — a town was requested but the response carries no
 *                          store provenance keys at all (older API): the
 *                          town-locality claim cannot be confirmed, so it is
 *                          not made (fail closed, never guessed).
 * - "fixture_fallback"   — dev/test only: this response was served from
 *                          fixtures (mockMode true); prices are synthetic.
 */
export type SearchDegradedReason =
  | "api_timeout"
  | "town_unresolved"
  | "national_fallback"
  | "radius_widened"
  | "scope_unconfirmed"
  | "fixture_fallback";

/**
 * #923: the data-truth metadata a search answer carries alongside its hits.
 * `townScoped` is true ONLY when the served prices provably come from the
 * town's own mapped stores — every UI town claim ("u {gradu}", "{grad}: N
 * trgovina") must gate on it, never on the requested town alone.
 */
export interface SearchMeta {
  /** True when the answer is not a clean, complete, town-local result. */
  degraded: boolean;
  /**
   * The PRIMARY reason — degradedReasons[0] when non-empty, null when the
   * answer is clean. Kept as the single-reason field for back-compat; when
   * several reasons apply at once (rev-939 S3-b: a response that is both
   * `degraded:true` and `town_radius`), this is the first in degradedReasons.
   */
  degradedReason: SearchDegradedReason | null;
  /**
   * rev-939 S3-b: ALL applicable reasons, most significant first — a response
   * that is both upstream-degraded and radius-widened carries BOTH, so the UI
   * surfaces every caveat instead of only the first applicable one. Empty
   * when the answer is clean; `degradedReasons.length > 0` ⇔ `degraded`.
   */
  degradedReasons: SearchDegradedReason[];
  /** True only when prices provably come from the town's own stores. */
  townScoped: boolean;
  /** Upstream provenance (#607): which store set produced the prices. */
  storeSource: "store_town" | "town_radius" | null;
  /** The widening radius applied, in km; null when not widened. */
  radiusKm: number | null;
  /** true only when the radius ring was actually widened beyond the town. */
  radiusWidened: boolean;
}

/**
 * #923: searchProducts resolves to the hit list PLUS its data-truth metadata.
 * Source-compatible with SearchHit[] for every existing consumer (the meta
 * rides on the array object, the same pattern as mockMode since #314) — but
 * consumers that re-map the array must capture the meta from the
 * searchProducts result itself, not from the re-mapped list.
 */
export type SearchResult = WithMockMode<SearchHit> & SearchMeta & {
  /** This caller received its own fresh, complete, town-local ranking. */
  freshForCount?: boolean;
};

/**
 * getProductDetail result: the ProductDetail shape plus the per-response
 * degradation flag (#314). Optional (same convention as PriceHistory.mockMode
 * / BasketPrices.mockMode) so existing ProductDetail consumers and mocks keep
 * compiling; always set by this module at runtime.
 */
export interface ProductDetailResult extends ProductDetail {
  mockMode?: boolean;
}

/**
 * getTownInfo result: the TownInfo shape plus the per-response degradation
 * flag (#314). Optional for the same reason as ProductDetailResult; always
 * set by this module at runtime.
 */
export interface TownInfoResult extends TownInfo {
  mockMode?: boolean;
}

/**
 * #314: CategoryListing (lib/category.ts — NOT owned by this lane) gains the
 * per-response degradation flag via declaration merging, so the category page
 * can render an inline DEMO PODACI notice from its OWN listing instead of
 * shared global state. Runtime wiring is a one-line follow-up in category.ts
 * (mockMode = any keyword searchProducts response carried mockMode —
 * searchProducts already carries it per #314). Until that lands the field is
 * declared but unset (undefined = healthy; the page renders no notice).
 */
declare module "./category" {
  interface CategoryListing {
    /** true when ANY keyword fetch backing this listing served fixtures (#314). */
    mockMode?: boolean;
  }
}

/**
 * #284: fixtures are a DEV/TEST-ONLY degradation path. NODE_ENV is statically
 * inlined by the Next bundler, so a production build eliminates every fixture
 * path here (dead-code elimination) and serves the honest outage state
 * instead; vitest runs with NODE_ENV=test, so the loud fixture behaviour (and
 * the existing suite) stays intact in dev/test. Every fixture fallback in this
 * file routes through this one gate — mockMode can never become true in
 * production, so the "DEMO PODACI" banner never fires there.
 */
export function fixturesAllowed(): boolean {
  return process.env.NODE_ENV !== "production";
}

// ── v2 response shapes (verified live 2026-12-06, field-by-field) ────────────

interface V2TownStore {
  chain_code: string;
  store_code: string;
  address: string | null;
  city: string | null;
  zipcode: string | null;
  lat: number | null;
  lon: number | null;
  store_type: string | null;
  /** true = present in public.stores (price-capable); false = city-mapped only. */
  imported: boolean;
  chain_name: string | null;
}

/**
 * GET /v2/stores/?town=<slug>&radius_km=<km> response (issue #315; upstream
 * #130/#181/#188). `source` says which path produced the rows: "store_town"
 * = real cjena.store_town mapping rows, "town_radius" = the purely geospatial
 * fallback that fires ONLY for genuinely unmapped towns (zero mapping rows AND
 * the town has coordinates). `radius_applied_km` is the radius actually used.
 * Row keys verified field-by-field against the running API (2026-12-07).
 */
interface V2StoresByTown {
  town: string;
  town_name: string;
  radius_km: number | null;
  count: number;
  limit: number;
  offset: number;
  has_more: boolean;
  total: number;
  source: string;
  radius_applied_km: number | null;
  stores: V2RadiusStore[];
}

/** One row of GET /v2/stores/ — every row is in public.stores (price-capable
 *  by construction: the endpoint INNER JOINs public.stores), so there is no
 *  `imported` flag to filter on. `distance_m` is great-circle distance to the
 *  town centre (null only when no radius was requested). */
interface V2RadiusStore {
  store_id: string;
  chain_code: string;
  store_code: string;
  store_type: string | null;
  address: string | null;
  city: string | null;
  zipcode: string | null;
  lat: number | null;
  lon: number | null;
  distance_m: number | null;
  chain_name: string | null;
}

interface V2FreshnessChain {
  chain: string;
  chain_name: string | null;
  latest_price_date: string | null;
  stale_days: number | null;
}

interface V2Freshness {
  generated_at: string | null;
  latest_price_date: string | null;
  chains: V2FreshnessChain[];
}

interface V2ProductRow {
  ean: string;
  name: string | null;
  display_name?: string | null;
  name_source?: string | null;
  raw_name?: string | null;
  brand: string | null;
  unit: string | null;
  quantity: string | null;
  /** Absent on /products/list/ rows; present on /products/{ean}/ and /search/. */
  base_quantity?: number | null;
  /**
   * #1326 (RC1-T4a, epic crawler#264): true when at least one PRICED store
   * in the selected settlement itself offers the product. Present on
   * /products/{ean}/ and /search/ rows since crawler #269; OPTIONAL for
   * older backends (the web ships before the API) — absent maps to
   * undefined, never a fabricated value.
   */
  has_town_offer?: boolean | null;
}

interface V2ProductsList {
  products: V2ProductRow[];
  next_cursor: number | null;
  has_more: boolean;
}

/**
 * Wire shape of the per-chain fake-discount flag (cjena-hr #104), as served
 * by GET /v2/products/{ean}/ chain rows. Exported so downstream lanes can
 * type against it; the domain shape is AkcijaFlag in lib/types.ts.
 */
export interface V2AkcijaFlag {
  verdict: string;
  current_price: number | null;
  best_price_30: number | null;
  regular_price: number | null;
  history_min: number | null;
  history_days: number;
  reference_min: number | null;
  reference: string | null;
  reason: string;
}

/**
 * #1333 (RC3-T5b, epic cjena-crawler#266): wire shape of the API's canonical
 * pack record for one row (crawler PR #270, the `canonical_pack` object).
 * The web consumes this record at its entry point instead of re-deriving the
 * pack from titles/quantities. hr#1332 (the contract pin) is still open:
 * older backends omit the whole key — feature detection is by KEY PRESENCE
 * (see canonicalKeyPresent), never by truthiness, so an explicit null is
 * still the API answering ("untrusted pack"), distinct from silence.
 */
export interface V2CanonicalPackWire {
  pack_count: number | null;
  inner_quantity: number | null;
  unit_base: string | null;
  evidence: string | null;
}

interface V2ChainRow {
  chain: string;
  brand?: string | null;
  chain_name: string | null;
  /**
   * The retailer's own name for this product row (#1128). Present on
   * /search/ and /products/{ean}/ chain rows (verified live 2026-12-10:
   * EAN 3850354016960 — Jadranka "JOGURT DUKATOS OKUS KAVA 150G" while the
   * product-level name is "DUKATOS 150 g SELE.KAVA"). Optional: older
   * backends may omit it. Feeds SearchHit.altNames for the staple
   * exclusion check (#1128) and is the retailer product title used to
   * recognize an explicit dry-paper nR pack (#1114). Single declaration —
   * #1128 and #1114 both added this field; de-duplicated on merge.
   */
  name?: string | null;
  min_price: number | null;
  max_price: number | null;
  unit_price_min: number | null;
  price_date: string | null;
  n_stores: number | null;
  /** Normalized unit ("kom") — raw_unit is crawler text ("ko"). */
  unit: string | null;
  raw_unit: string | null;
  /**
   * Retailer base quantity on the chain row (#1207): the feed's possibly
   * contradictory pack quantity (Konzum "grašak ledo" rows publish 1.0
   * under a 2.5 kg title). Present on live v2 chain rows; optional for
   * older backends. Consumed by canonicalOfferFacts (the API's own
   * canonical_pack mapping) and the display-layer pack resolution
   * (resolveDeclaredPack in one-result-mapper).
   */
  base_quantity?: number | null;
  /**
   * Retailer quantity string ("10 L", "15 L", "1 L", "1,0000", …) — the
   * priced SALES pack as the retailer states it (#942). Metro case rows
   * carry "10 L"/"15 L" while base_quantity/unit_price_min failed to
   * normalize; the #942 case-pack derivation consumed it until hr#1768
   * removed the legacy call sites (the API's canonical_pack is now the
   * authoritative source for priced offers).
   * Absent on older backends.
   */
  quantity?: string | null;
  reference_price: number | null;
  reference_price_date: string | null;
  /**
   * Fake-discount verdict (#104) — present on product-detail rows only,
   * null when the chain carries no special-price claim, absent elsewhere
   * (search/list). Backend merges before this field is consumed.
   */
  akcija?: V2AkcijaFlag | null;
  /**
   * #1326 (RC1-T4a, epic crawler#264): provenance of this row's offer —
   * "nearby" means the quoted store sits in a fellow settlement, not the
   * selected town. Present on chain rows since crawler #269; OPTIONAL for
   * older backends (the web ships before the API) — absent maps to
   * undefined, never a fabricated value.
   */
  offer_scope?: "town" | "nearby" | null;
  /**
   * #1326 (RC1-T4a): straight-line distance in km from the selected town's
   * centre to the quoted store; null when the distance is unknown.
   * Optional for older backends.
   */
  distance_km?: number | null;
  /**
   * #1326 (RC1-T4a): settlement the quoted store belongs to (e.g.
   * "Ladimirevci"); null when unknown. Optional for older backends.
   */
  town_name?: string | null;
  /**
   * #1333 (RC3-T5b): the API's canonical pack record for this row. ABSENT
   * on older backends (hr#1332 pin open) — the legacy derivation chain owns
   * such rows. PRESENT (even as an explicit null) once the API answers —
   * the record is authoritative and no legacy price preprocessing runs for
   * the row. Key presence is the authority signal; never conflate absent
   * with null.
   */
  canonical_pack?: V2CanonicalPackWire | null;
  /** #1333: the API's own pack-quantity conflict verdict for this row. */
  pack_quantity_conflict?: boolean | null;
  /** #1333: the API's wholesale-case flag for this row. */
  wholesale_case?: boolean | null;
}

interface V2Search {
  // (duplicate `degraded?: boolean` removed — the widened `degraded?: unknown`
  // declaration below is the single source; PR #991 review-991 round-3.)
  query: string;
  town: string | null;
  date: string | null;
  products: (V2ProductRow & { chains: V2ChainRow[] })[];
  /**
   * cjena-hr#843 (crawler #150, residual of #822): the envelope carries
   * `degraded: true` ONLY when the fuzzy trigram scan exceeded the
   * statement_timeout and the API fell back to the bounded substring branch —
   * the product list is then capped/partial. ABSENT on a normal 200
   * (additive, backwards-compatible key).
   *
   * Luna review of PR #854 (FIX): the wire value is NOT guaranteed boolean —
   * a live response may carry `degraded: "true"`, `1`, etc. Widened to
   * unknown; searchProducts normalises it via isDegraded() (STRICT: only the
   * boolean true or the string "true" — trimmed, case-insensitive — count as
   * degraded; everything else is treated as not degraded).
   *
   * #923 (carried through, cjena-hr#822 upstream): present ONLY when the
   * search degraded server-side — the fuzzy trigram scan exceeded the DB
   * statement_timeout and the API fell back to the bounded substring branch
   * (or returned an empty list when even that timed out). The list may then
   * be SHORTER than the truth; an empty list under this flag is a timeout,
   * never a confident "nothing here".
   */
  degraded?: unknown;
  /**
   * #923 (carried through, cjena-hr#607 upstream): provenance of the town's
   * price scope, present whenever `town` was given. "store_town" = the
   * town's own mapped stores (truly town-local); "town_radius" = the town
   * has no mapping rows and prices come from stores within a geospatial
   * ring around the town centre (NOT town-local).
   */
  store_source?: "store_town" | "town_radius" | null;
  /** The widening radius applied, in km; null when the town's own stores were used. */
  radius_km?: number | null;
  /** true only when the radius ring was actually widened beyond the town. */
  radius_widened?: boolean;
}

/** A retail price can be shown or compared only when it is finite and positive.
 * Retailer rows with a missing/zero/invalid amount are availability data, not
 * a free offer. */
export function isUsableRetailPrice(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

interface V2ProductDetail extends V2ProductRow {
  chains: V2ChainRow[];
  /** Issue #178: canonical product facts (EU 1169/2011); null when absent. */
  product_info?: ProductInfo | null;
}

interface V2DailyPoint {
  date: string;
  chain: string;
  chain_name: string | null;
  min_price: number | null;
  avg_price: number | null;
  max_price: number | null;
  n_stores: number | null;
  n_observations: number | null;
}

interface V2WeeklyRow {
  week_start: string;
  chain: string;
  chain_name: string | null;
  min_price: number | null;
  avg_price: number | null;
  max_price: number | null;
  n_stores: number | null;
  n_days: number | null;
  n_observations: number | null;
}

interface V2History {
  product: string;
  scope: string;
  town: string | null;
  label: string | null;
  from: string;
  to: string;
  points: V2DailyPoint[];
  weekly: V2WeeklyRow[];
}

interface V2BasketItem {
  ean: string;
  price: number | null;
  unit_price: number | null;
  regular_price: number | null;
  /** boolean or price — #202: the AK badge needs it STRICTLY below regular_price. */
  special_price: boolean | number | null;
  price_date: string | null;
  /**
   * #1333 (RC3-T5b): pack-parity fields (crawler `_pack_parity_fields`).
   * `price`/`unit_price` keep their per-item meaning; the parity values
   * (`unit_price_min`, `base_quantity`) and the canonical record are what
   * the basket consumer reads when the API answers. ABSENT on older
   * backends — the legacy per-item `unit_price` stands then.
   */
  canonical_pack?: V2CanonicalPackWire | null;
  unit_price_min?: number | null;
  base_quantity?: number | null;
}

interface V2BasketStore {
  chain: string;
  chain_name: string | null;
  store_code: string;
  address: string | null;
  complete: boolean;
  missing_count: number;
  missing_eans: string[];
  total: number | null;
  items: V2BasketItem[];
  /**
   * #1327 (RC1-T4b, epic crawler#264): provenance of this store row's offer —
   * "nearby" means the priced store sits in a fellow settlement, not the
   * selected town. Present on /basket/ store rows since crawler #269
   * (v2 `_offer_location`); OPTIONAL for older backends (the web ships
   * before the API) — absent maps to undefined, never a fabricated value.
   */
  offer_scope?: "town" | "nearby" | null;
  /**
   * #1327 (RC1-T4b): straight-line distance in km from the selected town's
   * centre to this store; null when the distance is unknown. Optional for
   * older backends.
   */
  distance_km?: number | null;
  /**
   * #1327 (RC1-T4b): settlement this store belongs to (e.g. "Ladimirevci");
   * null when unknown. Optional for older backends.
   */
  town_name?: string | null;
}

interface V2Basket {
  town: string;
  town_name: string | null;
  as_of: string | null;
  items_requested: number;
  unknown_eans: string[];
  stores: V2BasketStore[];
  // ranking / cheapest / rule are v2's qty-blind answers; web re-prices with
  // qty for display (see getBasketPrices) and keeps its own ranking rule.
  ranking: unknown;
  cheapest: unknown;
  rule: unknown;
  // Additive #130 radius keys (issue #962 on the GET /v2/basket/ side): which
  // store set produced the rows and the radius applied. Verified live
  // 2026-12-09 (demo API :8123, town gornji-bogicevci: store_source
  // "town_radius", radius_km 15.0) and documented in web/lib/api-schema.ts.
  // Optional — older/fixture responses omit them entirely.
  store_source?: string | null;
  radius_km?: number | null;
  radius_widened?: boolean;
}

// ── chain registry ──────────────────────────────────────────────────────────
// Live chain codes/names come from GET /v2/chains/ (verified 2026-12-06:
// boso, konzum, lidl, ntl, studenac, tommy). The API serves NO colors —
// CHAIN_COLORS is a LOCAL branding registry (placeholder hues for boso/ntl;
// lidl/tommy/studenac match the fixture palette). Fixture CHAINS remain the
// fallback registry when the API is down (plodine/kaufland/spar names/colors).

// Mirrors the API-side map fork/service/chain_names.py CHAIN_DISPLAY_NAMES
// (verified 2026-12-07: GET /v2/chains/ serves all 36 imported codes with
// these exact names). Keep in sync with the API; a code missing here leaks
// its raw lowercase code into tables (issue #99: pivac/bipa/trgocentar/
// zoocity rendered raw). brodokomerc and stanic are pre-mapped: the API map
// already names them before their import lands.
const LIVE_CHAIN_NAMES: Record<string, string> = {
  bipa: "Bipa",
  boso: "Boso",
  branka: "Branka",
  brodokomerc: "Brodokomerc",
  bure: "Bure",
  djelo_vodice: "Djelo Vodice",
  dm: "dm",
  dukat: "Dukat",
  eurospin: "Eurospin",
  gavranovic: "Gavranović",
  ina: "INA",
  inovine: "iNovine",
  jadranka_trgovina: "Jadranka Trgovina",
  kaufland: "Kaufland",
  konzum: "Konzum",
  ktc: "KTC",
  lidl: "Lidl",
  lorenco: "Lorenzo",
  metro: "Metro",
  mueller: "Müller",
  ntl: "NTL",
  petcentar: "Pet Centar",
  petrol: "Petrol",
  pivac: "Pivac",
  plodine: "Plodine",
  ribola: "Ribola",
  roto: "Roto",
  spar: "Spar",
  stanic: "Diskont Stanić",
  stridon: "Stridon",
  studenac: "Studenac",
  tisak: "Tisak",
  tommy: "Tommy",
  trgocentar: "Trgocentar",
  "trgovina-krk": "Trgovina Krk",
  vrutak: "Vrutak",
  zabac: "Žabac",
  zoocity: "ZooCity",
};

const CHAIN_COLORS: Record<string, string> = {
  boso: "#7c3aed",
  konzum: "#e30613",
  lidl: "#0058a8",
  ntl: "#f97316",
  studenac: "#0fb5ae",
  tommy: "#e4002b",
};

export function chainName(code: string): string {
  return LIVE_CHAIN_NAMES[code] ?? CHAINS.find((c) => c.code === code)?.name ?? code;
}

// Issues #748/#719: the chain registry doubles as a disambiguator for
// parseId (web/app/proizvod/[id]/page.tsx). Product URLs are
// `<slug>-<ean>`, and a chain code with a hyphen (e.g. `trgovina-krk`) makes
// the last-dash split ambiguous: `autokarta-trgovina-krk:9111926` could read
// as slug `autokarta-trgovina` + ean `krk:9111926` (wrong, 404s) OR slug
// `autokarta` + ean `trgovina-krk:9111926` (correct). parseId tries both
// candidate tails and asks this function which tail's chain prefix is a
// REGISTERED chain code; the registry answer (not a guess from the URL)
// decides. Keep this map in sync with the API chain list — a missing code
// makes parseId fall back to its generic last-dash split, which can 404
// hyphenated-chain product URLs.
export function isKnownChainCode(code: string): boolean {
  return Object.prototype.hasOwnProperty.call(LIVE_CHAIN_NAMES, code);
}

export function chainColor(code: string): string {
  return CHAIN_COLORS[code] ?? CHAINS.find((c) => c.code === code)?.color ?? "#666";
}

// ── mapping helpers ─────────────────────────────────────────────────────────

/** Normalize a v2 unit string. "ko" is crawler shorthand for komad. Unknown → null (never invented). */
function parseUnit(raw: unknown): UnitCode | null {
  if (typeof raw !== "string") return null;
  const s = raw.trim().toLowerCase();
  if (s === "kom" || s === "ko") return "kom";
  if (s === "g") return "g";
  if (s === "kg") return "kg";
  if (s === "ml") return "ml";
  if (s === "l") return "l";
  return null;
}

function slugify(s: string): string {
  return fold(s)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

function ageDays(iso: string): number {
  return Math.floor((Date.now() - parseIsoNoon(iso).getTime()) / 86_400_000);
}

/**
 * Quantity label with a Croatian decimal comma (#466 S3): "0.6" -> "0,6".
 * Only the decimal separator changes; precision is preserved as-is.
 * Exported for unit tests (mapProduct is private).
 */
export function quantityLabelText(baseQuantity: number, unit: string): string {
  return `${String(baseQuantity).replace(".", ",")} ${unit}`;
}

/**
 * #1333 (RC3-T5b, epic cjena-crawler#266): KEY-PRESENCE authority check.
 * `"canonical_pack" in row` is true even when the value is an explicit null
 * — that is what distinguishes "the API answered" (the canonical record is
 * authoritative, legacy derivation stays off) from "the API did not answer"
 * (older backend, key absent, legacy chain owns the row). NEVER a truthiness
 * check: an explicit-null record is still an answer.
 */
function canonicalKeyPresent(row: unknown): boolean {
  return typeof row === "object" && row !== null && "canonical_pack" in row;
}

/**
 * #1333: true when ANY chain row of the product answered `canonical_pack`
 * (key present, even as null). Product-level preprocessing (catalog-pack
 * normalization #1136, coffee-pack reconciliation #1133, dry-paper roll
 * count #1114) rewrites the same product facts the canonical record owns,
 * so it is skipped entirely for such products — the API's published facts
 * stand. Rows without the key on a canonical product keep the row-level
 * legacy chain (mixed backends cannot occur on one API, but the check is
 * per row, so behavior stays honest either way).
 */
function canonicalRowsPresent(p: { chains?: readonly unknown[] | null } | null | undefined): boolean {
  return Array.isArray(p?.chains) && p.chains.some(canonicalKeyPresent);
}

/**
 * #1333: project a CANONICAL row's offer facts from the API's published
 * values — NO legacy derivation runs for it. unitPrice = the row's published
 * `unit_price_min`; unit = the record's `unit_base` when the API published
 * one, else the row's own unit; casePackSize = `base_quantity` when
 * `pack_count > 1`, else null; the conflict flag is the API's own
 * `pack_quantity_conflict` boolean. An explicit-null record yields null
 * facts (fail closed per member) — the legacy chain stays off regardless.
 */
function canonicalOfferFacts(row: V2ChainRow): {
  unitPrice: number | null;
  unit: UnitCode | null;
  casePackSize: number | null;
  packQuantityConflict: boolean;
  canonicalPack: CanonicalPackRecord | null;
  wholesaleCase: boolean | null;
} {
  const rec = row.canonical_pack ?? null;
  const unitBase = rec != null && rec.unit_base != null ? parseUnit(rec.unit_base) : null;
  const packCount = rec != null && typeof rec.pack_count === "number" ? rec.pack_count : null;
  return {
    unitPrice: isUsableRetailPrice(row.unit_price_min) ? row.unit_price_min : null,
    unit: unitBase ?? parseUnit(row.unit),
    casePackSize:
      packCount != null && packCount > 1 && typeof row.base_quantity === "number"
        ? row.base_quantity
        : null,
    packQuantityConflict: row.pack_quantity_conflict === true,
    canonicalPack:
      rec == null
        ? null
        : {
            packCount: rec.pack_count ?? null,
            innerQuantity: rec.inner_quantity ?? null,
            unitBase,
            evidence: rec.evidence ?? null,
          },
    wholesaleCase: row.wholesale_case ?? null,
  };
}

/** Recover a sealed coffee pack's comparison base from a single named mass (#1133). */
function reconcileCoffeePack(p: V2ProductDetail): V2ProductDetail {
  let packKg: number | undefined;
  let conflictingMasses = false;
  const chains = (p.chains ?? []).map((r) => {
    const price = r.min_price;
    if (r.chain !== "inovine" || price == null || !Number.isFinite(price) || price <= 0 || !r.price_date) return r;

    const name = r.name || p.name || "";
    // Use Unicode letter boundaries rather than `\b`: retailer titles can
    // contain Croatian inflections and punctuation that the ASCII-only word
    // boundary does not describe precisely.
    if (!/(?:^|[^\p{L}])(?:kava|kave|kavi|kavu|kavom|coffee)(?=$|[^\p{L}])/iu.test(name) ||
        /\d+\s*(?:[x×/–-]\s*\d|kom\b|kapsul[ae]\b)/i.test(name)) {
      return r;
    }
    // iNovine sometimes joins the packaging abbreviation and the weight ("V9 G").
    const sizes = [...name.matchAll(/(?<![\p{L}\d.,+-])v?(\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l))(?![\p{L}\d])/giu)];
    if (sizes.length !== 1) return r;
    const mass = parseRetailerQuantity(sizes[0][1]);
    if (mass?.unit !== "g" && mass?.unit !== "kg") return r;
    const kg = mass.unit === "g" ? mass.size / 1000 : mass.size;
    if (kg < 0.0005 || kg > 200) return r; // Same plausibility bounds as the crawler.

    const unit = parseUnit(r.unit);
    const measured = unit === "kg" && r.base_quantity === kg;
    if (!measured) {
      if (unit !== "kom" || r.unit_price_min !== price ||
          (r.base_quantity != null && r.base_quantity !== 1)) return r;
      if (r.quantity?.trim()) {
        const quantity = parseRetailerQuantity(r.quantity);
        if (quantity?.size !== 1 || (quantity.unit !== null && quantity.unit !== "kom")) return r;
      }
    }

    if (packKg !== undefined && packKg !== kg) conflictingMasses = true;
    packKg = kg;
    return measured ? r : { ...r, unit: "kg", base_quantity: kg, unit_price_min: price / kg };
  });
  if (packKg === undefined) return p;
  if (!conflictingMasses && parseUnit(p.unit) === "kom" &&
      (p.base_quantity == null || p.base_quantity === 1 || p.base_quantity === packKg)) {
    return { ...p, unit: "kg", base_quantity: packKg, chains };
  }
  return { ...p, chains };
}

// #1136: the crawler reads 500 mg of tablet strength as pack mass.
// The barcode record confirms 20 tablets for this EAN.
// https://usporedicijene.com/proizvod/paracetamol-pharmas-tablete-20x500-mg-3856016804821
function normalizeCatalogPack<T extends V2ProductRow & { chains?: V2ChainRow[] }>(p: T): T {
  if (p.ean !== "3856016804821") return p;
  const count = 20;
  return {
    ...p,
    name: "Paracetamol Pharmas tablete 500 mg",
    unit: "kom",
    base_quantity: count,
    quantity: `${count} kom`,
    chains: p.chains?.map((row) => ({
      ...row,
      unit: "kom",
      quantity: `${count} kom`,
      unit_price_min: row.min_price == null ? null : round4(row.min_price / count),
    })),
  };
}

/**
 * #1114 (Luna review of PR #1166, VERDICT FIX at head e394b2d1): the ONE
 * authoritative title a dry-paper roll count may be derived from. The
 * product-level name and a retailer row's own title can diverge — a catalog
 * title may omit the `nR` roll notation while the retailer row's title
 * carries it (the #1128 pattern). The most specific available title wins:
 * the FIRST chain row's name when present, else the product name. Callers
 * MUST pass this SAME title to mapProduct and to the per-chain offer
 * mapping, so the
 * product facts and the offer facts can never be normalized from different
 * titles (which would leave the product in litres while its offer turns
 * kom — inconsistent units).
 */
function dryPaperAuthoritativeTitle(p: V2ProductRow & { chains?: V2ChainRow[] }): string {
  const rowName = p.chains?.find((r) => typeof r.name === "string" && r.name !== "")?.name;
  return rowName ?? p.name ?? p.ean;
}

/**
 * Map a v2 product payload onto the Product contract.
 * Honesty rules (verified live 2026-12-06): products.name/brand/unit/quantity
 * are NULL until enrichment lands — the EAN is the real unique identifier and
 * is used as the display-name fallback; unknown unit/base_quantity stay null
 * (never fabricated). quantityLabel is rendered only when it is meaningful
 * (kom requires a positive integer count — live base_quantity for kom products
 * is unreliable, e.g. 0.018; weight/volume units render as-is).
 *
 * #1114 (Luna review of PR #1166): the dry-paper roll count is derived from
 * `authoritativeTitle` — the same title the per-chain offer mapping consumes
 * (dryPaperAuthoritativeTitle) — never from a second, possibly divergent
 * name. Omitted (list/sitemap paths carry no chain rows) → the product's own
 * name, the previous behaviour, is used.
 */
function mapProduct(
  p: V2ProductRow,
  authoritativeTitle?: string,
  /**
   * #1333 (RC3-T5b): true when the product's chain rows answered
   * `canonical_pack` — the API's published product facts are authoritative,
   * so the #1114 dry-paper roll derivation (a title-derived product fact)
   * is skipped for the product. Undefined/false → unchanged.
   */
  canonicalRows?: boolean,
): Product {
  const name = p.name ?? p.ean;
  // #1114: Eurospin publishes dry toilet-paper packs as litres (e.g. "150 L")
  // even when the title proves an n-roll pack. The title's explicit nR count
  // is the sold-pack fact, so normalize product facts to rolls before any UI
  // labels or comparisons can consume the bogus liquid fields.
  // #1333: skipped when the API answered canonical facts for the rows.
  const rollCount = canonicalRows ? null : dryPaperRollCount(authoritativeTitle ?? name);
  const unit = rollCount == null ? parseUnit(p.unit) : "kom";
  const baseQuantity = rollCount ?? (typeof p.base_quantity === "number" ? p.base_quantity : null);
  let quantityLabel: string | null = null;
  if (baseQuantity != null && unit != null) {
    if (unit !== "kom" || (Number.isInteger(baseQuantity) && baseQuantity > 0)) {
      quantityLabel = quantityLabelText(baseQuantity, unit);
    }
  }
  return {
    ean: p.ean,
    slug: slugify(name) || p.ean,
    name,
    displayName: typeof p.display_name === "string" ? p.display_name : undefined,
    nameSource: typeof p.name_source === "string" ? p.name_source : undefined,
    rawName: typeof p.raw_name === "string" ? p.raw_name : undefined,
    brand: p.brand ?? null,
    unit,
    baseQuantity,
    quantityLabel,
    retailerQuantity: p.quantity ?? null,
    sidrenaCijena: null, // filled by getProductDetail from reference_price
  };
}

// ── fixture helpers (fallback bodies — old fixture logic, kept verbatim) ─────

const round2 = (n: number) => Math.round(n * 100) / 100;
const round4 = (n: number) => Math.round(n * 10000) / 10000;

/** EUR per base unit (kg / l / kom) — the primary comparison number. */
function fixtureUnitPrice(packagePrice: number, product: Product): number {
  const base = product.baseQuantity;
  if (base == null) return packagePrice; // fixture data always sets it; guard for the nullable type
  const baseUnits = product.unit === "kom" ? base : base / 1000;
  return packagePrice / baseUnits;
}

/** Scaled effective price (special wins) of `product` at `store`, day index i. */
function priceAtIndex(
  product: Product,
  storeId: string,
  chainCode: string,
  i: number,
): { price: number; special: boolean } | null {
  const series = chainSeries(product.ean, chainCode);
  if (!series) return null;
  if (!storeCarries(storeId, product.ean)) return null;
  const eff = series.special[i] ?? series.mpc[i];
  return {
    price: round2(eff * storeFactor(storeId, product.ean.slice(0, 12))),
    special: series.special[i] != null,
  };
}

/** Monday (local noon ms) of the week containing `d`. */
function mondayOf(d: Date): Date {
  const m = new Date(d);
  const day = (m.getDay() + 6) % 7; // Mon=0
  m.setDate(m.getDate() - day);
  return m;
}

function fixtureTownInfo(townSlug: string): TownInfo {
  const stores = storesInTown(townSlug);
  const demo = (DEMO_TOWN_SLUGS as readonly string[]).includes(townSlug);
  const chainFreshness: ChainFreshness[] = CHAINS.filter((c) =>
    stores.some((s) => s.chainCode === c.code),
  ).map((c) => ({
    chainCode: c.code,
    lastDate: chainLastDate(c.code),
    stale: isStale(c.code),
  }));
  const dataDate =
    chainFreshness
      .map((f) => f.lastDate)
      .filter((d): d is string => d != null)
      .sort()
      .at(-1) ?? null;
  return {
    slug: townSlug,
    demo,
    hasData: stores.length > 0,
    dataDate,
    stores,
    chainFreshness,
  };
}

function fixtureFreshness(): DatasetFreshness {
  const chains: ChainFreshness[] = CHAINS.map((c) => ({
    chainCode: c.code,
    lastDate: chainLastDate(c.code),
    stale: isStale(c.code),
  }));
  const dataDate = chains.map((c) => c.lastDate).sort().at(-1) ?? null;
  // #314: this response IS the fixture fallback, so it flags itself (true).
  // The old module-global set is gone — no other function can poison it.
  return { mockMode: true, dataDate, chains };
}

/** Exported for unit tests (fixtureSearch is private to the fallback path;
 *  same convention as mapProduct). The fixture search surface folds query and
 *  product name/brand with the SAME fold() (lib/diacritics.ts) — review-727
 *  regression tests pin đ-query ↔ đ-product matching through it. */
export function fixtureSearch(query: string, townSlug: string, limit: number): SearchHit[] {
  const q = fold(query.trim());
  const stores = storesInTown(townSlug);
  const hits: { product: Product; score: number }[] = [];

  if (q) {
    for (const product of PRODUCTS) {
      const name = fold(product.name);
      const brand = fold(product.brand ?? "");
      let best = matchScore(name, q);
      if (best === Infinity) best = matchScore(brand, q);
      if (product.ean.startsWith(q.replace(/\D/g, "") || "\u0000") && /\d/.test(q)) best = Math.min(best, 1);
      if (best === Infinity) {
        // one-edit typo tolerance on name words
        const words = name.split(/[\s,.-]+/);
        if (words.some((w) => withinOneEdit(w, q))) best = 4;
      }
      if (best < Infinity) hits.push({ product, score: best });
    }
    hits.sort((a, b) => a.score - b.score || a.product.name.localeCompare(b.product.name, "hr"));
  } else {
    hits.push(...PRODUCTS.map((product) => ({ product, score: 9 })));
  }

  const result: SearchHit[] = [];
  for (const { product } of hits.slice(0, limit)) {
    let cheapest: CheapestOffer | null = null;
    let storeCount = 0;
    for (const store of stores) {
      const idx = chainLastIndex(store.chainCode);
      const p = priceAtIndex(product, store.id, store.chainCode, idx);
      if (!p) continue;
      storeCount++;
      if (!cheapest || p.price < cheapest.price) {
        cheapest = {
          price: p.price,
          regularPrice: round2(
            (chainSeries(product.ean, store.chainCode)!.mpc[idx]) *
              storeFactor(store.id, product.ean.slice(0, 12)),
          ),
          special: p.special,
          unitPrice: round4(fixtureUnitPrice(p.price, product)),
          unit: product.unit,
          chainCode: store.chainCode,
          storeName: store.name,
          date: chainLastDate(store.chainCode),
        };
      }
    }
    result.push({ product, cheapest, storeCount });
  }
  return result;
}

function fixtureProductDetail(ean: string, townSlug: string): ProductDetail | null {
  const product = productByEan(ean);
  if (!product) return null;
  const info = fixtureTownInfo(townSlug);
  const perChain: ChainTownPrices[] = [];

  for (const chain of CHAINS) {
    const chainStores = info.stores.filter((s) => s.chainCode === chain.code);
    if (chainStores.length === 0) continue;
    const idx = chainLastIndex(chain.code);
    let min = Infinity;
    let max = -Infinity;
    let minPrice: { price: number; special: boolean } | null = null;
    let carried = 0;
    for (const store of chainStores) {
      const p = priceAtIndex(product, store.id, chain.code, idx);
      if (!p) continue;
      carried++;
      if (p.price < min) min = p.price;
      if (p.price > max) max = p.price;
      if (!minPrice || p.price < minPrice.price) minPrice = p;
    }
    if (!minPrice) continue;
    perChain.push({
      chainCode: chain.code,
      // hr#1788 Luna FIX 3: the registry display name — the fallback offer
      // label source (never the raw code).
      chainName: chain.name,
      min,
      max,
      unitPriceAtMin: round4(fixtureUnitPrice(min, product)),
      special: minPrice.special,
      unit: product.unit,
      latestDate: chainLastDate(chain.code),
      stale: isStale(chain.code),
      storeCount: carried,
    });
  }
  perChain.sort((a, b) => a.min - b.min);

  // 30-day low across the town (per chain, window ends at that chain's newest day).
  let low30d: number | null = null;
  for (const store of info.stores) {
    const endIdx = chainLastIndex(store.chainCode);
    for (let i = Math.max(0, endIdx - 29); i <= endIdx; i++) {
      const p = priceAtIndex(product, store.id, store.chainCode, i);
      if (p && (low30d == null || p.price < low30d)) low30d = p.price;
    }
  }

  return {
    product,
    townHasData: info.hasData,
    dataDate: info.dataDate,
    perChain,
    low30d: low30d == null ? null : round2(low30d),
    chainFreshness: info.chainFreshness,
  };
}

const RANGE_DAYS: Record<HistoryRange, number> = {
  "30d": 30,
  "90d": 90,
  "1y": 365,
  all: HISTORY_DAYS,
};

function fixturePriceHistory(
  ean: string,
  townSlug: string,
  range: HistoryRange,
): PriceHistory {
  const product = productByEan(ean);
  if (!product) return { granularity: "day", series: [] };
  const info = fixtureTownInfo(townSlug);
  const days = RANGE_DAYS[range];
  const startIdx = Math.max(0, HISTORY_DAYS - days);
  const granularity: PriceHistory["granularity"] = days > 90 ? "week" : "day";

  // Shared Monday grid for weekly mode — identical for every chain, so a
  // chain missing a whole week renders a gap instead of shifting the axis.
  const mondays: number[] = [];
  const seenMondays = new Set<number>();
  if (granularity === "week") {
    for (let i = startIdx; i < HISTORY_DAYS; i++) {
      const key = noonMs(mondayOf(parseIsoNoon(HISTORY_DATES[i])));
      if (!seenMondays.has(key)) {
        seenMondays.add(key);
        mondays.push(key);
      }
    }
  }

  const series: HistorySeries[] = [];
  for (const chain of CHAINS) {
    const chainStores = info.stores.filter(
      (s) => s.chainCode === chain.code && storeCarries(s.id, ean),
    );
    if (chainStores.length === 0) continue;

    const daily: { t: number; v: number | null }[] = [];
    for (let i = startIdx; i < HISTORY_DAYS; i++) {
      let sum = 0;
      let n = 0;
      for (const store of chainStores) {
        const p = priceAtIndex(product, store.id, chain.code, i);
        if (p) {
          sum += p.price;
          n++;
        }
      }
      daily.push({
        t: noonMs(parseIsoNoon(HISTORY_DATES[i])),
        v: n > 0 ? round2(sum / n) : null,
      });
    }

    if (granularity === "week") {
      const buckets = new Map<number, { sum: number; n: number }>();
      for (const point of daily) {
        if (point.v == null) continue;
        const key = noonMs(mondayOf(new Date(point.t)));
        const b = buckets.get(key) ?? { sum: 0, n: 0 };
        b.sum += point.v;
        b.n += 1;
        buckets.set(key, b);
      }
      const weekly = mondays.map((t) => {
        const b = buckets.get(t);
        return { t, v: b ? round2(b.sum / b.n) : null };
      });
      series.push({ chainCode: chain.code, chainName: chain.name, color: chain.color, points: weekly });
    } else {
      series.push({ chainCode: chain.code, chainName: chain.name, color: chain.color, points: daily });
    }
  }
  return { granularity, series };
}

function fixtureBasket(townSlug: string, items: { ean: string; qty: number }[]): BasketPrices {
  const info = fixtureTownInfo(townSlug);
  const products = items
    .map((it) => ({ item: it, product: productByEan(it.ean) }))
    .filter((x): x is { item: (typeof items)[number]; product: Product } => x.product != null);

  const rows: BasketStoreRow[] = info.stores.map((store) => {
    const idx = chainLastIndex(store.chainCode);
    const cells = products.map(({ item, product }) => {
      const p = priceAtIndex(product, store.id, store.chainCode, idx);
      return {
        ean: product.ean,
        price: p ? round2(p.price * item.qty) : null,
        unitPrice: p ? round4(fixtureUnitPrice(p.price, product)) : null,
        special: p?.special ?? false,
        // hr#1433: the fixture dataset carries no per-item dates — honest
        // null, never a copy of the row's latestDate.
        date: null,
      };
    });
    const missingCount = cells.filter((c) => c.price == null).length;
    const complete = missingCount === 0 && cells.length > 0;
    return {
      store,
      chainCode: store.chainCode,
      complete,
      missingCount,
      total: complete ? round2(cells.reduce((s, c) => s + (c.price ?? 0), 0)) : null,
      cells,
      latestDate: chainLastDate(store.chainCode),
      stale: isStale(store.chainCode),
    };
  });

  // Complete baskets first (cheapest total first); incomplete never compete.
  rows.sort((a, b) => {
    if (a.complete !== b.complete) return a.complete ? -1 : 1;
    if (a.complete && b.complete) return (a.total ?? 0) - (b.total ?? 0);
    return a.missingCount - b.missingCount || a.store.name.localeCompare(b.store.name, "hr");
  });

  const dataDate =
    rows.map((r) => r.latestDate).filter((d): d is string => d != null).sort().at(-1) ?? null;
  return { rows, dataDate, townHasData: info.hasData };
}

// ── town info ────────────────────────────────────────────────────────────────

/**
 * Issue #315 (upstream #130): the radius the plan endpoint widens to for
 * storeless towns. Mirrors PLAN_WIDEN_RADIUS_KM in fork/service/routers/v2.py
 * — keep the two in sync; the widening call below uses this value.
 */
const PLAN_WIDEN_RADIUS_KM = 15;

/**
 * Issue #829: store_type values that never price a grocery basket — newsstand
 * kiosks and petrol-station post offices. A town whose imported stores are ALL
 * of these types has rows but no usable grocery coverage, yet the #315 gate
 * (`stores.length === 0`) never widened it, so GOAL F2's "never an empty page"
 * failed for thin-coverage towns. Conservative DENYLIST: any store_type not
 * listed here — including unknown/null — counts as usable, so a widening is
 * never fabricated from an unclassified row. This set is the issue's proposed
 * default; the owner may refine it (issue #829).
 */
const NON_GROCERY_STORE_TYPES = new Set(["kiosk", "benzinska_postaja"]);

/**
 * WIRED (live): GET /v2/towns/{slug}/stores/ + GET /v2/freshness/.
 * Only IMPORTED stores (present in public.stores, price-capable) are listed —
 * city-mapped-only stores (v2 `imported: false`; 307 of Zagreb's 351) have no
 * price rows and would contradict getBasketPrices if counted.
 * chainFreshness/dataDate come from GLOBAL freshness (v2 has no town-scoped
 * freshness — caveat documented in web-wire-report.md).
 * Fallback: fixtures, LOUD. 404 (town not in registry): honest empty.
 *
 * Issue #315 (storeless towns) + #829 (thin-coverage towns): when the town has
 * NO usable grocery coverage — an empty imported list, or one whose every row
 * is a non-grocery store_type (kiosk / benzinska_postaja) — GET
 * /v2/stores/?town=<slug>&radius_km=15 is consumed. Its #130 geospatial
 * fallback fires only for genuinely unmapped towns (source "town_radius");
 * those rows are adopted so a town without usable stores lists nearby real
 * stores instead of an absence claim (hasData then follows the widened list).
 * The widening fetch is best-effort: any failure (e.g. 422 for a town without
 * coordinates) leaves the honest empty shape — fixtures are for API failures,
 * and a failed widening never flags the response mockMode (#314: no shared
 * state to touch). A town that 404s (soft-404) throws ApiNotFound from the
 * town-list fetch ABOVE this gate, so it never widens — the "town row
 * resolved" guard is structural. The widening radius stays at
 * PLAN_WIDEN_RADIUS_KM (15), within the server's PLAN_WIDEN_RADIUS_MAX_KM (30)
 * cap. A prerender-boundary rejection still propagates (#256).
 */
export async function getTownInfo(townSlug: string): Promise<TownInfoResult> {
  try {
    const storesData = (await cached(
      `town:${townSlug}:stores`,
      60_000,
      () => fetchV2(`/towns/${encodeURIComponent(townSlug)}/stores/`, { limit: 500 }),
    )) as { stores: V2TownStore[] };
    // #984 (S2): do NOT block town info on /v2/freshness/. That endpoint is a
    // slow on-the-fly rollup (measured 10–15 s against the demo API, past the
    // 8 s per-request fetch timeout) and getTownInfo previously awaited it
    // INLINE, so every cold product-detail render in a town — the Split coffee
    // card in shard3:S40 (#984) — hung on it while the App Router showed the
    // loading.tsx fallback ("Učitavanje cijena…") with no heading. Freshness
    // only feeds the SECONDARY per-town date badge + chain staleness here;
    // `hasData` and the store list come from the fast stores call above. Read
    // a freshness entry ONLY if one is already cached (getFreshness warms this
    // same key with a 600 s TTL); never fire a blocking request for it. When
    // it is absent the page shows the honest "—" placeholder it already has.
    let fresh: V2Freshness | null = null;
    const cachedFresh = cache.get("freshness") as
      | { value: unknown; expires: number }
      | undefined;
    if (cachedFresh) {
      // cacheComponents: the expiry check below reads Date.now(); mark THAT
      // as request-time I/O so a prerender defers instead of erroring (#256),
      // the same contract cached() upholds. The io() call is GUARDED to run
      // only when the expiry check actually executes (#1020 review): an
      // unconditional io() here would defer/fail the fast cache-only read
      // during prerender and undermine the #984 loading fix. A cache miss
      // reads no clock — no boundary needed, no request fired.
      await io();
      if (cachedFresh.expires > Date.now()) {
        fresh = cachedFresh.value as V2Freshness;
      }
    }
    let stores: Store[] = storesData.stores
      .filter((s) => s.imported)
      .map((s) => ({
        id: `${s.chain_code}:${s.store_code}`,
        chainCode: s.chain_code,
        // public.stores carries NO name column — the address is the honest
        // identifier; never invent a store name.
        name: s.address ?? `${s.chain_name ?? s.chain_code} ${s.store_code}`,
        address: s.address ?? "",
        townSlug,
      }));
    // Issue #315 + #829: town with NO usable grocery coverage → consume the
    // radius-widened store list. Usability is measured on the RAW rows (the
    // mapped Store[] above carries no store_type): widen when no imported row
    // has a grocery-capable store_type. The #315 empty-list case is a subset
    // (0 imported rows → 0 usable → widen); an all-kiosk/all-petrol town now
    // widens too instead of claiming coverage it does not have.
    const hasUsableGrocery = storesData.stores.some(
      (s) =>
        s.imported &&
        !NON_GROCERY_STORE_TYPES.has((s.store_type ?? "").toLowerCase()),
    );
    if (!hasUsableGrocery) {
      try {
        const wide = (await cached(
          `town:${townSlug}:radius`,
          60_000,
          () =>
            fetchV2("/stores/", {
              town: townSlug,
              radius_km: PLAN_WIDEN_RADIUS_KM,
              limit: 500,
            }),
        )) as V2StoresByTown;
        // Adopt ONLY the genuine #130 fallback rows (source "town_radius"):
        // "store_town" here would mean mapping rows exist — either none
        // survived the imported filter (#315) or all are non-grocery
        // (#829 thin coverage) — an honest empty, not a widening. The server's
        // geospatial fallback only fires for zero-mapping-row towns, so a
        // thin-coverage town keeps its honest rows until the API widens that
        // fallback (candidate follow-up issue; see radius-usability-829-report).
        if (wide.source === "town_radius" && Array.isArray(wide.stores) && wide.stores.length > 0) {
          stores = wide.stores.map((s) => ({
            id: `${s.chain_code}:${s.store_code}`,
            chainCode: s.chain_code,
            name: s.address ?? `${s.chain_name ?? s.chain_code} ${s.store_code}`,
            address: s.address ?? "",
            townSlug,
          }));
        }
      } catch (e) {
        // #256: a prerender-boundary rejection is "defer to request time",
        // never a data failure — it must propagate like every other io()/
        // fetch() rejection in this file.
        if (isPrerenderRejection(e)) throw e;
        // Any other failure (network/5xx/429/422): the town list itself
        // answered; the widening is best-effort, so keep the honest empty
        // shape. No fixtures — the response flags mockMode:false (#314).
      }
    }
    const presentChains = new Set(stores.map((s) => s.chainCode));
    // #984: freshness is cache-only here (see above) — with no cached entry
    // the chain-staleness list is honestly empty and dataDate stays null
    // (the page already renders "—" for an unknown date).
    const chainFreshness: ChainFreshness[] = (fresh?.chains ?? [])
      .filter((c) => presentChains.has(c.chain))
      .map((c) => ({
        chainCode: c.chain,
        lastDate: c.latest_price_date,
        // "unknown ≠ stale": a chain that never published is not stale.
        stale: c.stale_days != null && c.stale_days > STALE_DAYS,
      }));
    const dataDate =
      chainFreshness
        .map((f) => f.lastDate)
        .filter((d): d is string => d != null)
        .sort()
        .at(-1) ?? null;
    return {
      slug: townSlug,
      demo: false, // live registry towns are real
      hasData: stores.length > 0,
      dataDate,
      stores,
      chainFreshness,
      // #314: served live — this response says so itself.
      mockMode: false,
    };
  } catch (e) {
    // #256: io()/fetch() rejections at the prerender boundary defer to request
    // time — they are NOT data failures, so they must not flag this response
    // mockMode (#314: there is no shared state to poison any more; one
    // prerender-time false positive showed the DEMO PODACI banner on every
    // page, #256).
    if (isPrerenderRejection(e)) throw e;
    if (e instanceof ApiNotFound) {
      return {
        slug: townSlug,
        demo: false,
        hasData: false,
        dataDate: null,
        stores: [],
        chainFreshness: [],
        mockMode: false,
      };
    }
    // #284: production never serves fixtures — the honest unknown shape (same
    // as the ApiNotFound branch above: demo:false, no stores claimed, no
    // date claimed) is the only outage path, and it flags itself mockMode
    // false (#314) so the DEMO banner never fires in production.
    // #1288 (S2): this shape is an honest UNKNOWN, not a definitive absence —
    // the town-stores answer FAILED (network/5xx), so presenceUnknown:true
    // tells consumers (the product page's banner gate) never to turn it into
    // a "town has no data" claim while real prices may still render. The
    // ApiNotFound branch above stays UNFLAGGED: a 404 is a definitive
    // "town not in the registry" answer, and the genuine store-less town
    // keeps the unflagged shape so its absence banner still fires (#208).
    if (!fixturesAllowed()) {
      return {
        slug: townSlug,
        demo: false,
        hasData: false,
        presenceUnknown: true,
        dataDate: null,
        stores: [],
        chainFreshness: [],
        mockMode: false,
      };
    }
    // #314: THIS response is the fixture fallback — it flags itself, loudly
    // and only for itself (no shared module state).
    // #1288 (Luna FIX on PR #1291): the stores answer FAILED to reach this
    // fallback — whatever the fixture body claims (even hasData:false for a
    // town the fixture dataset does not cover), town presence is UNKNOWN,
    // never a definitive absence. Flag it exactly like the production
    // honest-empty branch above: the product page's banner gate must not turn
    // an outage into a "town has no data" claim. The definitive-empty shapes
    // (ApiNotFound branch above, and the genuine zero-store answer inside the
    // try) stay UNFLAGGED — the #208 true-absence contract.
    return { ...fixtureTownInfo(townSlug), presenceUnknown: true, mockMode: true };
  }
}

// ── dataset freshness (shown on every page) ─────────────────────────────────

/** #1351: the honest empty V2Freshness shape the negative cache stores while
 *  /v2/freshness/ is down. getFreshness maps it to {mockMode:false,
 *  dataDate:null, chains:[]} (FreshnessBar shows "—"); getTownInfo's
 *  cache-only read treats it as `fresh?.chains ?? []` → the same honest
 *  unknown as having no entry at all. A later success overwrites it. */
const HONEST_EMPTY_FRESHNESS: V2Freshness = {
  generated_at: null,
  latest_price_date: null,
  chains: [],
};

/**
 * WIRED (live): GET /v2/freshness/ — {chain, chain_name, latest_price_date,
 * stale_days} per chain (the trimmed shape; v_chain_freshness does not exist).
 * Freshness is infrastructure: ANY REAL failure (even 4xx) falls back to
 * fixtures LOUD, because a silently-stripped date badge would hide degradation
 * on every page. EXCEPTION (#256): an io()/fetch() rejection at the prerender
 * boundary is "defer to request time", not a failure — it rethrows instead of
 * falling back, so a healthy API never bakes the DEMO PODACI banner into the
 * prerender. mockMode is PER-RESPONSE (#314): true only while THIS call
 * serves fixtures — never a shared global set (one user's failed fetch used
 * to poison it for everyone). Self-heals: the next successful call reports
 * false.
 */
export async function getFreshness(): Promise<DatasetFreshness> {
  try {
    // #1351: freshness never blocks a page. The fetch is bounded at 1.5 s
    // (NOT the shared 8 s FETCH_TIMEOUT_MS), and in PRODUCTION a failure
    // stores the honest empty shape for 60 s (negative cache) so repeat
    // calls within the window are served instantly instead of re-waiting
    // the timeout; a later success replaces the stored shape. Fixtures mode
    // keeps its loud per-call fallback (#284/#314): the negative cache is
    // production-only, so a dev/test failure never masks a healthy re-fetch.
    const prod = !fixturesAllowed();
    const d = (await cached(
      "freshness",
      600_000,
      () => fetchV2("/freshness/", undefined, INTERACTIVE_429, FRESHNESS_TIMEOUT_MS),
      undefined,
      prod ? FRESHNESS_NEGATIVE_TTL_MS : undefined,
      prod ? HONEST_EMPTY_FRESHNESS : undefined,
    )) as V2Freshness;
    return {
      // #314: served live — this response says so itself (per-response flag,
      // no shared state; a stale global can no longer stick across users).
      mockMode: false,
      dataDate: d.latest_price_date,
      chains: d.chains.map((c) => ({
        chainCode: c.chain,
        lastDate: c.latest_price_date,
        stale: c.stale_days != null && c.stale_days > STALE_DAYS,
      })),
    };
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    // #284: production never serves fixtures — honest unknown shape instead:
    // no date claimed (null → FreshnessBar shows "—"), no chains claimed, and
    // mockMode false so the DEMO banner never fires.
    if (!fixturesAllowed()) {
      return { mockMode: false, dataDate: null, chains: [] };
    }
    // #314: THIS response is the fixture fallback — fixtureFreshness() flags
    // itself mockMode:true, loudly and only for itself.
    return fixtureFreshness();
  }
}

/**
 * WIRED (live): GET /v2/chains/ returns codes + display names (verified).
 * GAP: the API serves no colors — CHAIN_COLORS is a local branding registry
 * (placeholder hues for boso/ntl). Fixture chains remain the fallback.
 * #314: the returned list carries its OWN mockMode (per-response flag).
 */
export async function listChains(): Promise<WithMockMode<Chain>> {
  try {
    const d = (await cached("chains", 600_000, () => fetchV2("/chains/"))) as {
      chains: { code: string; name: string }[];
    };
    return Object.assign(
      d.chains.map((c) => ({ code: c.code, name: c.name, color: chainColor(c.code) })),
      { mockMode: false },
    );
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    // Registry is infrastructure — any failure falls back LOUD.
    // #284: production never serves fixture CHAINS. Honest empty list (the
    // registry drives chain badges; an empty list renders without claiming
    // chains), flagged mockMode:false (#314).
    if (!fixturesAllowed()) return Object.assign([], { mockMode: false });
    // #314: THIS response is the fixture fallback — copy the shared fixture
    // array before flagging it, so the flag lives on this response only.
    return Object.assign([...CHAINS], { mockMode: true });
  }
}

/**
 * WIRED (live): GET /products/list/ — keyset pagination (cursor/limit ≤ 1000).
 * With `limit` ≤ 1000: a single page (home page path, 1 request). Without:
 * the FULL catalog walk — terminates on the server's has_more=false since
 * #428 (the old 300-page cap is gone; SAFETY_CAP=2000 pages only guarantees
 * termination). Catalog measured 2026-12-07: ~601k–700k products — the
 * earlier "171 pages / 170,688" and "~122 pages / 121k" figures were stale
 * pre-#428 measurements. 10-min in-process cache, used by the sitemap.
 * Deduped by EAN. Fallback: fixtures, LOUD.
 * GAP: no total-count endpoint — the UI cannot honestly say "of N products".
 * #314: the returned list carries its OWN mockMode (per-response flag).
 */
async function listProductsUncached(
  opts: { limit?: number } = {},
): Promise<WithMockMode<Product>> {
  try {
    if (opts.limit != null && opts.limit <= 1000) {
      const d = (await fetchV2("/products/list/", {
        cursor: 0,
        limit: opts.limit,
      })) as V2ProductsList;
      return Object.assign(d.products.map((p) => mapProduct(normalizeCatalogPack(p))), { mockMode: false });
    }
    const all = await cached("products:full", 600_000, fetchFullCatalog);
    // #314: flag a fresh array (the cached catalog stays unflagged shared
    // state; slice/copy keeps the flag on THIS response only).
    const result = opts.limit != null ? all.slice(0, opts.limit) : [...all];
    return Object.assign(result, { mockMode: false });
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    // #284: production never serves fixture PRODUCTS (fabricated prices under
    // real chain names). Honest empty list — the home page renders its
    // existing "Nema podataka." state and the sitemap publishes only the home
    // entry (#192: its FIXTURE_EANS check inspects the products themselves,
    // so this honest empty stays race-proof), flagged mockMode:false (#314).
    if (!fixturesAllowed()) return Object.assign([], { mockMode: false });
    // #314: THIS response is the fixture fallback — copy before flagging.
    return Object.assign([...PRODUCTS], { mockMode: true });
  }
}

// #316 (S2, audit-frontier): React cache() dedupes identical calls within one
// server-render scope (one request). PURE wrapper — signature, return type,
// error handling and mock-mode behavior are unchanged; with no render scope
// (client components, event handlers, route handlers, sitemap) it is a
// pass-through, so nothing memoizes across requests. Caveat (React 19
// server build): OBJECT arguments dedupe by REFERENCE identity (WeakMap), so
// two separate `{ limit: 60 }` literals do NOT collapse — a cross-request
// TTL cache for the home-page listProducts call is a separate follow-up.
export const listProducts = reactCache(listProductsUncached);

async function fetchFullCatalog(): Promise<Product[]> {
  const out: Product[] = [];
  const seen = new Set<string>();
  let cursor = 0;
  // #428: the walk terminates on the server's has_more=false — there is NO
  // fixed page count. The old `page < 300` guard capped the walk at 300 ×
  // 1000 = 300k products while the live catalog holds ~601k–700k (measured
  // 2026-12-07), hiding the remainder from the sitemap. SAFETY_CAP exists
  // purely to guarantee termination against a buggy server cursor that never
  // clears has_more: 2000 pages × 1000 = 2M products, far above any real
  // catalog, so it can never truncate one. Cursor is strictly increasing
  // server-side (verified).
  const SAFETY_CAP = 2000;
  for (let page = 0; page < SAFETY_CAP; page++) {
    // #324: the sitemap's background catalog walk is the ONLY non-interactive
    // caller — it keeps the generous 429 policy (waiting out the rate limit
    // beats latency here). Every page-render path uses the interactive cap.
    const d = (await fetchV2(
      "/products/list/",
      { cursor, limit: 1000 },
      BATCH_429,
    )) as V2ProductsList;
    for (const p of d.products) {
      if (seen.has(p.ean)) continue;
      seen.add(p.ean);
      out.push(mapProduct(normalizeCatalogPack(p)));
    }
    if (!d.has_more || d.next_cursor == null) break;
    cursor = d.next_cursor;
  }
  return out;
}

/**
 * #843 / Luna review of PR #854 (FIX, strict pass): normalise the search
 * envelope's `degraded` flag. The API is only pinned to send a boolean
 * today; a live response could otherwise carry malformed wire values such as
 * `degraded: "false "` or `"0"`, which the earlier fail-safe-truthy rule
 * treated as degraded and surfaced as a misleading partial-results warning.
 * STRICT rule: degraded ONLY when the value is the boolean true, or the
 * string "true" (trimmed, case-insensitive) — the documented wire variant.
 * Everything else (false, "false", "0", "false ", 1, "yes", null, undefined,
 * "") is NOT degraded.
 */
const isDegraded = (v: unknown): boolean => v === true || (typeof v === "string" && v.trim().toLowerCase() === "true");

// ── product search ───────────────────────────────────────────────────────────

// #921: search results go through the shared TTL cache. Prices change at
// most daily; 5 minutes absorbs repeated popular town+query lookups (the
// issue's hit-rate target) while bounding staleness well inside any price
// update cycle. ONLY successful live results are cached — the fixture
// fallback below stays outside cached() so a recovered API is never masked
// by a cached mockMode:true entry (the #314 self-healing property).
const SEARCH_CACHE_TTL_MS = 300_000;

/**
 * #1221: how many retrieval WINDOW slots the explicit-multipack fan-out may
 * use — never the whole main window. Measured shape (Đakovo "vlažne maramice
 * 5x52", g1221-djakovo-5x52.json): the token answer is a short ranked list
 * (both Pampers 5×52 packs at positions 1-2, then trigram noise), so a
 * bounded window retrieves the pack candidates without spending the shopper's
 * shelf on noise.
 */
const SEARCH_FAN_OUT_WINDOW = 24;

/**
 * WIRED (live): GET /v2/search/?q=&town=&limit= — typo/diacritic tolerance is
 * server-side (pg_trgm + fuzzy). NOTE: v2 search matches name/brand only —
 * EAN queries are NOT supported upstream (verified: search?q=<EAN> returns []
 * even for EANs with prices).
 *
 * #923 (data truth): a town-scoped request that 404s (the API does not know
 * the town) is NEVER retried without town silently — national prices would
 * render as local. Instead:
 *   - default: the town-scoped failure stays VISIBLE — an honest empty list
 *     flagged degraded:true / degradedReason:"town_unresolved";
 *   - explicit opt-in (options.allowNationalFallback, paired with a
 *     user-visible "wider search" affordance): the search IS retried without
 *     town, and the result carries degraded:true / "national_fallback" so
 *     the UI labels the prices national, never local. rev-939 S3-c: if the
 *     town-less retry ITSELF 404s, the town_unresolved context is kept (the
 *     honest answer is "town prices unavailable and the wider search found
 *     nothing either") — never a plain degraded:false empty.
 *
 * The API's own data-truth metadata is carried through (#923 items 1/4):
 * `degraded` (upstream cjena-hr#822 — the API's internal statement_timeout;
 * an empty list under this flag is a TIMEOUT, never a "no results" claim,
 * #923 item 3) and the town price-scope provenance `store_source` /
 * `radius_km` / `radius_widened` (upstream cjena-hr#607). See SearchMeta.
 * rev-939 S3-b: EVERY applicable degraded reason rides along on
 * `degradedReasons` (a response both `degraded:true` and `town_radius`
 * surfaces both caveats); `degradedReason` stays the primary (first).
 *
 * CheapestOffer regularPrice/special/storeName are null on live data (v2
 * chain rows carry none of them); unit comes from the chain row (real).
 * storeCount sums n_stores across ALL chain rows, including rows whose price
 * is unusable (#1159): a chain's store presence is counted even when its row
 * cannot become an offer (the offer stays unavailable — #1112). Chains have
 * disjoint stores, so no double counting. Fallback: fixtures, LOUD.
 * #314: the returned list carries its OWN mockMode (per-response flag) — a
 * failing search flags THIS response, never a shared global.
 * #843: the returned list ALSO carries the API envelope's `degraded` flag
 * (crawler #150 / #822) as `degraded: true` when the search timed out and
 * fell back — the list is then capped/partial. Normal responses carry
 * `degraded: false`; fixture fallbacks leave it absent (mockMode already
 * flags those). Luna FIX (#843 / PR #854): the flag is normalised through
 * isDegraded() — STRICT rule: only the boolean true or the string "true"
 * (trimmed, case-insensitive) count as degraded; malformed values such as
 * "false " or "0" are not degraded.
 *
 * #957: dialectal query synonyms are expanded HERE, at the data boundary
 * that forms the API query (lib/search-relevance.ts expandQuerySynonyms):
 * the exact folded query "sveska" (Osijek dialect for notebook) is searched
 * as the catalog's own term "biljeznica", because the trigram index cannot
 * bridge the dialect word to the catalog's "BILJEŽNICA" names (measured
 * 2026-12-09: "sveska" returned soup/pork/cap hits and ZERO notebooks).
 * Every consumer (/pretraga, mission keywords, categories) gets this
 * consistently; all other queries pass through with the user's text
 * untouched. The fixture fallback searches the same expanded term.
 *
 * #921: the live path is cached per (town, limit, query) — the town is part
 * of the key so a cached Đakovo result is NEVER served for Zagreb.
 *
 * strictTownMatch (fuzzy=false) + degraded: NOT an outage (Luna FIX on PR
 * #991). A degraded 200 still carries valid, real offers in the partial
 * list, so the products are KEPT and the envelope's degraded flag rides on
 * the result (normalised through isDegraded(), same #843 rule) for the
 * caller to surface as a partial-results warning. The earlier rule threw
 * ApiUnavailable(503) on a degraded answer, discarding valid products.
 * Degraded results are also not cached (#996 predicate), so the next call
 * retries live. A real outage (fetch/HTTP failure) still throws — see catch.
 *
 * #1124 (S2, family trial 2026-12-10): a town-scoped search that answers
 * 200 `degraded:true` with an EMPTY product list (the server's statement
 * timeout fired in BOTH match modes — measured: q=kava town=zagreb, 4.01 s,
 * 3/3 probes) is no longer a zero-card dead end FOR CONSUMERS THAT OPT IN
 * (`options.allowWiderOnTimeout`; /pretraga only — it renders the national
 * label): the builder fires ONE town-less wider retry (the same query the
 * scope=national opt-in runs) and, when it returns HEALTHY products (a
 * wider response that is ITSELF degraded is NOT promoted — Luna review of
 * PR #1188), serves them flagged national_fallback + api_timeout — real
 * offers, labelled NATIONAL, every town-local claim dropped (#923's
 * data-truth rule preserved: never silent, never local). Consumers that
 * would render prices as local keep the honest town-scoped behaviour.
 * Guards: strictTownMatch keeps the town scope; partial degraded lists keep
 * their products untouched (PR #991); a failing, empty, or degraded wider
 * retry falls through to the honest degraded-empty answer. The result stays
 * degraded, so #996 never caches it.
 *
 */

/**
 * #1214 (Luna FIX on PR #1250): the ONE predicate that decides whether a
 * chain row is a PRICED row — the same validated-offer data the wider-retry
 * trigger counts AND the `cheapest` mapper builds from. A row is priced only
 * when it can produce a real, renderable offer:
 *  - the price passes #1112's `isUsableRetailPrice` (a number, FINITE — a
 *    `1e400` wire literal parses to Infinity, non-finite prices render no
 *    usable figure — and POSITIVE: €0 / negative, nobody can buy at it);
 *  - price_date is present AND a REAL ISO calendar date — the repo's
 *    canonical date validator `isIsoCalendarDate` (lib/price-provenance.ts,
 *    leap-year aware), the same guard the offer path's date consumers
 *    (ageDays staleness, formatDayMonth) assume. Luna round 3 on PR #1250:
 *    the trigger used to accept any non-null date string, so an invalid date
 *    ("not-a-date", "", "2026-02-30") counted as priced while the mapper
 *    could never turn the row into an offer — the retry fired on a row that
 *    produced nothing and the user was left with zero priced cards.
 * The trigger used to re-check min_price/price_date nullity inline; that
 * inline copy could count a row producing NO priced card and suppress the
 * recovery retry exactly when the page needed it (this finding). One
 * predicate, three call sites (the trigger, the #1131 chainCodes loop, the
 * `cheapest` loop), zero drift.
 */
function chainRowHasUsablePrice(r: V2ChainRow): boolean {
  return (
    isUsableRetailPrice(r.min_price) &&
    r.price_date != null &&
    isIsoCalendarDate(r.price_date)
  );
}

export async function searchProducts(
  query: string,
  townSlug: string,
  limit = 24,
  options?: {
    strictTownMatch?: true;
    allowNationalFallback?: boolean;
    /**
     * #1124: on the degraded-EMPTY town dead end (the town-scoped search
     * answered 200 `degraded:true` with ZERO products — the server's
     * statement timeout fired in both match modes), fire ONE wider town-less
     * retry and serve its products flagged national_fallback + api_timeout.
     * OPT-IN per consumer, same philosophy as #923's allowNationalFallback:
     * only callers that SURFACE the national label (/pretraga renders the
     * #923 national notice and drops every town-local claim) may take it —
     * consumers that would render the prices as local (staples tiles,
     * missions, categories, cheaper-alternative) must stay town-scoped and
     * keep their honest no-price state.
     */
    allowWiderOnTimeout?: boolean;
  },
): Promise<SearchResult> {
  const q = expandQuerySynonyms(query.trim());
  if (!q)
    return Object.assign([], {
      // v2 requires q ≥ 1 char; empty query → honest empty, no fixtures.
      mockMode: false,
      degraded: false,
      degradedReason: null,
      degradedReasons: [] as SearchDegradedReason[],
      townScoped: false,
      storeSource: null,
      radiusKm: null,
      radiusWidened: false,
    }); // #314: nothing fetched, nothing synthetic.
  const cappedLimit = Math.min(limit, 100);
  // hr#1757: the web stopped deciding — the API's own order renders
  // verbatim, so the candidate pool IS the output window.
  const candidateLimit = cappedLimit;
  // Only the invocation whose loader produced the returned array can claim
  // freshness. A refresh may run while this caller receives an older array.
  let freshHitsForCount: SearchHit[] | undefined;
  try {
    // #921: cached() handles io(), TTL, LRU eviction and in-flight dedupe.
    // The unknown-town retry (404 → national) happens INSIDE the cached
    // builder, so its outcome is cached under the same town-scoped key.
    // #923: the builder ALSO carries the API's data-truth metadata (degraded
    // reasons, town scope, store source, radius) through the cache, so a
    // cached result keeps its caveats; a degraded result is NOT cached (#996).
    // #991/strictTownMatch: the exact-match (barcode) search uses its own
    // cache-key suffix, so a fuzzy-cached result is never served for an
    // exact-match query.
    const result = await cached(
      `search:${townSlug}:${cappedLimit}:${q}${options?.strictTownMatch ? ":strict" : ""}`,
      SEARCH_CACHE_TTL_MS,
      async () => {
        let data: V2Search;
        let nationalFallback = false;
        try {
          // #1135: SEARCH_TRANSIENT — one bounded retry each for a network
          // hiccup and a transient 5xx, so a single blip does not become the
          // shopper-visible outage banner (issue #1135).
          data = (await fetchV2(
            "/search/",
            {
              q,
              town: townSlug,
              limit: candidateLimit,
              ...(options?.strictTownMatch ? { fuzzy: "false" } : {}),
            },
            SEARCH_TRANSIENT,
          )) as V2Search;
        } catch (e) {
          // #991: strictTownMatch never retries without town — an exact-match
          // search must stay town-scoped, so any error (including ApiNotFound)
          // propagates.
          if (options?.strictTownMatch) throw e;
          if (!(e instanceof ApiNotFound)) throw e;
          // #923: only a 404 is a town-scope failure. 400/422 are query-side
          // answers ("nothing here" for THIS query) — they fall through to the
          // honest-empty handling below, never to a town-less retry.
          if (e.status !== 404) throw e;
          if (!options?.allowNationalFallback) {
            // #923: NEVER retry without town silently. The town-scoped failure
            // stays visible: honest empty + degraded flag; the UI renders this
            // as "town prices unavailable", not as national prices.
            return {
              hits: [] as SearchHit[],
              degraded: true,
              degradedReason: "town_unresolved" as const,
              degradedReasons: ["town_unresolved"] as SearchDegradedReason[],
              townScoped: false,
              storeSource: null,
              radiusKm: null,
              radiusWidened: false,
            };
          }
          // #923: explicit opt-in — the caller offered a visible "wider search"
          // affordance and the user took it. The retry happens, and the result
          // carries the degraded flag so the UI can label the prices national.
          try {
            // #1135: same transient tolerance as the town-scoped call above.
            data = (await fetchV2(
              "/search/",
              { q, limit: candidateLimit },
              SEARCH_TRANSIENT,
            )) as V2Search;
          } catch (retryErr) {
            // rev-939 S3-c: if the town-less retry ITSELF 404s, the ApiNotFound
            // must not lose the town_unresolved context — propagating it would
            // render a plain degraded:false empty ("nothing here"), erasing the
            // fact that the town was never resolved. Keep the town_unresolved
            // flag: the honest answer is "town prices unavailable, and the
            // wider search found nothing either". Any other failure (400/422
            // query-side, outage) keeps the existing propagation.
            if (retryErr instanceof ApiNotFound && retryErr.status === 404) {
              return {
                hits: [] as SearchHit[],
                degraded: true,
                degradedReason: "town_unresolved" as const,
                degradedReasons: ["town_unresolved"] as SearchDegradedReason[],
                townScoped: false,
                storeSource: null,
                radiusKm: null,
                radiusWidened: false,
              };
            }
            throw retryErr;
          }
          nationalFallback = true;
        }
        // #1124 (S2, family trial 2026-12-10 N36/D17): the town-scoped dead
        // end. Measured live 2026-12-10: /v2/search/?q=kava&town=zagreb took
        // 4.01 s and answered HTTP 200 `degraded:true` with ZERO products —
        // the server's lexical scan blew its statement_timeout (2 s) AND the
        // fuzzy retry blew it too (QueryCanceledError in BOTH match modes),
        // so the API served an empty list under the timeout flag. The page
        // then rendered the timeout notices with zero priced cards while the
        // TOWN-LESS search for the SAME query returned 24 priced products in
        // 0.86 s (no store-scope join). The town-scoped failure is
        // DETERMINISTIC (3/3 probes identical), so retrying the same request
        // (#1135's transient budget) cannot help — the only in-request
        // recovery left is the wider, town-less query, which is exactly what
        // the explicit scope=national opt-in (#923) already does.
        //
        // #1124 fires that wider retry AUTOMATICALLY for consumers that opt
        // in with `allowWiderOnTimeout` (/pretraga only — it renders the
        // #923 national notice and drops every town-local claim), but NEVER
        // silently: the result carries national_fallback, so the UI shows
        // the national notice ("ovo su NACIONALNE cijene, a ne cijene za
        // mjesto …") and every town-local claim (townScoped, "Cijene za
        // grad …", the "u {gradu}" suffix) is dropped — #923's actual rule
        // (national prices must never render as LOCAL) is preserved, and
        // the shopper gets real, clearly-labelled offers instead of an
        // empty page. Consumers that would render prices as local (staples
        // tiles, missions, categories) do NOT opt in and keep their honest
        // town-scoped behaviour.
        // Guards: strictTownMatch (barcode/exact search stays town-scoped,
        // PR #991); a degraded response that still carries PARTIAL products
        // keeps them untouched (Luna FIX on PR #991 — the dead end is zero
        // rows, not partial rows); a wider retry that itself fails, comes
        // back empty, OR IS ITSELF DEGRADED falls through to the honest
        // degraded-empty answer below (never fabricated, never a false
        // "no results", never a partial list promoted as complete — Luna
        // review of PR #1188). The result stays degraded:true, so the #996
        // cache predicate refuses to cache it — the next search retries
        // live (self-healing).
        const townApiTimedOut = isDegraded(data.degraded);
        // #1214 (S2, family trial 2026-12-10b A03/D17-brasno): the dead end
        // is ZERO PRICED rows, not zero rows. The #1124 trigger counted
        // products, so a degraded town answer whose rows all lack a usable
        // price (every chain row unpriced — the #1131 "not a carrier"
        // condition) never fired the wider retry: the page rendered the
        // timeout notices with zero priced cards, the same shopper-visible
        // dead end as the #1124 empty shape. A row without a price is not
        // an offer — no shopper can buy at it — so it does not count as
        // content worth keeping over the wider retry.
        // #1214 Luna FIX on PR #1250 (round 3): "priced" is the SAME
        // validated-offer predicate the `cheapest` mapper builds from
        // (chainRowHasUsablePrice: FINITE, POSITIVE price AND a REAL ISO
        // date) — a row with non-null min_price/price_date but an unusable
        // price (€0, or a 1e400 wire literal → Infinity) OR an invalid date
        // ("not-a-date", "", "2026-02-30") produces no priced card and must
        // not suppress recovery.
        // Priced partial rows (PR #991 Luna fix) still short-circuit: one
        // priced row anywhere in the answer means the town scope answered.
        const townHasPricedProduct = data.products.some((p) =>
          (p.chains ?? []).some(chainRowHasUsablePrice),
        );
        if (
          townApiTimedOut &&
          !townHasPricedProduct &&
          !options?.strictTownMatch &&
          !nationalFallback &&
          options?.allowWiderOnTimeout === true
        ) {
          try {
            const wider = (await fetchV2(
              "/search/",
              { q, limit: candidateLimit },
              SEARCH_TRANSIENT,
            )) as V2Search;
            // Luna review of PR #1188: the wider retry is promoted ONLY when
            // it is a HEALTHY answer — a wider response that is itself
            // degraded (its own statement_timeout fired) carries a
            // capped/partial list, and promoting it would present partial
            // results as the complete national fallback. A degraded wider
            // response keeps the original honest degraded-empty town result.
            if (wider.products.length > 0 && !isDegraded(wider.degraded)) {
              data = wider;
              nationalFallback = true;
            }
          } catch {
            // The wider retry failed (outage / 404 / 422): keep the honest
            // degraded-empty town answer below — the timeout fact must
            // survive, and nothing is invented.
          }
        }
        // #1724: completeness is judged on the RAW page length against the
        // corresponding requested window — BEFORE the confidence gate or the
        // fan-out merge can hide a full (truncated) page. A page AT its window
        // may be truncated; only a strictly-below page proves completeness.
        // `data` here is post-wider-retry (the replaced answer's own length is
        // what the count consumer would see), so the check follows any
        // replacement above.
        const rawMainLength = data.products.length;
        // Luna FIX on PR #991: a degraded response under strictTownMatch is
        // a PARTIAL result, not an outage — keep the valid products and let
        // the `degraded` flag ride out of the builder (and onto the result)
        // so the caller can surface a partial-results warning. (The previous
        // rule threw ApiUnavailable(503) here, discarding valid offers.)
        // The #996 cache predicate below already refuses to cache degraded
        // results, so the next call retries live.
        // #1221 (S1): explicit-multipack fan-out BEFORE the gate/truncation.
        // The combined query's trigram ranking buries the spelled-pack
        // candidates (measured: Đakovo "vlažne maramice 5x52" answered 100
        // wet-wipe rows and NEITHER priced Pampers 5×52 pack, while the
        // token-only query "5x52" answered both at positions 1-2 —
        // evidence/fix-search-s1/g1221-djakovo-100.json / g1221-djakovo-
        // 5x52.json). #1120's tier logic already ranks pack matches first
        // WITHIN the retrieved set; this closes the retrieval gap: fan the
        // normalized token out as its own bounded retrieval query and merge
        // the PACK-MATCHING candidates (deduped by EAN) before truncation.
        // Best-effort: any failure leaves the main answer untouched. Skipped
        // for strictTownMatch (barcode queries stay town-scoped, PR #991).
        const fanOutToken = options?.strictTownMatch
          ? null
          : explicitMultipackFanOutQuery(q);
        let mergedRows = data.products;
        // #1724: the fan-out page's own window is checked separately — when it
        // participates and its page is AT SEARCH_FAN_OUT_WINDOW the additions
        // may be truncated, so the merged list cannot prove completeness.
        let fanOutRawLength: number | null = null;
        if (fanOutToken != null && fanOutToken !== fold(q)) {
          try {
            const fanOut = (await fetchV2(
              "/search/",
              { q: fanOutToken, town: townSlug, limit: SEARCH_FAN_OUT_WINDOW },
              SEARCH_TRANSIENT,
            )) as V2Search;
            fanOutRawLength = fanOut.products.length;
            const seen = new Set(data.products.map((row) => row.ean));
            const additions = fanOut.products.filter(
              (row) =>
                !seen.has(row.ean) &&
                textMatchesExplicitMultipack(
                  fanOutToken,
                  `${row.name ?? ""} ${row.quantity ?? ""}`,
                ),
            );
            if (additions.length > 0) {
              // Pack matches LEAD: a full main answer (limit=100) would push
              // trailing additions past the shelf truncation, and the
              // measured token answer itself leads with the packs.
              mergedRows = [...additions, ...data.products];
            }
          } catch {
            // Fan-out outage/404: the main answer stands unchanged, nothing
            // invented — the shopper sees the pre-#1221 result, never an
            // error they did not trigger.
          }
        }
        // #1211 (S1): retrieval confidence gate BEFORE the shelf truncation.
        // The v2 trigram index answers junk-suffixed stems with weak matches
        // ("mljekozzzq" matched the "mlje" trigrams inside the cosmetics'
        // "MLJEKO" names; measured 2026-12-10, evidence/fix-search-s1/
        // g1211-split.json) and the old code rendered every row. The gate
        // keeps a row only when a query token plausibly IS a name/brand token
        // (exact, compound, one-typo, partial-prefix or bounded inflection),
        // so the nonsense term answers an honest empty list while the
        // genuine "mlijeko" retry recovers. Skipped for strictTownMatch:
        // barcode queries match on the EAN, not the product name.
        const gateRows = options?.strictTownMatch
          ? mergedRows
          : mergedRows.filter((row) =>
              isConfidentSearchMatch(
                q,
                typeof row.name === "string" ? row.name : "",
                typeof row.brand === "string" ? row.brand : null,
              ),
            );
        const candidates = gateRows
          .map((row) => {
            // #1333 (RC3-T5b): canonical rows are authoritative — the
            // product-level preprocessing (catalog-pack normalization #1136,
            // coffee-pack reconciliation #1133) never runs for a product
            // whose rows answered `canonical_pack`.
            const p = canonicalRowsPresent(row) ? row : normalizeCatalogPack(reconcileCoffeePack(row));
            // #1114 (Luna FIX on PR #1166): ONE authoritative title for BOTH
            // the product facts and the offer patch — a catalog name lacking
            // the nR notation while a retailer row carries it must not leave
            // the product in litres and its offer in kom.
            const title = dryPaperAuthoritativeTitle(p);
            // #1333: the dry-paper derivation is skipped for canonical products.
            const product = mapProduct(p, title, canonicalRowsPresent(row));
            let cheapest: CheapestOffer | null = null;
            let cheapestRow: V2ChainRow | null = null;
            let storeCount = 0;
            // #1128: collect the retailers' own names for this product — the
            // product-level name can omit a product-class marker (e.g. the
            // coffee-flavoured yoghurt "DUKATOS 150 g SELE.KAVA" whose
            // Studenac/Jadranka rows read "JOGURT DUKATOS …"). The staple
            // exclusion check (lib/search-relevance.ts) consumes these.
            const altNames: string[] = [];
            // #1131 (Luna FIX on PR #1184): the FULL set of retailer chain
            // codes carrying this product, so lib/search-relevance.ts can
            // exclude PET-ONLY products without hiding a genuine peanut
            // butter that a grocery chain also carries (the cheapest offer's
            // chain alone is NOT the product's chain set). Luna round 4: a
            // chain row WITHOUT a usable price is not a carrier — no user
            // can buy at that price, so an unpriced grocery row must not
            // turn a pet-only product into a mixed-chain hit (same
            // usability condition as the cheapest-offer loop below).
            const chainCodes: string[] = [];
            for (const r of p.chains ?? []) {
              if (typeof r.name === "string" && r.name !== "") altNames.push(r.name);
              // #1214 Luna FIX on PR #1250: the SAME validated predicate as
              // the cheapest loop below — an unusably priced row (€0 /
              // non-finite) is not a carrier either.
              if (!chainRowHasUsablePrice(r)) continue; // unpriced row: not a carrier
              if (typeof r.chain === "string" && r.chain !== "") chainCodes.push(r.chain);
            }
            for (const r of p.chains ?? []) {
              // #1159 (Luna FIX): count the chain's store presence for EVERY
              // row — a chain can have stores in the town even when its price
              // is unusable; the offer below stays unavailable for those rows.
              storeCount += r.n_stores ?? 0;
              const min = r.min_price;
              const date = r.price_date;
              // #1214 Luna FIX on PR #1250 (round 3): the SAME validated
              // predicate the retry trigger counts — a finite, positive price
              // (#1112's isUsableRetailPrice) AND a REAL ISO date
              // (isIsoCalendarDate) — so an unusably priced OR dated row can
              // never become the `cheapest` offer. The inline null checks
              // narrow the types for the offer built below.
              if (!chainRowHasUsablePrice(r) || min == null || date == null) continue; // row without a usable price
              if (!cheapest || min < cheapest.price) {
                cheapest = {
                  price: min,
                  regularPrice: null, // v2 chain rows carry no regular price
                  special: null, // v2 chain rows carry no special flag
                  unitPrice: isUsableRetailPrice(r.unit_price_min) ? r.unit_price_min : null,
                  unit: parseUnit(r.unit),
                  chainCode: r.chain,
                  storeName: null, // v2 chain rows carry no store name
                  date,
                };
                cheapestRow = r;
              }
            }
            // hr#1768: the #1333 gate below is the ONLY pack source — a row
            // that answered `canonical_pack` renders the API's published
            // values; a row that did NOT answer keeps them as-is and its
            // pack/unit fields stay UNKNOWN (the legacy derivation chain is
            // deleted; cr#597/#624).
            if (cheapest != null && cheapestRow != null && canonicalKeyPresent(cheapestRow)) {
              // #1333 (RC3-T5b): the row answered `canonical_pack` (key
              // present, even as null) — the API's published values ARE the
              // answer. unitPrice = unit_price_min, unit = unit_base (row
              // unit when the record published none), casePackSize =
              // base_quantity when pack_count > 1 else null, the conflict
              // flag is the API's own boolean — and NO legacy derivation
              // (case-pack / title-qty / declared-pack / canonical-unit
              // derivations, all in one-result-mapper) runs for this row.
              const facts = canonicalOfferFacts(cheapestRow);
              cheapest.unitPrice = facts.unitPrice;
              cheapest.unit = facts.unit;
              cheapest.casePackSize = facts.casePackSize;
              cheapest.packQuantityConflict = facts.packQuantityConflict;
              cheapest.canonicalPack = facts.canonicalPack;
              cheapest.wholesaleCase = facts.wholesaleCase;
            }
            // hr#1768: no canonical_pack answer — the published values stand
            // and the pack/unit-price fields stay UNKNOWN (null/undefined),
            // never derived. (#942 case-pack, #1207 title-qty, #1215
            // canonical-unit fallback, #1209 declared-pack: all deleted.)
            const hit: SearchHit = {
              product, cheapest, storeCount, ...searchPackEvidence(p.chains ?? [], cheapestRow),
            };
            if (altNames.length > 0) hit.altNames = altNames;
            if (chainCodes.length > 0) hit.chainCodes = chainCodes;
            // #1326 (RC1-T4a): the product row's town-level offer claim —
            // absent on older backends (the web ships BEFORE the API) →
            // stays undefined, never a fabricated false.
            if (p.has_town_offer != null) hit.hasTownOffer = p.has_town_offer;
            return hit;
          });
        // hr#1757: API order verbatim — no local staple re-rank.
        const hits = candidates.slice(0, limit);
        // #923: carry the API's own data-truth metadata through — never drop it.
        // townScoped is true ONLY on positive proof (store_source "store_town");
        // missing provenance keys fail closed to "scope_unconfirmed" (never
        // guessed), and an upstream-degraded answer (api_timeout) or a
        // radius-widened store set (town_radius) is never town-local either.
        const storeSource = data.store_source ?? null;
        const radiusKm = data.radius_km ?? null;
        const radiusWidened = data.radius_widened === true;
        const townScoped = storeSource === "store_town";
        // rev-939 S3-b: carry EVERY applicable reason, not just the first — a
        // response that is both upstream-degraded and radius-widened must
        // surface both caveats. Order: the caller-driven reason first (it
        // explains WHY the search ran town-less), then the response's own
        // caveats. `degradedReason` (back-compat) stays the primary = first.
        const degradedReasons: SearchDegradedReason[] = [];
        if (nationalFallback) degradedReasons.push("national_fallback");
        // #1124: the town answer's timeout fact must survive the wider
        // retry — when the wider response REPLACED `data`, the town-scoped
        // envelope's own `degraded` flag is gone, so `townApiTimedOut`
        // carries it forward (the shopper needs to know WHY the prices are
        // national). Without a replacement it is identical to
        // isDegraded(data.degraded); a wider response that is ITSELF
        // degraded still rides along via the second disjunct.
        if (townApiTimedOut || isDegraded(data.degraded)) degradedReasons.push("api_timeout");
        if (storeSource === "town_radius") degradedReasons.push("radius_widened");
        if (!nationalFallback && storeSource == null) degradedReasons.push("scope_unconfirmed");
        if (townScoped && degradedReasons.length === 0 &&
            data.town === townSlug && data.query === q && Array.isArray(data.products) &&
            // #1724: a FULL raw page (at the requested window) may be
            // truncated — the confidence gate or the shelf slice can only
            // hide that fact, never prove it away. Require the main page
            // strictly below candidateLimit, a participating fan-out page
            // strictly below its own window, and the output window itself
            // not full; ambiguous completeness fails closed (no fresh flag).
            rawMainLength < candidateLimit &&
            (fanOutRawLength == null || fanOutRawLength < SEARCH_FAN_OUT_WINDOW) &&
            hits.length < limit &&
            mergedRows.every((row) =>
              typeof row?.ean === "string" && row.ean.trim() !== "" &&
              typeof row.name === "string" && row.name.trim() !== "")) {
          freshHitsForCount = hits;
        }
        return {
          hits,
          degraded: degradedReasons.length > 0,
          degradedReason: degradedReasons.length > 0 ? degradedReasons[0] : null,
          degradedReasons,
          townScoped,
          storeSource,
          radiusKm,
          radiusWidened,
        };
      },
      // #996/Luna FIX: a degraded 200 means the upstream timed out and served
      // a capped/partial product list. Caching it for the full 300 s TTL would
      // keep serving incomplete results after the upstream recovers, so a
      // degraded result is returned but NOT cached — the next call retries
      // live (same self-healing property as the failure path above).
      (result) => !result.degraded,
    );
    // #314: served live — this response says so itself. Copy the cached array
    // before adding response metadata so callers never share freshness state.
    // #843: carry the envelope's degraded flag per-response (true ONLY when
    // the API timed out and fell back; absent on a normal 200 → false here).
    // Luna FIX (#843 / PR #854): malformed wire values (e.g. "false ", "0")
    // must NOT trigger a misleading partial-results warning — strict via
    // isDegraded() (only boolean true or the string "true" → degraded:true).
    return Object.assign([...result.hits], {
      mockMode: false,
      degraded: result.degraded,
      degradedReason: result.degradedReason,
      degradedReasons: result.degradedReasons,
      townScoped: result.townScoped,
      storeSource: result.storeSource,
      radiusKm: result.radiusKm,
      radiusWidened: result.radiusWidened,
      freshForCount: freshHitsForCount !== undefined && result.hits === freshHitsForCount,
    });
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    // #284: production never serves fixtures. ApiNotFound means the API
    // answered "nothing here" → honest empty. Any other failure RETHROWS so
    // the page can render the outage state instead of fabricated hits or a
    // false "no results" claim — a TIMEOUT (ApiUnavailable) is therefore
    // never an empty list (#923 item 3: timeout ≠ no results). Both honest
    // paths flag mockMode:false (#314) and the DEMO banner never fires in
    // production. #991: strictTownMatch never falls back to fixtures either —
    // an exact-match search stays honest (or throws), never synthetic.
    if (options?.strictTownMatch || !fixturesAllowed()) {
      if (e instanceof ApiNotFound)
        return Object.assign([], {
          mockMode: false,
          degraded: false,
          degradedReason: null,
          degradedReasons: [] as SearchDegradedReason[],
          townScoped: false,
          storeSource: null,
          radiusKm: null,
          radiusWidened: false,
        });
      throw e;
    }
    // #314: THIS response is the fixture fallback — it flags itself, loudly
    // and only for itself. #923: fixture prices are synthetic, so they are
    // not town-local either — the degraded flag rides along. #957: the
    // fallback searches the SAME expanded term as the live path, so fixture
    // and live behavior stay consistent.
    return Object.assign(fixtureSearch(q, townSlug, limit), {
      mockMode: true,
      degraded: true,
      degradedReason: "fixture_fallback" as const,
      degradedReasons: ["fixture_fallback"] as SearchDegradedReason[],
      townScoped: false,
      storeSource: null,
      radiusKm: null,
      radiusWidened: false,
    });
  }
}

// ── product detail (SSR page) ────────────────────────────────────────────────

/**
 * WIRED (live): GET /v2/products/{ean}/?town= — product-level fields + per-chain
 * town rows. Unknown town OR unknown product both 404: disambiguated by
 * retrying without town (200 → product exists, town unknown → product fields
 * only, perChain []; 404 again → product unknown → honest null).
 * "Sidrena cijena" = first non-null reference_price across chains (real).
 * low30d = min of daily min_price over the last 30 days via /v2/history/ —
 * raw fetch, NO fixture fallback (a failed history call means low30d is
 * unknown → null, never fabricated). Fallback: fixtures, LOUD — but only
 * for fixture-covered products; for any other product an outage degrades
 * to a minimal honest detail (EAN identity, no prices), never a false
 * "product not found" (#177, Pula audit).
 * #314: the result carries its OWN mockMode (ProductDetailResult) — true
 * only when THIS call served fixture-backed data (including a degraded town
 * info folded into it); never shared global state.
 *
 * #611 (S2 perf): `options.skipHistory` skips the /v2/history/ round-trip
 * (low30d stays null — unknown, never fabricated) for consumers that only
 * need product identity + the published reference price / current town
 * rows (e.g. StaplesCard, whose judgement uses sidrenaCijena + perChain
 * only — lib/staples.ts RULE 2). Default behaviour (history included) is
 * UNCHANGED for every existing caller.
 */
async function getProductDetailUncached(
  ean: string,
  townSlug?: string,
  options?: { skipHistory?: boolean },
): Promise<ProductDetailResult | null> {
  // cacheComponents: ageDays/townLow30d below read the current time; mark
  // request-time I/O so prerendering takes a dynamic boundary instead of
  // erroring on the unstable read (see cached()).
  await io();
  try {
    let data: V2ProductDetail;
    let townScoped = townSlug != null;
    if (townSlug != null) {
      try {
        data = (await fetchV2(
          `/products/${encodeURIComponent(ean)}/`,
          { town: townSlug },
          PRODUCT_DETAIL_TRANSIENT,
        )) as V2ProductDetail;
      } catch (e) {
        if (!(e instanceof ApiNotFound)) throw e;
        data = (await fetchV2(
          `/products/${encodeURIComponent(ean)}/`,
          undefined,
          PRODUCT_DETAIL_TRANSIENT,
        )) as V2ProductDetail;
        townScoped = false;
      }
    } else {
      data = (await fetchV2(
        `/products/${encodeURIComponent(ean)}/`,
        undefined,
        PRODUCT_DETAIL_TRANSIENT,
      )) as V2ProductDetail;
    }
    // #1333 (RC3-T5b): canonical rows are authoritative — the product-level
    // preprocessing (catalog-pack normalization #1136, coffee-pack
    // reconciliation #1133) never runs for a product whose rows answered
    // `canonical_pack`.
    data = canonicalRowsPresent(data) ? data : normalizeCatalogPack(reconcileCoffeePack(data));
    // #1114 (Luna FIX on PR #1166): ONE authoritative title for the product
    // facts AND every per-chain patch — a catalog name lacking the nR
    // notation while a retailer row carries it must not leave the product in
    // litres while its rows turn kom.
    const title = dryPaperAuthoritativeTitle(data);
    // #1333: the dry-paper derivation is skipped for canonical products.
    const product = mapProduct(data, title, canonicalRowsPresent(data));
    const ref = (data.chains ?? [])
      .map((r) => r.reference_price)
      .find((v): v is number => v != null);
    product.sidrenaCijena = ref ?? null;

    const perChain: ChainTownPrices[] = townScoped
      ? (data.chains ?? [])
          .flatMap((r): ChainTownPrices | null => {
            const min = r.min_price;
            const date = r.price_date;
            if (!isUsableRetailPrice(min) || date == null) return null; // row without a usable price
            if (canonicalKeyPresent(r)) {
              // #1333 (RC3-T5b): the row answered `canonical_pack` (key
              // present, even as null) — the API's published values ARE the
              // answer; no legacy derivation (case-pack / title-qty /
              // declared-pack / canonical-unit, all in one-result-mapper)
              // runs for this row.
              const facts = canonicalOfferFacts(r);
              return {
                chainCode: r.chain,
                // hr#1788 Luna FIX 3: the wire's chain display name.
                chainName: r.chain_name ?? null,
                min,
                max: r.max_price ?? min,
                unitPriceAtMin: facts.unitPrice,
                casePackSize: facts.casePackSize,
                packQuantityConflict: facts.packQuantityConflict,
                special: null, // v2 chain rows carry no special flag
                unit: facts.unit,
                latestDate: date,
                stale: ageDays(date) > STALE_DAYS,
                storeCount: r.n_stores ?? 0,
                // #1326: offer provenance — map ONLY the keys the wire
                // carries (same convention as the legacy branch below).
                ...(r.offer_scope != null ? { offerScope: r.offer_scope } : {}),
                ...(r.distance_km != null ? { distanceKm: r.distance_km } : {}),
                ...(r.town_name != null ? { townName: r.town_name } : {}),
                akcija: r.akcija ?? null,
                canonicalPack: facts.canonicalPack,
                wholesaleCase: facts.wholesaleCase,
                // hr#1841: the feed's verbatim label rides along — raw_unit
                // wins over the normalized unit, quantity is the feed string.
                retailerPack: {
                  name: r.name ?? null,
                  quantity: r.quantity ?? null,
                  unit: r.raw_unit ?? r.unit ?? null,
                },
              };
            }
            // hr#1768: the row did NOT answer `canonical_pack` — the API's
            // published values stand as-is and the pack/unit fields stay
            // UNKNOWN (the legacy derivation chain #942/#1207/#1215/#1209 is
            // deleted; cr#597/#624 makes the API the single pack source).
            const publishedUnitPrice = isUsableRetailPrice(r.unit_price_min)
              ? r.unit_price_min
              : null;
            return {
              chainCode: r.chain,
              // hr#1788 Luna FIX 3: the wire's chain display name.
              chainName: r.chain_name ?? null,
              min,
              max: r.max_price ?? min,
              unitPriceAtMin: publishedUnitPrice,
              casePackSize: null,
              packQuantityConflict: null,
              special: null, // v2 chain rows carry no special flag
              unit: parseUnit(r.unit),
              latestDate: date,
              stale: ageDays(date) > STALE_DAYS,
              storeCount: r.n_stores ?? 0,
              // #1326 (RC1-T4a): offer provenance — map ONLY the keys the
              // wire carries; a row from an older API leaves them undefined
              // (the web ships BEFORE the API; never fabricate a value).
              ...(r.offer_scope != null ? { offerScope: r.offer_scope } : {}),
              ...(r.distance_km != null ? { distanceKm: r.distance_km } : {}),
              ...(r.town_name != null ? { townName: r.town_name } : {}),
              // #104: pass the verdict through when the backend provides it
              // (undefined on unmerged backends — render nothing, never guess).
              akcija: r.akcija ?? null,
              // hr#1841: the feed's verbatim label on the legacy branch too.
              retailerPack: {
                name: r.name ?? null,
                quantity: r.quantity ?? null,
                unit: r.raw_unit ?? r.unit ?? null,
              },
            };
          })
          .filter((v): v is ChainTownPrices => v != null)
          .sort((a, b) => a.min - b.min)
      : [];

    let townHasData = false;
    let dataDate: string | null = null;
    let chainFreshness: ChainFreshness[] = [];
    let low30d: number | null = null;
    // #314: the folded-in town info is per-response too — if IT degraded to
    // fixtures, this detail's town-level claims are synthetic, so this
    // response must flag itself as well.
    let townDegraded = false;
    // #1288 (S2): the town-stores answer FAILED → town presence is UNKNOWN,
    // never a definitive absence. Folded through to the page so the
    // "town has no data" banner gate stays silent (false-absence claim).
    let townPresenceUnknown = false;
    if (townScoped && townSlug != null) {
      const info = await getTownInfo(townSlug); // cached; may itself degrade LOUD
      townHasData = info.hasData;
      townPresenceUnknown = info.presenceUnknown === true;
      dataDate = info.dataDate;
      chainFreshness = info.chainFreshness;
      townDegraded = info.mockMode === true;
      // #611: consumers that don't need the 30-day low (StaplesCard) skip
      // the /v2/history/ round-trip entirely; low30d stays null (unknown,
      // never fabricated — same value the catch below would produce).
      // #1288 (S2): the low is gated on PROVABLE town data — the town info
      // says the town has stores (hasData), OR the stores answer FAILED
      // (presenceUnknown) and the product's OWN town-scoped rows carry
      // town-verified stores (storeCount > 0: the town-scoped products
      // answer says THIS town has stores pricing the product). A degraded
      // town info must not silently kill the "Najniža u zadnjih 30 dana"
      // row while real prices render above it — the issue's second silent
      // failure. Luna FIX on PR #1291 (r1-r2): bare `perChain.length > 0`
      // is NOT enough — a chain-wide row with n_stores 0 proves nothing
      // town-local (#1097 shape), so ghost rows never trigger the history
      // fetch. Luna FIX r3: the row-based unlock must ALSO stay aligned with
      // the banner's presence evidence — when the stores answer is a
      // DEFINITIVE empty (hasData false with presenceUnknown UNSET: zero
      // stores answered, the banner's own absence evidence), rows claiming
      // storeCount > 0 contradict that definitive answer and cannot be
      // town-local, so they never unlock the low either; only an UNKNOWN
      // stores answer lets town-scoped rows prove the town. A history
      // failure still degrades to null (unknown, never fabricated).
      if (
        (info.hasData ||
          (townPresenceUnknown && perChain.some((r) => r.storeCount > 0))) &&
        options?.skipHistory !== true
      ) {
        try {
          // #786/#1097 (Luna FIX, rounds 1-3): the 30-day low is derived
          // from the TOWN HISTORY (/v2/history/) ALONE — no seed from the
          // chain rows. Round 1 gated the seed on storeCount > 0, round 2
          // on the price_date window, but storeCount only proves the chain
          // HAS stores in the town — it does NOT prove the row's min_price
          // came FROM those stores: a chain-wide min_price from outside the
          // town rides on a row with n_stores > 0 too, and the V2ChainRow
          // shape carries no town-specific price field (no per-store town
          // price, no town-scoped min) to seed from. Seeding from such a
          // row could report an unavailable price as the 30-day low, so the
          // chain-min seed is dropped entirely; when the history cannot
          // establish a low the result stays null (unknown, never
          // fabricated — the existing null-guard hides the row).
          low30d = await townLow30d(ean, townSlug);
        } catch {
          low30d = null; // unknown, never fabricated
        }
      }
    }
    // #314: served live, and the town info folded into this response also
    // served live → this result flags mockMode:false itself. If the town
    // info degraded, the synthetic town-level claims ride with it.
    return {
      product,
      townHasData,
      // #1326 (RC1-T4a): the API's own town-level offer claim. Absent on
      // older backends (the web ships BEFORE the API) → the key stays
      // undefined; consumers must not read it as false.
      ...(data.has_town_offer != null ? { hasTownOffer: data.has_town_offer } : {}),
      // #1288: honest-UNKNOWN town presence when the stores answer failed —
      // the page's absence-banner gate stays silent while this is set.
      townPresenceUnknown,
      dataDate,
      perChain,
      low30d,
      chainFreshness,
      // #990 (follow-up to cr#192 / web#940): pass the product_info record
      // (#178 canonical facts) through when the API served it. Absent on
      // older backends (undefined → null here) — the product page hides the
      // facts section then. The outage-minimal and fixture paths below
      // leave it unset on purpose: no live facts record, no facts rendered.
      product_info: data.product_info ?? null,
      mockMode: townDegraded,
    };
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    if (e instanceof ApiNotFound) {
      return null; // unknown product — honest null, no fixtures
    }
    // #177 (Pula audit): the live API failed (ApiUnavailable) for a product
    // the fixture dataset does NOT cover. fixtureProductDetail() returned
    // null, which the product page renders as notFound() — "Proizvod nije
    // pronađen" — a FALSE absence claim: the product exists, the API is
    // transiently unavailable. Fail honest: a minimal detail claiming
    // nothing. Product identity = the EAN (the documented slug/name fallback
    // when the name is missing — the same one mapProduct uses for live
    // products), no prices claimed (perChain [], low30d null, townHasData
    // false). Nothing fixture-backed is served, so this result flags
    // mockMode:false (#314) — no synthetic prices are shown, so the DEMO
    // notice must not promise them. The product page's town-coverage banner
    // and per-chain empty state are gated on this error flag (#208, same
    // pattern as #204 for /kosarica).
    const minimalDetail: ProductDetailResult = {
      product: {
        ean,
        slug: ean,
        name: ean,
        brand: null,
        unit: null,
        baseQuantity: null,
        quantityLabel: null,
        sidrenaCijena: null,
      },
      townHasData: false,
      dataDate: null,
      perChain: [],
      low30d: null,
      chainFreshness: [],
      // Existing outage copy (app/popis/page.tsx) — no new Croatian wording.
      error: "Cijene trenutačno nisu dostupne — pokušaj kasnije.",
      mockMode: false,
    };
    // #284: production never serves fixtures — EVERY failing product takes
    // the minimal honest detail above, even when the fixture dataset covers
    // it; mockMode:false (#314).
    if (!fixturesAllowed()) return minimalDetail;
    const fixtureDetail = fixtureProductDetail(ean, townSlug ?? "");
    if (fixtureDetail != null) {
      // The fixture dataset covers this product: existing LOUD behavior —
      // THIS result is the fixture fallback, so it flags itself (#314).
      return { ...fixtureDetail, mockMode: true };
    }
    return minimalDetail;
  }
}

// #316 (S2, audit-frontier): React cache() dedupes identical calls within one
// server-render scope. The product page calls getProductDetail twice per
// request (generateMetadata + Page) with IDENTICAL arguments (parsed.ean,
// town.slug — both strings), which is exactly what cache() collapses: string
// args dedupe by VALUE. PURE wrapper — signature/return type/error handling/
// mock-mode unchanged (the #611 optional third arg is a client-side opt-in;
// server callers pass two args and dedupe exactly as before);
// client-component callers (e.g. StaplesCard) and
// event handlers get the pass-through (cache() is a no-op there).
export const getProductDetail = reactCache(getProductDetailUncached);

/**
 * #922 (request amplification): shared /v2/history/ fetch keyed by the EXACT
 * request window (ean, town, from, to — day-granularity strings). The product
 * page asks for the SAME window twice per render: townLow30d (the 30-day low
 * folded into the detail fetch) and getPriceHistory("30d") (the
 * historyStartDate caveat) — both compute now-29d..now, so both calls produce
 * the same key and share ONE request. Same convention as the freshness /
 * chains / products:full caches above: short TTL, FAILURES NEVER CACHED
 * (self-healing), concurrent reads of a key dedupe. The RAW response is
 * cached; each caller keeps its own mapping and error semantics (townLow30d
 * throws on failure, getPriceHistory maps series + fixture fallback).
 */
const HISTORY_WINDOW_TTL_MS = 60_000;
async function fetchHistoryWindow(
  ean: string,
  townSlug: string,
  from: string,
  to: string,
): Promise<V2History> {
  return (await cached(
    `history:${ean}:${townSlug}:${from}:${to}`,
    HISTORY_WINDOW_TTL_MS,
    () => fetchV2("/history/", { product: ean, town: townSlug, from, to }),
  )) as V2History;
}

/**
 * Raw town low over the available 30-day town history (#1097 round 3):
 * history ONLY — no seed from the product-detail chain rows. A chain row's
 * min_price cannot be proven town-local (storeCount only proves the chain
 * has town stores, not that this price came from them, and the row carries
 * no town-specific price field), so seeding from it could report an
 * unavailable price as the 30-day low. Throws on history failure — no
 * fixtures and no fabricated low.
 */
async function townLow30d(
  ean: string,
  townSlug: string,
): Promise<number | null> {
  const to = new Date();
  const from = new Date(Date.now() - 29 * 86_400_000);
  // #922: shares the cached window fetch with getPriceHistory("30d") — the
  // product page's two history asks collapse to one request.
  const d = await fetchHistoryWindow(ean, townSlug, isoDate(from), isoDate(to));
  let low: number | null = null;
  for (const p of d.points) {
    if (p.min_price != null && (low == null || p.min_price < low)) low = p.min_price;
  }
  return low;
}

// ── price history chart ──────────────────────────────────────────────────────

const MAX_HISTORY_DAYS = 1095; // "all" is capped at ~3 years

/**
 * WIRED (live): GET /v2/history/?product=&town=&from=&to= — v2 computes the
 * weekly rollup ON THE FLY (the price_weekly table does NOT exist — verified;
 * the stale PriceChart comment claiming otherwise is corrected). One response
 * carries both daily `points` and `weekly` buckets; granularity picks:
 * 30d/90d → daily, 1y/all → weekly. Unknown product/town → 404 → honest
 * empty series (chart says "no data"), no fixtures. v = avg_price (mean
 * effective price); points sorted by time. Fallback: fixtures, LOUD
 * (mockMode: true → PriceChart shows an inline notice).
 * NOTE: live cjena holds a single day of prices (2026-12-06) — series are
 * sparse by data reality, not by bug.
 */
async function getPriceHistoryUncached(
  ean: string,
  townSlug: string,
  range: HistoryRange,
): Promise<PriceHistory> {
  await io(); // cacheComponents: the date-range reads below use the current time.
  const days = Math.min(RANGE_DAYS[range], MAX_HISTORY_DAYS);
  const granularity: PriceHistory["granularity"] = days > 90 ? "week" : "day";
  try {
    const to = new Date();
    const from = new Date(Date.now() - (days - 1) * 86_400_000);
    // #922: shared cached window fetch. The "30d" range produces the SAME
    // (ean, town, now-29d..now) key townLow30d uses, so the product page's
    // two history asks collapse to ONE request; other ranges key differently.
    const d = await fetchHistoryWindow(ean, townSlug, isoDate(from), isoDate(to));

    const rows: { t: number; v: number | null; chain: string; chainName: string | null }[] =
      granularity === "week"
        ? d.weekly.map((r) => ({
            t: noonMs(parseIsoNoon(r.week_start)),
            v: r.avg_price,
            chain: r.chain,
            chainName: r.chain_name,
          }))
        : d.points.map((r) => ({
            t: noonMs(parseIsoNoon(r.date)),
            v: r.avg_price,
            chain: r.chain,
            chainName: r.chain_name,
          }));

    const byChain = new Map<string, HistorySeries>();
    for (const r of rows) {
      let s = byChain.get(r.chain);
      if (!s) {
        s = {
          chainCode: r.chain,
          chainName: r.chainName ?? chainName(r.chain),
          color: chainColor(r.chain),
          points: [],
        };
        byChain.set(r.chain, s);
      }
      s.points.push({ t: r.t, v: r.v ?? null });
    }
    const series = [...byChain.values()];
    for (const s of series) s.points.sort((a, b) => a.t - b.t);
    series.sort((a, b) => a.chainCode.localeCompare(b.chainCode));
    return { granularity, series, mockMode: false };
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    if (e instanceof ApiNotFound) {
      return { granularity, series: [], mockMode: false };
    }
    // #284: production never serves fixtures. Honest outage shape: an empty
    // series, mockMode false so the DEMO banner never fires.
    // #1232 (S2): the shape must ALSO say the service failed. The chart's
    // "Nema povijesnih podataka" copy is an absence claim about the town;
    // serving it after a 429/5xx/timeout claimed "no observations" when the
    // API merely failed (trial evidence: 90d settled with "no history" while
    // 30d/1y/Sve plotted the same observations; isolated replay plotted all
    // four). unavailable:true routes PriceChart to the outage state instead.
    // ApiNotFound above stays an honest empty: 404 = product/town genuinely
    // unknown to the API, a coverage fact, not a service failure.
    if (!fixturesAllowed()) {
      return { granularity, series: [], mockMode: false, unavailable: true };
    }
    // #314: THIS response is the fixture fallback — it flags itself.
    return { ...fixturePriceHistory(ean, townSlug, range), mockMode: true };
  }
}

// #316 (S2, audit-frontier): React cache() dedupes identical calls within one
// server-render scope; all arguments are strings → dedupe by VALUE. PURE
// wrapper — signature/return type/error handling/mock-mode unchanged. The
// client-side PriceChart re-fetch is a separate call path (client component:
// cache() is a no-op there); the page-level serial-call ordering is a
// separate follow-up.
export const getPriceHistory = reactCache(getPriceHistoryUncached);

// ── basket (Košarica) ────────────────────────────────────────────────────────

/**
 * WIRED (live): GET /v2/basket/?town=&eans=[&chains=] — stores × items with per-item
 * price/unit_price/regular_price/special_price/price_date (verified).
 *
 * RANKING RULE (verified review finding — do not regress): a store missing
 * ANY basket item is NEVER ranked as cheapest; `total` is null for incomplete
 * baskets; rows come back complete-first, sorted by total ascending.
 *
 * QTY: v2 prices per SINGLE item (its `ranking`/`cheapest` are qty-blind).
 * This function applies qty for DISPLAY (cell price × qty, qty-weighted
 * total) — arithmetic on real v2 prices, NOT a competing optimiser. The
 * two-store / split optimisation lives in cjena_etl/basket_opt.py (lane
 * basket-engine); see getTwoStorePlan below.
 *
 * Store rows are deduped by (chain, store_code) — v2 returns a duplicate row
 * for tommy 10142 (quirk reported). Store name = address (public.stores has
 * no name column). special = a REAL discount (#202): special_price strictly
 * below regular_price; equal/null/missing → false.
 * Unknown town → 404 → honest empty. Fallback: fixtures, LOUD — but ONLY for
 * the 5 fixture towns: for any other town the fixture result is an empty set
 * that the UI would misread as "town has no stores", so an API outage there
 * degrades to an honest outage state instead (#177), never a false absence.
 */
/**
 * Parse the additive #130 radius keys from a v2 response (issue #962).
 * PURE and defensive: store_source is normalised to the two known values
 * ("store_town" | "town_radius") — anything unexpected degrades to null,
 * never a guessed string. radius_km must be a finite number > 0 to count;
 * missing/null/non-positive → null (unknown radius, never a fabricated one).
 * Returns null ONLY when the response carries no radius information at all
 * (both store_source and radius_km absent) — callers then render no radius
 * disclosure rather than inventing one.
 */
function parseRadiusCoverage(d: {
  store_source?: unknown;
  radius_km?: unknown;
  radius_widened?: unknown;
}): RadiusCoverage | null {
  const src = d.store_source;
  const km = d.radius_km;
  const widened = d.radius_widened;
  const hasSource = src === "store_town" || src === "town_radius";
  const hasKm = typeof km === "number" && Number.isFinite(km) && km > 0;
  if (!hasSource && !hasKm && widened == null) return null;
  return {
    storeSource: hasSource ? (src as "store_town" | "town_radius") : null,
    radiusKm: hasKm ? (km as number) : null,
    radiusWidened: widened === true,
  };
}

/**
 * hr#1784 (SCAN S3): normalise a UPC-A/EAN identity for comparison. A 12-digit
 * UPC-A is an EAN-13 with a leading 0, so pad it to 13; a 13-digit EAN-13 is
 * unchanged. This makes a padded UPC-A ("0038000001086") and its stripped wire
 * form ("038000001086") the SAME identity, so basket cells match regardless of
 * which form the crawler keyed. Only the 12→13 pad is applied; other lengths
 * pass through unchanged.
 */
export function eanIdentity(ean: string): string {
  return ean.length === 12 ? "0" + ean : ean;
}

export async function getBasketPrices(
  townSlug: string,
  items: { ean: string; qty: number }[],
  /**
   * #922 (request amplification): optional chain filter. v2 accepts a
   * comma-joined `chains=` param (live-verified 2026-12-09: comma-joined
   * returns EVERY listed chain; repeated `chains=` params silently keep only
   * the LAST value — always comma-join). The product page narrows the one-item
   * basket to the chains that carry the item (perChain), so the response stops
   * carrying stores of chains without the item. Omitted (or empty) → the
   * previous all-chains behaviour, unchanged for every other caller.
   */
  chains?: string[],
  /**
   * #1341 (RC4-T2a): OPTIONAL external cancellation signal. When it aborts,
   * the abort cancels the in-flight fetch, the response-body read AND any
   * retry backoff sleep; the rejection is an ApiCancelled (cause
   * "superseded"), never wrapped as a timeout and never retried. Omitted →
   * the pre-#1341 behavior, unchanged for every existing caller.
   */
  signal?: AbortSignal,
): Promise<BasketPrices> {
  await io(); // cacheComponents: staleness checks below read the current time.
  if (items.length === 0) {
    return { rows: [], dataDate: null, townHasData: false, unknownEans: [], mockMode: false, radius: null };
  }
  if (items.length > 50) {
    // v2 caps baskets at 50 distinct items (MAX_BASKET_ITEMS). Report an
    // honest error rather than silently truncating; kosarica surfaces it.
    throw new ApiError(422, "Košarica podržava najviše 50 različitih artikala po izračunu.");
  }
  try {
    const params: Record<string, string> = {
      town: townSlug,
      eans: items.map((i) => i.ean).join(","),
    };
    if (chains != null && chains.length > 0) params.chains = chains.join(",");
    // #1340: measured deadline ladder (BASKET_POLICY) replaces the blanket
    // 8 s timeout for this endpoint. #1341: the external cancellation signal
    // is threaded through so an abort cancels fetch, body read and backoff.
    const data = (await fetchV2("/basket/", params, BASKET_POLICY, undefined, signal)) as V2Basket;

    const seen = new Set<string>();
    const rows: BasketStoreRow[] = [];
    for (const s of data.stores) {
      const key = `${s.chain}:${s.store_code}`;
      if (seen.has(key)) continue; // v2 duplicate-row quirk — dedupe
      seen.add(key);
      const cells: BasketCell[] = items.map((it) => {
        // hr#1784: match by normalised identity so a padded UPC-A and its
        // stripped wire form are the same item.
        const found = (s.items ?? []).find(
          (x) => eanIdentity(x.ean) === eanIdentity(it.ean),
        );
        return {
          ean: it.ean,
          price: found?.price != null ? round2(found.price * it.qty) : null,
          // #1333 (RC3-T5b): the basket consumer takes the SAME bypass —
          // when the item answered `canonical_pack` (key present, even as
          // null), the cell's unitPrice is the parity value `unit_price_min`
          // (an explicit null stands as null — the raw crawler copy must not
          // leak in). Key absent → the legacy per-item `unit_price` is
          // unchanged. `price` keeps its per-item meaning either way.
          unitPrice:
            found != null && canonicalKeyPresent(found)
              ? isUsableRetailPrice(found.unit_price_min)
                ? found.unit_price_min
                : null
              : (found?.unit_price ?? null), // per unit — qty-independent, real
          // #202: the AK badge means a REAL discount only. Crawlers write
          // special_price == regular_price when no promotion exists (99.3% of
          // live rows), so `special_price != null` alone is a fake-discount
          // signal. Badge only when the claimed special is STRICTLY below the
          // regular price; null/missing/equal — including a bare boolean
          // claim with no value — → no badge (unknown ≠ false).
          special:
            found != null &&
            typeof found.special_price === "number" &&
            typeof found.regular_price === "number" &&
            found.special_price < found.regular_price,
          // hr#1433 ([A2-KUPUJEM#1]): the PER-ITEM price date — map the
          // item's own `price_date`, never the row's latestDate (siblings
          // can be priced on different days). Missing/null → null, never a
          // guess.
          date: found?.price_date ?? null,
        };
      });
      const missingCount = cells.filter((c) => c.price == null).length;
      const complete = missingCount === 0 && cells.length > 0;
      const latestDate = (s.items ?? [])
        .map((x) => x.price_date)
        .filter((d): d is string => d != null)
        .sort()
        .at(-1) ?? null;
      rows.push({
        store: {
          id: key,
          chainCode: s.chain,
          name: s.address ?? `${s.chain_name ?? s.chain} ${s.store_code}`,
          address: s.address ?? "",
          townSlug,
          // #1327 (RC1-T4b): the store's settlement when the wire labels it
          // (fellow-settlement offer) — map ONLY the key the wire carries;
          // an older API leaves it undefined (never fabricate a town).
          ...(s.town_name != null ? { townName: s.town_name } : {}),
        },
        chainCode: s.chain,
        // #1327 (RC1-T4b): offer provenance — map ONLY the keys the wire
        // carries; a row from an older API leaves them undefined (the web
        // ships BEFORE the API; never fabricate a value).
        ...(s.offer_scope != null ? { offerScope: s.offer_scope } : {}),
        ...(s.distance_km != null ? { distanceKm: s.distance_km } : {}),
        complete,
        missingCount,
        total: complete ? round2(cells.reduce((sum, c) => sum + (c.price ?? 0), 0)) : null,
        cells,
        latestDate,
        stale: latestDate != null && ageDays(latestDate) > STALE_DAYS,
      });
    }

    // Complete baskets first (cheapest qty-weighted total first); incomplete never compete.
    rows.sort((a, b) => {
      if (a.complete !== b.complete) return a.complete ? -1 : 1;
      if (a.complete && b.complete) return (a.total ?? 0) - (b.total ?? 0);
      return a.missingCount - b.missingCount || a.store.name.localeCompare(b.store.name, "hr");
    });

    const dataDate =
      rows.map((r) => r.latestDate).filter((d): d is string => d != null).sort().at(-1) ?? null;
    return {
      rows,
      dataDate,
      townHasData: rows.length > 0,
      unknownEans: data.unknown_eans ?? [],
      mockMode: false,
      // Issue #962: the response's own radius fields, parsed — never invented.
      radius: parseRadiusCoverage(data),
    };
  } catch (e) {
    // #256: prerender-boundary rejection → defer to request time, not fixtures.
    if (isPrerenderRejection(e)) throw e;
    // #1341: an external cancellation is NOT an outage — rethrow so the
    // caller skips the state update (no fixtures, no outage copy, no retry).
    if (e instanceof ApiCancelled) throw e;
    if (e instanceof ApiNotFound) {
      return { rows: [], dataDate: null, townHasData: false, unknownEans: [], mockMode: false, radius: null };
    }
    // #284: production never serves fixtures. The gate is folded into the
    // existing honest-outage guard below so EVERY town — including the demo
    // towns — takes the honest `error` shape in production, reusing this exact
    // return (no duplicated prose). In dev/test the guard still fires only for
    // non-demo towns, preserving the loud fixture behavior for demo towns.
    // mockMode:false (#314, per-response) → DEMO banner never fires.
    if (!fixturesAllowed() || !(DEMO_TOWN_SLUGS as readonly string[]).includes(townSlug)) {
      // #177: ApiUnavailable (network/timeout/5xx/429-exhausted) for a town
      // the fixture dataset does NOT cover. fixtureBasket() would return an
      // EMPTY result for it — which the UI misreads as "town has no stores"
      // (false absence claim; the town may have dozens of real stores). Fail
      // honest: surface the outage itself via the `error` field, which
      // /kosarica already renders through knownErrorLabel as an honest
      // retry banner. mockMode stays false — no synthetic prices are shown,
      // so the DEMO banner must not fire either. Nothing fixture-backed is
      // served, so this response flags itself mockMode:false (#314). Demo
      // towns keep the existing loud fixture behavior in dev.
      // String reuse, no new Croatian prose (lane rule): the wording is the
      // existing outage copy from app/kosarica/spremi/page.tsx.
      return {
        rows: [],
        dataDate: null,
        townHasData: false,
        unknownEans: [],
        mockMode: false,
        radius: null,
        error: "Izračun košarice trenutačno nije dostupan — pokušajte kasnije.",
      };
    }
    // #314: THIS response is the fixture fallback — it flags itself, loudly
    // and only for itself (kosarica renders the inline notice from it).
    // Fixtures carry no radius fields → radius: null (never invented).
    return { ...fixtureBasket(townSlug, items), mockMode: true, radius: null };
  }
}

// ── two-store plan (WIRED — POST /v2/basket/plan/, issue #120) ───────────────

/**
 * Additive radius-widening fields (issue #315, upstream #130): which store
 * set produced the plan and the radius applied. `radius_km` is null when the
 * town's own stores were used; `radius_widened` is true only when the 15 km
 * ring was empty and 30 km was applied (PLAN_WIDEN_RADIUS_MAX_KM). Verified
 * against fork/service/routers/v2.py and the running API (2026-12-07).
 */
export interface TwoStorePlanRadius {
  /** "store_town" = the town's own mapped stores; "town_radius" = the
   *  geospatial fallback for storeless towns. */
  storeSource: "store_town" | "town_radius" | null;
  /** The widening radius applied, in km; null when own stores were used. */
  radiusKm: number | null;
  /** true only when the 15 km ring was empty and 30 km was applied. */
  radiusWidened: boolean;
}

/**
 * A three-store visit plan (recommendation "multi", issue #315): storeA and
 * storeB plus storeC, and `improvementVsPair` — how much the third store
 * adds over the best two-store visit (null when no pair exists). Additive
 * next to TwoStorePlan: consumers that ignore storeC keep working.
 */
export interface TwoStorePlanMulti extends TwoStorePlan, TwoStorePlanRadius {
  storeC: TwoStorePlanStore;
  improvementVsPair: number | null;
}

/**
 * What getTwoStorePlan resolves to: a pair plan carrying the radius fields,
 * or a three-store plan. Both are assignable to TwoStorePlan (types.ts is
 * owned by another lane), so existing consumers compile unchanged.
 */
export type TwoStorePlanResult =
  | (TwoStorePlan & TwoStorePlanRadius)
  | TwoStorePlanMulti;

/**
 * #611 (S2 perf): the single-call result for consumers that need the
 * endpoint's own `note`/`recommendation` EVEN when there is no plan (the
 * /kosarica "why no split" card). Produced by getTwoStorePlan with
 * `{ withReason: true }` from ONE POST /v2/basket/plan/ response — the
 * duplicate second POST that used to re-fetch the same endpoint just to
 * read `note` is gone. `plan` follows the exact seam rule below (null =
 * "no real offer"); `note`/`recommendation` are the raw response fields
 * (null when the response omits them — never invented).
 */
export interface TwoStorePlanWithReason {
  plan: TwoStorePlanResult | null;
  note: string | null;
  recommendation: string | null;
}

/**
 * The owner's ask includes "a two-store visit for more savings". The pure
 * optimisation lives SERVER-SIDE in the vendored optimiser (cjena_etl/
 * basket_opt.py) behind POST /v2/basket/plan/ — this function is a thin
 * fetch, NEVER a competing optimiser. Every figure rendered comes from the
 * endpoint response; nothing is recomputed or invented here.
 *
 * Wire contract (verified against the live openapi.json + a live response,
 * 2026-12-07; re-verified for #315 the same day): request {"town": slug,
 * "items": [{ean, qty}]}; the field is `qty` (not `quantity`); malformed qty
 * → 400 (ApiNotFound); unknown EANs are reported, not fatal; >50 distinct
 * items → 400. Response carries recommendation ("single"|"pair"|"multi"|
 * "none"), degraded, note, single, pair (store_a/store_b/total/
 * saving_vs_single/trustworthy/untrustworthy_reason/split), three_store
 * (store_a/store_b/store_c/total/saving_vs_single/improvement_vs_pair/
 * trustworthy/untrustworthy_reason/split), and coverage (basket_size/
 * comparable_items/coverage_fraction/thin). Additive since #130:
 * store_source ("store_town"|"town_radius"), radius_km (null when the town's
 * own stores were used) and radius_widened (true only when the 15 km ring
 * was empty and 30 km was applied) — surfaced via TwoStorePlanRadius.
 *
 * NULL vs PLAN (the seam rule, followed exactly):
 * - recommendation "pair" with saving_vs_single > 0 → return the plan.
 * - recommendation "multi" (issue #315) with three_store present → return
 *   the THREE-STORE plan (storeA + storeB + storeC). Previously this
 *   function returned null unless recommendation === "pair", silently
 *   hiding every three-store split recommendation the optimiser made.
 * - recommendation "single" (incl. a saving==0 tie) or "none" → null; the UI
 *   HIDES the section. null is NEVER rendered as "two stores cost the same".
 * - degraded=true where a multi-store plan COMPLETES the shop but no single
 *   store does (single==null, saving_vs_single==null) → that IS a real
 *   offer: return it so the UI renders it with `note` and
 *   coverage.comparable_items/basket_size beside the (absent) saving. Read
 *   the note before trusting the number.
 *
 * Errors are honest: a failed call throws ApiError/ApiUnavailable (kosarica
 * shows an error state); a 400/404/422 throws ApiNotFound. No fixtures, no
 * fake "no savings".
 *
 * #611 (S2 perf) — ONE call carries the reason too: pass
 * `{ withReason: true }` and the function resolves
 * `{ plan, note, recommendation }` from the SAME single POST response —
 * plan figures still come from this endpoint's response only (the single
 * source of truth), and consumers that need `note` when the plan is null
 * (the /kosarica "why" card) never fire a second identical POST. The
 * two-argument form is UNCHANGED (resolves the plan or null) so every
 * existing consumer and test compiles and behaves identically.
 */
export async function getTwoStorePlan(
  townSlug: string,
  items: { ean: string; qty: number }[],
): Promise<TwoStorePlanResult | null>;
export async function getTwoStorePlan(
  townSlug: string,
  items: { ean: string; qty: number }[],
  options: { withReason: true },
): Promise<TwoStorePlanWithReason>;
export async function getTwoStorePlan(
  townSlug: string,
  items: { ean: string; qty: number }[],
  options?: { withReason?: boolean },
): Promise<TwoStorePlanResult | null | TwoStorePlanWithReason> {
  if (items.length === 0) {
    // No call made → no note to read either (#611: honest empty reason).
    return options?.withReason === true
      ? { plan: null, note: null, recommendation: null }
      : null;
  }
  if (items.length > 50) {
    // Same cap as GET /v2/basket/ (MAX_BASKET_ITEMS); report honestly.
    throw new ApiError(422, "Košarica podržava najviše 50 različitih artikala po izračunu.");
  }
  // Sum duplicate-EAN quantities (hand-built carts only; the UI basket is
  // already one-entry-per-EAN). Matches the "same product, more units" intent.
  const summed = new Map<string, number>();
  for (const it of items) {
    summed.set(it.ean, (summed.get(it.ean) ?? 0) + it.qty);
  }
  const payload = {
    town: townSlug,
    items: [...summed.entries()].map(([ean, qty]) => ({ ean, qty })),
  };
  // #611: ONE POST per call — the response carries the plan AND the note/
  // recommendation, so /kosarica reads the reason from THIS response instead
  // of firing a second identical POST (the old fetchPlanReason path).
  // #1340: BASKET_PLAN_POLICY — the optimizer's measured 6 s attempt deadline
  // from the RC4-T0 ladder (was: blanket 8 s / #979 two-retry shape).
  const d = (await postV2("/basket/plan/", payload, BASKET_PLAN_POLICY)) as Record<string, unknown>;
  const plan = mapBasketPlanResponse(d, townSlug);
  if (options?.withReason === true) {
    const rec = d.recommendation;
    return {
      plan,
      note: (d.note as string | null) ?? null,
      recommendation: typeof rec === "string" ? rec : null,
    };
  }
  return plan;
}

/**
 * Maps a raw POST /v2/basket/plan/ response to a TwoStorePlanResult (or null
 * per the seam rule documented on getTwoStorePlan). Pure — extracted for
 * #611 so the plan mapping runs for BOTH return shapes (plan-only and
 * withReason) from the SAME response object; every figure still comes from
 * the endpoint response, nothing is recomputed or invented here.
 */
function mapBasketPlanResponse(
  d: Record<string, unknown>,
  townSlug: string,
): TwoStorePlanResult | null {

  const storeRef = (r: unknown): TwoStorePlanStore => {
    const o = (r ?? {}) as Record<string, unknown>;
    return {
      storeId: String(o.store_id ?? ""),
      storeCode: (o.store_code as string | null) ?? null,
      address: (o.address as string | null) ?? null,
      chain: String(o.chain ?? ""),
      chainName: (o.chain_name as string | null) ?? null,
    };
  };
  const mapSplit = (block: Record<string, unknown>): TwoStorePlanSplitLine[] =>
    Array.isArray(block.split)
      ? (block.split as Record<string, unknown>[]).map<TwoStorePlanSplitLine>((l) => ({
          ean: String(l.ean ?? ""),
          storeId: String(l.store_id ?? ""),
          storeName: String(l.store_name ?? ""),
          unitPrice: (l.unit_price as number | null) ?? null,
          qty: Number(l.qty ?? 0),
          lineTotal: (l.line_total as number | null) ?? null,
        }))
      : [];
  const cov = (d.coverage ?? {}) as Record<string, unknown>;
  const coverage: TwoStorePlanCoverage = {
    basketSize: Number(cov.basket_size ?? 0),
    comparableItems: Number(cov.comparable_items ?? 0),
    coverageFraction: Number(cov.coverage_fraction ?? 0),
    thin: Boolean(cov.thin),
  };
  const single = d.single as Record<string, unknown> | null | undefined;
  // Additive #130 fields: which store set produced the plan and the radius
  // applied. store_source is normalised to the two known values — anything
  // unexpected degrades to null, never a guessed string.
  const src = d.store_source;
  const radius: TwoStorePlanRadius = {
    storeSource: src === "store_town" || src === "town_radius" ? src : null,
    radiusKm: (d.radius_km as number | null | undefined) ?? null,
    radiusWidened: Boolean(d.radius_widened),
  };
  const common = {
    town: String(d.town ?? townSlug),
    townName: (d.town_name as string | null) ?? null,
    asOf: (d.as_of as string | null) ?? null,
    degraded: Boolean(d.degraded),
    note: (d.note as string | null) ?? null,
  };
  const singleBits = {
    singleTotal: single != null ? ((single.total as number | null) ?? null) : null,
    singleStoreName:
      single != null
        ? ((single.address as string | null) ??
          ((single.chain_name as string | null) ?? null))
        : null,
  };

  const recommendation = d.recommendation as string | undefined;

  // Issue #315: the optimiser's three-store answer ("multi") is a real
  // offer — return it (storeA + storeB + storeC) instead of dropping it.
  if (recommendation === "multi") {
    const t3 = d.three_store as Record<string, unknown> | null | undefined;
    if (!t3) return null; // defensive: "multi" recommended but no three_store object
    const saving = t3.saving_vs_single as number | null | undefined;
    const improvement = t3.improvement_vs_pair as number | null | undefined;
    const pair = d.pair as Record<string, unknown> | null | undefined;
    // Same seam rule as the pair path below: a real offer is a strict saving
    // over the best single store, a strict improvement over the best pair,
    // or a COMPLETION (no single store finishes the shop). Tie/loss → hide.
    const isCompletion = single == null && pair == null && saving == null;
    if (
      !((saving != null && saving > 0) ||
        (improvement != null && improvement > 0) ||
        isCompletion)
    ) {
      return null;
    }
    return {
      ...common,
      ...radius,
      storeA: storeRef(t3.store_a),
      storeB: storeRef(t3.store_b),
      storeC: storeRef(t3.store_c),
      total: (t3.total as number | null) ?? null,
      savingVsSingle: saving ?? null,
      improvementVsPair: improvement ?? null,
      ...singleBits,
      trustworthy: Boolean(t3.trustworthy),
      untrustworthyReason: (t3.untrustworthy_reason as string | null) ?? null,
      split: mapSplit(t3),
      coverage,
    };
  }

  if (recommendation !== "pair") return null; // "single" (incl. tie) / "none" → hide

  const pair = d.pair as Record<string, unknown> | null | undefined;
  if (!pair) return null; // defensive: "pair" recommended but no pair object

  const saving = pair.saving_vs_single as number | null | undefined;
  // A real offer is either a strict saving over the best single store, or a
  // COMPLETION (no single store finishes the shop; saving_vs_single is null).
  const isCompletion = single == null && saving == null;
  if (!((saving != null && saving > 0) || isCompletion)) return null; // tie/loss → hide

  return {
    ...common,
    ...radius,
    storeA: storeRef(pair.store_a),
    storeB: storeRef(pair.store_b),
    total: (pair.total as number | null) ?? null,
    savingVsSingle: (saving as number | null) ?? null,
    ...singleBits,
    trustworthy: Boolean(pair.trustworthy),
    untrustworthyReason: (pair.untrustworthy_reason as string | null) ?? null,
    split: mapSplit(pair),
    coverage,
  };
}

// ── registration (register-path lane contract, frozen 2026-12-06) ───────────

/**
 * WIRED (live): POST /v2/users/ with {"name"} — 201 → {id, name, api_key,
 * created_at}. The api_key is returned ONCE: the form stores it in
 * localStorage ("cjena_api_key") and it is sent thereafter ONLY as
 * Authorization: Bearer (#67), never as a query param. Name is the only
 * field (no email/phone — contact data awaits #68). Errors are surfaced
 * honestly to the form: 422 invalid name, 429 rate-limited (Retry-After),
 * 503 registration DB not configured. No fixture fallback — registration
 * must say the truth, not pretend.
 */
export async function registerUser(name: string): Promise<RegisterResult> {
  let res: Response;
  try {
    res = await fetch(v2Url("/users/"), {
      method: "POST",
      cache: "no-store",
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
      headers: { ...authHeaders(), "content-type": "application/json" },
      body: JSON.stringify({ name }),
    });
  } catch (e) {
    throw new ApiError(0, `Registracija nije moguća — API nedostupan (${describeError(e)})`);
  }
  if (res.status === 201) {
    const d = (await res.json()) as {
      id: number;
      name: string;
      api_key: string;
      created_at: string;
    };
    return { id: d.id, name: d.name, apiKey: d.api_key, createdAt: d.created_at };
  }
  if (res.status === 429) {
    const ra = Number(res.headers.get("retry-after"));
    const wait =
      Number.isFinite(ra) && ra > 0 ? ` — pokušajte ponovno za ${Math.ceil(ra)} s` : "";
    throw new ApiError(429, `Previše zahtjeva${wait}`);
  }
  if (res.status === 503) {
    throw new ApiError(503, "Registracija trenutačno nije dostupna — pokušajte kasnije");
  }
  if (res.status === 422) {
    throw new ApiError(422, "Ime nije valjano — unesite 1 do 255 znakova (razmaci s krajeva se uklanjaju)");
  }
  throw new ApiError(res.status, `Registracija nije uspjela (HTTP ${res.status})`);
}

export { STALE_DAYS, parseIsoNoon } from "./fixtures";
