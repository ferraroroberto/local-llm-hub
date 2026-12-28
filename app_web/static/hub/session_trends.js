/* Code tab: the Sessions card and its sheet.
 *
 * Reads /admin/api/code/sessions/trends (the per-turn session database): context %,
 * session length and cost over time for the tab's period and agent, narrowed by the
 * card's own model and project. The sheet lists the recent sessions behind the chart
 * and draws the chosen one's context curve, turn by turn.
 *
 * A figure the database does not know is null and drawn as a gap or a dash, never 0.
 */

import { startPoll } from '../shared/poll.js';
import { loadChartJs } from '../shared/script_loader.js';
import { els, state } from '../shared/state.js';
import { jsonApi, fmtTok, fmtCost, fmtDuration, escapeHtml, isAuthError, plainModelName } from '../shared/api.js';
import { row, defineInfo } from '../shared/rows.js';
import { bucketTitle } from './code_usage_chart.js';

defineInfo('code-sessions', 'About sessions',
  '<p><strong>Context %</strong> is how full the model\'s context window was: the prompt of a turn\'s largest single '
  + 'model call (cached tokens included) divided by the model\'s published window. A turn is one prompt of yours and '
  + 'everything the agent did for it. A model with no known window reads as unknown and is left out.</p>'
  + '<p><strong>Length</strong> is active time: from your prompt to the agent\'s last call, without the waits between '
  + 'turns. <strong>Cost</strong> is the equivalent metered-API cost and includes sub-agents, which run in a window of '
  + 'their own and so never count towards context % or length. A program\'s one-shot completion (<code>claude -p</code> '
  + 'answering one request, as this hub sends for other apps) also counts towards cost only.</p>'
  + '<p>A model call is counted once here. Usage above counts each transcript entry, so its Claude figures are higher.</p>'
  + '<p>The database is built from the transcripts on this machine and never leaves it.</p>');

const POLL_MS = 60_000;
const METRIC_LABEL = { context: 'Context %', length: 'Length', cost: 'Cost' };

let _poll = null;
let _ctl = null;          // the read in flight; a newer choice aborts it
let _body = null;         // the last answer
let _metric = 'context';
let _model = 'all';
let _project = 'all';
let _chart = null;
let _curveChart = null;
let _curve = null;        // the last curve read, redrawn on a theme flip
let _selected = null;     // the session id whose curve is shown

// ---------------------------------------------------------------- lifecycle

export function wireSessionTrends() {
  els.sessMetric.addEventListener('click', function (e) {
    const btn = e.target.closest('button[data-metric]');
    if (!btn) return;
    _metric = btn.dataset.metric;
    els.sessMetric.querySelectorAll('button').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b === btn));
    });
    draw();
  });
  els.sessModel.addEventListener('change', function () { _model = els.sessModel.value; loadSessionTrends(); });
  els.sessProject.addEventListener('change', function () { _project = els.sessProject.value; loadSessionTrends(); });
  els.sessOpenBtn.addEventListener('click', function () {
    if (!els.sessSheet.open) els.sessSheet.showModal();
    const sessions = (_body && _body.sessions) || [];
    // Open on a session with a curve to see: one turn is a single dot.
    const first = sessions.find(function (s) { return s.turns > 1; }) || sessions[0];
    if (_selected === null && first) showCurve(first.id);
    else drawCurve();
  });
  els.sessList.addEventListener('click', function (e) {
    const item = e.target.closest('[data-session]');
    if (item) showCurve(Number(item.dataset.session));
  });
}

export function startSessionTrendPolls() {
  if (_poll === null) _poll = startPoll(loadSessionTrends, POLL_MS, { immediate: true });
}

export function stopSessionTrendPolls() {
  if (_poll !== null) { _poll.stop(); _poll = null; }
}

/* Read the current choice; also called when the tab's period or agent changes. */
export async function loadSessionTrends() {
  if (_ctl) _ctl.abort();
  els.sessCard.hidden = state.cldVendor === 'subagents';
  if (els.sessCard.hidden) return;
  const ctl = _ctl = new AbortController();
  const query = new URLSearchParams({
    period: state.cldPeriod, agent: state.cldVendor, model: _model, project: _project,
  });
  try {
    const body = await jsonApi('/admin/api/code/sessions/trends?' + query, { signal: ctl.signal });
    if (ctl.signal.aborted) return;
    render(body);
  } catch (exc) {
    if (ctl.signal.aborted || isAuthError(exc)) return;
    _body = null;
    showEmpty('Sessions could not be loaded: ' + (exc && exc.message ? exc.message : 'unknown error') + '. Retrying every minute.');
  }
}

// ------------------------------------------------------------------- render

