/* Machines tab (rows + sheet) — fleet status/actions/terminal.
 *
 * Mirrors the Code tab's tab-lifecycle shape (start/stopMachinesPolls,
 * only polled while the tab is active). Five async lifecycle states
 * (design.md): loading / ready / empty / stale / error — see
 * fetchMachinesStatus() + renderMachines().
 *
 * Layout (the shared parts in rows.js): one row per machine whose face
 * answers "is it up" (the avatar's alive badge, the uptime) and carries at
 * most one verb (Wake on a down machine, Start hub on a machine whose own hub
 * is down). Tapping a row opens the machine's sheet on a phone, or fills the
 * detail pane beside the list on a wide window; both render machineBody():
 * gauges, the health watch (this machine and every peer running its own hub), Terminal and Remote, connection, the machine's own hub (Sync, the
 * out-of-sync state, Start hub), its Actions runner (machines_runner.js), then Reboot and Shut down last, behind the
 * confirm dialog. A row's kebab menu carries the health fix (Reboot, confirm-gated). The pane header line names "N offline", the stale age or "N to fix",
 * else the machine count (plus how many are dormant). A dormant machine
 * (intentionally off, switched in Settings › Machines) is a neutral row
 * sorted after the live ones and never counts as offline. Dormant machines are
 * left out unless Settings › Machines › "Show dormant machines" is on; a muted
 * line under the list then says how many are hidden.
 */

import { startPoll } from '../shared/poll.js';
import { els, state, MACHINES_POLL_MS } from '../shared/state.js';
import { jsonApi, postJson, api, toast, escapeHtml, codeHtml, fmtClock, fmtDuration, shortGpu, fmtGbValue, isAuthError } from '../shared/api.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { confirmDialog } from '../shared/confirm_dialog.js';
import { row, chip, setHeadLine, infoButton, defineInfo, isWide, onWideChange } from '../shared/rows.js';
import { openMachinesTerminal, wireMachinesTerminal } from './machines_terminal.js';
import { initRunner, runnerSection, runnerVerb, refreshRunnerIfDue } from './machines_runner.js';
import { openDiagnostics, wireDiagnostics, refreshDiagnosticsChip } from './diagnostics.js';
import { createRowMenu } from '../_vendored/controls/row-menu/row-menu.js';

let pollHandle = null;

// One controller for the list: at most one row's menu is open, and it reopens
// on its rebuilt kebab when the poll repaints the rows.
const rowMenu = createRowMenu();

defineInfo('peer-hub', 'Its own hub',
  '<p>This machine runs its own copy of the hub. Its diagnostics capture runs inside that hub, '
  + 'so open that machine’s admin to start a capture or read its runs.</p>'
  + '<p>Sync updates that hub to the latest main and restarts it, so it is offered only when that hub is '
  + 'behind main. When this hub is the stale side, or either side runs work that is not on main, the '
  + 'line under the state says what to do instead. Start hub brings a stopped hub back up. Both run '
  + 'over a restricted remote command.</p>');

defineInfo('resource-watch', 'Resources',
  '<p>Every minute the hub reads free RAM, free space on each fixed drive and, on Windows, how long each '
  + 'disk takes per read and write. A sustained breach sends one Telegram line per condition every six hours.</p>'
  + '<p>The stall lines count the stretches where a disk averaged over half a second per operation for two '
  + 'minutes or more. Not confirmed means a reading could not be taken or too little of the week was measured, '
  + 'so it is never counted as fine.</p>');

defineInfo('health-watch', 'Health watch',
  '<p>The hub samples this machine every few minutes: per-process handles, memory, GDI/USER objects and '
  + 'threads, plus commit charge, kernel pools, system handles, ports and disk. A process that keeps '
  + 'growing over hours, or a counter past its limit, moves the verdict to Watch, then Act.</p>'
  + '<p>The suggested fix restarts one process before it suggests a reboot. Nothing is restarted for you. '
  + 'Not confirmed means a probe failed or no fresh sample exists yet, so the machine is not known to be fine.</p>');

// --------------------------------------------------------- fetch + lifecycle
export async function fetchMachinesStatus() {
  try {
    const body = await jsonApi('/admin/api/machines/status');
    state.machinesStatus = body;
    state.machinesLastUpdated = Date.now();
    state.machinesDataState = (body.machines || []).length ? 'ready' : 'empty';
    // A fresh read has landed — whatever power action prompted a recheck is
    // now reflected (or will be on the very next poll), so clear every
    // pending "rechecking…" mark regardless of which id it was for.
    state.machinesRecheckIds = {};
    renderMachines();
    // The re-render replaced the Diagnostics row, so its meta line needs
    // repainting from its own (cheap) read.
    refreshDiagnosticsChip();
    return body;
  } catch (exc) {
    if (isAuthError(exc)) return null;
    if (state.machinesStatus) {
      // Good data exists from an earlier fetch — stale, not error (design.md:
      // preserve + label last-known content, disable freshness-sensitive
      // actions, never treat it as actionable).
      state.machinesDataState = 'stale';
    } else {
      state.machinesDataState = 'error';
      // Sanitized — never surface exc.message (hostnames/exception text)
      // in user-facing copy; logs already have the detail via jsonApi's throw.
      state.machinesErrorMsg = 'Could not read machine status.';
    }
    renderMachines();
    return null;
  }
}

export function startMachinesPolls() {
  if (pollHandle) return;
  pollHandle = startPoll(fetchMachinesStatus, MACHINES_POLL_MS, { immediate: true });
}

export function stopMachinesPolls() {
  if (pollHandle) { pollHandle.stop(); pollHandle = null; }
}

// --------------------------------------------------------- formatting
function fmtPct(n) { return Number.isFinite(n) ? Math.round(n) + '%' : '—'; }

