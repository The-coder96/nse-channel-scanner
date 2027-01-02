/**
 * Cloudflare Worker backend for NSE Channel Scanner Dashboard.
 * Provides read-only Sahi Trade API integration (`marketdata.read`, plus optional `funds.read`)
 * behind a constant-time PIN gate (`X-Dashboard-Pin`).
 *
 * Required Cloudflare Worker runtime bindings (NEVER hardcode in git):
 *   Secrets: SAHI_KEY_ID, SAHI_SECRET, SAHI_TOTP_SECRET, DASHBOARD_PIN
 *   KV:      SAHI_CACHE
 *   Assets:  ASSETS (serves ./docs)
 */

const SAHI_AUTH_URL = "https://apis.sahi.com/api/v1/apikeys/token";
const SAHI_API_BASE = "https://direct.sahi.com";
const MARGINS_ORDER_PATH = "/v1/margins/order";
const SCRIP_MASTER_URL = "https://assets.sahi.com/external/instruments.csv";
const SAHI_USER_AGENT = "AlphaResearchDesk/1.0";

const TOKEN_KV_KEY = "sahi:access_token:v2";
const SYM_KV_PREFIX = "sahi:sym:v1:";
const QUOTES_KV_PREFIX = "sahi:quotes:v2:";
const MARGIN_LTP_KV_PREFIX = "sahi:margin_q:v2:";
const OPT_ENTRY_KV_PREFIX = "sahi:opt_entry:v2:";
const MARGIN_ORDER_KV_PREFIX = "sahi:fut_margin:v1:";

const IST_OFFSET_MS = 5.5 * 60 * 60 * 1000;
const DAY_MS = 24 * 60 * 60 * 1000;
const TOKEN_BUFFER_MS = 5 * 60 * 1000;
const QUOTES_TTL_SEC = 30;
const MARGIN_LTP_TTL_SEC = 20;
const MARGIN_ORDER_TTL_SEC = 30 * 60;
const OPT_ENTRY_TTL_SEC = 7 * 24 * 60 * 60;
const OPT_ENTRY_MISS_TTL_SEC = 24 * 60 * 60;
const MAX_LTP_BATCH = 100;
const MAX_CANDIDATE_STRIKES = 26;
const LTP_MIN_INTERVAL_MS = 1150;
const MARGIN_MIN_INTERVAL_MS = 220;
const MAX_RETRY_AFTER_SEC = 5;
const DEFAULT_RETRY_AFTER_MS = 1200;
const MIN_ROLL_DTE = 5;
const FUTURES_MARGIN_RATE_PCT = 22;
const FUTURES_MARGIN_RATE = FUTURES_MARGIN_RATE_PCT / 100;
const FUNDS_READ_NOTE = "Enable funds.read on Sahi key for exact SPAN+ELM";

const UNCONFIGURED_MESSAGE = "Sahi API secrets not configured yet in Cloudflare";

const BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

// Fast L1 isolate caches (KV remains the persistent L2 cache)
let memToken = null; // { access_token: string, expires_at_ms: number, scope: string }
let lastLtpCallMs = 0;
let nextLtpAllowedMs = 0;
let lastMarginCallMs = 0;
let nextMarginAllowedMs = 0;
const memQuotes = new Map(); // key -> { expires_at_ms: number, payload: object }
const memMarginLtp = new Map(); // key -> { expires_at_ms: number, queriedIds: number[], ltpById: object }
const memOptEntry = new Map(); // key -> { expires_at_ms: number, found: boolean, entry_price: number | null, candle_ts: number | null }
const memFutMargin = new Map(); // key -> { expires_at_ms: number, exact_margin: number, span_margin: number | null, elm_margin: number | null }

// ---------------------------------------------------------------------------
// Response & Security Helpers
// ---------------------------------------------------------------------------

function jsonResponse(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function unconfiguredResponse() {
  return jsonResponse({
    ok: false,
    configured: false,
    message: UNCONFIGURED_MESSAGE,
  }, 200);
}

function hasKvBinding(env) {
  return Boolean(
    env &&
    env.SAHI_CACHE &&
    typeof env.SAHI_CACHE.get === "function" &&
    typeof env.SAHI_CACHE.put === "function" &&
    typeof env.SAHI_CACHE.delete === "function"
  );
}

function hasSahiBindings(env) {
  return Boolean(
    env &&
    typeof env.SAHI_KEY_ID === "string" && env.SAHI_KEY_ID.trim() &&
    typeof env.SAHI_SECRET === "string" && env.SAHI_SECRET.trim() &&
    typeof env.SAHI_TOTP_SECRET === "string" && env.SAHI_TOTP_SECRET.trim() &&
    hasKvBinding(env)
  );
}

function hasPinBinding(env) {
  return Boolean(env && typeof env.DASHBOARD_PIN === "string" && env.DASHBOARD_PIN.trim());
}

/**
 * Constant-time string comparison using SHA-256 digests so length differences
 * never leak timing information.
 */
async function constantTimeEqual(a, b) {
  const enc = new TextEncoder();
  const [hashA, hashB] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(String(a ?? ""))),
    crypto.subtle.digest("SHA-256", enc.encode(String(b ?? ""))),
  ]);
  const bytesA = new Uint8Array(hashA);
  const bytesB = new Uint8Array(hashB);
  let diff = 0;
  for (let i = 0; i < bytesA.length; i++) {
    diff |= bytesA[i] ^ bytesB[i];
  }
  return diff === 0;
}

// ---------------------------------------------------------------------------
// Time (IST) Helpers
// ---------------------------------------------------------------------------

function getNext0600IstMs(nowMs = Date.now()) {
  const ist = new Date(nowMs + IST_OFFSET_MS);
  const y = ist.getUTCFullYear();
  const m = ist.getUTCMonth();
  const d = ist.getUTCDate();
  const h = ist.getUTCHours();
  const targetDay = h < 6 ? d : d + 1;
  return Date.UTC(y, m, targetDay, 6, 0, 0) - IST_OFFSET_MS;
}

function getTodayIstDayUtcMs(nowMs = Date.now()) {
  const ist = new Date(nowMs + IST_OFFSET_MS);
  return Date.UTC(ist.getUTCFullYear(), ist.getUTCMonth(), ist.getUTCDate());
}

function getTtlUntil0600IstSec(nowMs = Date.now(), bufferMs = TOKEN_BUFFER_MS) {
  const targetMs = getNext0600IstMs(nowMs) - bufferMs;
  const sec = Math.floor((targetMs - nowMs) / 1000);
  // Cloudflare KV requires expirationTtl >= 60
  return Math.max(60, sec);
}

function parseDdMmYyyyUtcMs(str) {
  const m = String(str || "").trim().match(/^(\d{2})-(\d{2})-(\d{4})$/);
  if (!m) return null;
  const dd = Number(m[1]);
  const mm = Number(m[2]);
  const yyyy = Number(m[3]);
  if (mm < 1 || mm > 12 || dd < 1 || dd > 31) return null;
  return Date.UTC(yyyy, mm - 1, dd);
}

function computeDte(expiryDateStr, nowMs = Date.now()) {
  const expUtcMs = parseDdMmYyyyUtcMs(expiryDateStr);
  if (expUtcMs === null) return null;
  return Math.round((expUtcMs - getTodayIstDayUtcMs(nowMs)) / DAY_MS);
}

// ---------------------------------------------------------------------------
// RFC 6238 TOTP (Web Crypto HMAC-SHA1)
// ---------------------------------------------------------------------------

function base32Decode(input) {
  const cleaned = String(input || "").toUpperCase().replace(/[\s=-]+/g, "");
  if (!cleaned) {
    throw new Error("TOTP secret is empty");
  }
  let bits = 0;
  let value = 0;
  const out = [];
  for (let i = 0; i < cleaned.length; i++) {
    const idx = BASE32_ALPHABET.indexOf(cleaned[i]);
    if (idx === -1) {
      throw new Error("Invalid Base32 character in TOTP secret");
    }
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return new Uint8Array(out);
}

async function generateTotp(base32Secret, timestampMs = Date.now(), stepSec = 30) {
  const keyBytes = base32Decode(base32Secret);
  const counter = Math.floor(timestampMs / 1000 / stepSec);
  const counterBuf = new ArrayBuffer(8);
  const view = new DataView(counterBuf);
  view.setUint32(0, Math.floor(counter / 0x100000000), false);
  view.setUint32(4, counter >>> 0, false);

  const key = await crypto.subtle.importKey(
    "raw",
    keyBytes,
    { name: "HMAC", hash: "SHA-1" },
    false,
    ["sign"]
  );
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, counterBuf));
  const offset = sig[sig.length - 1] & 0x0f;
  const codeInt =
    ((sig[offset] & 0x7f) << 24) |
    ((sig[offset + 1] & 0xff) << 16) |
    ((sig[offset + 2] & 0xff) << 8) |
    (sig[offset + 3] & 0xff);
  return String(codeInt % 1_000_000).padStart(6, "0");
}

// ---------------------------------------------------------------------------
// Sahi Auth & Market Data Client
// ---------------------------------------------------------------------------

