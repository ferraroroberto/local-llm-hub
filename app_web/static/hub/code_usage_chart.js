/* The Code tab's trend chart: stacked bars, one per day, week or month, one
 * segment per model in its vendor's hue.
 */

import { fmtTok } from '../shared/api.js';

// Vendor hues for the trend's stacked bars. Hardcoded (not from CSS
// vars) because the Chart.js canvas cannot read CSS custom properties; each
// holds at least 3:1 against the card on both themes (white and #161b22).
// Order is the stack order, base first. `point` is the legend's shape, the
// non-colour cue the design spec asks of every colour-coded series.
const VENDORS = {
  anthropic: { rgb: [219, 109, 40], point: 'circle'   },  // orange
  openai:    { rgb: [45, 164, 78],  point: 'rect'     },  // green
  google:    { rgb: [47, 129, 247], point: 'triangle' },  // blue
  microsoft: { rgb: [137, 87, 229], point: 'rectRot'  },  // purple
  other:     { rgb: [139, 148, 158], point: 'crossRot' },  // grey
};
const VENDOR_ORDER = ['anthropic', 'openai', 'google', 'microsoft', 'other'];
// Within a vendor the most-used model in the shown range is solid, the next
// ones step down; any further model keeps the floor.
const OPACITY_STEPS = [1, 0.75, 0.5, 0.25];

// The legend is drawn inside the canvas, so the box grows with its rows: a
// long one then neither squeezes the bars nor drops its last entries. A row is
// the 11px label plus its 12px padding; the rest is the plot and the axis.
const PLOT_PX = 134;
const LEGEND_ROW_PX = 23;
const legendRoom = {
  id: 'legendRoom',
  afterUpdate: function (chart) {
    const want = PLOT_PX + chart.legend.lineWidths.length * LEGEND_ROW_PX + 'px';
    const box = chart.canvas.parentNode;
    if (box.style.height !== want) box.style.height = want;
  },
};

/* The vendor behind a chart series key: the server's model_display() label
 * (Haiku/Sonnet/Opus/Fable, GPT-5.5, or the raw model id). */
export function modelVendor(key) {
  const k = String(key || '').toLowerCase();
  if (/claude|haiku|sonnet|opus|fable/.test(k)) return 'anthropic';
  if (/^gpt|codex|^o\d/.test(k)) return 'openai';
  if (/gemini|gemma/.test(k)) return 'google';
  if (/^mai-|copilot/.test(k)) return 'microsoft';
  return 'other';
}

/* A week's bar is labelled with its Monday, so its tooltip says so. */
export function bucketTitle(unit, label) {
  return unit === 'week' ? 'Week of ' + label : label;
}

/* The stacked series for one metric: every model with a non-zero total in
 * the shown range, grouped by vendor in VENDOR_ORDER and, within a vendor,
 * most-used first. Opacity follows that rank, so the solid segment sits at
 * the base of its vendor's block and the legend reads in the same order. */
export function trendSeries(ts, field) {
  const totals = {};
  ts.forEach(function (b) {
    Object.keys(b.models || {}).forEach(function (k) {
      totals[k] = (totals[k] || 0) + (b.models[k][field] || 0);
    });
  });
  const keys = Object.keys(totals).filter(function (k) { return totals[k] > 0; });
  keys.sort(function (x, y) {
    const vx = VENDOR_ORDER.indexOf(modelVendor(x));
    const vy = VENDOR_ORDER.indexOf(modelVendor(y));
    return vx - vy || totals[y] - totals[x] || x.localeCompare(y);
  });
  const rank = {};
  return keys.map(function (k) {
    const vendor = modelVendor(k);
    const i = rank[vendor] || 0;
    rank[vendor] = i + 1;
    return {
      key: k,
      label: k === 'unknown' ? 'Other' : k,
      vendor: vendor,
      opacity: OPACITY_STEPS[Math.min(i, OPACITY_STEPS.length - 1)],
      data: ts.map(function (b) { return ((b.models || {})[k] || {})[field] || 0; }),
    };
  });
}

function _rgba(rgb, a) {
  return 'rgba(' + rgb.join(',') + ',' + a + ')';
}

/* Draw the series on ``canvas``, replacing ``existing``; returns the chart. */
export function makeTrendChart(canvas, existing, ts, view) {
  if (!canvas) return existing;

  const datasets = trendSeries(ts, view.field).map(function (s) {
    const v = VENDORS[s.vendor];
    return {
      label: s.label,
      data: s.data,
      backgroundColor: _rgba(v.rgb, s.opacity),
      // A solid 1px edge keeps a faded segment's boundary at the hue's
      // contrast against the card.
      borderColor: _rgba(v.rgb, 1),
      borderWidth: 1,
      pointStyle: v.point,
    };
  });

  if (existing) { existing.destroy(); }

  /* global Chart */
  return new Chart(canvas, {
    type: 'bar',
    data: { labels: ts.map(function (b) { return b.label; }), datasets: datasets },
    options: _chartOptions(view),
    plugins: [legendRoom],
  });
}

/* Chart.js cannot read CSS custom properties from the canvas itself, so
 * resolve the theme tokens at (re)creation time — and again on theme flip
 * via restyleCodeUsageCharts(). */
function _cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function _chartOptions(view) {
  var fmt = view.fmt;
  var isTok = view.isTok;
  var gridColor  = _cssVar('--line');
  var tickColor  = _cssVar('--muted');
  var fgColor    = _cssVar('--ink');
  return {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { mode: 'index', intersect: false },
    scales: {
      x: {
        stacked: true,
        grid: { display: false },
        ticks: { color: tickColor, font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 },
      },
      y: {
        stacked: true,
        beginAtZero: true,
        grid: { color: gridColor },
        ticks: {
          color: tickColor,
          font: { size: 11 },
          callback: isTok ? function (v) { return v === 0 ? '0' : fmtTok(v); } : undefined,
        },
      },
    },
    plugins: {
      legend: {
        position: 'bottom',
        maxHeight: 1000, // past Chart.js's half-the-box cap; legendRoom makes the room
        labels: { color: fgColor, boxWidth: 12, padding: 12, font: { size: 11 }, usePointStyle: true },
      },
      // The precise-value path: the models with a value in this bucket, in
      // stack order, then the bucket total.
      tooltip: {
        filter: function (item) { return item.parsed.y !== 0; },
        callbacks: {
          title: function (items) { return items.length ? bucketTitle(view.unit, items[0].label) : ''; },
          label: function (ctx) {
            return ' ' + ctx.dataset.label + ': ' + fmt(ctx.parsed.y);
          },
          footer: function (items) {
            if (!items.length) return '';
            const i = items[0].dataIndex;
            const total = items[0].chart.data.datasets.reduce(function (sum, d) {
              return sum + (d.data[i] || 0);
            }, 0);
            return 'Total: ' + fmt(total);
          },
        },
      },
    },
  };
}

/* Re-resolve the axis/legend token colors on the live chart after a theme
 * flip. Dataset fills are saturated and
 * theme-stable, so only grid/tick/legend colors need the update. */
export function restyleTrendChart(chart) {
  chart.options.scales.x.ticks.color = _cssVar('--muted');
  chart.options.scales.y.grid.color = _cssVar('--line');
  chart.options.scales.y.ticks.color = _cssVar('--muted');
  chart.options.plugins.legend.labels.color = _cssVar('--ink');
  chart.update('none');
}