/* Wi-Fi RSSI (dBm) -> a plain-English band. Conventional Wi-Fi
 * thresholds (Excellent/Good/Fair/Weak); the raw dBm value is always shown
 * alongside it. */
function signalQuality(dbm) {
  if (!Number.isFinite(dbm)) return null;
  if (dbm >= -60) return 'Excellent';
  if (dbm >= -70) return 'Good';
  if (dbm >= -80) return 'Fair';
  return 'Weak';
}

// --------------------------------------------------------- machine facts
function isDown(m) { return m.state === 'down'; }
function isDormant(m) { return m.state === 'dormant'; }
/* A dormant machine that answers again (after Wake, say): reachable, but the
 * flag is the owner's to flip in Settings, so it stays dormant. */
function isAnswering(m) { return isDormant(m) && !!m.answering; }

/* Live machines first, dormant ones after (stable, so config order holds). */
function orderMachines(list) {
  return list.filter(function (m) { return !isDormant(m); })
    .concat(list.filter(isDormant));
}

function visibleMachines() {
  const list = (state.machinesStatus && state.machinesStatus.machines) || [];
  return state.showDormant ? orderMachines(list) : list.filter(function (m) { return !isDormant(m); });
}

function renderHiddenNote(count) {
  const el = els.machinesHiddenNote;
  if (!el) return;
  el.hidden = !count;
  el.textContent = count
    ? count + ' dormant machine' + (count === 1 ? '' : 's') + ' hidden, shown in Settings'
    : '';
}

/* Repaint from the last read, for a setting that changes what is drawn. */
export function repaintMachines() {
  if (state.machinesStatus) renderMachines();
}

/* The avatar's corner badge means alive and nothing else (design.md avatar):
 * up for this machine and every reachable peer, down for one that should
 * answer and does not, none for a dormant box (legitimately off). */
function badgeFor(m) {
  if (m.state === 'self' || m.state === 'up' || isAnswering(m)) return 'up';
  if (m.state === 'down') return 'down';
  return null;
}

/* The meta line's lead (its tail, which never ellipsizes): the state in words
 * (the badge is decoration, so the text must say it too), then the uptime. */
function leadFor(m) {
  const uptime = fmtDuration(m.uptime_seconds, { days: true, empty: null });
  if (m.state === 'self' || m.state === 'up') return uptime ? 'Up ' + uptime : 'Up';
  if (isAnswering(m)) return 'Reachable · still dormant';
  if (isDormant(m)) return 'Dormant';
  return m.detail && m.detail !== 'Offline' ? m.detail : 'Offline';
}

function hubDown(m) { return !!(m.hub && !m.hub.reachable); }
function hubOutOfSync(m) { return !!(m.hub && m.hub.reachable && m.hub.git_sha_match === false); }
/* Sync can close the gap only when the diagnosis says the peer is behind main.
 * A status without a diagnosis keeps the old rule: offered whenever out of sync. */
function syncHelps(h) { return h.sync ? !!h.sync.sync_helps : h.git_sha_match === false; }

/* The health watch verdict of a machine that samples itself (this one, or a peer
 * running its own hub); a disabled watch says nothing. */
function healthOf(m) { return m.health && m.health.enabled ? m.health : null; }
/* The resource watch (RAM, free space, disk latency); a disabled watch says nothing. */
function resourcesOf(m) { return m.resources && m.resources.enabled ? m.resources : null; }
const RESOURCE_CHIPS = {
  alert: { text: 'resource alert', tone: 'danger' },
  watch: { text: 'resource watch', tone: 'attention' },
  unknown: { text: 'resources not confirmed', tone: '' },
};
const HEALTH_CHIPS = {
  act: { text: 'needs action', tone: 'danger' },
  watch: { text: 'health watch', tone: 'attention' },
  unknown: { text: 'health not confirmed', tone: '' },
};

/* Exceptions only, in the tone map: a healthy machine carries no chip. */
function exceptionChips(m) {
  const out = [];
  const health = healthOf(m);
  if (health && HEALTH_CHIPS[health.verdict]) out.push(HEALTH_CHIPS[health.verdict]);
  const resources = resourcesOf(m);
  if (resources && RESOURCE_CHIPS[resources.state]) out.push(RESOURCE_CHIPS[resources.state]);
  if (m.state === 'up' && hubDown(m)) out.push({ text: 'hub down', tone: 'danger' });
  if (hubOutOfSync(m)) out.push({ text: 'out of sync', tone: 'attention' });
  if (m.via_tailscale) out.push({ text: 'via tailnet', tone: 'attention' });
  if (m.flaky) out.push({ text: 'flaky link', tone: 'attention' });
  return out;
}

function findMachine(id) {
  const list = (state.machinesStatus && state.machinesStatus.machines) || [];
  return list.find(function (m) { return m.id === id; });
}

// --------------------------------------------------------- the row
/* Wake-on-LAN is the one action a powered-off machine can take, so a down or
 * dormant machine with a MAC shows it as the row's visible verb. It is
 * non-destructive (a magic packet, never a confirm) and NOT gated on
 * freshness: sending a packet to a machine last seen down is always safe; the
 * recheck guard is its only in-flight lock. A reachable machine whose own hub
 * is down shows Start hub instead (the bootstrap the Hub tab offered). */
