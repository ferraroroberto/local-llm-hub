# Webapp design language

The admin SPA at `/admin` (FastAPI sub-app, `app_web/static/`) follows the
**fleet design system** — `~/.claude/design.md` (light) + `design.dark.md`
(dark), the same canon as the home app (reference implementation) and
app-launcher. **Light + dark themed, phone-first, no-bundler vanilla JS**
(a fleet-wide migration to the shared design system).

This file records the hub's instance of the canon. When the spec evolves,
the hub follows; when the hub finds a generalisable improvement, propagate
up to `project-scaffolding` per the fleet rule.

## Tokens

Token *names* are this app's; their *values* are the spec's. Light lives in
`:root`, dark in `[data-theme="dark"]`, saturated tokens carry P3 `oklch()`
twins behind `@media (color-gamut: p3)` — see the token block at the top of
`styles.css` for the authoritative values (don't mirror them here; they are
the spec's and change with it).

| Token | Spec role | Used for |
|---|---|---|
| `--bg` | `colors.canvas` | Page background |
| `--card` | `colors.card` | Card surface, tab bar background, toast |
| `--card-off` | `colors.canvas-subtle` | Inset surfaces on the page canvas; inside a card it is true black in dark, so use the tile tokens |
| `--tile-bg` / `--tile-muted` | `canvas-subtle` (light), `border-muted` + `fg` (dark) | A tile, chip or chart well inside a card (Code usage counters, sparkline tiles, placement pills, diagnostics badges) and its secondary text; `fg-muted` is 4.08:1 on `border-muted`, so dark text is `fg` |
| `--panel-bg` | `canvas-subtle` (light), `card` (dark) | An inline editor panel under a card row, so the control fills inside it stay raised |
| `--fg` / `--muted` | `colors.fg` / `colors.fg-muted` | Body / secondary text |
| `--border` / `--border-muted` | `colors.border` / `border-muted` | Hairlines / in-card dividers |
| `--accent` / `--accent-fg` | `colors.accent` / `accent-fg` | Primary action, links, focus ring; text on accent |
| `--success` / `--attention` / `--danger` | status colors | State only, never decoration |
| `--radius-sm/-md/(--radius)/-pill/-nav` | `rounded.*` | 8 / 12 / 16 (cards) / pill / nav |
| `--space-xs…xl`, `--gap` | `spacing.*` | Scale + the 12px uniform gutter |
| `--font-heading-xl…caption` | `typography.*` | The five text roles — no ad-hoc sizes |
| `--control-h` | `components.control.height` | 36px shared control height |

**One card-title scale:** every card header h2 renders at `--font-body`
(`.card-header h2`), matching the vendored disclosure's `.collapse-title` —
no per-card title sizes. Every card title carries a leading Lucide
glyph at `--icon-title` (18px), same as the disclosure summaries.

**One app font:** monospace only where console output genuinely lives —
`<pre>` panes (log tail, model reply, trace bodies) and the Recent-sessions
session-id chip. Inline `<code>` and the dense card lists render in the app
font.

Derived hub tokens (mapped onto the roles above, re-theme for free):
`--input-bg`, `--code-bg` and `--code-line` (the Machines terminal mount; in dark it is `--card` on a `--line` hairline), `--font-code` (13px, the `code-listing` size; `.logpane` sits on `--card` with a hairline), and the
`--accent-soft`/`--danger-border`-style `color-mix()` status composites.

**Theme selection:** a pre-paint boot script in `index.html` stamps
`html[data-theme]` from localStorage `llmhub.theme`, falling back to the OS
`prefers-color-scheme`; the sun/moon `.theme-toggle` in every pane's
vendored `home-head` header flips and persists it (`main.js` theme block —
the the home app/app-launcher mechanism).

**Text size:** the same boot script (the vendored `text-size-boot`, prefix
`llmhub`) also stamps `html[data-textsize]` from `llmhub.textsize`; the gear
beside the theme toggle opens a Settings dialog (`settings.js`) with the
vendored Small / Default / Large `segmented` row. The steps move the root
font-size, so type stays rem-based and geometry (nav, rows, hit targets, icons)
stays in px.

**Last good paint:** the Hub's Services summary and the Models list are drawn on
launch from the last successful read, kept in localStorage under
`llmhub.lastgood.*` (`last_good.js`), so the row the page is ready on does not
wait on the probe. A drawn copy is never a fresh answer: Services reads
"last seen" with no Start or down row, Models reads "not confirmed" in its header
line, and the live read replaces either as soon as it lands. A 401 clears the copy.

## Frame

```
.app {
  max-width: 772px;       /* the spec's centered desktop measure */
  margin: 0 auto;
  padding: env(safe-area-inset-top, 0) var(--gap)
           calc(env(safe-area-inset-bottom, 0) + var(--space-lg));
}

html, body {
  -webkit-tap-highlight-color: transparent;
  -webkit-text-size-adjust: 100%;
  overscroll-behavior-y: contain;
  scrollbar-gutter: stable;   /* no left/right jitter on tab change */
}
```

## Vendored components

Beyond `icons/` and `nav/`, the hub adopts the fleet's vendored components (byte-for-byte from `project-scaffolding`, per-app variation is markup + tokens only): **card** (the base `.card` contract — the hub's own `.card-header`/`.card-actions` patterns layer on top), **switch** (the boolean controls — the Playground Image mode's Refine toggle and the Speech mode's Stream toggle; green on-track), and **empty-state** (every zero-items list renders the icon + reason block, never a bare dash). The **disclosure** component (`.card--collapsible`) is still vendored but no longer used anywhere in the live page — the Hub's four diagnostic cards folded into Serving/Services/Activity and Health & install moved into the Settings dialog (the Hub is a glance, and the Settings dialog holds install health). `escapeHtml`/`fmtClock` live once in `api.js` (sibling dedup).

