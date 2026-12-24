/* script_loader.js — import a classic (non-module) vendored script on first use.
 *
 * chart.js and xterm are UMD bundles that set a window global, so they cannot
 * be `import`ed; a parser-blocking <script> for each delayed first paint on
 * every launch even though only two tabs draw a chart or a terminal. A load is
 * memoised per URL, so concurrent callers share one fetch, and a failed load
 * is forgotten so the next call retries. */

const _loads = new Map();

function _inject(src) {
  return new Promise(function (resolve, reject) {
    const tag = document.createElement('script');
    tag.src = src;
    tag.async = false; // keeps order when several are requested together
    tag.onload = function () { resolve(); };
    tag.onerror = function () { tag.remove(); reject(new Error('Failed to load ' + src)); };
    document.head.appendChild(tag);
  });
}

/* Load one script once; resolves when it has executed. */
export function loadScript(src) {
  let p = _loads.get(src);
  if (!p) {
    p = _inject(src);
    _loads.set(src, p);
    p.catch(function () { _loads.delete(src); });
  }
  return p;
}

const CHART_SRC = '/admin/static/_vendored/chartjs/chart.umd.min.js';
const XTERM_SRCS = [
  '/admin/static/_vendored/xterm/xterm.js',
  '/admin/static/_vendored/xterm/addon-fit.js',
];

/* Resolves once window.Chart exists. */
export function loadChartJs() {
  return loadScript(CHART_SRC);
}

/* Resolves once window.Terminal and window.FitAddon exist. addon-fit only
 * touches the Terminal global when used, so the two fetch in parallel. */
export function loadXterm() {
  return Promise.all(XTERM_SRCS.map(loadScript)).then(function () {});
}
