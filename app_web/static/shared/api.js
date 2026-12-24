/* HTTP + SSE helpers, bearer-token plumbing, sign-in, toast. */

import { els, state, TOKEN_KEY } from './state.js';
import { clearLastGood } from './last_good.js';
import { requestSignIn } from '../_vendored/access/sign-in/sign-in.js';
import { showToast, hideToast } from '../_vendored/surfaces/toast/toast.js';

// --------------------------------------------------------------- tokens
export function tokenFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const t = (params.get('token') || '').trim();
  if (!t) return null;
  params.delete('token');
  const newQuery = params.toString();
  const newUrl =
    window.location.pathname +
    (newQuery ? '?' + newQuery : '') +
    window.location.hash;
  window.history.replaceState({}, '', newUrl);
  return t;
}

export function readToken() { return localStorage.getItem(TOKEN_KEY) || ''; }
// The bearer header for a request made outside api() (the usage-log client).
export function authHeaders() {
  const token = readToken();
  return token ? { Authorization: 'Bearer ' + token } : {};
}
export function writeToken(t) { if (t) localStorage.setItem(TOKEN_KEY, t); }

// A URL that cannot carry the bearer header (an EventSource, a WebSocket) gets a
// ticket the page minted over an authenticated request: single-use, good for
// that one path for seconds. The bearer itself never goes in a URL. One request
// mints for every path the page is about to open.
export async function urlsWithTickets(paths) {
  const pathnames = paths.map(function (p) { return new URL(p, window.location.origin).pathname; });
  const body = await jsonApi('/admin/api/auth/ticket', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths: pathnames }),
  });
  const urls = {};
  paths.forEach(function (p, i) {
    const url = new URL(p, window.location.origin);
    url.searchParams.set('ticket', body.tickets[pathnames[i]]);
    urls[p] = url.pathname + url.search + url.hash;
  });
  return urls;
}

export async function urlWithTicket(path) {
  return (await urlsWithTickets([path]))[path];
}

// --------------------------------------------------------------- fetch
// Thrown by api() on a 401 after the sign-in sheet is opened. Callers that
// have nothing more to do (the sheet already told the user) test it with
// isAuthError(exc) instead of matching the message text.
export class AuthRequiredError extends Error {
  constructor() { super('auth required'); this.name = 'AuthRequiredError'; }
}
export function isAuthError(exc) { return exc instanceof AuthRequiredError; }

export async function api(path, opts) {
  opts = opts || {};
  const headers = new Headers(opts.headers || {});
  Object.entries(authHeaders()).forEach(function (kv) { headers.set(kv[0], kv[1]); });
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  if (res.status === 401) {
    clearLastGood();
    showLogin();
    throw new AuthRequiredError();
  }
  return res;
}

