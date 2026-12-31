/* Transcription dictionary editor — inline panel opened from a whisper row.
 *
 * One shared dictionary (config/transcription_glossary.json) feeds every
 * whisper backend, so this editor is the same regardless of which whisper
 * row opens it. Sections:
 *   • Replacements — ordered {from → to} literal fixes (add/edit/delete/reorder)
 *   • Boost terms  — vocabulary chips fed to whisper at launch (add/delete)
 *   • ✨ Suggest    — mine recent transcripts for candidate additions
 *
 * mountGlossaryEditor(container) renders into `container` with its own
 * closure state, fetching fresh on mount and saving the whole file.
 */

import { jsonApi, postJson, putJson, toast } from '../shared/api.js';
import { icon } from '../_vendored/shell/icons/icons.js';

export function mountGlossaryEditor(container) {
  // Per-mount editor: the working copy of the dictionary plus the nodes the
  // render/load/save helpers below repaint.
  const ed = { model: { replacements: [], boost_terms: [] } };

  container.replaceChildren();
  container.classList.add('glossary-editor');
  container.dataset.surface = 'models.dictionary-editor';

  // Make the shared nature unmistakable: this is one list, reachable from
  // every whisper row, not a per-model dictionary.
  const sharedNote = document.createElement('p');
  sharedNote.className = 'glossary-shared-note';
  sharedNote.textContent =
    '🔗 Shared dictionary — one list used by every whisper model. ' +
    'Editing it here (Turbo or Translate) changes it everywhere.';

  ed.status = document.createElement('p');
  ed.status.className = 'muted small glossary-status';
  ed.status.textContent = 'Loading…';

  const replSection = section('Replacements',
    'Literal fixes applied after whisper returns text — e.g. “cloud code” → “Claude Code”. Order matters; longest match wins.');
  ed.replList = document.createElement('div');
  ed.replList.className = 'glossary-repl-list';
  const addReplBtn = ghostBtn('+ add rule', function () {
    ed.model.replacements.push({ from: '', to: '' });
    renderRepl(ed);
  }, { track: 'glossary-add-rule' });
  replSection.body.append(ed.replList, addReplBtn);

  const boostSection = section('Boost terms',
    'Vocabulary biased into whisper at launch. Edits here bind on the next whisper start, not immediately.');
  ed.boostChips = document.createElement('div');
  ed.boostChips.className = 'glossary-chips';
  const boostAddRow = document.createElement('div');
  boostAddRow.className = 'row-control-group glossary-add-row';
  boostAddRow.dataset.rowSurface = 'edit';
  const boostLabel = document.createElement('label');
  boostLabel.className = 'settings-row row-control row-control-add';
  boostLabel.innerHTML = icon('plus', 'settings-row-icon');
  const boostInput = document.createElement('input');
  boostInput.type = 'text';
  boostInput.className = 'row-control-input';
  boostInput.placeholder = 'Add a boost term';
  boostInput.setAttribute('aria-label', 'Add boost term');
  boostInput.dataset.track = 'glossary-add-boost';
  // `change` fires on Enter and on leaving the field, so a phone needs no button.
  boostInput.addEventListener('change', function () { addBoost(ed, boostInput.value); boostInput.value = ''; });
  boostLabel.appendChild(boostInput);
  boostAddRow.appendChild(boostLabel);
  ed.boostBudget = document.createElement('p');
  ed.boostBudget.className = 'glossary-budget muted small';
  boostSection.body.append(ed.boostChips, boostAddRow, ed.boostBudget);

  // Suggestions area (filled by the miner).
  ed.suggestWrap = document.createElement('div');
  ed.suggestWrap.className = 'glossary-suggest';
  ed.suggestWrap.hidden = true;

  const actions = document.createElement('div');
  actions.className = 'glossary-actions';
  ed.mineBtn = document.createElement('button');
  ed.mineBtn.type = 'button';
  ed.mineBtn.dataset.track = 'glossary-mine';
  ed.mineBtn.className = 'button-ghost';
  ed.mineBtn.innerHTML = icon('sparkles') + 'Suggest from transcripts';
  ed.mineBtn.addEventListener('click', function () { onMine(ed); });
  ed.saveBtn = document.createElement('button');
  ed.saveBtn.type = 'button';
  ed.saveBtn.dataset.track = 'glossary-save';
  ed.saveBtn.className = 'button-primary';
  ed.saveBtn.innerHTML = icon('save') + 'Save';
  ed.saveBtn.addEventListener('click', function () { onSave(ed); });
  actions.append(ed.mineBtn, ed.saveBtn);

  container.append(sharedNote, ed.status, replSection.root, boostSection.root, ed.suggestWrap, actions);

  load(ed);
}

