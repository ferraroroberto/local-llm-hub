"""The Models tab's placement editor.

The GET contract is pinned with route interception so the render is
deterministic; the PUT is intercepted too, so no real config write ever happens:
the SPA is the unit under test (validation and the git transaction are covered
in ``tests/unit/core/test_config_write.py`` / ``tests/routers/test_models_router.py``).

What it locks in:
  * the editor only offers itself where the server says this hub may write
    (``config.write_enabled``: satellites render read-only cards), and never on a
    virtual-alias row (``placement.editable: false``);
  * the full edit surface drives the PUT payload faithfully: reorder / remove /
    add chain hosts, cpu-tier toggle, startup policy, idle window; a 200 closes
    the editor;
  * a validation rejection (400) surfaces its detail *inline* in the open editor,
    the VRAM arithmetic being the message, and nothing closes;
  * the editor opens in the model's detail pane on a wide window and in its sheet
    on a phone, and the shared transcription dictionary opens in the same slot.
"""

from __future__ import annotations

import copy
import json

from tests._hub_host import HUB_HOST
from tests.e2e._flow import PHONE, fresh_page
from tests.e2e._models_rows import gemma_row, whisper_row
from tests.e2e._surface import surface

BASE_CONFIG = {
    "sha": "abc1234",
    "write_enabled": True,
    "write_host": HUB_HOST,
    "fleet_hosts": [
        {"id": HUB_HOST, "vram_mb": 16384},
        {"id": "mac-mini-m4", "vram_mb": None},
        {"id": "openclaw", "vram_mb": None},
        {"id": "gaming", "vram_mb": 8192},
    ],
}

FAKE_MODELS = {
    "models": [
        # Multi-host chain with a degraded cpu last resort: the editor's
        # reorder/remove/cpu controls act on this.
        whisper_row(editable=True),
        # On-demand row: the idle-window edit target.
        gemma_row(editable=True),
        {
            # Virtual alias: placement rendered but never editable.
            "id": "qwen35_4b_nothink", "display_name": "qwen3.5-4b-nothink",
            "backend": "openai", "engine": None, "port": 8088, "url": None,
            "aliases": [], "controllable": False, "ownership": "none",
            "pid": None, "reachable": True, "model_path": None, "host": HUB_HOST,
            "placement": {
                "chain": [{"id": HUB_HOST, "cpu": False}],
                "startup": "eager", "idle_unload_minutes": None,
                "est_vram_mb": 0, "editable": False,
            },
        },
    ],
    "config": BASE_CONFIG,
}

VALIDATION_DETAIL = (
    f"placing gemma4_26b (~13400 MB) on {HUB_HOST} overcommits its VRAM budget: "
    "~25700 MB estimated vs the 16384 MB ceiling"
)


def _payload(write_enabled=True):
    body = copy.deepcopy(FAKE_MODELS)
    body["config"]["write_enabled"] = write_enabled
    return body


def _open_models_tab(page, admin_url, body, put_handler=None):
    page.add_init_script("localStorage.setItem('llmhub.models.activeOnly', 'false');")

    def handler(route):
        if route.request.method == "PUT" and put_handler is not None:
            put_handler(route)
            return
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    # ``**`` (not ``*``): Playwright's single star never crosses a ``/``, and the
    # PUT lands on /admin/api/models/<id>/placement. Both the GET and the PUT must
    # be intercepted for the suite to stay hermetic.
    page.route("**/admin/api/models**", handler)
    page.goto(admin_url, wait_until="load")
    page.click("#tabModels")
    page.wait_for_selector("#paneModels", state="visible", timeout=5000)
    page.wait_for_selector("#modelsList .model-row", state="visible", timeout=10000)


def _item(page, model_id):
    return page.locator(f'#modelsList .model-row[data-id="{model_id}"]')


def _menu_acts(page, model_id):
    """The data-act of every item a row's menu offers (empty: the row has no
    menu). The vendored row-menu mounts its items only while it is open."""
    kebab = _item(page, model_id).locator(".row-kebab")
    if not kebab.count():
        return []
    kebab.click()
    page.wait_for_selector("body > .row-menu", state="visible", timeout=5000)
    acts = page.locator("body > .row-menu .row-menu-item").evaluate_all("els => els.map(e => e.dataset.act)")
    page.keyboard.press("Escape")
    return acts


def _open_editor(page, model_id):
    """Edit placement from the row menu: the editor mounts in the model's detail
    pane (wide window) or its sheet (phone), never under the row."""
    _item(page, model_id).locator(".row-kebab").click()
    page.locator('body > .row-menu .row-menu-item[data-act="edit-placement"]').click()
    page.wait_for_selector(
        f'.model-body[data-id="{model_id}"] .placement-editor', state="visible", timeout=5000)
    return page.locator(f'.model-body[data-id="{model_id}"] .placement-editor')


def _a_satellite_renders_read_only_cards(page, admin_url):
    """A satellite hub (write_enabled false) renders the cards read-only: zero
    edit buttons anywhere."""
    _open_models_tab(page, admin_url, _payload(write_enabled=False))
    for model_id in ("whisper", "gemma4_26b"):
        acts = _menu_acts(page, model_id)
        assert acts, f"{model_id} should still offer its menu"
        assert "edit-placement" not in acts, f"{model_id} offers Edit placement on a satellite"
    assert page.locator(".placement-edit-btn").count() == 0


