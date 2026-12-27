/* Entry point: boots the SPA. Each module exposes named functions; this
 * file sequences boot, polling, and tab-change driven start/stop of
 * background event streams.
 */

import { state, els, TAB_KEY, STATUS_POLL_MS, COUNTERS_POLL_MS, MODELS_POLL_MS } from './shared/state.js';
import { api, jsonApi, tokenFromUrl, writeToken, setSignInHandler, toast, isAuthError } from './shared/api.js';
import { initRestartSheet, openRestartSheet } from './_vendored/shell/page-foot/restart-sheet.js';
import { bindSecuritySettings } from './_vendored/access/security-settings/security-settings.js';
import { initStartupUpdate } from './_vendored/shell/page-foot/startup-update.js';
import { bindAutoUpdate } from './_vendored/shell/auto-update/auto-update.js';
import { wireTabs, onTabChange, setTab } from './tabs.js';
import { wireUsageLog } from './shared/usage.js';
import { buildReadoutText, fmtBuildTime } from './_vendored/shell/page-foot/page-foot.js';
import { initBuildWatch } from './_vendored/shell/build-watch/build-watch.js';
import { wireHub, fetchHubStatus, fetchCounters, startHubStreams, stopHubStreams, fetchServicesStatus, paintLastGoodServices, renderSparklines } from './hub/hub.js';
import { wireModels, fetchModels, fetchRoles, paintLastGoodModels } from './models/models.js';
import { wireStartupProfile, fetchStartupProfile } from './settings/startup.js';
import { fetchDormant } from './hub/dormant.js';
import { wireWorkerPools, fetchWorkerPools } from './settings/pools.js';
import { fetchFleetPlacement } from './machines/fleet_placement.js';
import { wirePlayground, wirePlayModes, setPlayMode, fetchPlaygroundModels, fetchTtsModels, fetchImageModels } from './playground/playground.js';
import { wireJev, fetchJevInfo } from './playground/playground_jev.js';
import { fetchOtelHealth } from './hub/langfuse.js';
import { wireTheme } from './shared/theme.js';
import { wireCodeUsage, startCodeUsagePolls, stopCodeUsagePolls } from './hub/code_usage.js';
import { wireSessionTrends, startSessionTrendPolls, stopSessionTrendPolls } from './hub/session_trends.js';
import { wireMachines, startMachinesPolls, stopMachinesPolls } from './machines/machines.js';
import { wireSettings } from './settings/settings.js';
import { startPoll } from './shared/poll.js';
import { wireInfoSheet } from './shared/rows.js';

// --------------------------------------------------------------- #telemetry
// The retired OTel pane's ways in: a #telemetry link, a stored
// `telemetry` tab and an in-app data-open-tab="telemetry" all open Hub with
// the Activity feed (which carries the pane's traces) in view.
const RETIRED_TAB = 'telemetry';

function storedTab() {
  try { return localStorage.getItem(TAB_KEY); } catch (_) { return null; }
}

function showActivity() {
  setTab('hub');
  if (location.hash === '#' + RETIRED_TAB) {
    history.replaceState(null, '', location.pathname + location.search);
  }
  // After the nav's own scroll reset (setTab scrolls to the top).
  requestAnimationFrame(function () {
    const card = document.getElementById('activityCard');
    if (card) card.scrollIntoView({ block: 'start' });
  });
}

function openTab(tab) {
  if (tab === RETIRED_TAB) { showActivity(); return; }
  // "Send a test request" lands on the Playground's Chat.
  if (tab === 'playground') setPlayMode('chat');
  setTab(tab);
}

// The sheet's POST reads the status itself (a refusal is an answer, not an error).
async function postRestart(url, body) {
  let res;
  try {
    res = await api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  } catch (exc) {
    if (isAuthError(exc)) return { status: 401, body: null };
    throw exc;
  }
  let data = null;
  try { data = await res.json(); } catch (_) { data = null; }
  return { status: res.status, body: data };
}

async function fetchVersion() {
  try {
    const body = await jsonApi('/admin/api/version');
    state.version = body;
    const sha = body.git_sha || 'unknown';
    const ts = fmtBuildTime(body.built_at || '');
    if (els.buildReadout) els.buildReadout.textContent = buildReadoutText(sha, body.built_at || '');
    if (els.aboutBuild) els.aboutBuild.title = els.aboutBuild.textContent = ts ? sha + ' · ' + ts : sha;
  } catch (_) { /* ignore */ }
}

// Every authed data fetch behind the tabs — one list shared by boot() and
// resumeAfterLogin(), so a fetch added for a new card reaches both. The
// version readout isn't here: /admin/api/version is auth-exempt, so boot()
// already has it and a login doesn't change it. Two live-probe endpoints are
// left out on purpose (seconds each, neither feeds the landing view):
// fleet-placement loads when the Models tab opens (onTabChange below) and
// install/status when Settings › Health opens (settings.js).
function fetchAllData() {
  return Promise.allSettled([
    fetchHubStatus(),
    fetchCounters(),
    fetchModels(),
    fetchStartupProfile(),
    fetchDormant(),
    fetchWorkerPools(),
    fetchServicesStatus(),
    fetchOtelHealth(),
    fetchPlaygroundModels(),
    fetchTtsModels(),
    fetchImageModels(),
    fetchJevInfo(),
  ]);
}