// ----------------------------------------------------------- rendering
function renderRepl(ed) {
  const rules = ed.model.replacements;
  ed.replList.replaceChildren();
  rules.forEach(function (rule, idx) {
    const group = document.createElement('div');
    group.className = 'row-control-group glossary-repl-row';
    group.dataset.rowSurface = 'edit';

    const from = textRow('Heard as', 'Replace from', rule.from, function (v) { rule.from = v; });
    const to = textRow('Correct to', 'Replace to', rule.to, function (v) { rule.to = v; });

    const actions = document.createElement('div');
    actions.className = 'settings-row';
    const name = document.createElement('span');
    name.className = 'settings-row-label muted small';
    name.textContent = 'Rule ' + (idx + 1);
    const up = iconBtn(icon('chevron-up'), 'Move up', function () { move(ed, idx, -1); }, { track: 'glossary-rule-up' });
    const down = iconBtn(icon('chevron-down'), 'Move down', function () { move(ed, idx, 1); }, { track: 'glossary-rule-down' });
    up.disabled = idx === 0;
    down.disabled = idx === rules.length - 1;
    const del = iconBtn(icon('x'), 'Delete rule', function () {
      rules.splice(idx, 1); renderRepl(ed);
    }, { track: 'glossary-rule-delete' });
    del.classList.add('danger');
    actions.append(name, up, down, del);

    group.append(from, to, actions);
    ed.replList.appendChild(group);
  });
}

// One borderless text row (controls/row-control) that writes what is typed.
function textRow(labelText, ariaLabel, value, onInput) {
  const label = document.createElement('label');
  label.className = 'settings-row row-control';
  const name = document.createElement('span');
  name.className = 'settings-row-label';
  name.textContent = labelText;
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'row-control-input';
  input.value = value;
  input.placeholder = 'None';
  input.setAttribute('aria-label', ariaLabel);
  input.addEventListener('input', function () { onInput(input.value); });
  label.append(name, input);
  return label;
}

function move(ed, idx, delta) {
  const rules = ed.model.replacements;
  const j = idx + delta;
  if (j < 0 || j >= rules.length) return;
  const tmp = rules[idx];
  rules[idx] = rules[j];
  rules[j] = tmp;
  renderRepl(ed);
}

function renderBoost(ed) {
  const terms = ed.model.boost_terms;
  ed.boostChips.replaceChildren();
  if (!terms.length) {
    const empty = document.createElement('span');
    empty.className = 'muted small';
    empty.textContent = 'No boost terms yet.';
    ed.boostChips.appendChild(empty);
    return;
  }
  terms.forEach(function (term, idx) {
    const chip = document.createElement('span');
    chip.className = 'glossary-chip';
    chip.append(document.createTextNode(term));
    const x = document.createElement('button');
    x.type = 'button'; x.dataset.track = 'glossary-boost-remove'; x.className = 'icon-button glossary-chip-x'; x.innerHTML = icon('x');
    x.setAttribute('aria-label', 'Remove ' + term);
    x.addEventListener('click', function () { terms.splice(idx, 1); renderBoost(ed); });
    chip.appendChild(x);
    ed.boostChips.appendChild(chip);
  });
}

