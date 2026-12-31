/* Load by lane, the first block of the Diagnostics dialog: what each lane
 * uses of this machine now, and over a chosen window by gate stage.
 *
 * "Now" is served from the hub's memory and polled while the dialog is open.
 * The window's totals read the database, which gains a minute at a time, so
 * they are read once a minute. CPU is a share of the whole machine; the cores
 * behind it are on each cell's title.
 */

import { startPoll } from '../shared/poll.js';
import { els } from '../shared/state.js';
import { jsonApi, escapeHtml, fmtDuration, isAuthError } from '../shared/api.js';

const NOW_MS = 5000;
const TOTALS_MS = 60000;
const MAX_OTHERS = 8;
let polls = [];
let hours = 24;
let totalsAsk = 0;

function fmtSize(mb) {
  if (!Number.isFinite(mb)) return '—';
  if (mb >= 1024) return (mb / 1024).toFixed(1) + ' GB';
  return (mb > 0 && mb < 10 ? mb.toFixed(1) : Math.round(mb)) + ' MB';
}

function name(row) {
  if (row.kind === 'unknown') return 'Unknown owner';
  if (row.kind === 'other') return 'Other programs';
  if (row.kind === 'job') return 'Job: ' + row.job_id;
  if (row.kind === 'app') return row.key;
  if (row.issue !== null) return row.repo + ' #' + row.issue;
  // A session with no issue is told apart by its pid, the number after the @.
  const pid = row.key.split('@').pop().split('-')[0];
  return (row.repo || 'Session') + ' · ' + pid;
}

function cpuCell(row) {
  const peak = Number.isFinite(row.peak_cpu_percent) ? ', peak ' + row.peak_cpu_percent.toFixed(1) + '%' : '';
  return '<td title="' + escapeHtml(row.cores_used + ' of ' + row.cores + ' cores' + peak) + '">'
    + escapeHtml(row.cpu_percent.toFixed(1)) + '%</td>';
}

function table(heads, rows) {
  return '<div class="diag-table-wrap"><table class="diag-table lane-table"><thead><tr>'
    + heads.map(function (h) {
      return '<th scope="col"' + (h[1] ? ' title="' + h[1] + '"' : '') + '>' + h[0] + '</th>';
    }).join('')
    + '</tr></thead><tbody>' + rows.join('') + '</tbody></table></div>';
}

function rowHead(label, isStage) {
  return '<tr><th scope="row"' + (isStage ? ' class="lane-stage"' : '') + '>' + escapeHtml(label) + '</th>';
}

const CPU_HEAD = ['CPU', 'Percent of the whole machine, all cores'];
const DISK_TITLE = 'Read and written as Windows counts it, cached files and pipes included';

function nowRow(label, row, isStage) {
  return rowHead(label, isStage) + cpuCell(row)
    + '<td>' + escapeHtml(fmtSize(row.memory_mb)) + '</td>'
    + '<td>' + escapeHtml(fmtSize(row.read_mb_s + row.write_mb_s)) + '/s</td>'
    + '<td>' + escapeHtml(String(row.processes)) + '</td></tr>';
}

function totalsRow(label, row, isStage) {
  return rowHead(label, isStage) + cpuCell(row)
    + '<td>' + escapeHtml(fmtSize(row.peak_memory_mb)) + '</td>'
    + '<td>' + escapeHtml(fmtSize(row.read_mb + row.write_mb)) + '</td>'
    + '<td>' + escapeHtml(fmtDuration(row.active_s)) + '</td></tr>';
}

/* Lanes with their gate stages under them, then the busiest of everything else. */
function rowsOf(body, draw) {
  const rows = [];
  body.lanes.forEach(function (lane) {
    rows.push(draw(name(lane), lane, false));
    lane.stages.forEach(function (s) { rows.push(draw('Gate: ' + s.stage, s, true)); });
  });
  body.others.slice(0, MAX_OTHERS).forEach(function (row) { rows.push(draw(name(row), row, false)); });
  return rows;
}

function note(text) {
  return '<p class="muted small" role="status">' + escapeHtml(text) + '</p>';
}

/* A Job the hub could not place counts as an unknown owner, so the table has to say so. */
function jobsNote(jobs) {
  return jobs.state === 'unknown' || jobs.state === 'partial' ? ' Jobs not fully known: ' + jobs.reason + '.' : '';
}

function renderNow(body) {
  if (body.state !== 'ok') {
    return note(body.state === 'unsupported' ? 'Lanes are not sampled on this machine: ' + body.reason + '.'
      : 'Not known yet: ' + body.reason + '.');
  }
  return note('Machine ' + body.machine.cpu_percent.toFixed(1) + '% of ' + body.cores + ' cores. '
      + body.unseen.cpu_percent.toFixed(1) + '% went to processes too short to see.' + jobsNote(body.jobs))
    + table([['Lane, Job or app'], CPU_HEAD, ['Memory'], ['Disk', DISK_TITLE], ['Procs']], rowsOf(body, nowRow));
}

function renderTotals(body) {
  if (body.state !== 'ok') return note('Not known: ' + body.reason + '.');
  return note('Measured for ' + fmtDuration(body.measured_s) + ' of this window. CPU is the average while running.')
    + table([['Lane, Job or app'], CPU_HEAD, ['Memory', 'The most it held'], ['Disk', DISK_TITLE], ['Ran']],
      rowsOf(body, totalsRow));
}

/* An unchanged answer leaves the DOM alone, so a table's scroll position survives a poll. */
function paint(el, html) {
  if (el.dataset.painted === html) return;
  el.innerHTML = html;
  el.dataset.painted = html;
}

function failed(el) {
  const kept = el.dataset.good;
  paint(el, kept ? note('Live data unavailable. This is the last reading.') + kept : note('Could not read the lane load.'));
}

async function readNow() {
  try {
    const html = renderNow(await jsonApi('/admin/api/diagnostics/lanes'));
    els.laneNow.dataset.good = html;
    paint(els.laneNow, html);
  } catch (exc) {
    if (!isAuthError(exc)) failed(els.laneNow);
  }
}

async function readTotals() {
  const ask = ++totalsAsk;
  try {
    const body = await jsonApi('/admin/api/diagnostics/lanes/totals?hours=' + hours);
    if (ask !== totalsAsk) return;  // another window was picked meanwhile
    const html = renderTotals(body);
    els.laneTotals.dataset.good = html;
    paint(els.laneTotals, html);
  } catch (exc) {
    if (ask === totalsAsk && !isAuthError(exc)) failed(els.laneTotals);
  }
}

function pickWindow(ev) {
  const picked = ev.target.closest('.segmented-item');
  if (!picked) return;
  hours = Number(picked.dataset.value);
  els.laneWindow.querySelectorAll('.segmented-item').forEach(function (b) {
    b.setAttribute('aria-pressed', String(b === picked));
  });
  delete els.laneTotals.dataset.good;  // the last reading was another window's
  paint(els.laneTotals, note('Reading…'));
  readTotals();
}

export function startLaneLoad() {
  if (polls.length) return;
  polls = [startPoll(readNow, NOW_MS, { immediate: true }), startPoll(readTotals, TOTALS_MS, { immediate: true })];
}

export function stopLaneLoad() {
  polls.forEach(function (p) { p.stop(); });
  polls = [];
}

export function wireLaneLoad() {
  if (els.laneWindow) els.laneWindow.addEventListener('click', pickWindow);
}
