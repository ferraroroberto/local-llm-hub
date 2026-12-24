/* models.yaml config version — the HEAD sha of the file, shown in
 * Settings › About. Every converged hub shows the same sha, so
 * drift between hubs is visible by comparing their /admin pages. */

import { els, state } from '../shared/state.js';

export function renderConfigChip() {
  const el = els.modelsConfigSha;
  if (!el) return;
  const cfg = state.modelsConfig;
  const sha = cfg && cfg.sha && cfg.sha !== 'unknown' ? cfg.sha : '';
  el.textContent = sha || '—';
  el.title = sha
    ? 'models.yaml config version (HEAD sha of config/models.yaml) — the same on every converged hub'
    : '';
}