export async function jsonApi(path, opts) {
  const res = await api(path, opts);
  let body = null;
  try { body = await res.json(); } catch (_) { body = null; }
  if (!res.ok) {
    const detail = (body && body.detail) || ('HTTP ' + res.status);
    const err = new Error(detail);
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}

// JSON POST helper.
export function postJson(path, payload) {
  return jsonApi(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
}

// JSON PUT helper.
export function putJson(path, payload) {
  return jsonApi(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
}

// JSON PATCH helper.
export function patchJson(path, payload) {
  return jsonApi(path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
}

// --------------------------------------------------------------- SSE
// EventSource doesn't support custom headers, so each connection opens on a
// single-use ticket. A ticket is spent by the first connection, so the
// browser's own auto-reconnect (same URL) would be refused: on an error the
// source is closed and a fresh ticket is minted for the next attempt.
// Returns { close() } — the caller is responsible for close().
const SSE_RETRY_MS = 3000;

// `firstUrl` is the promise of the ticketed URL for the first connection (so
// several streams can share one mint); every reconnect mints its own.
function connectStream(path, handlers, firstUrl) {
  let es = null;
  let closed = false;
  let retryTimer = null;
  let pending = firstUrl;

  function retry() {
    if (closed || retryTimer) return;
    retryTimer = setTimeout(function () { retryTimer = null; open(); }, SSE_RETRY_MS);
  }

  async function open() {
    let url;
    try {
      url = await (pending || urlWithTicket(path));
    } catch (exc) {
      if (!isAuthError(exc)) retry();
      return;
    } finally {
      pending = null;
    }
    if (closed) return;
    es = new EventSource(url);
    if (handlers && handlers.message) {
      es.onmessage = function (ev) {
        let data = ev.data;
        try { data = JSON.parse(ev.data); } catch (_) { /* keep raw */ }
        handlers.message(data, ev);
      };
    }
    es.onerror = function (ev) {
      if (handlers && handlers.error) handlers.error(ev);
      if (es) es.close();
      es = null;
      retry();
    };
  }

  open();
  return {
    close: function () {
      closed = true;
      if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
      if (es) { es.close(); es = null; }
    },
  };
}

export function eventStream(path, handlers) {
  return connectStream(path, handlers, urlWithTicket(path));
}

// Several streams opened together share one ticket request. Returns their controllers in order.
export function eventStreams(specs) {
  const urls = urlsWithTickets(specs.map(function (s) { return s.path; }));
  return specs.map(function (s) {
    return connectStream(s.path, s.handlers, urls.then(function (m) { return m[s.path]; }));
  });
}

// --------------------------------------------------------------- sign-in
// Called from every 401. The sheet hands every caller the same promise while
// it is open, so the follow-up runs once per sign-in, not once per 401.
let onSignedIn = null;
let signInOpen = false;

export function showLogin() {
  if (signInOpen) return;
  signInOpen = true;
  requestSignIn({
    endpoint: '/admin/api/login',
    hint: 'This hub is locked. Enter the password to continue.',
    onToken: writeToken,
  }).then(function () {
    signInOpen = false;
    if (onSignedIn) onSignedIn();
  }, function (exc) {
    signInOpen = false;
    console.warn('sign-in failed to open', exc);
  });
}

// Boot hook called from main.js: the follow-up to run after a successful
// sign-in, so this module stays independent of the boot sequence.
export function setSignInHandler(onLoginSuccess) {
  onSignedIn = onLoginSuccess;
}

// --------------------------------------------------------------- toast
// The fleet's vendored toast; only 'error' tints, every other kind renders neutral.
// The live pending toast (toastPending), if any — a plain toast supersedes it.
let pendingToast = null;
export function toast(msg, kind) {
  pendingToast = null;
  showToast(msg, kind);
}

/* A toast that stays up while a user-started load runs: no auto-hide.
 * Returns `done(errorMsg?)` — it hides the toast, or swaps it for an error toast
 * when given a message. A later toast (or a newer pending one) supersedes this
 * one, and its `done` then does nothing, so a stale load can never hide the
 * message of the load that replaced it. */
export function toastPending(msg) {
  showToast(msg, undefined, { ms: 0 });
  const mine = {};
  pendingToast = mine;
  return function done(errorMsg) {
    if (pendingToast !== mine) return;
    pendingToast = null;
    if (errorMsg) toast(errorMsg, 'error');
    else hideToast();
  };
}

// --------------------------------------------------------------- clipboard
/* `writeText` needs a secure context, so over plain http it is missing or
 * rejects. The fallback is a selected hidden textarea copied with execCommand,
 * still inside the tap's activation. `host` is where that textarea goes: pass
 * the open modal <dialog>, because the page behind a modal is inert and a
 * textarea out there cannot take the selection, so nothing would be copied. */
export async function writeClipboard(text, host) {
  let failure = null;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (exc) {
      failure = exc;
    }
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.setAttribute('aria-hidden', 'true');
  area.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;';
  const previous = document.activeElement;
  (host || document.body).appendChild(area);
  let copied = false;
  try {
    area.focus();
    area.select();
    area.setSelectionRange(0, text.length);
    copied = document.activeElement === area && document.execCommand('copy');
  } finally {
    area.remove();
    if (previous && previous.focus) previous.focus();
  }
  if (!copied) throw failure || new Error('the browser blocked the clipboard');
}

// --------------------------------------------------------------- fmt
/* Shared across hub.js / models.js / code_usage.js — one definition (the
 * per-file copies would diverge). */
export function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]);
  });
}

/* An identifier (an address, a MAC, a model alias) shown in a detail sheet:
 * escaped and wrapped in <code>, so it reads as a name, not prose (COMP-11). */
export function codeHtml(s) {
  return '<code>' + escapeHtml(s) + '</code>';
}