function rowVerb(m) {
  const a = m.actions || {};
  const name = m.display_name || m.id;
  const rechecking = !!state.machinesRecheckIds[m.id];
  if (a.wake && (m.state === 'down' || (isDormant(m) && !isAnswering(m)))) {
    return {
      attrs: ' data-machine-action="wake" aria-label="Wake ' + escapeHtml(name) + '"',
      tip: rechecking ? 'Rechecking ' + name + '…' : 'Wake ' + name, track: 'machine-wake',
      glyph: 'power', disabled: rechecking,
    };
  }
  if (m.state === 'up' && hubDown(m)) {
    const busy = !!state.machinesHubBusyIds[m.id];
    return {
      attrs: ' data-machine-action="bootstrap" aria-label="Start the hub on ' + escapeHtml(name) + '"',
      tip: busy ? 'Starting the hub on ' + name + '…' : 'Start the hub on ' + name, track: 'machine-start-hub',
      glyph: 'play', disabled: busy,
    };
  }
  return null;
}

/* The menu's one header line: the health verdict and its suggested fix, for a
 * machine whose watch is not fine. A healthy machine has nothing to say. */
function menuHeader(m) {
  const h = healthOf(m);
  if (!h || (!HEALTH_TONES[h.verdict] && h.verdict !== 'unknown')) return '';
  const reason = (h.reason || '').replace(/[.\s]+$/, '');
  return HEALTH_WORDS[h.verdict] + ': ' + reason + '.' + (h.fix ? ' Suggested: ' + h.fix.replace(/[.\s]+$/, '') + '.' : '');
}

/* Reboot is the one fix the hub can carry out for a machine; restarting a
 * single process stays advice (docs/health-watch.md). Same gate as the sheet's
 * Reboot: never against stale data, an action in flight or a recheck. */
function menuItems(m) {
  const a = m.actions || {};
  const blocked = state.machinesDataState === 'stale' || !!state.machinesBusyIds[m.id] || !!state.machinesRecheckIds[m.id];
  let hint = '';
  if (!a.reboot) hint = m.is_host ? 'The hub runs here; reboot this machine from the machine itself' : 'Not available while this machine is unreachable';
  else if (blocked) hint = 'Wait for the current action or fresh data';
  return [{
    label: 'Reboot', glyph: 'rotate-ccw', danger: true, disabled: !a.reboot || blocked, hint: hint,
    dataset: { track: 'machine-menu-reboot' },
    onTap: function () {
      const live = findMachine(m.id);
      if (live) confirmPowerAction(live.id, live.display_name || live.id, 'reboot');
    },
  }];
}

/* A kebab only where the menu has something to say or do: a reboot this
 * machine can take, or a health verdict worth a header. */
function kebabHtml(m) {
  if (!(m.actions && m.actions.reboot) && !menuHeader(m)) return '';
  return '<button type="button" class="icon-button row-kebab" data-track="machine-menu"'
    + ' title="More actions" aria-label="More actions for ' + escapeHtml(m.display_name || m.id) + '">'
    + icon('ellipsis-vertical') + '</button>';
}

/* Hand each painted kebab to the vendored row-menu; every poll repaints the
 * rows, so every render re-attaches (an open menu reopens on its new kebab). */
function attachRowMenus(root) {
  root.querySelectorAll('.machine-row').forEach(function (li) {
    const kebab = li.querySelector('.row-kebab');
    const m = findMachine(li.dataset.machineId);
    if (!kebab || !m) return;
    // The vendored menu builds its own element; its call site names it.
    const menu = rowMenu.attach(m.id, kebab, menuItems(m), { header: menuHeader(m) });
    menu.dataset.surface = 'machines.row-menu';
  });
  rowMenu.endRender();
}

function machineRow(m) {
  const wide = isWide();
  return row({
    cls: 'machine-row',
    attrs: ' data-machine-id="' + escapeHtml(m.id) + '"',
    glyph: m.icon || 'monitor',
    badge: badgeFor(m),
    title: m.display_name || m.id,
    lead: leadFor(m),
    // One chip on the face (design.md action-row: a chip closes the line, for
    // an exception); the sheet lists every one.
    chips: exceptionChips(m).slice(0, 1),
    // "This machine" marks the host in the words, which truncate, so the tail
    // stays the short state figure. The words carry only the role's first
    // phrase: a later one holds figures ("8 GB VRAM") an ellipsis would cut;
    // the sheet lists the whole role.
    meta: [m.state === 'self' ? 'This machine' : '', (m.role || '').split(' · ')[0]].filter(Boolean).join(' · '),
    selected: wide && state.machinesSelectedId === m.id,
    mainAttrs: ' data-machine-action="open"' + (wide ? '' : ' aria-haspopup="dialog"'),
    verb: rowVerb(m),
    trail: kebabHtml(m),
  });
}

// --------------------------------------------------------- the sheet body
/* Resource-pressure level for a gauge fill — a genuine state signal: accent
 * while healthy, attention past 75%, danger past 90%. */
function gaugeLevel(pct) {
  if (!Number.isFinite(pct)) return 'ok';
  if (pct >= 90) return 'high';
  if (pct >= 75) return 'warn';
  return 'ok';
}

function gauge(label, pct, valueText) {
  const p = Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : 0;
  return '<div class="gauge" data-level="' + gaugeLevel(pct) + '">'
    + '<div class="gauge-head"><span class="gauge-label">' + escapeHtml(label) + '</span>'
    + '<span class="gauge-value">' + escapeHtml(valueText) + '</span></div>'
    + '<div class="gauge-track"><div class="gauge-fill" style="width:' + p.toFixed(0) + '%"></div></div>'
    + '</div>';
}

/* A peer's stats are the hub's last reading, never waited for: say when there
 * is none yet, or how old an old one is. A current one needs no words. */
function statsReadingNote(r) {
  if (!r || r.state === 'current') return '';
  const text = r.state === 'unknown'
    ? 'Stats unknown: not read yet'
    : 'Stats read ' + fmtDuration(r.age_seconds) + ' ago';
  return '<p class="sheet-meta">' + escapeHtml(text) + '</p>';
}