// Saved-state token budget of the launch prompt (the server ranks and caps it);
// warns when launch would drop terms, since whisper honours only the prompt tail.
const DROPPED_NAMES_SHOWN = 5;

function renderBudget(ed, b) {
  ed.boostBudget.replaceChildren();
  ed.boostBudget.classList.remove('warn');
  if (!b) return;
  const dropped = b.dropped || [];
  if (!dropped.length) {
    ed.boostBudget.textContent = 'Launch prompt (saved): ~' + b.total_tokens + ' / ' + b.budget + ' tokens.';
    return;
  }
  ed.boostBudget.classList.add('warn');
  const names = dropped.slice(0, DROPPED_NAMES_SHOWN).join(', ')
    + (dropped.length > DROPPED_NAMES_SHOWN ? ', …' : '');
  ed.boostBudget.innerHTML = icon('triangle-alert');
  ed.boostBudget.append(
    'Over budget (saved): ~' + b.total_tokens + ' / ' + b.budget + ' tokens — '
    + dropped.length + ' term(s) will be dropped at launch, e.g. ' + names + '.');
}

function addBoost(ed, value) {
  const term = String(value || '').trim();
  if (!term) return;
  if (ed.model.boost_terms.some(function (t) { return t.toLowerCase() === term.toLowerCase(); })) {
    toast('“' + term + '” is already a boost term', 'error');
    return;
  }
  ed.model.boost_terms.push(term);
  renderBoost(ed);
}

// ----------------------------------------------------------- load / save
// Replace the working copy with a server-side dictionary and repaint it.
function adopt(ed, glossary) {
  ed.model.replacements = (glossary.replacements || []).map(function (r) {
    return { from: String(r.from || ''), to: String(r.to || '') };
  });
  ed.model.boost_terms = (glossary.boost_terms || []).map(String);
  renderRepl(ed);
  renderBoost(ed);
}

async function load(ed) {
  try {
    const body = await jsonApi('/admin/api/glossary');
    adopt(ed, body);
    renderBudget(ed, body.boost_budget);
    ed.status.textContent = ed.model.replacements.length + ' replacement(s) · ' + ed.model.boost_terms.length + ' boost term(s)';
  } catch (exc) {
    ed.status.textContent = 'Failed to load dictionary: ' + String(exc.message || exc);
  }
}

async function onSave(ed) {
  // Drop blank replacement rows before persisting.
  const replacements = ed.model.replacements.filter(function (r) {
    return r.from.trim() && typeof r.to === 'string';
  });
  ed.saveBtn.disabled = true;
  try {
    const body = await putJson('/admin/api/glossary', {
      replacements: replacements,
      boost_terms: ed.model.boost_terms,
    });
    adopt(ed, body.glossary || {});
    renderBudget(ed, body.boost_budget);
    toast(body.boost_terms_need_restart
      ? 'Saved · replacements live now, boost terms apply on next whisper start'
      : 'Dictionary saved', 'good');
  } catch (exc) {
    toast('Save failed: ' + String(exc.message || exc), 'error');
  } finally {
    ed.saveBtn.disabled = false;
  }
}

// ----------------------------------------------------------- mining
async function onMine(ed) {
  ed.mineBtn.disabled = true;
  const orig = ed.mineBtn.innerHTML;
  ed.mineBtn.innerHTML = icon('hourglass') + 'Mining…';
  try {
    const body = await postJson('/admin/api/glossary/mine', {});
    renderSuggestions(ed, body);
  } catch (exc) {
    toast('Mining failed: ' + String(exc.message || exc), 'error');
  } finally {
    ed.mineBtn.disabled = false;
    // security-exempt: restores the button's own markup, saved before the request
    ed.mineBtn.innerHTML = orig;
  }
}