function isTokenUsable(entry, nowMs = Date.now()) {
  return Boolean(
    entry &&
    typeof entry.access_token === "string" &&
    entry.access_token &&
    typeof entry.expires_at_ms === "number" &&
    entry.expires_at_ms - nowMs > TOKEN_BUFFER_MS
  );
}

async function clearCachedToken(env) {
  memToken = null;
  if (hasKvBinding(env)) {
    try {
      await env.SAHI_CACHE.delete(TOKEN_KV_KEY);
    } catch (_) {
      // Ignore transient KV delete failure
    }
  }
}

function sanitizeDiagnosticText(raw, secretValues = [], maxLen = 140) {
  let text = String(raw ?? "")
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]*>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'");

  for (const s of secretValues) {
    if (typeof s === "string" && s.length >= 4) {
      text = text.split(s).join("[REDACTED]");
    }
  }

  text = text
    .replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [REDACTED]")
    .replace(/\bpk_[A-Za-z0-9_-]+/g, "[REDACTED_KEY]")
    .replace(/\bsahi_sk_[A-Za-z0-9_-]+/g, "[REDACTED_SECRET]")
    .replace(/\beyJ[A-Za-z0-9_.-]+/g, "[REDACTED_TOKEN]")
    .replace(/\s+/g, " ")
    .trim();

  if (text.length > maxLen) {
    return `${text.slice(0, maxLen).trimEnd()}...`;
  }
  return text;
}

async function buildUpstreamErrorMessage(res, label, env, extraSecrets = []) {
  const contentType = (res.headers.get("content-type") || "").trim();
  const server = (res.headers.get("server") || "").trim();
  const cfRay = (res.headers.get("cf-ray") || "").trim();
  const secretValues = [
    env && typeof env.SAHI_KEY_ID === "string" ? env.SAHI_KEY_ID.trim() : "",
    env && typeof env.SAHI_SECRET === "string" ? env.SAHI_SECRET.trim() : "",
    env && typeof env.SAHI_TOTP_SECRET === "string" ? env.SAHI_TOTP_SECRET.trim() : "",
    env && typeof env.DASHBOARD_PIN === "string" ? env.DASHBOARD_PIN.trim() : "",
    ...extraSecrets,
  ].filter(Boolean);

  let rawText = "";
  try {
    rawText = await res.text();
  } catch (_) {}

  let parsed = null;
  const trimmedBody = rawText.trim();
  if (
    contentType.toLowerCase().includes("json") ||
    trimmedBody.startsWith("{") ||
    trimmedBody.startsWith("[")
  ) {
    try {
      const candidate = JSON.parse(trimmedBody);
      if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
        parsed = candidate;
      }
    } catch (_) {}
  }

  const metaParts = [`content-type: ${contentType || "unknown"}`];

  if (parsed) {
    const fieldParts = [];
    const pickStr = (v) => {
      if (typeof v === "string" || typeof v === "number") return String(v);
      return "";
    };
    const code = pickStr(parsed.code);
    const errorVal = typeof parsed.error === "object" && parsed.error !== null
      ? pickStr(parsed.error.code || parsed.error.message || "")
      : pickStr(parsed.error);
    const message = pickStr(parsed.message);
    const requestId = pickStr(parsed.request_id);

    if (code) fieldParts.push(`code=${sanitizeDiagnosticText(code, secretValues, 80)}`);
    if (errorVal) fieldParts.push(`error=${sanitizeDiagnosticText(errorVal, secretValues, 120)}`);
    if (message) fieldParts.push(`message=${sanitizeDiagnosticText(message, secretValues, 180)}`);
    if (requestId) fieldParts.push(`request_id=${sanitizeDiagnosticText(requestId, secretValues, 80)}`);

    const fieldsSuffix = fieldParts.length ? ` ${fieldParts.join(" | ")}` : "";
    return `${label} failed with HTTP ${res.status} [${metaParts.join("; ")}]${fieldsSuffix}`;
  }

  if (server) metaParts.push(`server: ${sanitizeDiagnosticText(server, secretValues, 60)}`);
  if (cfRay) metaParts.push(`cf-ray: ${sanitizeDiagnosticText(cfRay, secretValues, 60)}`);
  const preview = sanitizeDiagnosticText(rawText, secretValues, 140);
  return `${label} failed with HTTP ${res.status} [${metaParts.join("; ")}]${preview ? ` ${preview}` : ""}`;
}

function parseScopeSet(scopeStr) {
  if (typeof scopeStr !== "string") return new Set();
  return new Set(scopeStr.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean));
}

function tokenHasFundsRead(tokenEntry) {
  if (!tokenEntry || typeof tokenEntry.scope !== "string" || !tokenEntry.scope.trim()) {
    return true;
  }
  return parseScopeSet(tokenEntry.scope).has("funds.read");
}

async function mintAccessTokenWithScopes(env, keyId, secret, totp, scopes) {
  return fetch(SAHI_AUTH_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Accept": "application/json",
      "User-Agent": SAHI_USER_AGENT,
    },
    body: JSON.stringify({
      key_id: keyId,
      secret,
      totp,
      scopes,
    }),
  });
}

async function getAccessTokenEntry(env, { forceRefresh = false } = {}) {
  const nowMs = Date.now();
  if (!forceRefresh) {
    if (isTokenUsable(memToken, nowMs)) {
      return memToken;
    }
    try {
      const kvToken = await env.SAHI_CACHE.get(TOKEN_KV_KEY, "json");
      if (isTokenUsable(kvToken, nowMs)) {
        memToken = kvToken;
        return kvToken;
      }
    } catch (_) {
      // Fall through to mint
    }
  }

  const keyId = env.SAHI_KEY_ID.trim();
  const secret = env.SAHI_SECRET.trim();
  const totpSecret = env.SAHI_TOTP_SECRET.trim();
  const totp = await generateTotp(totpSecret, nowMs);

  let requestedScopes = ["marketdata.read", "funds.read"];
  let mintRes = await mintAccessTokenWithScopes(env, keyId, secret, totp, requestedScopes);

  // If the Sahi key is Market-data-only (lacks funds.read), fall back once to marketdata.read
  // so quotes, candles, and the Margin modal never break.
  if (!mintRes.ok && (mintRes.status === 400 || mintRes.status === 403 || mintRes.status === 422)) {
    const errText = await mintRes.clone().text().catch(() => "");
    if (/scope|funds\.read|not allowed|insufficient|forbidden/i.test(errText)) {
      try { await mintRes.text(); } catch (_) {}
      requestedScopes = ["marketdata.read"];
      mintRes = await mintAccessTokenWithScopes(env, keyId, secret, totp, requestedScopes);
    }
  }

  if (!mintRes.ok) {
    const errMsg = await buildUpstreamErrorMessage(mintRes, "Sahi auth", env, [totp]);
    const err = new Error(errMsg);
    err.status = mintRes.status;
    throw err;
  }

  const data = await mintRes.json();
  if (!data || typeof data.access_token !== "string" || !data.access_token) {
    throw new Error("Sahi auth response missing access_token");
  }

  let expiresAtMs = null;
  if (typeof data.expires_at === "string") {
    const parsed = Date.parse(data.expires_at);
    if (Number.isFinite(parsed)) expiresAtMs = parsed;
  }
  if (expiresAtMs === null && Number.isFinite(Number(data.expires_in))) {
    expiresAtMs = nowMs + Number(data.expires_in) * 1000;
  }
  if (expiresAtMs === null) {
    expiresAtMs = getNext0600IstMs(nowMs);
  }

  const grantedScope = typeof data.scope === "string" && data.scope.trim()
    ? data.scope.trim()
    : requestedScopes.join(" ");

  const entry = {
    access_token: data.access_token,
    expires_at_ms: expiresAtMs,
    scope: grantedScope,
  };
  memToken = entry;

  const ttlSec = Math.max(60, Math.floor((expiresAtMs - nowMs - TOKEN_BUFFER_MS) / 1000));
  try {
    await env.SAHI_CACHE.put(TOKEN_KV_KEY, JSON.stringify(entry), { expirationTtl: ttlSec });
  } catch (_) {
    // Non-fatal: keep L1 token active for this isolate
  }

  return entry;
}