/* CPU / RAM / GPU / disk on every machine that reports stats (this host +
 * every reachable peer); two columns on a wide window (.wide-cols). */
function statsSection(m) {
  const s = m.stats;
  const note = statsReadingNote(m.stats_reading);
  const bare = note ? '<div class="sheet-section">' + note + '</div>' : '';
  if (!s) return bare;
  const gauges = [];
  if (s.cpu && Number.isFinite(s.cpu.percent)) {
    gauges.push(gauge('CPU', s.cpu.percent, fmtPct(s.cpu.percent)));
  }
  if (s.ram) {
    gauges.push(gauge('RAM', s.ram.percent, fmtGbValue(s.ram.used_gb) + ' / ' + fmtGbValue(s.ram.total_gb) + ' GB'));
  }
  const gpus = s.gpus || [];
  gpus.forEach(function (g, i) {
    const label = 'GPU' + (gpus.length > 1 ? ' ' + (i + 1) : '') + (g.name ? ' · ' + shortGpu(g.name) : '');
    const value = fmtGbValue((g.used_mb || 0) / 1024) + ' / ' + fmtGbValue((g.total_mb || 0) / 1024) + ' GB · ' + fmtPct(g.util_percent) + ' util';
    gauges.push(gauge(label, g.vram_percent, value));
  });
  if (s.disk) {
    gauges.push(gauge('Disk', s.disk.percent, fmtGbValue(s.disk.used_gb) + ' / ' + fmtGbValue(s.disk.total_gb) + ' GB'));
  }
  if (!gauges.length) return bare;
  return '<div class="sheet-section">' + note + '<div class="machine-stats wide-cols">' + gauges.join('') + '</div></div>';
}

function actionButton(action, glyph, label, available) {
  return '<button type="button" class="button-tint" data-machine-action="' + action + '"'
    + (available ? '' : ' disabled') + '>' + icon(glyph) + '<span>' + escapeHtml(label) + '</span></button>';
}

/* Terminal and Remote. On a wide window Terminal sits in the detail pane's
 * header instead, so it is drawn once. */
function toolsSection(m, wide) {
  const a = m.actions || {};
  const btns = [];
  if (!wide) btns.push(actionButton('terminal', 'terminal', 'Terminal', a.ssh_terminal));
  btns.push(actionButton('rdp', 'monitor-smartphone', 'Remote', a.rdp));
  return '<div class="sheet-section"><div class="sheet-buttons">' + btns.join('') + '</div></div>';
}

function networkText(net) {
  if (!net || net.wireless == null) return '';
  if (net.wireless === false) return 'Wired';
  const bits = ['Wi-Fi'];
  if (net.ssid) bits.push(net.ssid);
  const q = signalQuality(net.signal_dbm);
  if (Number.isFinite(net.signal_dbm)) bits.push(Math.round(net.signal_dbm) + ' dBm' + (q ? ' (' + q + ')' : ''));
  return bits.join(' · ');
}

/* Address, MAC, link and tailnet state behind one row (a disclosure). The
 * address and MAC are config-sourced, so they show even on a down peer. Both
 * are identifiers, so they render in <code>, never as prose (COMP-11). */
function connectionSection(m, connOpen) {
  const net = networkText(m.network);
  const q = m.network && signalQuality(m.network.signal_dbm);
  const weak = q === 'Weak' || q === 'Fair';
  const tailnet = m.via_tailscale ? 'Reached via tailnet' : (m.has_tailscale ? 'Available' : '');
  const pairs = [];
  if (m.ip) pairs.push(['Address', m.ip, null, true]);
  if (m.mac) pairs.push(['MAC', m.mac, null, true]);
  if (net) pairs.push(['Network', net, weak ? 'attention' : null]);
  if (tailnet) pairs.push(['Tailnet', tailnet, m.via_tailscale ? 'attention' : null]);
  if (m.flaky) pairs.push(['Link', 'Flaky (answered on retry)', 'attention']);
  if (!pairs.length) return '';
  const summaryValue = m.via_tailscale ? 'via tailnet'
    : (net ? net.split(' · ')[0] : (m.ip || ''));
  const summaryTone = m.via_tailscale || m.flaky || weak ? ' data-tone="attention"' : '';
  return '<div class="sheet-section"><details class="sheet-disclosure"' + (connOpen ? ' open' : '') + '>'
    + '<summary data-track="machine-connection" class="sheet-row">' + icon('signal')
    + '<span class="sheet-row-label">Connection</span>'
    + '<span class="sheet-row-value"' + summaryTone + '>'
    + (summaryValue === m.ip ? codeHtml(summaryValue) : escapeHtml(summaryValue)) + '</span>'
    + icon('chevron-right', 'sheet-chevron') + '</summary>'
    + '<dl class="sheet-pairs">' + pairs.map(function (p) {
      return '<dt>' + escapeHtml(p[0]) + '</dt><dd' + (p[2] ? ' data-tone="' + p[2] + '"' : '') + '>'
        + (p[3] ? codeHtml(p[1]) : escapeHtml(p[1])) + '</dd>';
    }).join('') + '</dl></details></div>';
}

/* A peer that runs its own hub (moved from the Hub tab's Services card):
 * its state, both build ids when they differ, then Sync (reachable) or Start
 * hub (down). git_sha_match is null until both sides answer; only an
 * explicit false is "out of sync". */