function renderSuggestions(ed, body) {
  const wrapEl = ed.suggestWrap;
  wrapEl.replaceChildren();
  wrapEl.hidden = false;
  const meta = body.meta || {};
  const head = document.createElement('div');
  head.className = 'glossary-suggest-head';
  head.innerHTML = icon('sparkles');
  head.append(' Suggestions · ' + (meta.n_sessions || 0) + ' transcript(s), last ' + (meta.days || '?') + 'd'
    + (meta.llm_used ? ' · LLM-assisted' : (meta.llm_failed ? ' · LLM pass failed' : '')));
  wrapEl.appendChild(head);

  const boosts = body.boost_terms || [];
  const repls = body.replacements || [];
  if (!boosts.length && !repls.length) {
    const empty = document.createElement('p');
    empty.className = 'muted small';
    empty.textContent = 'No new suggestions — your dictionary already covers the recent vocabulary.';
    wrapEl.appendChild(empty);
    return;
  }

  if (boosts.length) {
    wrapEl.append(subLabel('Candidate boost terms'), suggestionChips(boosts, function (c) {
      return c.term + ' ·' + c.count;
    }, function (c) {
      addBoost(ed, c.term);
    }));
  }

  if (repls.length) {
    wrapEl.append(subLabel('Candidate replacements'), suggestionChips(repls, function (r) {
      return r.from + ' to ' + r.to;
    }, function (r) {
      ed.model.replacements.push({ from: r.from, to: r.to });
      renderRepl(ed);
    }));
  }

  const hint = document.createElement('p');
  hint.className = 'muted small';
  hint.textContent = 'Tap a suggestion to add it, then Save.';
  wrapEl.appendChild(hint);
}

// A chip row of suggestions; accepting one applies it and removes its chip.
function suggestionChips(items, labelOf, accept) {
  const wrap = document.createElement('div');
  wrap.className = 'glossary-chips';
  items.forEach(function (item) {
    const chip = suggestionChip(labelOf(item), function () {
      accept(item); chip.remove();
    }, { track: 'glossary-suggestion-accept' });
    wrap.appendChild(chip);
  });
  return wrap;
}

// --------------------------------------------------------------- helpers
function section(title, hint) {
  const root = document.createElement('div');
  root.className = 'glossary-section';
  const h = document.createElement('h3');
  h.className = 'opt-group-title';
  h.textContent = title;
  const p = document.createElement('p');
  p.className = 'muted small';
  p.textContent = hint;
  const body = document.createElement('div');
  root.append(h, p, body);
  return { root: root, body: body };
}

function ghostBtn(label, onClick, opts) {
  const b = document.createElement('button');
  b.type = 'button';
  if (opts && opts.track) b.dataset.track = opts.track;
  b.className = 'button-ghost';
  b.textContent = label;
  b.addEventListener('click', onClick);
  return b;
}

function iconBtn(glyph, label, onClick, opts) {
  const b = document.createElement('button');
  b.type = 'button';
  if (opts && opts.track) b.dataset.track = opts.track;
  b.className = 'icon-button';
  // security-exempt: every caller passes an icon() SVG string
  b.innerHTML = glyph;  // glyph is an icon() SVG string (no user input)
  b.title = label;
  b.setAttribute('aria-label', label);
  b.addEventListener('click', onClick);
  return b;
}

function suggestionChip(label, onAccept, opts) {
  const chip = document.createElement('button');
  chip.type = 'button';
  if (opts && opts.track) chip.dataset.track = opts.track;
  chip.className = 'glossary-chip glossary-chip-suggest';
  chip.innerHTML = icon('plus');     // static SVG; label appended as text below
  chip.append(' ' + label);
  chip.title = 'Add to dictionary';
  chip.addEventListener('click', onAccept);
  return chip;
}

function subLabel(text) {
  const el = document.createElement('div');
  el.className = 'glossary-sublabel muted small';
  el.textContent = text;
  return el;
}
