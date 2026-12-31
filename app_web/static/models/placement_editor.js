/* The placement editor's body: hosts chain (reorder / add / remove / cpu
 * tier), startup policy and idle-unload window, saved with a PUT to
 * /admin/api/models/<id>/placement. The server validates hard (schema + the
 * VRAM budget) and then writes through to git, so its refusal is shown inline.
 * models.js decides who may open it and where it mounts.
 */

import { state } from '../shared/state.js';
import { putJson, toast, fmtGb } from '../shared/api.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { parseNumber, readNumberRow, showNumberRow } from '../_vendored/controls/row-control/number-row.js';

/* `done` runs after an accepted save, `cancel` on Cancel. */
export function mountPlacementEditor(panel, m, { done, cancel }) {
  panel.dataset.surface = 'models.placement-editor';
  const p = m.placement || {};
  const ed = {
    panel: panel,
    m: m,
    draft: {
      chain: (p.chain || []).map(function (e) { return { id: e.id, cpu: !!e.cpu }; }),
      startup: p.startup === 'on_demand' ? 'on_demand' : 'eager',
      idle: p.idle_unload_minutes || null,
    },
    errorMsg: '',
    done: done,
    cancel: cancel,
    saving: false,
  };
  renderPlacementEditor(ed);
}

function fleetHosts() {
  const cfg = state.modelsConfig;
  return (cfg && cfg.fleet_hosts) || [];
}

function movePlacementHost(ed, i, delta) {
  const chain = ed.draft.chain;
  const j = i + delta;
  if (j < 0 || j >= chain.length) return;
  const tmp = chain[i];
  chain[i] = chain[j];
  chain[j] = tmp;
  renderPlacementEditor(ed);
}

// The idle window's limits; an empty field means the model is never unloaded.
const IDLE_MINUTES = { min: 1, max: 100000, decimal: false };

async function savePlacement(ed) {
  const draft = ed.draft;
  // A typed idle window the row refuses must not be saved as "never".
  if (draft.startup === 'on_demand' && draft.idle
      && parseNumber(String(draft.idle), IDLE_MINUTES) === null) {
    ed.errorMsg = 'Idle unload: enter a whole number of minutes, or leave it empty';
    renderPlacementEditor(ed);
    return;
  }
  ed.errorMsg = '';
  ed.saving = true;
  renderPlacementEditor(ed);
  try {
    const body = await putJson(
      '/admin/api/models/' + encodeURIComponent(ed.m.id) + '/placement',
      {
        hosts: draft.chain,
        startup: draft.startup,
        idle_unload_minutes:
          draft.startup === 'on_demand' && draft.idle ? Number(draft.idle) : null,
      }
    );
    if (body.changed) {
      toast('Committed ' + (body.commit || '') + ' — syncing satellites', 'good');
    } else {
      toast('No changes — placement already matches', 'good');
    }
    ed.done();
  } catch (exc) {
    // Inline, not just a toast: the validation detail (e.g. the VRAM
    // overcommit arithmetic) is the whole point of the rejection.
    ed.errorMsg = String(exc.message || exc);
    ed.saving = false;
    renderPlacementEditor(ed);
  }
}