/* A model key the hub stores as snake_case ("claude_opus", "audio_transcribe")
 * said in words ("Claude Opus"): the key is the system's, not the reader's.
 * A name with no underscore ("parakeet", "claude-opus-5-5") already reads as a
 * name and passes through. The raw key stays in the cell's title attribute. */
export function plainModelName(key) {
  const s = String(key || '');
  if (!/^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+$/.test(s)) return s;
  return s.split('_').map(function (w) { return w.charAt(0).toUpperCase() + w.slice(1); }).join(' ');
}

/* Plain-text label for a request record's model: the requested name, the model
 * that actually served it when the hub resolved one to the other, and the host
 * that served it ("Audio Transcribe, served by parakeet @mac-mini-m4"). The served host
 * is the dimension the old drill-down was missing — a `model=whisper` answered by
 * a machine with no whisper bound was a legitimate remote hop, and no field
 * said so. Only the audio paths populate the served pair, so ordinary chat
 * rows render exactly as before. */
export function modelLabelText(rec, fallback) {
  const requested = (rec && rec.model) || '';
  const served = (rec && rec.served_model) || '';
  const host = (rec && rec.served_host) || '';
  let out = plainModelName(requested) || fallback || '';
  if (served && served !== requested) out += ', served by ' + plainModelName(served);
  if (host) out += ' @' + host;
  return out;
}

/* Trim the vendor prefix off an nvidia-smi GPU name ("NVIDIA GeForce RTX
 * 4080" -> "RTX 4080") — shared by the Hub sparkline labels and the
 * Machines-tab stats card (same shared-helper pattern as escapeHtml). */
export function shortGpu(name) {
  if (!name) return '';
  return name.replace('NVIDIA ', '').replace('GeForce ', '').trim();
}

/* HH:MM:SS from a unix-seconds timestamp; '' when absent (append a
 * placeholder at the call site where one is wanted). */