function hubSection(m) {
  const h = m.hub;
  if (!h) return '';
  const busy = !!state.machinesHubBusyIds[m.id];
  let value = 'In sync';
  let tone = '';
  if (!h.reachable) { value = 'Down'; tone = 'danger'; }
  else if (h.git_sha_match === false) { value = 'Out of sync'; tone = 'attention'; }
  else if (h.git_sha_match == null) { value = 'Build not compared'; }
  const ids = h.reachable && h.git_sha_match === false
    ? '<dl class="sheet-pairs"><dt>This hub</dt><dd>' + escapeHtml(h.local_git_sha || '?') + '</dd>'
      + '<dt>That hub</dt><dd data-tone="attention">' + escapeHtml(h.remote_git_sha || '?') + '</dd></dl>'
    : '';
  const reason = h.reachable && h.git_sha_match !== true && h.sync && h.sync.reason
    ? '<div class="sheet-row"><span class="sheet-row-text" data-machine-hub-reason'
      + (h.git_sha_match === false ? ' data-tone="attention"' : '') + '>' + escapeHtml(h.sync.reason) + '</span></div>'
    : '';
  // In sync or not compared keeps Sync as a manual refresh; a known mismatch
  // that Sync cannot close offers no button, since pressing it would change nothing.
  const action = h.reachable && h.git_sha_match === false && !syncHelps(h)
    ? ''
    : h.reachable
    ? '<button type="button" class="button-tint" data-machine-action="sync"' + (busy ? ' disabled' : '') + '>'
      + icon('refresh-cw') + '<span>' + (busy ? 'Syncing…' : 'Sync') + '</span></button>'
    : '<button type="button" class="button-tint" data-machine-action="bootstrap"' + (busy ? ' disabled' : '') + '>'
      + icon('play') + '<span>' + (busy ? 'Starting…' : 'Start hub') + '</span></button>';
  return '<div class="sheet-section machine-hub">'
    + '<div class="sheet-row">' + icon('layers') + '<span class="sheet-row-label">Hub</span>'
    + '<span class="sheet-row-value"' + (tone ? ' data-tone="' + tone + '"' : '') + '>' + escapeHtml(value) + '</span>'
    + infoButton('peer-hub', 'About this machine’s own hub') + '</div>'
    + ids
    + reason
    + (action ? '<div class="sheet-row">' + action + '</div>' : '')
    + '</div>';
}

const HEALTH_WORDS = { ok: 'Fine', watch: 'Watch', act: 'Act', unknown: 'Not confirmed' };
const HEALTH_TONES = { watch: 'attention', act: 'danger' };

/* The health watch's verdict, every finding, and the suggested fix. The fix is
 * advice here; the row menu carries the one action the hub can take (Reboot). */
function healthSection(m) {
  const h = healthOf(m);
  if (!h) return '';
  const tone = HEALTH_TONES[h.verdict] || '';
  const findings = h.findings || [];
  const list = findings.length > 1
    ? '<dl class="sheet-pairs">' + findings.map(function (f) {
      const t = HEALTH_TONES[f.level];
      return '<dt>' + escapeHtml(HEALTH_WORDS[f.level] || f.level) + '</dt><dd' + (t ? ' data-tone="' + t + '"' : '') + '>'
        + escapeHtml(f.reason) + '</dd>';
    }).join('') + '</dl>'
    : '<p class="sheet-meta">' + escapeHtml(h.reason || '') + '</p>';
  const fix = h.fix ? '<p class="sheet-meta" data-machine-health-fix>Suggested: ' + escapeHtml(h.fix) + '</p>' : '';
  return '<div class="sheet-section machine-health">'
    + '<div class="sheet-row">' + icon('activity') + '<span class="sheet-row-label">Health</span>'
    + '<span class="sheet-row-value" data-machine-health' + (tone ? ' data-tone="' + tone + '"' : '') + '>'
    + escapeHtml(HEALTH_WORDS[h.verdict] || h.verdict) + '</span>'
    + infoButton('health-watch', 'About the health watch') + '</div>'
    + list
    + fix
    + '</div>';
}

const RESOURCE_WORDS = { ok: 'Fine', watch: 'Watch', alert: 'Alert', unknown: 'Not confirmed' };

/* One live line per physical disk: busy %, queue and per-operation latency. */
function diskLoadLine(d) {
  if (d.busy_percent == null) return '';
  const ms = [d.read_ms, d.write_ms].filter(function (v) { return v != null; });
  return (d.drives || []).join(', ') + ' ' + d.busy_percent + '% busy, queue ' + d.queue
    + (ms.length ? ', ' + Math.max.apply(null, ms) + ' ms' : '');
}

/* The resource watch's state, what is firing, and the weekly per-drive stall
 * summary (the measurement behind moving the fleet off the slow disk). */
function resourcesSection(m) {
  const r = resourcesOf(m);
  if (!r) return '';
  const tone = r.state === 'alert' ? 'danger' : (r.state === 'watch' ? 'attention' : '');
  const stalls = r.stalls || {};
  const lines = (stalls.drives && stalls.drives.length ? stalls.drives : [{ line: stalls.line || '' }]);
  return '<div class="sheet-section machine-resources">'
    + '<div class="sheet-row">' + icon('hard-drive') + '<span class="sheet-row-label">Resources</span>'
    + '<span class="sheet-row-value" data-machine-resources' + (tone ? ' data-tone="' + tone + '"' : '') + '>'
    + escapeHtml(RESOURCE_WORDS[r.state] || r.state) + '</span>'
    + infoButton('resource-watch', 'About the resource watch') + '</div>'
    + (r.state !== 'ok' && r.reason ? '<p class="sheet-meta">' + escapeHtml(r.reason) + '</p>' : '')
    + (r.disks || []).map(function (d) {
      const line = diskLoadLine(d);
      return line ? '<p class="sheet-meta" data-machine-disk-load' + (d.load_state === 'alert' ? ' data-tone="danger"'
        : (d.load_state === 'watch' ? ' data-tone="attention"' : '')) + '>' + escapeHtml(line) + '</p>' : '';
    }).join('')
    + lines.map(function (d) {
      return '<p class="sheet-meta" data-machine-stall' + (d.state === 'unknown' ? ' data-tone="attention"' : '') + '>'
        + escapeHtml(d.line) + '</p>';
    }).join('')
    + '</div>';
}