function render(body) {
  _body = body;
  const db = body.database || {};
  if (!body.totals) {
    showEmpty(db.problem ? 'The session database cannot be used: ' + db.problem : 'Building the session database from your transcripts…');
    return;
  }
  // A choice the new agent or data no longer has falls back to everything.
  const models = body.options.models.map(function (m) { return { value: m, label: plainModelName(m) }; });
  const projects = body.options.projects.map(function (p) { return { value: p.key, label: p.name }; });
  const kept = _model + '|' + _project;
  _model = fillSelect(els.sessModel, 'All models', models, _model);
  _project = fillSelect(els.sessProject, 'All projects', projects, _project);
  if (kept !== _model + '|' + _project) { loadSessionTrends(); return; }

  els.sessNote.textContent = noteText(body);
  els.sessNote.hidden = !els.sessNote.textContent;
  renderList(body.sessions);
  if (!body.totals.known_turns && !body.totals.unknown_turns && body.totals.cost === null) {
    showEmpty('No sessions here: pick a longer period or another agent, model or project above.');
    return;
  }
  els.sessEmpty.hidden = true;
  els.sessBody.hidden = false;
  draw();
}

function noteText(body) {
  const db = body.database;
  const parts = [];
  if (db.problem) parts.push('Not updating: ' + db.problem);
  else if (db.state === 'building') parts.push('Still building from your transcripts: figures are partial.');
  else if (body.reading.error) parts.push('The last update failed; these are the figures before it.');
  if (db.notes.copilot && (state.cldVendor === 'all' || state.cldVendor === 'copilot')) {
    parts.push('Copilot not updated: ' + db.notes.copilot + '.');
  }
  return parts.join(' ');
}

function showEmpty(text) {
  destroyChart();
  els.sessBody.hidden = true;
  els.sessNote.hidden = true;
  els.sessEmpty.hidden = false;
  els.sessEmptyMsg.textContent = text;
}

/* Fill a filter, touching the DOM only when its options changed (an open native
 * list closes when it is rebuilt). Returns the value that is now selected. */
function fillSelect(select, allLabel, options, value) {
  const html = '<option value="all">' + allLabel + '</option>' + options.map(function (o) {
    return '<option value="' + escapeHtml(o.value) + '">' + escapeHtml(o.label) + '</option>';
  }).join('');
  if (select.dataset.filled !== html) {
    select.innerHTML = html;
    select.dataset.filled = html;
  }
  const known = options.some(function (o) { return o.value === value; });
  select.value = known ? value : 'all';
  return select.value;
}

function pct(v) { return v === null || v === undefined ? '—' : v + '%'; }

function summaryText(t) {
  if (_metric === 'length') {
    return t.sessions.toLocaleString('en-US') + ' sessions · median '
      + (t.median_minutes === null ? '—' : t.median_minutes + ' min') + ' · ' + (t.median_turns === null ? '—' : t.median_turns) + ' turns';
  }
  if (_metric === 'cost') {
    return (t.cost === null ? 'Cost unknown' : fmtCost(t.cost) || '≈ $0.00')
      + (t.unpriced_turns ? ' · ' + t.unpriced_turns.toLocaleString('en-US') + ' turns with no price' : '');
  }
  return 'Median ' + pct(t.median_pct) + ' · peak ' + pct(t.peak_pct) + ' · above 20%: ' + pct(t.above_20_share)
    + ' of turns, above 30%: ' + pct(t.above_30_share)
    + (t.unknown_turns ? ' · ' + t.unknown_turns.toLocaleString('en-US') + ' unknown' : '');
}

function renderList(sessions) {
  els.sessOpenMeta.textContent = sessions.length ? 'Context curve of the last ' + sessions.length : 'None this period';
  els.sessOpenBtn.disabled = !sessions.length;
  els.sessList.innerHTML = sessions.map(function (s) {
    const cost = s.cost === null && s.subagent_cost === null ? 'no price' : fmtCost((s.cost || 0) + (s.subagent_cost || 0)) || '≈ $0.00';
    const bits = [
      new Date(s.started_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }),
      s.turns + (s.turns === 1 ? ' turn' : ' turns'), fmtDuration(s.active_s), cost,
    ];
    return row({
      attrs: ' data-session="' + s.id + '"',
      mainAttrs: ' data-track="code-session-curve"',
      title: s.project,
      meta: bits.join(' · '),
      lead: 'peak ' + pct(s.peak_pct),
      selected: s.id === _selected,
    });
  }).join('');
}

// ------------------------------------------------------------------- charts

