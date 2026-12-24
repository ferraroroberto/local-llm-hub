/* The last good read of a view's data, kept in localStorage so a relaunch can
 * paint it at once instead of waiting on the live read.
 *
 * A painted copy is never a fresh answer: the caller marks it "last seen" or
 * "not confirmed" until the live read lands. Only a successful read is saved
 * (a failed probe must not overwrite a good copy), and storage that is blocked,
 * full or unparsable reads as "nothing cached". */

const PREFIX = 'llmhub.lastgood.';
// Bump when a cached body's shape changes, so an old copy is dropped, not painted.
const SCHEMA = 1;

export const LAST_GOOD_SERVICES = 'services';
export const LAST_GOOD_MODELS = 'models';

export function saveLastGood(name, body) {
  try {
    localStorage.setItem(PREFIX + name, JSON.stringify({ v: SCHEMA, body: body }));
  } catch (_) { /* private mode or full: the next launch just waits on the read */ }
}

/* The cached body, or null when there is none, it is for another schema, or it
 * does not parse. */
export function readLastGood(name) {
  try {
    const raw = localStorage.getItem(PREFIX + name);
    if (!raw) return null;
    const entry = JSON.parse(raw);
    return entry && entry.v === SCHEMA && entry.body ? entry.body : null;
  } catch (_) {
    return null;
  }
}

// Called on a 401: a locked hub must not paint its last answer on the next launch.
export function clearLastGood() {
  try {
    [LAST_GOOD_SERVICES, LAST_GOOD_MODELS].forEach(function (name) {
      localStorage.removeItem(PREFIX + name);
    });
  } catch (_) { /* nothing to clear */ }
}