function renderPlacementEditor(ed) {
  const panel = ed.panel;
  panel.replaceChildren();

  const note = document.createElement('p');
  note.className = 'pe-note muted small';
  note.textContent =
    'Edits are validated (schema + VRAM budget), then committed to config/models.yaml and pushed — satellites sync automatically.';
  panel.appendChild(note);

  const title = document.createElement('div');
  title.className = 'opt-group-title';
  title.textContent = 'Hosts chain — priority order';
  panel.appendChild(title);

  const list = document.createElement('div');
  list.className = 'pe-chain';
  ed.draft.chain.forEach(function (entry, i) { list.appendChild(placementHostRow(ed, entry, i)); });
  panel.appendChild(list);

  const addRow = placementAddRow(ed);
  if (addRow) panel.appendChild(addRow);

  const policyTitle = document.createElement('div');
  policyTitle.className = 'opt-group-title';
  policyTitle.textContent = 'Lifecycle';
  panel.appendChild(policyTitle);
  panel.appendChild(placementPolicy(ed));

  const err = document.createElement('div');
  err.className = 'pe-error';
  err.setAttribute('role', 'alert');
  err.hidden = !ed.errorMsg;
  err.textContent = ed.errorMsg;
  panel.appendChild(err);

  const actions = document.createElement('div');
  actions.className = 'pe-actions';
  const saveBtn = document.createElement('button');
  saveBtn.type = 'button';
  saveBtn.dataset.track = 'placement-save';
  saveBtn.className = 'button-primary pe-save';
  saveBtn.innerHTML = icon('save') + (ed.saving ? 'Saving…' : 'Save & commit');
  saveBtn.disabled = ed.saving;
  saveBtn.addEventListener('click', function () { savePlacement(ed); });
  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.dataset.track = 'placement-cancel';
  cancelBtn.className = 'button-ghost pe-cancel';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.addEventListener('click', ed.cancel);
  actions.appendChild(saveBtn);
  actions.appendChild(cancelBtn);
  panel.appendChild(actions);
}

function placementHostRow(ed, entry, i) {
  const chain = ed.draft.chain;
  const hostRow = document.createElement('div');
  hostRow.className = 'pe-host-row';
  hostRow.dataset.host = entry.id;

  const name = document.createElement('span');
  name.className = 'pe-host-name';
  name.textContent = entry.id;
  hostRow.appendChild(name);

  const cpuLabel = document.createElement('label');
  cpuLabel.className = 'pe-cpu-label muted small';
  const cpu = document.createElement('input');
  cpu.type = 'checkbox';
  cpu.dataset.track = 'placement-cpu-tier';
  cpu.className = 'pe-cpu';
  cpu.checked = entry.cpu;
  cpu.addEventListener('change', function () { entry.cpu = cpu.checked; });
  cpuLabel.appendChild(cpu);
  cpuLabel.appendChild(document.createTextNode(' cpu tier'));
  cpuLabel.title = 'Degraded CPU-offload last resort (#342) — holds no VRAM';
  hostRow.appendChild(cpuLabel);

  const controls = [
    { track: 'placement-host-up', cls: 'pe-up', glyph: 'chevron-up', label: 'Move up', disabled: i === 0, fn: function () { movePlacementHost(ed, i, -1); } },
    { track: 'placement-host-down', cls: 'pe-down', glyph: 'chevron-down', label: 'Move down', disabled: i === chain.length - 1, fn: function () { movePlacementHost(ed, i, 1); } },
    { track: 'placement-host-remove', cls: 'pe-remove', glyph: 'x', label: 'Remove host', danger: true, fn: function () { chain.splice(i, 1); renderPlacementEditor(ed); } },
  ];
  controls.forEach(function (c) {
    const b = document.createElement('button');
    b.type = 'button';
    // dynamic-id-exempt: ids come from the fixed `controls` table of literals above
    b.dataset.track = c.track;
    b.className = 'icon-button ' + c.cls + (c.danger ? ' danger' : '');
    b.title = c.label;
    b.setAttribute('aria-label', c.label);
    b.disabled = !!c.disabled;
    b.innerHTML = icon(c.glyph);
    b.addEventListener('click', c.fn);
    hostRow.appendChild(b);
  });
  return hostRow;
}