def _an_edit_drives_the_put_and_a_rejection_stays_inline(page, admin_url, mark):
    """Reorder + remove + cpu-toggle + add + policy edits land in the PUT body
    exactly as drafted and a 200 closes the editor; a 400 (the VRAM hard gate)
    renders its detail inline in the open editor and nothing is lost."""
    captured = {}
    reject = {"on": False}

    def put_handler(route):
        if reject["on"]:
            route.fulfill(status=400, content_type="application/json",
                          body=json.dumps({"detail": VALIDATION_DETAIL}))
            return
        captured["url"] = route.request.url
        captured["body"] = route.request.post_data_json
        route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"ok": True, "changed": True, "commit": "beefcaf", "config_sha": "beefcaf"}),
        )

    _open_models_tab(page, admin_url, _payload(), put_handler=put_handler)
    assert _menu_acts(page, "whisper").count("edit-placement") == 1
    assert "edit-placement" not in _menu_acts(page, "qwen35_4b_nothink")

    editor = _open_editor(page, "whisper")
    mark("models.placement-editor")
    # Chain: [gaming, mac-mini-m4, the hub PC·cpu] → remove mac-mini-m4, move the hub PC to
    # the front, clear its cpu flag, then add mac-mini-m4 back.
    editor.locator('.pe-host-row[data-host="mac-mini-m4"] .pe-remove').click()
    editor.locator(f'.pe-host-row[data-host="{HUB_HOST}"] .pe-up').click()
    editor.locator(f'.pe-host-row[data-host="{HUB_HOST}"] .pe-cpu').uncheck()
    editor.locator(".pe-add-select").select_option("mac-mini-m4")
    editor.locator(".pe-add-btn").click()
    editor.locator(".pe-startup").select_option("on_demand")
    editor.locator(".pe-idle").fill("45")
    editor.locator(".pe-save").click()

    page.wait_for_selector(".placement-editor", state="detached", timeout=5000)
    assert "/admin/api/models/whisper/placement" in captured["url"]
    assert captured["body"] == {
        "hosts": [
            {"id": HUB_HOST, "cpu": False},
            {"id": "gaming", "cpu": False},
            {"id": "mac-mini-m4", "cpu": False},
        ],
        "startup": "on_demand",
        "idle_unload_minutes": 45,
    }

    reject["on"] = True
    editor = _open_editor(page, "gemma4_26b")
    editor.locator(".pe-startup").select_option("eager")
    editor.locator(".pe-save").click()
    page.wait_for_selector(".placement-editor .pe-error", state="visible", timeout=5000)
    assert "overcommits" in editor.locator(".pe-error").inner_text()
    mark("models.placement-error")
    # The editor stays open with the draft intact for correction, also across the
    # 5 s models poll, which repaints the pane's info but never its editor slot.
    assert editor.locator(".pe-startup").input_value() == "eager"
    assert page.locator("#modelsDetail .placement-editor").count() == 1, "wide window: the detail pane"
    page.wait_for_timeout(5600)
    assert editor.locator(".pe-startup").input_value() == "eager"
    assert "overcommits" in editor.locator(".pe-error").inner_text()


def _a_phone_edits_in_the_sheet_and_the_dictionary_takes_its_slot(page, admin_url, mark):
    _open_models_tab(page, admin_url, _payload())
    editor = _open_editor(page, "whisper")
    assert page.locator("#modelSheet[open] .placement-editor").count() == 1
    assert editor.locator(".pe-idle").is_disabled()  # an eager policy has no idle window
    editor.locator(".pe-startup").select_option("on_demand")
    assert editor.locator(".pe-idle").is_enabled()

    # The shared dictionary opens in the same slot, replacing the editor.
    page.click("#modelSheetCloseBtn")
    _item(page, "whisper").locator(".row-kebab").click()
    page.locator('body > .row-menu .row-menu-item[data-act="dictionary"]').click()
    page.wait_for_selector("#modelSheet[open] .model-editor .glossary-panel", timeout=5000)
    assert page.locator(".placement-editor").count() == 0
    mark("models.dictionary-editor")

    # The pencil in the sheet's Placement header is the same entry as the menu
    # item: a glyph-only icon-button, not a labelled tint in the button grid.
    page.click("#modelSheetCloseBtn")
    _item(page, "whisper").locator(".action-row-main").click()
    page.wait_for_selector("#modelSheet[open] .placement-edit-btn", state="visible", timeout=5000)
    assert page.locator("#modelSheet .placement-edit-btn.icon-button").count() == 1
    assert page.evaluate("!!document.querySelector('#i-pencil')"), "the pencil glyph is in the sprite"
    assert page.locator('#modelSheet .sheet-buttons [data-act="edit-placement"]').count() == 0
    page.click("#modelSheet .placement-edit-btn")
    page.wait_for_selector("#modelSheet[open] .placement-editor", state="visible", timeout=5000)


def test_models_placement_editor(browser, admin_url):
    with fresh_page(browser) as page:
        _a_satellite_renders_read_only_cards(page, admin_url)
    with fresh_page(browser) as page:
        _an_edit_drives_the_put_and_a_rejection_stays_inline(page, admin_url, lambda name: surface(page, name))
    with fresh_page(browser, viewport=PHONE) as page:
        _a_phone_edits_in_the_sheet_and_the_dictionary_takes_its_slot(
            page, admin_url, lambda name: surface(page, name))