## Navigation

Primary nav is the **vendored fleet component** at `app_web/static/_vendored/shell/nav/` (copied byte-for-byte from `project-scaffolding`; never edited per-app). Desktop renders a sticky top segmented control; coarse pointers get the floating bottom-tab pill, with the standalone-PWA fixed-inset `.app` scroller shell (as in the home app). `tabs.js` is a thin adapter bridging `initNavTabs` to the app's `onTabChange`/`setTab` API; the active tab persists under `llmhub.tab`. The sign-in sheet is a native `<dialog>` (vendored `_vendored/access/sign-in/` on the `modal` shell), so the bar hides while it is open through `body:has(dialog[open])`.

## Buttons

- **`.button-primary launch-btn`** — the vendored fleet primary tier
  (`app_web/static/_vendored/controls/button/`, byte-for-byte from
  `project-scaffolding`; never edited per-app) supplies the solid accent
  fill, border, radius, weight, `48 px` min-height, and the shared
  `:disabled` recipe. `.launch-btn` is the local layout helper (full-width
  flex, icon+label gap, padding, font-size) — the image reading app's
  `class="button-primary extract-btn"` pattern. Exactly one per view: the
  Services card, the Health & install disclosure, and the sign-in sheet
  each hold their own. Use for: Launch Docker + Langfuse, Fix all, Sign in.
