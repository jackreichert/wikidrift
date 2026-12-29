"""Run with 'uv run --with playwright python tests/viewer_browser.py' and installed Chrome."""

import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "viewer"))
import build  # noqa: E402


def layer(name, ids):
    records = [{"episode_id": key} for key in ids]
    content = build._episode_analysis_section(records, name, lambda row: row["episode_id"])
    return f'<section id="{name}">{content}</section>'


def check_events(page):
    # The same event has different positions in these two lists. The third has no match.
    page.set_content(layer("lexical", ["a", "b"]) + layer("sources", ["c", "a", "b"])
                     + layer("stance", ["c", "d"]))
    page.add_style_tag(path=build.VIEWER / "style.css")
    page.add_script_tag(path=build.VIEWER / "site.js")
    page.locator("#lexical label").nth(1).click()
    for name, expected in (("lexical", "b"), ("sources", "b"), ("stance", "c")):
        panel = page.locator("#" + name)
        expect(panel.locator("input:checked")).to_have_value(expected)
        expect(panel.locator("[data-episode-view]:visible")).to_have_text([expected])


def check_diagram(page):
    # Only the Mermaid renderer is stubbed. Exercise the actual DOM, dialog and focus events.
    page.set_content('<pre><code class="language-mermaid">graph TD; A-->B</code></pre>')
    page.add_script_tag(content="window.mermaid = {initialize() {}, async run() {}}")
    page.add_script_tag(path=build.VIEWER / "site.js")
    opener = page.get_by_role("button", name="Enlarge diagram")
    opener.click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_have_accessible_name("Enlarged diagram")
    expect(dialog.get_by_role("button", name="Close")).to_be_focused()
    expect(dialog.get_by_role("region")).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused()
    expect(page.get_by_role("region")).to_be_visible()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        check_events(browser.new_page())
        check_diagram(browser.new_page())
        browser.close()