export function fmtClock(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

/* Compact token count — 1.2k / 3.4M / 2,323.7M (shared by the Hub counters, OTel
 * leaderboard, and Code-usage tables). Millions group their integer
 * part so a four-digit figure stays readable. The grouping is pinned to
 * en-US: the decimal point of every existing figure ("1.0M") must not move with
 * the browser's locale, and the figure then reads the same on every device. */
export function fmtTok(n) {
  if (!n) return '—';
  if (n >= 1_000_000) {
    return (n / 1_000_000).toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + 'M';
  }
  if (n >= 1_000) return (n / 1_000).toFixed(1) + 'k';
  return String(n);
}

/* Latency in seconds — two decimals under 1s, one above ("0.35s", "12.4s"),
 * so the p50/p95 columns stay narrow on a phone. */
export function fmtSecs(ms) {
  const n = Number(ms) || 0;
  return (n / 1000).toFixed(n < 995 ? 2 : 1) + 's';
}

/* Elapsed seconds as "45s" / "22m" / "3h 5m"; with `days` the hours roll over
 * to "3d 14h". A zero remainder is dropped ("3h", not "3h 0m"). `empty` is
 * what a missing or negative value reads as — '—' unless the caller wants to
 * test for absence (null). */
export function fmtDuration(seconds, { days = false, empty = '—' } = {}) {
  if (!Number.isFinite(seconds) || seconds < 0) return empty;
  const s = Math.floor(seconds);
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm';
  const h = Math.floor(m / 60);
  if (days && h >= 24) {
    const remH = h % 24;
    return Math.floor(h / 24) + 'd' + (remH ? ' ' + remH + 'h' : '');
  }
  const remM = m % 60;
  return h + 'h' + (remM ? ' ' + remM + 'm' : '');
}

/* Client-side row filter for a rendered list (design.md action-row: a list over
 * 12 rows gets a filter). Hides the rows whose text lacks the query; call it
 * after every re-render and from the input's own `input` event. */
export function applyListFilter(input, list) {
  if (!input || !list) return;
  const q = input.value.trim().toLowerCase();
  list.querySelectorAll(':scope > li').forEach(function (li) {
    li.hidden = !!q && !li.textContent.toLowerCase().includes(q);
  });
}

/* One "in / out" token cell — merges the former In tok / Out tok columns. */
export function tokPair(inTok, outTok) {
  if (!inTok && !outTok) return '—';
  const one = function (n) { return n ? fmtTok(n) : '0'; };
  return one(inTok) + ' / ' + one(outTok);
}

/* Shared plumbing behind every table-render function in this file (and
 * in code_usage.js too): resolve `table`'s
 * <tbody>, bail silently (-1) if either isn't in the DOM, else fill it from
 * `rows` via `cellsFn` — one row's full '<tr>...</tr>' markup — and return
 * the row count so the caller can drive its own empty-state UI (an inline
 * colspan row here, a sibling "no data" block in `renderTable` below —
 * different tables want different empty treatments, so this only owns the
 * fill, never the emptiness decision). */
function fillTableBody(table, rows, cellsFn) {
  if (!table) return -1;
  const tbody = table.querySelector('tbody');
  if (!tbody) return -1;
  const list = rows || [];
  tbody.innerHTML = list.map(cellsFn).join('');
  return list.length;
}

/* Fill a per-backend counter table's <tbody>: one empty-state row, else one
 * row per record with the same Backend/Model · Req · Err · p50 · p95 ·
 * I/O-tok cells. Shared by the Hub tab's /hub/counters table and the
 * Telemetry tab's per-model leaderboard, which had the whole scaffold
 * copy-pasted even though their cell formatters were already deduped here.
 * No-op when the table (or its tbody) isn't in the DOM. */
export function renderCounterTable(table, rows) {
  const count = fillTableBody(table, rows, function (r) {
    return '<tr>' +
      '<td class="td-trunc" title="' + escapeHtml(r.key) + '">' + escapeHtml(plainModelName(r.key)) + '</td>' +
      '<td>' + r.requests + '</td>' +
      '<td>' + r.errors + '</td>' +
      '<td>' + fmtSecs(r.p50_ms) + '</td>' +
      '<td>' + fmtSecs(r.p95_ms) + '</td>' +
      '<td>' + tokPair(r.in_tok, r.out_tok) + '</td>' +
      '</tr>';
  });
  if (count === 0) {
    table.querySelector('tbody').innerHTML =
      '<tr><td colspan="6" class="muted small">No requests yet — send a test request from the Playground tab.</td></tr>';
  }
}

/* Fill a <table>'s <tbody> from `rows`, toggling a sibling "no data" element
 * on emptiness — the scaffold five different panels (code_usage.js's
 * vendor/model/project/Copilot-billing tables, the Code tab's Sub-agents (OTel)
 * usage table) each re-derived by hand: resolve tbody, bail if absent,
 * clear + fill, toggle `emptyEl.hidden` on `rows.length`. `renderCounterTable`
 * above was already the deduplicated version of this exact shape for the two
 * counter tables; this widens it into the general form so newer tables stop
 * walking past it. `cellsFn(row)` returns one row's full '<tr>...</tr>'
 * markup. `emptyEl` is optional — pass a falsy value to skip the toggle
 * (e.g. a caller that drives its own empty-state text). No-op when `table`
 * (or its tbody) isn't in the DOM. */
export function renderTable(table, emptyEl, rows, cellsFn) {
  const count = fillTableBody(table, rows, cellsFn);
  if (count < 0) return;
  if (emptyEl) emptyEl.hidden = count > 0;
}

/* Equivalent metered-API dollar cost — "≈ $1.23" / "≈ <$0.01" / "" when
 * zero/absent (shared by Code-usage tables and the OTel tab's Claude Code
 * panel). */
export function fmtCost(n) {
  if (!n) return '';
  if (n < 0.01) return '≈ <$0.01';
  if (n >= 1000) return '≈ $' + Math.round(n).toLocaleString('en-US');
  return '≈ $' + n.toFixed(2);
}

/* MB (VRAM/RAM figure) -> compact "X.X GB" label, unit baked in. Shared by
 * the Models fleet-editor and Machines/Placement tabs (was
 * defined verbatim in both). */
export function fmtGb(mb) {
  return (Number(mb || 0) / 1024).toFixed(1) + ' GB';
}

/* Bare "X.X" (no unit suffix) for a value already in GB — distinct contract
 * from fmtGb, which takes raw MB and bakes the unit in (was
 * defined verbatim in both Machines and Placement). */
export function fmtGbValue(n) {
  return Number.isFinite(n) ? n.toFixed(1) : '—';
}