- **`.button-primary`** — the commit of a form or editor (Playground Send /
  Generate / Speak / Evaluate, the glossary Save, the placement editor's
  Save & commit): one per view, never a second solid fill. A secondary
  action beside it (the generated image's Download) is `.button-tint`.
- **`.button-tint.danger`** — every destructive verb (diagnostics Stop and
  Delete, the machine Reboot / Shut down, a model's Force stop, the
  playground's Reset sample, the confirm dialog's Confirm): the outlined
  recipe, never a fill.
- **`.button-surface`** — the vendored labelled utility tier: Choose file,
  Re-check, the Services Start / Stop, Pause log, a model's Stop in the wide pane. `.file-row` and
  `.services-row` only size and place it.
- **`.button-ghost`** — the vendored quiet tier for a tertiary action: Clear
  (an unsaved value, nothing deleted), Cancel, Add host, the individual
  install-row fixers, the diagnostics run actions.
  The app keeps no local button class of its own: `.ghost-btn` and
  `.sheet-danger-row` are gone, and the only bespoke control is the
  `.cld-counter` metric tile that selects a trend.
- **`icon-button`** — a glyph-only control: the pencil that opens Edit
  placement in a model's Placement section, the row kebab, the close X.
- **Row open** — an `action-row-main` button, also for a row that leaves the
  app (Frontier report, Open Langfuse UI): the address rides in `data-href`
  and opens in a tab of its own (a page of this hub on a single-use ticket).
- **`.icon-btn`** — row-level button, `52 × 60 px`, lives inside a
  `.row-actions` column on the right of an `.app-item`. Use for:
  Start / Stop / Log / Ping on the Models tab.

Choice groups (Models scope, Hub activity, Code period, Playground mode and
max-tokens, Settings text size and theme) are the vendored `segmented`
control: one track, borderless segments, the selected one raised
(`aria-pressed="true"`), never tinted. The app carries no `.segmented` rules of
its own beyond layout. File pickers hide
the native input behind a surface "Choose file" button with the selected
filename to its right (`.file-row`).

Every interactive element has `min-height: 36 px` and a
`:focus-visible` ring (`2px solid var(--accent); outline-offset: 2px`).

## Row pattern (`.app-item`)

Lifted verbatim from app-launcher's launcher tiles:

```
<li class="app-item">
  <div class="app-main">title + meta + status badge</div>
  <div class="row-actions">
    <button class="icon-btn"><svg class="icon"><use href="#i-play"></use></svg></button>
    <button class="icon-btn danger"><svg class="icon"><use href="#i-square"></use></svg></button>
    ...
  </div>
</li>
```

Inline detail panes (e.g. the shared transcription-dictionary editor,
`toggleDictionaryPanel` in `models.js`) append as a **child `<div>` of
the row's `<li class="app-item">`**, after `.app-main`/`.row-actions`.
Per-model log tailing (which would have used a sibling-`<li>` pane,
app-launcher's `.jobs-history-li` trick) was tried and pulled
back — see the header comment in `models.js` — so the child-`<div>`
shape is the pattern actually in use today.

## Hub-specific layout

The Hub tab is a glance, not a diagnostics dashboard. Two columns on
a wide window (`.hub-cols.wide-cols`), one column on a phone, stacked in DOM
order:

- **Serving** (`#hubGlance`) — "is the hub serving, is anything failing":
  Requests / Errors / Median since hub start, one load sparkline with a
  segmented control to swap its series, and the uptime line.
- **Services as exceptions** (`#servicesCard`) — a healthy Docker/Langfuse/
  AgentsView folds into one row that opens the Services sheet; a stopped or
  failing service gets its own row with Start, right on the Hub pane.
- **Activity** (`#activityCard`) — one feed of shared rows for live
  requests and errors (true alternatives via a segmented control, not two
  disclosures), a filter, and two links into sheets: **By model**
  (per-backend counters) and **Server log** (the live tail).

The four-disclosure diagnostics layout and the Compact/Expanded density
toggle it replaced are gone; so is the separate Telemetry tab — Health &
install and the Langfuse/OTel health now live in the Settings dialog and
the Services sheet. The build-identity footer is
the vendored `page-foot`: one centered muted line, no links.

## Live status indicator

The `.hub-live-status` dot + word sits inline in the Services sheet's three
service rows (Docker, Langfuse, AgentsView) and is reused wherever else a
status dot is needed (e.g. diagnostics run rows) — it replaced the old
always-on status strip and the Hub/Telemetry card headers that carried it
before the restructure. It tints by state via the status tokens —
`--success` up, `--attention` degraded, `--danger` unreachable — which
signal state only, never decoration.

## Load-failure banner (`.cld-error`)

An inline `--danger` banner (soft fill, danger border, caption type, leading
`triangle-alert` glyph) that a view shows when the data behind it **could not
be fetched**. Same tone as the sign-in sheet's error line; the tokens are `color-mix`
derivations of `--danger`, so light and dark follow the palette with no
second rule.

The rule it exists to enforce (global `CLAUDE.md`): **a lookup
that failed is its own state, never the zero-valued version of a successful
one.** While the banner is up, the view's numbers go to the unknown dash
`—` rather than `0`, charts are torn down rather than drawn flat, and each
empty-state swaps its copy to "could not load". The state is driven only by
the server reporting failure — never inferred from totals being zero, so a
genuinely idle period still renders its honest zeroes. Endpoints backing such
a view should answer non-2xx on failure rather than a 200 carrying empty
data, so a client cannot mistake failure for data by omission.

## Icons

The SPA's UI glyphs are **Lucide**, the canonical fleet icon set (`~/.claude/design.md` → "Icons"), adopted via the **vendored** component at `app_web/static/_vendored/shell/icons/` (sprite + `icons.js` helper, copied verbatim from `project-scaffolding`).

- **How to reference one.** Static markup: `<svg class="icon"><use href="#i-NAME"></use></svg>`. From JS: `import { icon } from './_vendored/shell/icons/icons.js'` then `el.innerHTML = icon('NAME')`. Glyphs inherit `currentColor` (the `.icon` CSS contract), so they recolor for free in any context — tint a status glyph by setting its parent's `color`.
- **The sprite is injected server-side**, once, after `<body>` (see `app_web/routers/misc.py::_icon_sprite`) from the single app-owned `app_web/static/icons-sprite.html` source (outside `_vendored/`, so the vendored `icons/` folder stays byte-identical to the scaffold). It must stay **inline** in-document — iOS Safari silently fails to resolve external `<use href="file.svg#id">` references.
- **Vendor verbatim.** Don't edit `icons.js` per-app; the only per-app change is *which `<symbol>` glyphs* live in the app-owned `icons-sprite.html` (add the ones a view needs from lucide-static 0.544.0, keeping the `i-NAME` id + `fill="none"`). To change the helper or share a new glyph fleet-wide, change it in `project-scaffolding` and re-vendor. Full recipe: `_vendored/shell/icons/README.md`.
- **No backend-identity glyph.** The Models tab rows previously carried a per-provider emoji (Claude/Gemini/whisper/TTS/llama); these were **removed** entirely rather than substituted — provider brands have no faithful Lucide equivalent, and the backend name already labels each row. Emoji remain only in genuine prose/content (the page `<title>`, the transcription-dictionary editor's help text) — never in chrome.

## What we deliberately *don't* copy from app-launcher

- **`.detached-toggle` / `.edit-toggle`** — these label-as-button
  patterns are launcher-specific (Detached console mode, Settings
  edit-mode). The hub has no equivalent.
- **`.terminal-overlay` and the xterm.js host** — the launcher
  embeds full PTYs over WebSocket. The hub's "log" view is a
  one-way SSE tail, doesn't need a terminal grid.
- **`.coding-card` / `.coding-summary`** — launcher-only (the
  Coding tab and its options).

## Divergence we track

| Aspect | Hub | app-launcher | Reason |
|---|---|---|---|
| `--code-bg` token | present | absent | The hub's terminal mount reads its xterm theme from a token (`--card-off` in light, `--card` in dark, so it is never true black inside a card); launcher's xterm.js paints its own background. |
| Counters table | compact plain-word columns (Median and Slowest 5% in seconds, one Tokens in/out column, `.td-trunc` first column; headers wrap, phone padding is 5px) inside `.counters-wrap` | n/a — launcher has no equivalent | Fits the phone width without horizontal scrolling; the scroll wrap stays as a safety net only. |
| Icon set | Lucide via vendored `_vendored/shell/icons/` | varied | Adopted the canonical fleet Lucide set per `~/.claude/design.md`; nav tabs now show icon + label. Backend-identity emoji were dropped (no faithful Lucide equivalent; the backend name labels the row). See the **Icons** section above. |

## When to update this file

- A new token lands in the canonical → mirror here.
- The hub picks a new pattern that's *generalisable* → file an issue
  on `project-scaffolding` (per the fleet rule), then update both
  this file and the canonical when the pattern lands.
- A divergence is deliberately introduced → add a row to the
  divergence table with the reason.