/* Reboot and Shut down: last, in danger-text, each behind the confirm dialog.
 * Freshness-sensitive (design.md "stale"): never fired against data already
 * known to be out of date, nor while one is in flight or being rechecked. An
 * action the machine does not support is disabled, never omitted. */
function dangerSection(m, isStale) {
  const a = m.actions || {};
  const busy = !!state.machinesBusyIds[m.id];
  const rechecking = !!state.machinesRecheckIds[m.id];
  const blocked = isStale || busy || rechecking;
  function label(verb, base) {
    if (busy) return verb === 'reboot' ? 'Rebooting…' : 'Shutting down…';
    if (rechecking) return 'Rechecking…';
    return base;
  }
  function btn(action, glyph, text, available) {
    return '<button type="button" class="button-tint danger" data-machine-action="' + action + '"'
      + (!available || blocked ? ' disabled' : '') + '>' + icon(glyph) + '<span>' + escapeHtml(text) + '</span></button>';
  }
  return '<div class="sheet-section sheet-danger">'
    + btn('reboot', 'rotate-ccw', label('reboot', 'Reboot'), a.reboot)
    + btn('shutdown', 'power', label('shutdown', 'Shut down'), a.shutdown)
    + '</div>';
}

function machineBody(m, isStale, wide, connOpen) {
  const chips = exceptionChips(m);
  const metaBits = [leadFor(m)];
  if (m.role) metaBits.push(m.role);
  return '<div class="machine-body" data-machine-id="' + escapeHtml(m.id) + '">'
    + '<div class="sheet-section">'
    + '<p class="sheet-meta">' + escapeHtml(metaBits.join(' · ')) + '</p>'
    + (chips.length ? '<div class="sheet-chips">' + chips.map(function (c) { return chip(c.text, c.tone); }).join('') + '</div>' : '')
    + (isAnswering(m)
      ? '<p class="sheet-meta">It answers again. Switch Dormant off in Settings&nbsp;›&nbsp;Machines to watch it like the others.</p>'
      : '')
    + '</div>'
    + statsSection(m)
    + healthSection(m)
    + resourcesSection(m)
    + toolsSection(m, wide)
    + connectionSection(m, connOpen)
    + hubSection(m)
    + runnerSection(m)
    + dangerSection(m, isStale)
    + '</div>';
}

// --------------------------------------------------------- render
function renderHeadLine(machines) {
  const ds = state.machinesDataState;
  const el = els.machinesHeadLine;
  if (ds === 'loading') { setHeadLine(el, [], 'Reading machines…'); return; }
  if (ds === 'error') { setHeadLine(el, [{ text: 'Status unavailable', tone: 'danger' }]); return; }
  const parts = [];
  const down = machines.filter(isDown).length;
  if (down) parts.push({ text: down + ' offline', tone: 'danger' });
  let title = '';
  if (ds === 'stale' && state.machinesLastUpdated) {
    parts.push({ text: 'stale ' + fmtDuration((Date.now() - state.machinesLastUpdated) / 1000) });
    title = 'Last updated ' + fmtClock(state.machinesLastUpdated / 1000) + ' · live data unavailable';
  }
  // A health verdict is an exception only when it is not fine; the worse level
  // wins the one part so the line stays inside its two-part budget.
  const verdicts = machines.map(function (m) { const h = healthOf(m); return h && h.verdict; });
  const act = verdicts.filter(function (v) { return v === 'act'; }).length;
  const watch = verdicts.filter(function (v) { return v === 'watch'; }).length;
  // Short words: the line holds about 22 characters at 390px before an ellipsis cuts a part.
  if (act) parts.push({ text: act + ' to fix', tone: 'danger' });
  else if (watch) parts.push({ text: watch + ' watch', tone: 'attention' });
  let fact = machines.length ? machines.length + (machines.length === 1 ? ' machine' : ' machines') : 'No machines';
  // Intentionally off is a plain fact, never a toned part.
  const dormant = machines.filter(isDormant).length;
  if (dormant) fact += ' · ' + dormant + ' dormant';
  setHeadLine(el, parts, fact, title);
}

/* On a wide window one machine's detail is always showing: keep the open one,
 * else the first that is down, else the first. */
function ensureSelection(machines) {
  if (!isWide() || !machines.length) return;
  if (machines.some(function (m) { return m.id === state.machinesSelectedId; })) return;
  const first = machines.find(isDown) || machines[0];
  state.machinesSelectedId = first.id;
}

function connOpenIn(container) {
  const d = container && container.querySelector('details.sheet-disclosure');
  return !!(d && d.open);
}

function renderDetail(isStale) {
  const pane = els.machinesDetail;
  if (!pane) return;
  const m = state.machinesSelectedId ? findMachine(state.machinesSelectedId) : null;
  if (!m) {
    pane.innerHTML = '<div class="empty-state"><svg class="icon empty-state-icon" aria-hidden="true"><use href="#i-server"></use></svg>'
      + '<p class="empty-state-message">Select a machine.</p></div>';
    return;
  }
  const a = m.actions || {};
  const connOpen = connOpenIn(pane);
  pane.innerHTML = '<div class="wide-detail-head"><h2>' + icon(m.icon || 'monitor') + escapeHtml(m.display_name || m.id) + '</h2>'
    + '<span data-machine-id="' + escapeHtml(m.id) + '">' + actionButton('terminal', 'terminal', 'Terminal', a.ssh_terminal) + '</span></div>'
    + machineBody(m, isStale, true, connOpen);
}