// The "add host" picker, or null when every fleet host is already in the chain.
function placementAddRow(ed) {
  const inChain = {};
  ed.draft.chain.forEach(function (e) { inChain[e.id] = true; });
  const addable = fleetHosts().filter(function (h) { return !inChain[h.id]; });
  if (!addable.length) return null;
  const addRow = document.createElement('div');
  addRow.className = 'pe-add-row';
  const sel = document.createElement('select');
  sel.className = 'settings-row-select pe-add-select';
  sel.dataset.track = 'placement-add-host-select';
  addable.forEach(function (h) {
    const opt = document.createElement('option');
    opt.value = h.id;
    opt.textContent = h.id + (h.vram_mb ? ' · ' + fmtGb(h.vram_mb) + ' VRAM' : '');
    sel.appendChild(opt);
  });
  const addBtn = document.createElement('button');
  addBtn.type = 'button';
  addBtn.dataset.track = 'placement-add-host';
  addBtn.className = 'button-ghost pe-add-btn';
  addBtn.innerHTML = icon('plus') + 'Add host';
  addBtn.addEventListener('click', function () {
    if (!sel.value) return;
    ed.draft.chain.push({ id: sel.value, cpu: false });
    renderPlacementEditor(ed);
  });
  addRow.appendChild(rowGroup(pickerRow('Host to add', sel)));
  addRow.appendChild(addBtn);
  return addRow;
}

// The hairline box around a run of borderless field rows (controls/row-control).
function rowGroup(...rows) {
  const group = document.createElement('div');
  group.className = 'row-control-group';
  group.dataset.rowSurface = 'edit';
  group.append(...rows);
  return group;
}

function fieldRow(labelText) {
  const label = document.createElement('label');
  label.className = 'settings-row row-control';
  const name = document.createElement('span');
  name.className = 'settings-row-label';
  name.textContent = labelText;
  label.appendChild(name);
  return label;
}

function pickerRow(labelText, select) {
  const label = fieldRow(labelText);
  label.appendChild(select);
  label.insertAdjacentHTML('beforeend', icon('chevron-down', 'settings-row-chevron'));
  return label;
}

function placementPolicy(ed) {
  const draft = ed.draft;

  const startupSel = document.createElement('select');
  startupSel.className = 'settings-row-select pe-startup';
  startupSel.dataset.track = 'placement-startup';
  [
    { v: 'eager', t: 'Always on' },
    { v: 'on_demand', t: 'On demand' },
  ].forEach(function (o) {
    const opt = document.createElement('option');
    opt.value = o.v;
    opt.textContent = o.t;
    if (draft.startup === o.v) opt.selected = true;
    startupSel.appendChild(opt);
  });
  startupSel.addEventListener('change', function () {
    draft.startup = startupSel.value;
    renderPlacementEditor(ed);
  });

  const onDemand = draft.startup === 'on_demand';
  const idleRow = fieldRow('Idle unload');
  idleRow.classList.toggle('pe-field-off', !onDemand);
  idleRow.title = onDemand
    ? 'Minutes without a request before the idle watchdog unloads the backend (empty = stays up)'
    : 'Only applies to on-demand rows';
  const number = document.createElement('span');
  number.className = 'settings-row-number';
  const idle = document.createElement('input');
  idle.type = 'text';
  idle.inputMode = 'numeric';
  idle.className = 'settings-row-input pe-idle';
  idle.placeholder = 'never';
  idle.value = draft.idle == null ? '' : String(draft.idle);
  idle.disabled = !onDemand;
  idle.dataset.min = IDLE_MINUTES.min;
  idle.dataset.max = IDLE_MINUTES.max;
  idle.dataset.track = 'placement-idle';
  const unit = document.createElement('span');
  unit.className = 'settings-row-unit';
  unit.textContent = 'min';
  number.append(idle, unit);
  const error = document.createElement('span');
  error.className = 'row-control-error';
  error.id = 'peIdleError';
  error.setAttribute('role', 'alert');
  error.hidden = true;
  idle.setAttribute('aria-describedby', error.id);
  idle.addEventListener('input', function () { draft.idle = idle.value.trim() || null; });
  // Empty is a valid answer here, so only a typed value is checked.
  idle.addEventListener('blur', function () {
    if (idle.value.trim()) readNumberRow(idle);
    else showNumberRow(idle, '');
  });
  idleRow.append(number, error);

  return rowGroup(pickerRow('Startup', startupSel), idleRow);
}