async function getAccessToken(env, opts) {
  const entry = await getAccessTokenEntry(env, opts);
  return entry.access_token;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForLtpSlot() {
  const now = Date.now();
  const minFromLast = lastLtpCallMs > 0 ? lastLtpCallMs + LTP_MIN_INTERVAL_MS : 0;
  const target = Math.max(nextLtpAllowedMs, minFromLast);
  const waitMs = Math.max(0, target - now);
  const slotStart = now + waitMs;
  nextLtpAllowedMs = slotStart + LTP_MIN_INTERVAL_MS;
  if (waitMs > 0) {
    await sleep(waitMs);
  }
}

async function waitForMarginSlot() {
  const now = Date.now();
  const minFromLast = lastMarginCallMs > 0 ? lastMarginCallMs + MARGIN_MIN_INTERVAL_MS : 0;
  const target = Math.max(nextMarginAllowedMs, minFromLast);
  const waitMs = Math.max(0, target - now);
  const slotStart = now + waitMs;
  nextMarginAllowedMs = slotStart + MARGIN_MIN_INTERVAL_MS;
  if (waitMs > 0) {
    await sleep(waitMs);
  }
}

async function sahiGetJson(env, pathWithQuery, { retried = false, rateLimitRetried = false } = {}) {
  const isRateLimitedMd =
    pathWithQuery.startsWith("/v1/marketdata/ltp") ||
    pathWithQuery.startsWith("/v1/marketdata/quotes") ||
    pathWithQuery.startsWith("/v1/marketdata/candles");
  if (isRateLimitedMd) {
    await waitForLtpSlot();
    lastLtpCallMs = Date.now();
  }

  const token = await getAccessToken(env, { forceRefresh: false });
  const res = await fetch(`${SAHI_API_BASE}${pathWithQuery}`, {
    method: "GET",
    headers: {
      "Authorization": `Bearer ${token}`,
      "Accept": "application/json",
      "User-Agent": SAHI_USER_AGENT,
    },
  });

  if (res.status === 401 && !retried) {
    await clearCachedToken(env);
    await getAccessToken(env, { forceRefresh: true });
    return sahiGetJson(env, pathWithQuery, { retried: true, rateLimitRetried });
  }

  if (res.status === 429 && isRateLimitedMd && !rateLimitRetried) {
    const rawRetry = (res.headers.get("retry-after") || "").trim();
    let delayMs = DEFAULT_RETRY_AFTER_MS;
    if (/^\d+$/.test(rawRetry)) {
      const retrySec = Number(rawRetry);
      if (retrySec > MAX_RETRY_AFTER_SEC) {
        const route = pathWithQuery.split("?")[0];
        const errMsg = await buildUpstreamErrorMessage(res, `Sahi API ${route}`, env, [token]);
        const err = new Error(errMsg);
        err.status = res.status;
        throw err;
      }
      delayMs = retrySec * 1000 + 150;
    }
    // Drain body cleanly and schedule the single retry right after delayMs
    try { await res.text(); } catch (_) {}
    const retryAt = Date.now() + delayMs;
    lastLtpCallMs = retryAt - LTP_MIN_INTERVAL_MS;
    nextLtpAllowedMs = retryAt;
    await sleep(delayMs);
    return sahiGetJson(env, pathWithQuery, { retried, rateLimitRetried: true });
  }

  if (!res.ok) {
    const route = pathWithQuery.split("?")[0];
    const errMsg = await buildUpstreamErrorMessage(res, `Sahi API ${route}`, env, [token]);
    const err = new Error(errMsg);
    err.status = res.status;
    throw err;
  }

  return res.json();
}

async function sahiPostJson(env, path, body, { retried = false, rateLimitRetried = false } = {}) {
  const isMarginRoute = path.startsWith("/v1/margins/");
  if (isMarginRoute) {
    await waitForMarginSlot();
    lastMarginCallMs = Date.now();
  }

  const token = await getAccessToken(env, { forceRefresh: false });
  const res = await fetch(`${SAHI_API_BASE}${path}`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${token}`,
      "Content-Type": "application/json",
      "Accept": "application/json",
      "User-Agent": SAHI_USER_AGENT,
    },
    body: JSON.stringify(body),
  });

  if (res.status === 401 && !retried) {
    await clearCachedToken(env);
    await getAccessToken(env, { forceRefresh: true });
    return sahiPostJson(env, path, body, { retried: true, rateLimitRetried });
  }

  if (res.status === 429 && isMarginRoute && !rateLimitRetried) {
    const rawRetry = (res.headers.get("retry-after") || "").trim();
    let delayMs = DEFAULT_RETRY_AFTER_MS;
    if (/^\d+$/.test(rawRetry)) {
      const retrySec = Number(rawRetry);
      if (retrySec > MAX_RETRY_AFTER_SEC) {
        const errMsg = await buildUpstreamErrorMessage(res, `Sahi API ${path}`, env, [token]);
        const err = new Error(errMsg);
        err.status = res.status;
        throw err;
      }
      delayMs = retrySec * 1000 + 150;
    }
    try { await res.text(); } catch (_) {}
    const retryAt = Date.now() + delayMs;
    lastMarginCallMs = retryAt - MARGIN_MIN_INTERVAL_MS;
    nextMarginAllowedMs = retryAt;
    await sleep(delayMs);
    return sahiPostJson(env, path, body, { retried, rateLimitRetried: true });
  }

  if (!res.ok) {
    const errMsg = await buildUpstreamErrorMessage(res, `Sahi API ${path}`, env, [token]);
    const err = new Error(errMsg);
    err.status = res.status;
    throw err;
  }

  return res.json();
}

function toNonNegativePaise(v) {
  if (typeof v === "number" && Number.isFinite(v) && v >= 0) return v;
  if (typeof v === "string" && v.trim() !== "") {
    const n = Number(v);
    if (Number.isFinite(n) && n >= 0) return n;
  }
  return null;
}

function toPositivePaise(v) {
  if (typeof v === "number" && Number.isFinite(v) && v > 0) return v;
  if (typeof v === "string" && v.trim() !== "") {
    const n = Number(v);
    if (Number.isFinite(n) && n > 0) return n;
  }
  return null;
}

/**
 * Extract best non-zero price in paise from a Sahi quote/ltp entry.
 * Official Sahi `/v1/marketdata/quotes` fields: `last_trade_price`, `prev_close_price`.
 * Falls back to alternate close/LTP keys so weekend/after-hours 0/null LTP still resolves.
 * Returns { price: number (INR), source: "ltp" | "prev_close" } | null.
 */
function extractBestQuotePrice(node) {
  const direct = toPositivePaise(node);
  if (direct !== null) {
    return { price: round2(direct / 100), source: "ltp" };
  }
  if (!node || typeof node !== "object") return null;

  for (const k of ["last_trade_price", "ltp", "last_price", "last_traded_price", "price"]) {
    const p = toPositivePaise(node[k]);
    if (p !== null) {
      return { price: round2(p / 100), source: "ltp" };
    }
  }

  for (const k of ["prev_close_price", "prev_close", "previous_close", "close_price", "close"]) {
    const p = toPositivePaise(node[k]);
    if (p !== null) {
      return { price: round2(p / 100), source: "prev_close" };
    }
  }

  if (node.ohlc && typeof node.ohlc === "object") {
    const p = toPositivePaise(node.ohlc.close);
    if (p !== null) {
      return { price: round2(p / 100), source: "prev_close" };
    }
  }

  return null;
}

function summarizeRawSampleValue(v) {
  if (v === null) return null;
  if (typeof v === "number" || typeof v === "boolean") return v;
  if (typeof v === "string") return `str(${v.length})`;
  if (Array.isArray(v)) return `arr(${v.length})`;
  if (typeof v === "object") return "obj";
  return typeof v;
}

function buildQuotesDebugSummary(endpoint, queriedCount, payload) {
  const sampleTopKeys = payload && typeof payload === "object" && !Array.isArray(payload)
    ? Object.keys(payload).slice(0, 8)
    : (Array.isArray(payload) ? ["<array>"] : [typeof payload]);

  const dataNode = payload && typeof payload === "object" && !Array.isArray(payload) && payload.data && typeof payload.data === "object"
    ? payload.data
    : payload;

  let returnedKeysCount = 0;
  let sampleEntryKeys = [];
  const sampleRawValues = {};

  if (dataNode && typeof dataNode === "object" && !Array.isArray(dataNode)) {
    const keys = Object.keys(dataNode);
    returnedKeysCount = keys.length;
    const firstKey = keys.find((k) => dataNode[k] && typeof dataNode[k] === "object") ?? keys[0];
    if (firstKey !== undefined) {
      const sample = dataNode[firstKey];
      if (sample && typeof sample === "object" && !Array.isArray(sample)) {
        sampleEntryKeys = Object.keys(sample).slice(0, 12);
        for (const k of ["last_trade_price", "prev_close_price", "ltp", "last_traded_price", "close", "open_price"]) {
          if (Object.prototype.hasOwnProperty.call(sample, k)) {
            sampleRawValues[k] = summarizeRawSampleValue(sample[k]);
          }
        }
      } else {
        sampleRawValues.value = summarizeRawSampleValue(sample);
      }
    }
  } else if (Array.isArray(dataNode)) {
    returnedKeysCount = dataNode.length;
    const sample = dataNode[0];
    if (sample && typeof sample === "object") {
      sampleEntryKeys = Object.keys(sample).slice(0, 12);
      for (const k of ["last_trade_price", "prev_close_price", "ltp", "last_traded_price", "close"]) {
        if (Object.prototype.hasOwnProperty.call(sample, k)) {
          sampleRawValues[k] = summarizeRawSampleValue(sample[k]);
        }
      }
    }
  }

  return {
    endpoint,
    query_style: "repeated_i",
    queried_count: queriedCount,
    returned_keys_count: returnedKeysCount,
    sample_top_keys: sampleTopKeys,
    sample_entry_keys: sampleEntryKeys,
    sample_raw_values: sampleRawValues,
  };
}

/**
 * Parse Sahi `/v1/marketdata/quotes` (or `/ltp`) response into
 * Map<instrument_id, { price: number (INR), source: "ltp" | "prev_close" }>.
 * Official response shape: `{ "data": { "12027": { "last_trade_price": 251000, "prev_close_price": 250200, ... } } }`.
 */
function parseQuotesResponse(payload, requestedIds) {
  const out = new Map();
  const idSet = new Set(requestedIds.map((id) => Number(id)));

  const ingestMap = (obj) => {
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) return false;
    let foundAny = false;
    for (const [k, v] of Object.entries(obj)) {
      const numId = Number(k);
      if (Number.isInteger(numId) && idSet.has(numId)) {
        const best = extractBestQuotePrice(v);
        if (best !== null) {
          out.set(numId, best);
          foundAny = true;
        }
      } else if (v && typeof v === "object" && Number.isInteger(Number(v.instrument_id))) {
        const innerId = Number(v.instrument_id);
        const best = extractBestQuotePrice(v);
        if (idSet.has(innerId) && best !== null) {
          out.set(innerId, best);
          foundAny = true;
        }
      }
    }
    return foundAny;
  };

  const ingestArray = (arr) => {
    if (!Array.isArray(arr)) return false;
    let foundAny = false;
    for (const item of arr) {
      if (!item || typeof item !== "object") continue;
      const itemId = Number(item.instrument_id ?? item.id);
      if (!Number.isInteger(itemId) || !idSet.has(itemId)) continue;
      const best = extractBestQuotePrice(item);
      if (best !== null) {
        out.set(itemId, best);
        foundAny = true;
      }
    }
    return foundAny;
  };

  if (Array.isArray(payload)) {
    ingestArray(payload);
  } else if (payload && typeof payload === "object") {
    if (Array.isArray(payload.data)) ingestArray(payload.data);
    else if (payload.data && typeof payload.data === "object") ingestMap(payload.data);

    if (out.size === 0 && Array.isArray(payload.quotes)) ingestArray(payload.quotes);
    else if (out.size === 0 && payload.quotes && typeof payload.quotes === "object") ingestMap(payload.quotes);

    if (out.size === 0 && Array.isArray(payload.prices)) ingestArray(payload.prices);
    else if (out.size === 0 && payload.prices && typeof payload.prices === "object") ingestMap(payload.prices);

    if (out.size === 0 && Array.isArray(payload.ltp)) ingestArray(payload.ltp);
    else if (out.size === 0 && payload.ltp && typeof payload.ltp === "object") ingestMap(payload.ltp);

    if (out.size === 0 && Array.isArray(payload.items)) ingestArray(payload.items);
    if (out.size === 0) ingestMap(payload);
  }

  return out;
}

const MARKETDATA_QUOTES_PATH = "/v1/marketdata/quotes";

async function fetchBatchQuotes(env, rawIds) {
  const uniqueIds = [...new Set(rawIds.map((x) => Number(x)).filter((n) => Number.isInteger(n) && n > 0))];
  const prices = new Map();
  let debug = {
    endpoint: MARKETDATA_QUOTES_PATH,
    query_style: "repeated_i",
    queried_count: uniqueIds.length,
    returned_keys_count: 0,
    sample_top_keys: [],
    sample_entry_keys: [],
    sample_raw_values: {},
  };

  for (let i = 0; i < uniqueIds.length; i += MAX_LTP_BATCH) {
    const chunk = uniqueIds.slice(i, i + MAX_LTP_BATCH);
    const qs = chunk.map((id) => `i=${encodeURIComponent(String(id))}`).join("&");
    const payload = await sahiGetJson(env, `${MARKETDATA_QUOTES_PATH}?${qs}`);
    if (i === 0) {
      debug = buildQuotesDebugSummary(MARKETDATA_QUOTES_PATH, uniqueIds.length, payload);
    }
    const parsed = parseQuotesResponse(payload, chunk);
    for (const [id, entry] of parsed.entries()) {
      prices.set(id, entry);
    }
  }
  return { prices, debug };
}

// ---------------------------------------------------------------------------
// Scrip Master Streaming Lookup & KV Cache
// ---------------------------------------------------------------------------

function normalizeSymbol(sym) {
  return String(sym || "")
    .trim()
    .toUpperCase()
    .replace(/^NSE:/, "")
    .replace(/-EQ$/, "");
}

function parseCsvLine(line) {
  const fields = [];
  let cur = "";
  let inQuotes = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (inQuotes) {
      if (ch === "\"") {
        if (i + 1 < line.length && line[i + 1] === "\"") {
          cur += "\"";
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        cur += ch;
      }
    } else if (ch === "\"") {
      inQuotes = true;
    } else if (ch === ",") {
      fields.push(cur);
      cur = "";
    } else {
      cur += ch;
    }
  }
  fields.push(cur);
  return fields;
}

function selectActiveExpiry(expiryStrings, nowMs = Date.now()) {
  const todayUtc = getTodayIstDayUtcMs(nowMs);
  const candidates = [];
  for (const expStr of expiryStrings) {
    const expMs = parseDdMmYyyyUtcMs(expStr);
    if (expMs === null) continue;
    const dte = Math.round((expMs - todayUtc) / DAY_MS);
    if (dte >= 0) {
      candidates.push({ expStr, expMs, dte });
    }
  }
  if (!candidates.length) return null;
  candidates.sort((a, b) => a.expMs - b.expMs);
  // If nearest monthly expiry has DTE <= 5, roll to the next month's expiry
  const rolled = candidates.find((c) => c.dte > MIN_ROLL_DTE);
  return rolled ? rolled.expStr : candidates[candidates.length - 1].expStr;
}

function buildCompactSymbolEntry(symbol, bucket, nowMs = Date.now()) {
  const allExps = new Set([
    ...bucket.futuresByExp.keys(),
    ...bucket.optionsByExp.keys(),
  ]);
  const chosenExp = selectActiveExpiry(allExps, nowMs);
  const fut = chosenExp ? (bucket.futuresByExp.get(chosenExp) || null) : null;
  const optGroup = chosenExp ? (bucket.optionsByExp.get(chosenExp) || { calls: [], puts: [] }) : { calls: [], puts: [] };
  optGroup.calls.sort((a, b) => a[1] - b[1]);
  optGroup.puts.sort((a, b) => a[1] - b[1]);

  const lotSize = (fut && fut.lot_size > 0)
    ? fut.lot_size
    : ((optGroup.calls[0] && optGroup.calls[0][3]) || (optGroup.puts[0] && optGroup.puts[0][3]) || null);

  return {
    symbol,
    spot: bucket.spot || null,
    expiry_date: chosenExp || null,
    lot_size: lotSize,
    future: fut,
    calls: optGroup.calls, // [id, strike, symbol, lot_size]
    puts: optGroup.puts,   // [id, strike, symbol, lot_size]
  };
}

/**
 * Stream-scan Sahi's daily scrip-master CSV once for all missing symbols.
 */
async function scanScripMasterForSymbols(targetSymbols) {
  const wanted = [...new Set(targetSymbols.map(normalizeSymbol).filter(Boolean))];
  const buckets = new Map();
  for (const sym of wanted) {
    buckets.set(sym, {
      spot: null,
      futuresByExp: new Map(),
      optionsByExp: new Map(),
    });
  }
  if (!wanted.length) return new Map();

  const res = await fetch(SCRIP_MASTER_URL, { method: "GET" });
  if (!res.ok || !res.body) {
    throw new Error(`Failed to fetch Sahi scrip master (HTTP ${res.status})`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let remainder = "";
  let colIdx = null;

  const processLine = (rawLine) => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (!line) return;

    if (!colIdx) {
      const headers = parseCsvLine(line);
      colIdx = {};
      for (let i = 0; i < headers.length; i++) {
        colIdx[headers[i].trim()] = i;
      }
      return;
    }

    // Fast path: skip lines that cannot possibly match any requested symbol
    let maybeMatch = false;
    for (let i = 0; i < wanted.length; i++) {
      if (line.includes(wanted[i])) {
        maybeMatch = true;
        break;
      }
    }
    if (!maybeMatch) return;

    const cols = parseCsvLine(line);
    const get = (name) => {
      const idx = colIdx[name];
      return idx !== undefined && idx < cols.length ? cols[idx].trim() : "";
    };

    const segment = get("segment");
    const instType = get("instrument_type");
    const id = Number(get("id"));
    if (!Number.isInteger(id) || id <= 0) return;

    if (segment === "NSE" && instType === "STK") {
      const sym = get("symbol").toUpperCase();
      const bucket = buckets.get(sym);
      if (!bucket) return;
      const series = get("series").toUpperCase();
      if (!bucket.spot || series === "EQ") {
        bucket.spot = {
          id,
          symbol: get("symbol"),
          lot_size: Number(get("lot_size")) || 1,
        };
      }
      return;
    }

    if (segment === "NFO" && (instType === "FUTSTK" || instType === "OPTSTK")) {
      const underlying = get("underlying_symbol").toUpperCase();
      const bucket = buckets.get(underlying);
      if (!bucket) return;
      const expiryDate = get("expiry_date");
      if (!expiryDate || parseDdMmYyyyUtcMs(expiryDate) === null) return;
      const lotSize = Number(get("lot_size")) || 0;
      const contractSymbol = get("symbol");

      if (instType === "FUTSTK") {
        bucket.futuresByExp.set(expiryDate, {
          id,
          symbol: contractSymbol,
          expiry_date: expiryDate,
          lot_size: lotSize,
        });
      } else {
        const optType = get("option_type").toUpperCase();
        if (optType !== "CE" && optType !== "PE") return;
        const strike = Number(get("strike_price"));
        if (!Number.isFinite(strike) || strike <= 0) return;
        let grp = bucket.optionsByExp.get(expiryDate);
        if (!grp) {
          grp = { calls: [], puts: [] };
          bucket.optionsByExp.set(expiryDate, grp);
        }
        const tuple = [id, strike, contractSymbol, lotSize];
        if (optType === "CE") grp.calls.push(tuple);
        else grp.puts.push(tuple);
      }
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    remainder += decoder.decode(value, { stream: true });
    let nlIdx = remainder.indexOf("\n");
    while (nlIdx !== -1) {
      processLine(remainder.slice(0, nlIdx));
      remainder = remainder.slice(nlIdx + 1);
      nlIdx = remainder.indexOf("\n");
    }
  }
  remainder += decoder.decode();
  if (remainder.trim()) {
    processLine(remainder);
  }

  const nowMs = Date.now();
  const out = new Map();
  for (const [sym, bucket] of buckets.entries()) {
    out.set(sym, buildCompactSymbolEntry(sym, bucket, nowMs));
  }
  return out;
}

async function getContractsForSymbols(env, rawSymbols) {
  const symbols = [...new Set(rawSymbols.map(normalizeSymbol).filter(Boolean))];
  const result = new Map();
  const missing = [];

  await Promise.all(
    symbols.map(async (sym) => {
      try {
        const cached = await env.SAHI_CACHE.get(`${SYM_KV_PREFIX}${sym}`, "json");
        if (cached && cached.symbol === sym && (cached.spot || cached.future)) {
          result.set(sym, cached);
          return;
        }
      } catch (_) {}
      missing.push(sym);
    })
  );

  if (missing.length > 0) {
    const scanned = await scanScripMasterForSymbols(missing);
    const ttlSec = getTtlUntil0600IstSec();
    await Promise.all(
      [...scanned.entries()].map(async ([sym, entry]) => {
        result.set(sym, entry);
        if (entry && (entry.spot || entry.future)) {
          try {
            await env.SAHI_CACHE.put(
              `${SYM_KV_PREFIX}${sym}`,
              JSON.stringify(entry),
              { expirationTtl: ttlSec }
            );
          } catch (_) {}
        }
      })
    );
  }

  return result;
}

// ---------------------------------------------------------------------------
// Math & Formatting Helpers
// ---------------------------------------------------------------------------

function round2(v) {
  return Math.round(Number(v) * 100) / 100;
}

function toFiniteNumber(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function findNearestAtmOption(optionTuples, refPrice) {
  if (!Array.isArray(optionTuples) || !optionTuples.length || !Number.isFinite(refPrice)) {
    return null;
  }
  let best = optionTuples[0];
  let bestDiff = Math.abs(best[1] - refPrice);
  for (let i = 1; i < optionTuples.length; i++) {
    const diff = Math.abs(optionTuples[i][1] - refPrice);
    if (diff < bestDiff) {
      best = optionTuples[i];
      bestDiff = diff;
    }
  }
  return {
    id: best[0],
    strike: best[1],
    symbol: best[2],
    lot_size: best[3],
  };
}

// ---------------------------------------------------------------------------
// Route Handlers
// ---------------------------------------------------------------------------

async function handleStatus(env) {
  return jsonResponse({
    ok: true,
    configured: hasSahiBindings(env) && hasPinBinding(env),
  });
}

async function handleQuotes(request, env) {
  let body;
  try {
    body = await request.json();
  } catch (_) {
    return jsonResponse({ ok: false, error: "Invalid JSON body" }, 400);
  }

  const rawSymbols = Array.isArray(body && body.symbols) ? body.symbols : [];
  const symbols = [...new Set(rawSymbols.map(normalizeSymbol).filter(Boolean))].slice(0, 50);
  if (!symbols.length) {
    return jsonResponse({ ok: false, error: "symbols array is required" }, 400);
  }

  const cacheKey = `${QUOTES_KV_PREFIX}${[...symbols].sort().join(",")}`;
  const nowMs = Date.now();

  const l1 = memQuotes.get(cacheKey);
  if (l1 && l1.expires_at_ms > nowMs) {
    return jsonResponse(l1.payload);
  }

  try {
    const kvCached = await env.SAHI_CACHE.get(cacheKey, "json");
    if (kvCached && kvCached.payload && kvCached.payload.ok && kvCached.expires_at_ms > nowMs) {
      memQuotes.set(cacheKey, { expires_at_ms: kvCached.expires_at_ms, payload: kvCached.payload });
      return jsonResponse(kvCached.payload);
    }
  } catch (_) {}

  const contracts = await getContractsForSymbols(env, symbols);
  const idsToFetch = [];
  for (const sym of symbols) {
    const c = contracts.get(sym);
    if (!c) continue;
    if (c.spot && c.spot.id) idsToFetch.push(c.spot.id);
    if (c.future && c.future.id) idsToFetch.push(c.future.id);
  }

  const { prices: quoteMap } = idsToFetch.length
    ? await fetchBatchQuotes(env, idsToFetch)
    : { prices: new Map() };
  const quotes = {};
  for (const sym of symbols) {
    const c = contracts.get(sym);
    if (!c) {
      quotes[sym] = {
        spot_ltp: null,
        spot_price_source: null,
        futures_ltp: null,
        futures_price_source: null,
        futures_symbol: null,
        expiry: null,
        dte: null,
        lot_size: null,
      };
      continue;
    }
    const spotQ = c.spot ? quoteMap.get(c.spot.id) : null;
    const futQ = c.future ? quoteMap.get(c.future.id) : null;
    quotes[sym] = {
      spot_ltp: spotQ ? spotQ.price : null,
      spot_price_source: spotQ ? spotQ.source : null,
      futures_ltp: futQ ? futQ.price : null,
      futures_price_source: futQ ? futQ.source : null,
      futures_symbol: c.future ? c.future.symbol : null,
      expiry: c.expiry_date || null,
      dte: c.expiry_date ? computeDte(c.expiry_date, nowMs) : null,
      lot_size: c.lot_size || null,
    };
  }

  const payload = {
    ok: true,
    fetched_at: new Date(nowMs).toISOString(),
    quotes,
  };

  const expiresAtMs = nowMs + QUOTES_TTL_SEC * 1000;
  memQuotes.set(cacheKey, { expires_at_ms: expiresAtMs, payload });
  try {
    await env.SAHI_CACHE.put(
      cacheKey,
      JSON.stringify({ expires_at_ms: expiresAtMs, payload }),
      { expirationTtl: Math.max(60, QUOTES_TTL_SEC) }
    );
  } catch (_) {}

  return jsonResponse(payload);
}

function selectCandidateOptions(optionTuples, refPrice, maxCount = MAX_CANDIDATE_STRIKES) {
  if (!Array.isArray(optionTuples) || !optionTuples.length) return [];
  let pivot = refPrice;
  if (!Number.isFinite(pivot) || pivot <= 0) {
    pivot = optionTuples[Math.floor(optionTuples.length / 2)][1];
  }
  return optionTuples
    .map((tuple, idx) => ({ tuple, idx, diff: Math.abs(tuple[1] - pivot) }))
    .sort((a, b) => a.diff - b.diff || a.idx - b.idx)
    .slice(0, maxCount)
    .map((x) => x.tuple)
    .sort((a, b) => a[1] - b[1]);
}

async function readMarginLtpCache(env, cacheKey, nowMs) {
  const l1 = memMarginLtp.get(cacheKey);
  if (l1 && l1.expires_at_ms > nowMs && l1.ltpById) {
    return l1;
  }
  try {
    const kvEntry = await env.SAHI_CACHE.get(cacheKey, "json");
    if (kvEntry && kvEntry.expires_at_ms > nowMs && kvEntry.ltpById) {
      memMarginLtp.set(cacheKey, kvEntry);
      return kvEntry;
    }
  } catch (_) {}
  return null;
}

async function writeMarginLtpCache(env, cacheKey, queriedIds, priceMap, debugSummary, nowMs) {
  const ltpById = {};
  for (const [id, qEntry] of priceMap.entries()) {
    ltpById[String(id)] = qEntry;
  }
  const entry = {
    expires_at_ms: nowMs + MARGIN_LTP_TTL_SEC * 1000,
    queriedIds: [...new Set(queriedIds.map(Number).filter((n) => Number.isInteger(n) && n > 0))],
    ltpById,
    debug: debugSummary || null,
  };
  memMarginLtp.set(cacheKey, entry);
  try {
    await env.SAHI_CACHE.put(
      cacheKey,
      JSON.stringify(entry),
      { expirationTtl: Math.max(60, MARGIN_LTP_TTL_SEC) }
    );
  } catch (_) {}
}

const MARKETDATA_CANDLES_PATH = "/v1/marketdata/candles";

function parseEntryTimeMs(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    return raw < 1e12 ? Math.round(raw * 1000) : Math.round(raw);
  }
  const s = String(raw).trim();
  if (!s) return null;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) {
    const parsed = Date.parse(`${s}T09:15:00+05:30`);
    return Number.isFinite(parsed) ? parsed : null;
  }
  const normalized = s.includes("T") ? s : s.replace(" ", "T");
  const withTz = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized) ? normalized : `${normalized}+05:30`;
  const parsed = Date.parse(withTz);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeCandleSize(tf) {
  const s = String(tf || "").trim().toLowerCase();
  if (s === "1m" || s === "3m" || s === "5m" || s === "15m" || s === "30m" || s === "1h" || s === "1d") {
    return s;
  }
  return "1h";
}

function candleBarMs(size) {
  if (size === "1m") return 60 * 1000;
  if (size === "3m") return 3 * 60 * 1000;
  if (size === "5m") return 5 * 60 * 1000;
  if (size === "15m") return 15 * 60 * 1000;
  if (size === "30m") return 30 * 60 * 1000;
  if (size === "1d") return DAY_MS;
  return 60 * 60 * 1000;
}

function pickBreakoutCandlePrice(candles, entryMs, barMs) {
  if (!Array.isArray(candles) || !candles.length) return null;
  let exact = null;
  let best = null;
  let bestDiff = Infinity;

  for (const c of candles) {
    if (!Array.isArray(c) || c.length < 5) continue;
    const ts = Number(c[0]);
    const closePaise = toPositivePaise(c[4]);
    if (!Number.isFinite(ts) || closePaise === null) continue;
    const diff = Math.abs(ts - entryMs);
    if (diff > barMs) continue;
    if (ts === entryMs) {
      exact = { price: round2(closePaise / 100), candle_ts: ts };
      break;
    }
    if (diff < bestDiff) {
      bestDiff = diff;
      best = { price: round2(closePaise / 100), candle_ts: ts };
    }
  }
  return exact || best;
}

function pickFirstAvailableCandle(candles, minTs) {
  if (!Array.isArray(candles) || !candles.length) return null;
  let firstWithVol = null;
  let firstAny = null;
  for (const c of candles) {
    if (!Array.isArray(c) || c.length < 5) continue;
    const ts = Number(c[0]);
    const closePaise = toPositivePaise(c[4]);
    const vol = Number(c[5] ?? 0);
    if (!Number.isFinite(ts) || ts < minTs || closePaise === null) continue;
    if (!firstAny || ts < firstAny.candle_ts) {
      firstAny = { price: round2(closePaise / 100), candle_ts: ts };
    }
    if (vol > 0 && (!firstWithVol || ts < firstWithVol.candle_ts)) {
      firstWithVol = { price: round2(closePaise / 100), candle_ts: ts };
    }
  }
  return firstWithVol || firstAny;
}

async function fetchBreakoutOptionEntry(env, { symbol, expiryDate, optionType, entry, entryMs, timeframe, optionId }) {
  const size = normalizeCandleSize(timeframe);
  const barMs = candleBarMs(size);
  const cacheKey = `${OPT_ENTRY_KV_PREFIX}${symbol}:${expiryDate || "na"}:${optionType}:${Math.round(entry * 100)}:${entryMs}`;
  const nowMs = Date.now();

  const l1 = memOptEntry.get(cacheKey);
  if (l1 && l1.expires_at_ms > nowMs) {
    return l1;
  }

  try {
    const kvCached = await env.SAHI_CACHE.get(cacheKey, "json");
    if (kvCached && kvCached.expires_at_ms > nowMs) {
      memOptEntry.set(cacheKey, kvCached);
      return kvCached;
    }
  } catch (_) {}

  const fromMs = entryMs - 15 * 60 * 1000;
  const toMs = entryMs + barMs + 15 * 60 * 1000;
  const qs =
    `instrument_id=${encodeURIComponent(String(optionId))}` +
    `&size=${encodeURIComponent(size)}` +
    `&from=${encodeURIComponent(String(fromMs))}` +
    `&to=${encodeURIComponent(String(toMs))}`;

  try {
    // 1. Exact breakout-time candle lookup
    const payload = await sahiGetJson(env, `${MARKETDATA_CANDLES_PATH}?${qs}`);
    const candles = payload && Array.isArray(payload.candles) ? payload.candles : [];
    const exactHit = pickBreakoutCandlePrice(candles, entryMs, barMs);

    let result;
    let ttlSec;

    if (exactHit) {
      result = {
        found: true,
        entry_price: exactHit.price,
        entry_note: null,
        candle_ts: exactHit.candle_ts,
        size,
        expires_at_ms: nowMs + OPT_ENTRY_TTL_SEC * 1000,
      };
      ttlSec = OPT_ENTRY_TTL_SEC;
    } else {
      // 2. Fallback: first available candle of this SAME breakout-strike contract after entry_time
      const wideToMs = Math.max(entryMs + barMs, nowMs);
      const wideQs =
        `instrument_id=${encodeURIComponent(String(optionId))}` +
        `&size=${encodeURIComponent(size)}` +
        `&from=${encodeURIComponent(String(entryMs))}` +
        `&to=${encodeURIComponent(String(wideToMs))}`;
      const widePayload = await sahiGetJson(env, `${MARKETDATA_CANDLES_PATH}?${wideQs}`);
      const wideCandles = widePayload && Array.isArray(widePayload.candles) ? widePayload.candles : [];
      const firstHit = pickFirstAvailableCandle(wideCandles, entryMs);

      if (firstHit) {
        result = {
          found: true,
          entry_price: firstHit.price,
          entry_note: "Rolled to current expiry · first available candle",
          candle_ts: firstHit.candle_ts,
          size,
          expires_at_ms: nowMs + OPT_ENTRY_TTL_SEC * 1000,
        };
        ttlSec = OPT_ENTRY_TTL_SEC;
      } else {
        // 3. Zero historical candles exist at all for this contract -> keep breakout strike, use live LTP
        result = {
          found: false,
          entry_price: null,
          entry_note: "Rolled to current expiry · using live LTP",
          candle_ts: null,
          size,
          expires_at_ms: nowMs + OPT_ENTRY_MISS_TTL_SEC * 1000,
        };
        ttlSec = OPT_ENTRY_MISS_TTL_SEC;
      }
    }

    memOptEntry.set(cacheKey, result);
    try {
      await env.SAHI_CACHE.put(cacheKey, JSON.stringify(result), { expirationTtl: ttlSec });
    } catch (_) {}
    return result;
  } catch (err) {
    // Transient upstream error — do NOT cache as a miss
    console.error("[sahi-worker] candles lookup failed:", err && err.message ? err.message : String(err));
    return {
      found: false,
      entry_price: null,
      entry_note: "Rolled to current expiry · using live LTP",
      candle_ts: null,
      size,
      transient_error: true,
    };
  }
}

function buildMarginCandidateOptions(optionPool, isOpen, entry, refPriceInput, maxTotal = MAX_CANDIDATE_STRIKES) {
  // Open Positions always keep the breakout-time strike, so center the full batch around `entry`
  const pivot = isOpen && entry !== null ? entry : (refPriceInput ?? entry ?? null);
  return selectCandidateOptions(optionPool, pivot, maxTotal);
}

async function fetchExactFuturesMargin(env, { symbol, futuresSymbol, txnType, qty, anchorPrice }) {
  const pricePaise = Math.round(anchorPrice * 100);
  if (!Number.isInteger(pricePaise) || pricePaise <= 0 || !Number.isInteger(qty) || qty <= 0) {
    return { ok: false, margin_note: null };
  }

  const nowMs = Date.now();
  const cacheKey = `${MARGIN_ORDER_KV_PREFIX}${symbol}:${futuresSymbol}:${txnType}:${qty}:${pricePaise}`;

  const mem = memFutMargin.get(cacheKey);
  if (mem && nowMs < mem.expires_at_ms && mem.exact_margin > 0) {
    return {
      ok: true,
      exact_margin: mem.exact_margin,
      span_margin: mem.span_margin,
      elm_margin: mem.elm_margin,
    };
  }

  try {
    const kvHit = await env.SAHI_CACHE.get(cacheKey, "json");
    if (kvHit && nowMs < kvHit.expires_at_ms && Number(kvHit.exact_margin) > 0) {
      memFutMargin.set(cacheKey, kvHit);
      return {
        ok: true,
        exact_margin: kvHit.exact_margin,
        span_margin: kvHit.span_margin ?? null,
        elm_margin: kvHit.elm_margin ?? null,
      };
    }
  } catch (_) {}

  // Check cached token scope before calling so Market-data-only keys fail fast with zero extra API calls
  try {
    const tokenEntry = await getAccessTokenEntry(env, { forceRefresh: false });
    if (!tokenHasFundsRead(tokenEntry)) {
      return { ok: false, status: 403, margin_note: FUNDS_READ_NOTE };
    }
  } catch (err) {
    console.error("[sahi-worker] token check before margin failed:", err && err.message ? err.message : String(err));
    return { ok: false, status: err ? err.status : null, margin_note: null };
  }

  try {
    const payload = await sahiPostJson(env, MARGINS_ORDER_PATH, {
      exchange_segment: "NFO",
      symbol: futuresSymbol,
      txn_type: txnType,
      qty,
      order_type: "LMT",
      product: "M",
      validity: "DAY",
      price: pricePaise,
    });

    const reqPaise = toPositivePaise(
      payload && (payload.required_margin ?? payload.total_margin ?? payload.margin)
    );
    if (reqPaise === null) {
      return { ok: false, margin_note: null };
    }

    const spanPaise = toNonNegativePaise(payload && (payload.span_margin ?? payload.span));
    const elmPaise = toNonNegativePaise(
      payload && (payload.elm_margin ?? payload.exposure_margin ?? payload.exposure)
    );

    const record = {
      exact_margin: Math.round(reqPaise / 100),
      span_margin: spanPaise !== null ? Math.round(spanPaise / 100) : null,
      elm_margin: elmPaise !== null ? Math.round(elmPaise / 100) : null,
      expires_at_ms: Date.now() + MARGIN_ORDER_TTL_SEC * 1000,
    };

    memFutMargin.set(cacheKey, record);
    try {
      await env.SAHI_CACHE.put(cacheKey, JSON.stringify(record), { expirationTtl: MARGIN_ORDER_TTL_SEC });
    } catch (_) {}

    return {
      ok: true,
      exact_margin: record.exact_margin,
      span_margin: record.span_margin,
      elm_margin: record.elm_margin,
    };
  } catch (err) {
    console.error("[sahi-worker] /v1/margins/order failed:", err && err.message ? err.message : String(err));
    if (err && err.status === 403) {
      return { ok: false, status: 403, margin_note: FUNDS_READ_NOTE };
    }
    return { ok: false, status: err ? err.status : null, margin_note: null };
  }
}

async function handleMargin(request, env) {
  let body;
  try {
    body = await request.json();
  } catch (_) {
    return jsonResponse({ ok: false, error: "Invalid JSON body" }, 400);
  }

  const symbol = normalizeSymbol(body && body.symbol);
  if (!symbol) {
    return jsonResponse({ ok: false, error: "symbol is required" }, 400);
  }

  const dirRaw = String((body && body.direction) || "UPSIDE").trim().toUpperCase();
  const isLong = dirRaw === "UPSIDE" || dirRaw === "LONG" || dirRaw === "BUY";
  const status = String((body && body.status) || "OPEN").trim().toUpperCase();
  const isOpen = status === "OPEN";

  const refPriceInput = toFiniteNumber(body && body.ref_price);
  const entry = toFiniteNumber(body && body.entry);
  const sl = toFiniteNumber(body && body.sl);
  const t1 = toFiniteNumber(body && body.t1);
  const trailSl = toFiniteNumber(body && body.trail_sl);
  const explicitOptionEntryPrice = toFiniteNumber(body && body.option_entry_price);
  const entryTimeRaw = body && (body.entry_time ?? body.entry_ts ?? body.entry_date);
  const entryMs = parseEntryTimeMs(entryTimeRaw);
  const timeframe = body && body.timeframe ? String(body.timeframe) : "1h";

  const contracts = await getContractsForSymbols(env, [symbol]);
  const info = contracts.get(symbol);
  if (!info || (!info.spot && !info.future)) {
    return jsonResponse({ ok: false, error: `F&O contract metadata not found for ${symbol}` }, 404);
  }

  const optionType = isLong ? "CE" : "PE";
  const optionPool = isLong ? info.calls : info.puts;
  const fallbackRefPrice = refPriceInput ?? entry ?? sl ?? t1 ?? null;
  const candidateOptions = buildMarginCandidateOptions(
    optionPool,
    isOpen,
    entry,
    fallbackRefPrice,
    MAX_CANDIDATE_STRIKES
  );

  const batchIds = [];
  if (info.spot && info.spot.id) batchIds.push(info.spot.id);
  if (info.future && info.future.id) batchIds.push(info.future.id);
  for (const optTuple of candidateOptions) {
    if (optTuple && optTuple[0]) batchIds.push(optTuple[0]);
  }

  const nowMs = Date.now();
  const marginCacheKey = `${MARGIN_LTP_KV_PREFIX}${symbol}:${optionType}`;
  const cached = await readMarginLtpCache(env, marginCacheKey, nowMs);

  let queriedIds = [];
  let quoteMap = new Map();
  let debugSummary = null;
  let cacheUsable = false;
  if (cached) {
    const cachedQueriedSet = new Set((cached.queriedIds || []).map(Number));
    const hasBase =
      (!info.spot || !info.spot.id || cachedQueriedSet.has(Number(info.spot.id))) &&
      (!info.future || !info.future.id || cachedQueriedSet.has(Number(info.future.id)));
    if (hasBase) {
      cacheUsable = true;
      queriedIds = [...cachedQueriedSet];
      debugSummary = cached.debug || null;
      for (const [k, v] of Object.entries(cached.ltpById || {})) {
        const numId = Number(k);
        if (!Number.isInteger(numId)) continue;
        if (typeof v === "number" && Number.isFinite(v)) {
          quoteMap.set(numId, { price: v, source: "ltp" });
        } else if (v && typeof v === "object" && typeof v.price === "number" && Number.isFinite(v.price)) {
          quoteMap.set(numId, { price: v.price, source: v.source || "ltp" });
        }
      }
    }
  }

  if (!cacheUsable && batchIds.length > 0) {
    queriedIds = [...new Set(batchIds.map(Number).filter((n) => Number.isInteger(n) && n > 0))];
    const fetched = await fetchBatchQuotes(env, queriedIds);
    quoteMap = fetched.prices;
    debugSummary = fetched.debug;
    await writeMarginLtpCache(env, marginCacheKey, queriedIds, quoteMap, debugSummary, nowMs);
  }

  const queriedIdSet = new Set(queriedIds);
  const spotQuote = info.spot && quoteMap.has(info.spot.id) ? quoteMap.get(info.spot.id) : null;
  const futQuote = info.future && quoteMap.has(info.future.id) ? quoteMap.get(info.future.id) : null;
  const spotLtp = spotQuote ? spotQuote.price : null;
  const spotPriceSource = spotQuote ? spotQuote.source : null;
  const futuresLtp = futQuote ? futQuote.price : null;
  const futuresPriceSource = futQuote ? futQuote.source : null;

  // Two distinct ATM targets:
  // - breakoutOpt: nearest ATM strike to breakout `entry` (for Open Positions)
  // - currentOpt:  nearest ATM strike to live `spotLtp` (for Active Radar & prior-series fallback)
  const currentRefPrice = spotLtp ?? fallbackRefPrice ?? futuresLtp;
  const currentOpt = currentRefPrice !== null ? findNearestAtmOption(optionPool, currentRefPrice) : null;
  const breakoutOpt = isOpen && entry !== null ? findNearestAtmOption(optionPool, entry) : currentOpt;

  let selectedOpt = isOpen && entry !== null ? breakoutOpt : currentOpt;
  let optionEntryPrice = explicitOptionEntryPrice !== null && explicitOptionEntryPrice > 0
    ? round2(explicitOptionEntryPrice)
    : null;
  let optionEntryNote = null;

  if (isOpen && optionEntryPrice === null && entry !== null && entryMs !== null && breakoutOpt && breakoutOpt.id) {
    const hist = await fetchBreakoutOptionEntry(env, {
      symbol,
      expiryDate: info.expiry_date,
      optionType,
      entry,
      entryMs,
      timeframe,
      optionId: breakoutOpt.id,
    });
    selectedOpt = breakoutOpt;
    if (hist && hist.found && hist.entry_price !== null && hist.entry_price > 0) {
      optionEntryPrice = round2(hist.entry_price);
      optionEntryNote = hist.entry_note || null;
    } else {
      optionEntryPrice = null;
      optionEntryNote = (hist && hist.entry_note) || "Rolled to current expiry · using live LTP";
    }
  }

  let rawOptLtp = null;
  let optionPriceSource = null;
  if (selectedOpt && selectedOpt.id) {
    if (quoteMap.has(selectedOpt.id)) {
      const optQuote = quoteMap.get(selectedOpt.id);
      rawOptLtp = optQuote.price;
      optionPriceSource = optQuote.source;
    } else if (!queriedIdSet.has(Number(selectedOpt.id))) {
      // Fallback ONLY when the selected strike fell outside the pre-batched window
      const fb = await fetchBatchQuotes(env, [selectedOpt.id]);
      queriedIds.push(Number(selectedOpt.id));
      for (const [id, qEntry] of fb.prices.entries()) {
        quoteMap.set(id, qEntry);
      }
      if (fb.prices.has(selectedOpt.id)) {
        const optQuote = fb.prices.get(selectedOpt.id);
        rawOptLtp = optQuote.price;
        optionPriceSource = optQuote.source;
      } else if (!debugSummary) {
        debugSummary = fb.debug;
      }
      await writeMarginLtpCache(env, marginCacheKey, queriedIds, quoteMap, debugSummary, Date.now());
    }
  }

  // Intrinsic-value floor for illiquid deep-ITM options with stale or missing LTP
  let optLtp = rawOptLtp;
  let ltpIsIntrinsic = false;
  if (selectedOpt && spotLtp !== null && selectedOpt.strike !== null && selectedOpt.strike !== undefined) {
    const intrinsic = round2(
      optionType === "CE"
        ? Math.max(0, spotLtp - selectedOpt.strike)
        : Math.max(0, selectedOpt.strike - spotLtp)
    );
    if (intrinsic > 0 && (rawOptLtp === null || rawOptLtp < intrinsic)) {
      optLtp = intrinsic;
      ltpIsIntrinsic = true;
    }
  }

  const lotSize = (info.future && info.future.lot_size) || (selectedOpt && selectedOpt.lot_size) || info.lot_size || null;
  const dte = info.expiry_date ? computeDte(info.expiry_date) : null;

  // Option Buying payload:
  // - If real breakout/supplied entry_price exists: Capital = Entry × Lot Size; P&L = (LTP - Entry) × Lot Size
  // - Else (Active Radar or prior-series fallback): Capital = LTP × Lot Size; Running P&L = null
  const optLotSize = (selectedOpt && selectedOpt.lot_size) || lotSize;
  const optCapitalReq = optionEntryPrice !== null && optLotSize
    ? Math.round(optionEntryPrice * optLotSize)
    : (optLtp !== null && optLotSize ? Math.round(optLtp * optLotSize) : null);

  let optRunningPnl = null;
  let optRunningPnlPct = null;
  if (optionEntryPrice !== null && optionEntryPrice > 0 && optLtp !== null && optLotSize) {
    optRunningPnl = Math.round((optLtp - optionEntryPrice) * optLotSize);
    optRunningPnlPct = round2(((optLtp - optionEntryPrice) / optionEntryPrice) * 100);
  }

  const optionPayload = selectedOpt
    ? {
        contract_symbol: selectedOpt.symbol,
        option_type: optionType,
        strike: selectedOpt.strike,
        lot_size: optLotSize,
        entry_price: optionEntryPrice,
        entry_note: optionEntryNote,
        ltp: optLtp,
        ltp_is_intrinsic: ltpIsIntrinsic,
        ...(ltpIsIntrinsic ? { raw_ltp: rawOptLtp } : {}),
        price_source: optionPriceSource,
        capital_required: optCapitalReq,
        running_pnl: optRunningPnl,
        running_pnl_pct: optRunningPnlPct,
      }
    : null;

  // Futures payload: exact live margin via POST /v1/margins/order (falling back to ~22% estimate)
  // - Open Positions anchor contract_value & margin strictly to breakout `entry`
  // - Active Radar uses live Futures LTP (falling back to Spot / entry)
  const futLotSize = (info.future && info.future.lot_size) || lotSize;
  const futAnchor = isOpen && entry !== null ? entry : (futuresLtp ?? spotLtp ?? entry);
  const contractValue = futAnchor !== null && futLotSize ? Math.round(futAnchor * futLotSize) : null;
  let estMargin = contractValue !== null ? Math.round(contractValue * FUTURES_MARGIN_RATE) : null;
  let marginIsEstimate = true;
  let spanMargin = null;
  let elmMargin = null;
  let marginRatePct = FUTURES_MARGIN_RATE_PCT;
  let leverage = null;
  let marginNote = null;

  if (info.future && futLotSize && futAnchor !== null && futAnchor > 0 && contractValue !== null) {
    const exactRes = await fetchExactFuturesMargin(env, {
      symbol,
      futuresSymbol: info.future.symbol,
      txnType: isLong ? "B" : "S",
      qty: futLotSize,
      anchorPrice: futAnchor,
    });
    if (exactRes.ok && exactRes.exact_margin > 0) {
      estMargin = exactRes.exact_margin;
      marginIsEstimate = false;
      spanMargin = exactRes.span_margin;
      elmMargin = exactRes.elm_margin;
      marginRatePct = contractValue > 0 ? round2((estMargin / contractValue) * 100) : null;
      leverage = estMargin > 0 ? round2(contractValue / estMargin) : null;
      marginNote = null;
    } else if (exactRes.margin_note) {
      marginNote = exactRes.margin_note;
    }
  }

  const dirSign = isLong ? 1 : -1;

  const pctOfMargin = (amt) => {
    if (amt === null || estMargin === null || estMargin <= 0) return null;
    return round2((amt / estMargin) * 100);
  };

  let futRunningPnl = null;
  let futRunningPnlPct = null;
  if (isOpen && entry !== null && spotLtp !== null && futLotSize) {
    futRunningPnl = Math.round((spotLtp - entry) * dirSign * futLotSize);
    futRunningPnlPct = pctOfMargin(futRunningPnl);
  }

  let slRisk = null;
  let slRiskPct = null;
  if (entry !== null && sl !== null && futLotSize) {
    const rawRisk = (entry - sl) * dirSign * futLotSize;
    slRisk = Math.round(-Math.abs(rawRisk));
    slRiskPct = pctOfMargin(slRisk);
  }

  let t1Profit = null;
  let t1ProfitPct = null;
  if (entry !== null && t1 !== null && futLotSize) {
    const rawT1 = (t1 - entry) * dirSign * futLotSize;
    t1Profit = Math.round(Math.max(0, rawT1));
    t1ProfitPct = pctOfMargin(t1Profit);
  }

  let trailLockedProfit = null;
  let trailLockedProfitPct = null;
  if (isOpen && entry !== null && trailSl !== null && futLotSize) {
    const lockedMove = (trailSl - entry) * dirSign;
    if (lockedMove > 0) {
      trailLockedProfit = Math.round(lockedMove * futLotSize);
      trailLockedProfitPct = pctOfMargin(trailLockedProfit);
    }
  }

  const futuresPayload = info.future
    ? {
        contract_symbol: info.future.symbol,
        txn_type: isLong ? "BUY" : "SELL",
        lot_size: futLotSize,
        ltp: futuresLtp,
        price_source: futuresPriceSource,
        contract_value: contractValue,
        est_margin: estMargin,
        margin_is_estimate: marginIsEstimate,
        span_margin: spanMargin,
        elm_margin: elmMargin,
        margin_rate_pct: marginRatePct,
        leverage,
        margin_note: marginNote,
        running_pnl: futRunningPnl,
        running_pnl_pct: futRunningPnlPct,
        sl_risk: slRisk,
        sl_risk_pct: slRiskPct,
        t1_profit: t1Profit,
        t1_profit_pct: t1ProfitPct,
        trail_locked_profit: trailLockedProfit,
        trail_locked_profit_pct: trailLockedProfitPct,
      }
    : null;

  const missingAnyPrice =
    spotLtp === null ||
    (info.future && futuresLtp === null) ||
    (selectedOpt && optLtp === null);

  const responseBody = {
    ok: true,
    symbol,
    expiry: info.expiry_date || null,
    dte,
    lot_size: lotSize,
    spot_ltp: spotLtp,
    spot_price_source: spotPriceSource,
    fetched_at: new Date().toISOString(),
    option: optionPayload,
    futures: futuresPayload,
  };
  if (missingAnyPrice && debugSummary) {
    responseBody.debug = debugSummary;
  }

  return jsonResponse(responseBody);
}

// ---------------------------------------------------------------------------
// Worker Entrypoint
// ---------------------------------------------------------------------------

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { pathname } = url;

    if (!pathname.startsWith("/api/")) {
      return env.ASSETS.fetch(request);
    }

    if (!pathname.startsWith("/api/sahi/")) {
      return jsonResponse({ ok: false, error: "Not found" }, 404);
    }

    // Never block unconfigured fresh deployments with a 401 before DASHBOARD_PIN is added
    if (!hasPinBinding(env)) {
      return unconfiguredResponse();
    }

    const suppliedPin = request.headers.get("X-Dashboard-Pin") || "";
    const pinOk = suppliedPin && (await constantTimeEqual(suppliedPin, env.DASHBOARD_PIN.trim()));
    if (!pinOk) {
      return jsonResponse({ ok: false, error: "Invalid or missing dashboard PIN" }, 401);
    }

    if (!hasSahiBindings(env)) {
      return unconfiguredResponse();
    }

    try {
      if (pathname === "/api/sahi/status") {
        if (request.method !== "GET") return jsonResponse({ ok: false, error: "Method not allowed" }, 405);
        return await handleStatus(env);
      }

      if (pathname === "/api/sahi/quotes") {
        if (request.method !== "POST") return jsonResponse({ ok: false, error: "Method not allowed" }, 405);
        return await handleQuotes(request, env);
      }

      if (pathname === "/api/sahi/margin") {
        if (request.method !== "POST") return jsonResponse({ ok: false, error: "Method not allowed" }, 405);
        return await handleMargin(request, env);
      }

      return jsonResponse({ ok: false, error: "Not found" }, 404);
    } catch (err) {
      // Log only safe operational error message (never secrets, TOTP seed, or tokens)
      console.error("[sahi-worker]", pathname, err && err.message ? err.message : String(err));
      const status = err && typeof err.status === "number" && err.status >= 400 && err.status < 600
        ? (err.status === 401 ? 502 : err.status)
        : 502;
      return jsonResponse({
        ok: false,
        error: err && err.message ? err.message : "Upstream Sahi API error",
      }, status);
    }
  },
};
