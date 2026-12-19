"""Local LLM Hub admin webapp — FastAPI sub-app mounted at /admin.

Replaces the Streamlit control panel. Tabs: Hub, Models, Play, OTel, Code.
Lives inside the hub's own FastAPI process; no second port, no second
Python process.

Auth model (mirrors app-launcher):
  * Loopback callers (PC itself) bypass the bearer token.
  * Non-loopback callers must present ``Authorization: Bearer <token>``
    (or, for a URL that cannot send a header, a single-use ``?ticket=…``). Token is hashed-compare.

Cloudflare tunnel termination is supported via ``config/cloudflared.yml``;
the tray surfaces the configured public hostname as a "Copy Cloudflare URL"
menu item with ``?token=…`` appended, which the page's own script reads and strips.
"""

from __future__ import annotations

from .server import create_app

__all__ = ["create_app"]
