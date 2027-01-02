# `scrollbar` — thin scrollbar with no track or arrows

The fleet's one scrollbar: a transparent track, no arrow buttons and a rounded thumb that is faint at rest, stronger while the pointer is over the scroll area and solid while held. It applies to the page and every inner scroll container, in both themes. Devices without a fine pointer keep their native overlay scrollbars. The rules are the `scrollbar` component of `design.md` / `design.dark.md`.

## Files

| File | Role |
| --- | --- |
| `scrollbar.css` | The rules. No markup. |

## Which one an app links

- **The app vendors [`base/`](https://github.com/ferraroroberto/project-scaffolding/tree/main/app/webapp/static/_vendored/shell/base)** → nothing to add. `base.css` carries these rules byte for byte; `tests/unit/styles/test_color_scheme_source.py` fails the scaffold's gate if the two differ.
- **The app does not vendor `base`** → copy `scrollbar/` **verbatim** into `app/webapp/static/_vendored/shell/scrollbar/`, link it before the app's own stylesheets and record it as `scrollbar` in the `.fleet.toml` `[vendored]` table:
  ```html
  <link rel="stylesheet" href="/static/_vendored/shell/scrollbar/scrollbar.css">
  ```

## Rounded and full-bleed scroll areas

- **Full-bleed** (the page, a list that reaches its edges): the thumb is flush with the edge. This is the default.
- **Rounded inset** (a pane with rounded corners): a `--space-xs` gap beside the thumb, and a track that stops short of both ends by the corner radius. `.card`, `dialog`, `.code-listing pre` and `textarea` have it built in.
- **An app's own rounded pane** takes the class `scroll-inset`. A pane whose radius is not `--radius` also sets `--scrollbar-track-margin` to its radius in the app's stylesheet.

## Limits

CSS has no "is scrolling" state, so the stronger thumb follows the pointer, not keyboard scrolling. A sandboxed preview draws its own document's scrollbar, which app CSS cannot reach. An engine without the `::-webkit-scrollbar` pseudo-elements (Firefox) gets its own thin scrollbar in the same colours, with no inset.

## Required design tokens

All optional: each has a fallback.

| Token | Used for | Fallback |
| --- | --- | --- |
| `--muted` | thumb colour | `GrayText` |
| `--space-xs` | gap of a rounded pane | `4px` |
| `--space-lg` | smallest thumb in a textarea | `24px` |
| `--radius` | track end margin | `16px` |
| `--radius-md` | track end margin of a code listing | `12px` |
| `--radius-pill` | thumb corners | `9999px` |
| `--hit-min` | smallest thumb length | `44px` |

## Don't diverge

`scrollbar.css` is vendored verbatim. To change it, change it **here in `project-scaffolding`**, change `base.css` to match in the same PR, and re-vendor downstream. Don't set `scrollbar-width` or `scrollbar-color` in an app: Chromium then draws its own bar with arrows. Streamlit POC spikes are exempt.
