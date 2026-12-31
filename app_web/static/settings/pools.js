/* Settings › Performance — "Worker pools": the size of each of the six thread
 * pools blocking work runs on.
 *
 * Thin view over GET/PUT /admin/api/worker-pools. The hub builds the pools when
 * it starts, so a saved size applies at the next restart; the sheet says so,
 * and says it again while a saved size differs from the running one. The
 * server refuses an out-of-range value and its reason is shown as-is.
 */

import { els, state } from '../shared/state.js';
import { jsonApi, putJson, toast } from '../shared/api.js';
import { bindNumberRow, readNumberRow } from '../_vendored/controls/row-control/number-row.js';

export async function fetchWorkerPools() {
  try {
    state.workerPools = await jsonApi('/admin/api/worker-pools');
    renderPools();
  } catch (_) {
    if (els.poolsSummary) els.poolsSummary.textContent = 'not confirmed';
  }
}

function renderPools() {
  const data = state.workerPools;
  if (!els.poolsList || !data) return;
  els.poolsList.replaceChildren(...data.pools.map(function (p) { return buildRow(p, data); }));
  renderStatus();
}

function renderStatus() {
  const data = state.workerPools;
  if (!data) return;
  const custom = data.pools.filter(function (p) { return p.size !== p.default; }).length;
  if (els.poolsSummary) els.poolsSummary.textContent = custom ? custom + ' changed' : 'Defaults';
  if (els.poolsPending) els.poolsPending.hidden = !data.restart_pending;
}

function buildRow(p, data) {
  const label = document.createElement('label');
  label.className = 'settings-row row-control pool-row';
  label.dataset.poolId = p.id;

  const text = document.createElement('span');
  text.className = 'settings-row-text';
  const name = document.createElement('span');
  name.className = 'settings-row-label';
  name.textContent = p.label;
  const hint = document.createElement('span');
  hint.className = 'muted small';
  hint.textContent = p.description + ' Default ' + p.default + '.';
  text.append(name, hint);

  const number = document.createElement('span');
  number.className = 'settings-row-number';
  const input = document.createElement('input');
  input.type = 'text';
  input.inputMode = 'numeric';
  input.pattern = '[0-9]*';
  input.className = 'settings-row-input';
  input.dataset.min = data.min;
  input.dataset.max = data.max;
  input.value = p.size;
  input.id = 'poolSize-' + p.id;
  input.dataset.poolId = p.id;
  input.dataset.track = 'pool-size';
  number.appendChild(input);

  const error = document.createElement('span');
  error.className = 'row-control-error';
  error.id = input.id + '-error';
  error.setAttribute('role', 'alert');
  error.hidden = true;
  input.setAttribute('aria-describedby', error.id);
  // The sheet saves all sizes at once, so leaving a row only checks it.
  bindNumberRow(input, function () {});

  label.append(text, number, error);
  return label;
}

async function save() {
  const sizes = {};
  let refused = false;
  els.poolsList.querySelectorAll('input[data-pool-id]').forEach(function (input) {
    const size = readNumberRow(input);
    if (size === undefined) refused = true;
    else sizes[input.dataset.poolId] = size;
  });
  // The refused row shows its own reason; nothing is sent until all are good.
  if (refused) return;
  els.poolsSaveBtn.disabled = true;
  try {
    state.workerPools = await putJson('/admin/api/worker-pools', { sizes: sizes });
    renderPools();
    toast('Saved. Pool sizes apply at the next hub restart.', 'success');
  } catch (exc) {
    toast(String(exc.message || exc), 'error');
  } finally {
    els.poolsSaveBtn.disabled = false;
  }
}

export function wireWorkerPools() {
  if (els.poolsSaveBtn) els.poolsSaveBtn.addEventListener('click', save);
}