function token(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function line(label, data, color, point, dash) {
  return {
    type: 'line', label: label, data: data, borderColor: color, backgroundColor: color,
    pointStyle: point, pointRadius: 3, borderWidth: 2, borderDash: dash || [], tension: 0, spanGaps: false,
  };
}

/* The two marks context % is judged by: short grey dashes at 20%, long red ones at 30%. */
function marks(count) {
  return [[20, '--muted', [2, 3]], [30, '--danger', [9, 4]]].map(function (m) {
    return Object.assign(line(m[0] + '% mark', Array(count).fill(m[0]), token(m[1]), 'line', m[2]), { pointRadius: 0 });
  });
}

function bars(label, data, color) {
  return { type: 'bar', label: label, data: data, backgroundColor: color, borderColor: color, pointStyle: 'rect' };
}

function options(format, title) {
  const muted = token('--muted');
  return {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { mode: 'index', intersect: false },
    onResize: function (chart, size) { chart.options.scales.x.ticks.maxTicksLimit = size.width < 480 ? 4 : 8; },
    scales: {
      x: { grid: { display: false }, ticks: { color: muted, font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
      y: { beginAtZero: true, grid: { color: token('--line') }, ticks: { color: muted, font: { size: 11 }, callback: format } },
    },
    plugins: {
      legend: { position: 'bottom', labels: { color: token('--ink'), boxWidth: 12, padding: 12, font: { size: 11 }, usePointStyle: true } },
      tooltip: {
        filter: function (item) { return !/ mark$/.test(item.dataset.label); },
        callbacks: {
          title: title,
          label: function (ctx) { return ' ' + ctx.dataset.label + ': ' + format(ctx.parsed.y); },
        },
      },
    },
  };
}

function destroyChart() {
  if (_chart) { _chart.destroy(); _chart = null; }
}

const asPct = function (v) { return v + '%'; };

function draw() {
  if (!_body || !_body.totals || els.sessBody.hidden) return;
  els.sessMetricLabel.textContent = METRIC_LABEL[_metric];
  els.sessSummary.textContent = summaryText(_body.totals);
  const drawn = _body;
  loadChartJs().then(function () {
    if (_body !== drawn || els.sessBody.hidden) return;
    const s = _body.series;
    const pick = function (key) { return s.map(function (b) { return b[key]; }); };
    const accent = token('--accent');
    const attention = token('--attention');
    let datasets;
    let format = asPct;
    if (_metric === 'length') {
      datasets = [bars('Median minutes', pick('median_minutes'), accent)];
      format = function (v) { return v + ' min'; };
    } else if (_metric === 'cost') {
      datasets = [bars('Cost', pick('cost'), accent)];
      format = function (v) { return '$' + Number(v).toLocaleString('en-US', { maximumFractionDigits: 2 }); };
    } else {
      datasets = [
        line('Median', pick('median_pct'), accent, 'circle'),
        line('Peak', pick('peak_pct'), attention, 'triangle', [6, 4]),
      ].concat(marks(s.length));
    }
    destroyChart();
    /* global Chart */
    _chart = new Chart(els.sessChart, {
      data: { labels: s.map(function (b) { return b.label; }), datasets: datasets },
      options: options(format, function (items) {
        return items.length ? bucketTitle(_body.bucket, items[0].label) : '';
      }),
    });
  }).catch(function (exc) { console.warn('Chart.js failed to load; the next poll retries', exc); });
}

// -------------------------------------------------------- the session curve

async function showCurve(id) {
  _selected = id;
  _curve = null;
  renderList(_body.sessions);
  els.sessCurveNote.textContent = 'Reading the session…';
  try {
    const curve = await jsonApi('/admin/api/code/sessions/' + id + '/curve');
    if (_selected !== id) return;
    _curve = curve;
    drawCurve();
  } catch (exc) {
    if (_selected !== id || isAuthError(exc)) return;
    _selected = null;
    if (_curveChart) { _curveChart.destroy(); _curveChart = null; }
    els.sessCurveNote.textContent = 'Could not read the session: ' + (exc && exc.message ? exc.message : 'unknown error');
  }
}

function drawCurve() {
  if (!_curve || !els.sessSheet.open) return;
  const curve = _curve;
  const turns = curve.turns;
  const compacted = turns.filter(function (t) { return t.compactions; }).length;
  const known = turns.map(function (t) { return t.context_pct; }).filter(function (p) { return p !== null; });
  const unknown = turns.length - known.length;
  const average = known.length ? known.reduce(function (a, b) { return a + b; }, 0) / known.length : null;
  els.sessCurveNote.textContent = curve.project + ' · ' + turns.length + (turns.length === 1 ? ' turn' : ' turns')
    + ' · average ' + (average === null ? '—' : average.toFixed(1) + '%') + (compacted ? ' · compacted in ' + compacted : '') + (unknown ? ' · ' + unknown + ' unknown' : '');
  loadChartJs().then(function () {
    if (_curve !== curve) return;
    if (_curveChart) _curveChart.destroy();
    const context = line('Context', turns.map(function (t) { return t.context_pct; }), token('--accent'), 'circle');
    // A compacted turn is a larger diamond, so it reads without the colour.
    context.pointStyle = turns.map(function (t) { return t.compactions ? 'rectRot' : 'circle'; });
    context.pointRadius = turns.map(function (t) { return t.compactions ? 7 : 3; });
    const opts = options(asPct, function (items) {
      const t = turns[items[0].dataIndex];
      return 'Turn ' + (items[0].dataIndex + 1) + ' · ' + plainModelName(t.model) + ' · ' + fmtTok(t.context_tokens || 0) + ' tokens'
        + (t.compactions ? ' · compacted' : '');
    });
    _curveChart = new Chart(els.sessCurve, {
      data: {
        labels: turns.map(function (_, i) { return String(i + 1); }),
        datasets: [context].concat(marks(turns.length)),
      },
      options: opts,
    });
  }).catch(function (exc) { console.warn('Chart.js failed to load', exc); });
}

/* Canvases cannot follow CSS variables: draw again with the new theme's tokens. */
export function restyleSessionCharts() {
  if (_chart) draw();
  if (_curveChart) drawCurve();
}