function renderSheet(isStale) {
  const dlg = els.machineSheet;
  if (!dlg || !dlg.open) return;
  const m = state.machinesSelectedId ? findMachine(state.machinesSelectedId) : null;
  if (!m) { dlg.close(); return; }
  els.machineSheetTitle.textContent = m.display_name || m.id;
  els.machineSheetBody.innerHTML = machineBody(m, isStale, false, connOpenIn(els.machineSheetBody));
}

function renderDiagCard(machines) {
  const card = els.machinesDiagCard;
  if (!card) return;
  const host = machines.find(function (m) { return m.is_host; });
  card.hidden = !host;
  if (!host) { card.innerHTML = ''; return; }
  card.innerHTML = '<ul class="action-rows">' + row({
    cls: 'diag-row',
    glyph: 'stethoscope',
    title: 'Diagnostics',
    lead: 'This machine',
    mainCls: 'diag-entry',
    mainAttrs: ' data-machine-action="diagnostics" aria-haspopup="dialog"',
    metaAttrs: ' data-diag-chip',
  }) + '</ul>';
}

function renderMachines() {
  const ds = state.machinesDataState;
  if (els.machinesLoading) els.machinesLoading.hidden = ds !== 'loading';
  if (els.machinesError) els.machinesError.hidden = ds !== 'error';
  if (els.machinesErrorMsg && ds === 'error') {
    els.machinesErrorMsg.textContent = state.machinesErrorMsg || 'Could not read machine status.';
  }
  const status = state.machinesStatus;
  const machines = visibleMachines();
  renderHeadLine(machines);
  const showList = (ds === 'ready' || ds === 'stale' || ds === 'empty') && !!status;
  renderHiddenNote(showList ? status.machines.length - machines.length : 0);
  if (!els.machinesList) return;
  els.machinesList.hidden = !showList;
  if (!showList) {
    els.machinesList.innerHTML = '';
    rowMenu.endRender();
    if (els.machinesDiagCard) els.machinesDiagCard.hidden = true;
    return;
  }
  if (!machines.length) {
    els.machinesList.classList.remove('action-list');
    els.machinesList.innerHTML = '<div class="empty-state"><svg class="icon empty-state-icon" aria-hidden="true"><use href="#i-server"></use></svg>'
      + '<p class="empty-state-message">No machines configured.</p></div>';
    rowMenu.endRender();
    renderDiagCard(machines);
    renderDetail(false);
    return;
  }
  const isStale = ds === 'stale';
  ensureSelection(machines);
  els.machinesList.classList.add('action-list');
  els.machinesList.classList.toggle('is-stale', isStale);
  els.machinesList.innerHTML = '<ul class="action-rows" aria-label="Machines">'
    + machines.map(machineRow).join('') + '</ul>';
  attachRowMenus(els.machinesList);
  renderDiagCard(machines);
  renderDetail(isStale);
  renderSheet(isStale);
  refreshOpenRunner();
}

/* The runner is read only for the machine whose sheet or detail pane is showing. */
function refreshOpenRunner() {
  const open = isWide() || (els.machineSheet && els.machineSheet.open);
  if (open && state.machinesSelectedId) refreshRunnerIfDue(findMachine(state.machinesSelectedId));
}

// --------------------------------------------------------- open a machine
function openMachine(id) {
  state.machinesSelectedId = id;
  if (isWide()) { renderMachines(); return; }
  const m = findMachine(id);
  if (!m || !els.machineSheet) return;
  els.machineSheetBody.innerHTML = '';
  if (!els.machineSheet.open) els.machineSheet.showModal();
  renderSheet(state.machinesDataState === 'stale');
  // The wide path repaints the whole tab, which reads the runner; the sheet path
  // must ask itself, or the section waits for the next status poll.
  refreshOpenRunner();
}

// --------------------------------------------------------- destructive confirm
async function confirmPowerAction(id, displayName, action) {
  const reboot = action === 'reboot';
  const ok = await confirmDialog({
    title: reboot ? 'Reboot machine' : 'Shut down machine',
    body: reboot
      ? 'Reboot "' + displayName + '"? Anything running there right now will be interrupted.'
      : 'Shut down "' + displayName + '"? It will need to be turned back on manually.',
    confirmLabel: reboot ? 'Reboot' : 'Shut down',
  });
  if (!ok) return;
  state.machinesBusyIds = Object.assign({}, state.machinesBusyIds);
  state.machinesBusyIds[id] = true;
  renderMachines();
  try {
    await postJson('/admin/api/machines/' + encodeURIComponent(id) + '/' + action, {});
    toast((action === 'reboot' ? 'Reboot' : 'Shutdown') + ' scheduled on ' + displayName + '.', 'good');
  } catch (exc) {
    // Sanitized — never surface exc.message (may carry raw infra detail
    // from a 502/exception) in this toast.
    toast((action === 'reboot' ? 'Reboot' : 'Shutdown') + ' failed on ' + displayName + '.', 'error');
  } finally {
    const nextBusy = Object.assign({}, state.machinesBusyIds);
    delete nextBusy[id];
    state.machinesBusyIds = nextBusy;
    state.machinesRecheckIds = Object.assign({}, state.machinesRecheckIds);
    state.machinesRecheckIds[id] = true;
    renderMachines();
    fetchMachinesStatus();
  }
}

