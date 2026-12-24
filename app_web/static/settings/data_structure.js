/* Settings › Data structure: how the hub's own databases are built.
 *
 * The rows and the sheet are the vendored data-structure's (GET
 * /admin/api/schema: structure only, never a row of data). Read when Settings
 * opens, never polled.
 */

import { jsonApi, writeClipboard } from '../shared/api.js';
import { initDataStructure } from '../_vendored/data/data-structure/data-structure.js';

/* Returns `{refresh}`, or null where the page has no group for it. */
export function wireDataStructure() {
  const group = document.getElementById('dataStructure');
  if (!group) return null;
  return initDataStructure(group, {
    endpoint: '/admin/api/schema',
    fetchJson: function (url) { return jsonApi(url); },
    // The copy is made inside the open sheet, so it also works over plain http.
    copyText: function (text) {
      return writeClipboard(text, document.querySelector('.data-structure-sheet'));
    },
  });
}
