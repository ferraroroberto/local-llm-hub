/* The Ping action on a model row or sheet: one probe, reported in a toast. */

import { postJson, toast } from '../shared/api.js';

export async function pingModel(m) {
  try {
    const body = await postJson('/admin/api/models/' + encodeURIComponent(m.id) + '/ping', {});
    // Status 0 is a transport failure whose text is a raw exception; only a
    // reason the hub answered with is fit to show.
    const why = !body.ok && body.status && body.error ? ' · ' + body.error : '';
    toast(m.display_name + ' · ' + body.status + ' · ' + body.latency_ms + ' ms' + why, body.ok ? 'good' : 'error');
  } catch (exc) { toast(String(exc.message || exc), 'error'); }
}