// --------------------------------------------------------- RDP download
async function downloadRdp(id, displayName) {
  try {
    const res = await api('/admin/api/machines/' + encodeURIComponent(id) + '/rdp');
    if (!res.ok) {
      let detail = 'HTTP ' + res.status;
      try { const body = await res.json(); detail = (body && body.detail) || detail; } catch (_) { /* not JSON */ }
      throw new Error(detail);
    }
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition') || '';
    const match = /filename="?([^";]+)"?/i.exec(cd);
    const filename = (match && match[1]) || (displayName.replace(/[^\w.-]+/g, '_') + '.rdp');
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
    toast('Downloading ' + filename, 'good');
  } catch (exc) {
    if (isAuthError(exc)) return;
    toast('Could not fetch the Remote Desktop file for ' + displayName + '.', 'error');
  }
}

// --------------------------------------------------------- wake-on-LAN
/* Fire a magic packet at a powered-off machine, then mark it for recheck so
 * the row shows "Rechecking…" until the next status read reflects the (hoped)
 * boot. Non-destructive, so — unlike reboot/shutdown — there is no confirm
 * dialog and no danger styling; the click goes straight to the endpoint. */
async function wakeMachine(id, displayName) {
  try {
    await postJson('/admin/api/machines/' + encodeURIComponent(id) + '/wake', {});
    toast('Wake packet sent to ' + displayName + '.', 'good');
    state.machinesRecheckIds = Object.assign({}, state.machinesRecheckIds);
    state.machinesRecheckIds[id] = true;
    renderMachines();
    fetchMachinesStatus();
  } catch (exc) {
    if (isAuthError(exc)) return;
    // The wake endpoint returns a clean, user-safe detail (no-MAC / clean send
    // failure), so surface it directly; fall back to a sanitized line if the
    // throw carried no message.
    toast(exc.message || 'Could not send the wake packet to ' + displayName + '.', 'error');
  }
}

// --------------------------------------------------------- peer hub
/* Start a peer's stopped hub (bootstrap) or update it to the latest main and
 * restart it (sync) — the same endpoints the Hub tab's peer rows call. A sync
 * is reported by its outcome, not its request: the status is re-read and the
 * toast says whether the hubs now match, and if not, why. */
async function peerHubAction(id, displayName, action) {
  if (state.machinesHubBusyIds[id]) return;
  state.machinesHubBusyIds = Object.assign({}, state.machinesHubBusyIds);
  state.machinesHubBusyIds[id] = true;
  renderMachines();
  try {
    await postJson('/admin/api/hosts/' + encodeURIComponent(id) + '/' + action, {});
    if (action === 'sync') {
      const body = await fetchMachinesStatus();
      const fresh = body && (body.machines || []).find(function (x) { return x.id === id; });
      const kind = fresh && fresh.hub && fresh.hub.sync && fresh.hub.sync.kind;
      toast(syncOutcome(fresh, displayName), kind === 'in_sync' ? 'good' : 'error');
    } else {
      toast(displayName + ' hub started.', 'good');
    }
  } catch (exc) {
    if (isAuthError(exc)) return;
    toast((action === 'sync' ? 'Sync' : 'Start hub') + ' failed on ' + displayName + '.', 'error');
  } finally {
    const next = Object.assign({}, state.machinesHubBusyIds);
    delete next[id];
    state.machinesHubBusyIds = next;
    fetchMachinesStatus();
  }
}

/* The sentence a finished Sync toasts: in sync now, still out of sync and why,
 * or not confirmed when the re-read could not compare the builds. */
function syncOutcome(m, displayName) {
  const sync = m && m.hub && m.hub.sync;
  if (!sync) return displayName + ' hub synced; the builds were not re-checked.';
  if (sync.kind === 'in_sync') return displayName + ' hub is in sync.';
  if (sync.kind === 'unknown') return displayName + ' hub synced; not confirmed. ' + sync.reason;
  return displayName + ' hub is still out of sync. ' + sync.reason;
}

// --------------------------------------------------------- wiring
function onMachinesClick(ev) {
  const btn = ev.target.closest('[data-machine-action]');
  if (!btn || btn.disabled) return;
  const action = btn.dataset.machineAction;
  if (action === 'diagnostics') { openDiagnostics(); return; }
  const holder = btn.closest('[data-machine-id]') || ev.currentTarget.querySelector('[data-machine-id]');
  const id = holder && holder.dataset ? holder.dataset.machineId : '';
  const machine = findMachine(id);
  if (!machine) return;
  const displayName = machine.display_name || id;
  if (action === 'open') openMachine(id);
  else if (action === 'terminal') openMachinesTerminal(id, displayName);
  else if (action === 'rdp') downloadRdp(id, displayName);
  else if (action === 'wake') wakeMachine(id, displayName);
  else if (action === 'bootstrap' || action === 'sync') peerHubAction(id, displayName, action);
  else if (action.indexOf('runner-') === 0) runnerVerb(id, displayName, action.slice('runner-'.length));
  else if (action === 'reboot' || action === 'shutdown') confirmPowerAction(id, displayName, action);
}

export function wireMachines() {
  initRunner(function () { if (state.machinesStatus) renderMachines(); });
  if (els.machinesRetryBtn) {
    els.machinesRetryBtn.addEventListener('click', function () {
      state.machinesDataState = 'loading';
      renderMachines();
      fetchMachinesStatus();
    });
  }
  [els.machinesList, els.machinesDiagCard, els.machinesDetail, els.machineSheetBody].forEach(function (el) {
    if (el) el.addEventListener('click', onMachinesClick);
  });
  if (els.machineSheetCloseBtn) {
    els.machineSheetCloseBtn.addEventListener('click', function () { els.machineSheet.close(); });
  }
  // Crossing the wide breakpoint swaps the sheet for the detail pane (or
  // back): an open sheet hands its machine to the pane.
  onWideChange(function (wide) {
    if (wide && els.machineSheet && els.machineSheet.open) els.machineSheet.close();
    if (state.machinesStatus) renderMachines();
  });
  wireDiagnostics();
  wireMachinesTerminal();
}
