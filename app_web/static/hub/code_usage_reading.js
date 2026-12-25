/* Following a usage summary the hub holds in memory: it answers with its last
 * build and that build's age (`reading`), and rebuilds behind the reply. */

import { jsonApi } from '../shared/api.js';

// The hub is asked again soon while a build it has never finished is running,
// or while the one shown is from before anyone was looking.
const REBUILD_WAIT_MS = 2_000;
const OLD_SUMMARY_S = 60;

/* Read url, handing each answer to show(), until it is one worth leaving on
 * screen. wanted() turns false when a newer choice supersedes this read;
 * watched() turns false when nobody is looking, and the next poll then picks the
 * build up. An answer whose state is 'unknown' carries no figures. Resolves 'ok'
 * or 'aborted'; a failed request or a failed build throws. */
export async function followSummary(url, { signal, wanted, watched, show }) {
  let oldBuild = null;   // the old summary first shown: asking stops once a newer one lands
  let shown = null;      // what is on screen, so a repeat of it is not redrawn
  for (;;) {
    const body = await jsonApi(url, { signal });
    if (!wanted()) return 'aborted';
    // A 200 that still carries `error` (an older hub on a peer machine) is a
    // failure too: read the field rather than trusting the status alone.
    if (body && body.error) throw new Error(String(body.error));
    const reading = (body && body.reading) || {};
    const answer = reading.built_at + '|' + reading.error;
    if (shown === null || answer !== shown) show(body);
    shown = answer;
    if (oldBuild === null && reading.state === 'stale' && reading.age_seconds > OLD_SUMMARY_S) {
      oldBuild = reading.built_at;
    }
    const behind = !reading.error &&
      (reading.state === 'unknown' || (oldBuild !== null && reading.built_at === oldBuild));
    if (!behind || !watched()) return 'ok';
    await new Promise(function (resolve) { setTimeout(resolve, REBUILD_WAIT_MS); });
    if (!wanted()) return 'aborted';
  }
}

/* "updated 12s ago" from the summary's own age; an older hub sends none. */
export function freshnessText(reading) {
  const age = reading && reading.age_seconds;
  if (age === null || age === undefined) return 'updated ' + new Date().toLocaleTimeString();
  const word = age < 60 ? Math.round(age) + 's'
    : age < 3600 ? Math.round(age / 60) + ' min'
      : Math.round(age / 3600) + ' h';
  return 'updated ' + word + ' ago' + (reading.error ? ' · refresh failed' : '');
}