// The restart sheet, the startup update toast and the "Update automatically" row share
// these options; the vendored defaults are /api/restart/*, and this app serves its API under /admin.
function wireRestartAndUpdate() {
  const restartApi = {
    fetchJson: jsonApi, postJson: postRestart,
    endpoint: '/admin/api/restart', versionEndpoint: '/admin/api/version',
    pullEndpoint: '/admin/api/restart/pull',
  };
  initRestartSheet({ ...restartApi, checkEndpoint: '/admin/api/restart/check' });
  // Once per process start the hub checks its remote; a checkout that is behind says so here
  // and one tap pulls and restarts. The Settings row is the opt-in to pull by itself.
  initStartupUpdate({ ...restartApi, startupEndpoint: '/admin/api/restart/startup-check' });
  bindAutoUpdate(document.getElementById('autoUpdateRow'), {
    endpoint: '/admin/api/restart/auto-update', fetchJson: jsonApi, postJson: postRestart,
  });
}

// Settings → Security → Password. The hub never needs a restart for a new password
// (every login reads the stored hash), so the sheet's Restart now stays hidden.
function wireSecurity() {
  bindSecuritySettings(document.getElementById('securityPasswordRow'), {
    endpoint: '/admin/api/security/password',
    fetchJson: jsonApi, postJson: postRestart, restart: openRestartSheet,
  });
}

async function boot() {
  const fromUrl = tokenFromUrl();
  if (fromUrl) writeToken(fromUrl);

  setSignInHandler(function () { return resumeAfterLogin(); });
  wireTheme();
  wireHub();
  wireModels();
  wireStartupProfile();
  wireWorkerPools();
  wirePlayground();
  wirePlayModes();
  wireJev();
  wireCodeUsage();
  wireSessionTrends();
  wireMachines();
  wireSettings();
  wireInfoSheet();

  // Paint the last good services and models now; the live reads below replace them.
  paintLastGoodServices();
  paintLastGoodModels();

  // Start the usage log first so the restored tab counts as the first view.
  onTabChange(wireUsageLog().trackView);

  // Register the tab-change hook BEFORE wiring the nav: the vendored
  // component restores the persisted tab during wireTabs() and fires
  // onChange for it, which is what starts the right streams/polls.
  onTabChange(function (tab) {
    if (tab === 'hub') {
      startHubStreams();
      // Draw the tiles now instead of leaving them blank until the 2.5 s poll.
      renderSparklines();
    } else {
      stopHubStreams();
    }
    if (tab === 'code-usage') {
      startCodeUsagePolls();
      startSessionTrendPolls();
    } else {
      stopCodeUsagePolls();
      stopSessionTrendPolls();
    }
    if (tab === 'machines') {
      startMachinesPolls();
    } else {
      stopMachinesPolls();
    }
    // Refresh the memory glance each time the Models tab opens so it is
    // current when you look at it. The GET runs live peer probes, so it is
    // tab-triggered (+ once after a Start / Stop), never polled. Roles ride
    // along for the model sheets.
    if (tab === 'models') {
      fetchFleetPlacement().catch(function () {});
      fetchRoles().catch(function () {});
    }
  });
  // A stored `telemetry` (the retired pane) is not a tab any more: the nav
  // would fall back to Hub anyway, but the Activity feed should be in view.
  const toActivity = location.hash === '#' + RETIRED_TAB || storedTab() === RETIRED_TAB;
  wireTabs();
  if (toActivity) showActivity();
  window.addEventListener('hashchange', function () {
    if (location.hash === '#' + RETIRED_TAB) showActivity();
  });
  // Buttons that open a destination which is not in the bottom bar.
  document.querySelectorAll('[data-open-tab]').forEach(function (btn) {
    btn.addEventListener('click', function () { openTab(btn.dataset.openTab); });
  });

  await Promise.allSettled([fetchVersion(), fetchAllData()]);
  wireRestartAndUpdate();
  wireSecurity();

  // The vendored nav already restored the persisted tab (and its streams)
  // in wireTabs(); only (re)start the hub streams if that's where we are.
  if (state.tab === 'hub') startHubStreams();

  // Poll loops — light, no SSE for these; none runs in a hidden tab.
  startPoll(fetchHubStatus, STATUS_POLL_MS);
  startPoll(fetchCounters, COUNTERS_POLL_MS);
  startPoll(function () {
    if (state.tab === 'models') return fetchModels();
  }, MODELS_POLL_MS);
  // The Hub tab's two streams push for as long as they are open, so a hidden
  // tab closes them and showing it again reopens them (each re-seeds itself).
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) stopHubStreams();
    else if (state.tab === 'hub') startHubStreams();
  });
  // "New version available · Reload" when a deploy lands under an open page;
  // the version route is auth-exempt, so the default same-origin read serves it.
  initBuildWatch({ endpoint: '/admin/api/version' });
}

async function resumeAfterLogin() {
  toast('Signed in.', 'good');
  await fetchAllData();
  if (state.tab === 'hub') startHubStreams();
}

window.addEventListener('DOMContentLoaded', function () {
  boot().catch(function (err) {
    console.error('boot failed', err);
  });
});
