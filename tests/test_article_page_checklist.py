"""Sanity checklist for every published article page.

These checks read ``docs/article/*.html``, the pages readers open. Renderer unit
tests can stay green while the published HTML still contradicts itself. This
module is the regression gate for that published copy.

Run the full per-page checklist::

    uv run python tests/test_article_page_checklist.py

A local ``*.l1-confirmation.json`` is optional. Those files are gitignored
operator state. When one is present, the checklist also checks that a saved
confirmed rewrite is shown or explicitly withheld.
"""

from __future__ import annotations

import html
import json
import re
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

from wikidrift.config import ELEVATED

ROOT = Path(__file__).resolve().parents[1]
ARTICLE_DIR = ROOT / "docs" / "article"
STATUS_PATH = ROOT / "viewer" / "data" / "rewrite_status.json"
SHARD_FINDINGS = ROOT / ".planning" / "spikes" / "data" / "articles"
CANON_FINDINGS = ROOT / ".planning" / "spikes" / "data" / "findings"

P_PAGE_RE = re.compile(r"\.p\d+\.html$")
PANEL_OPEN_RE = re.compile(r'<section class="panel[\s"]')
ROW_RE = re.compile(r'<li class="([^"]*\bdrift-row\b[^"]*)">(.*?)</li>', re.S)
LOSS_RE = re.compile(r"Loss\s+([0-9]+(?:\.[0-9]+)?)%")
CONFIRMED_WINDOW_RE = re.compile(
    r"confirmed rewrite from (\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})"
)
DISCLAIMER = "Something to inspect — not a judgment of bias or bad faith."

# Check id, then the rule a passing page satisfies. Order is the checklist order.
RULES: tuple[tuple[str, str], ...] = (
    (
        "shell.disclaimer",
        "The page says this is something to inspect, not a judgment of bias or bad faith.",
    ),
    (
        "shell.tabs",
        "Overview and Rewrite exist, and each tab controls a matching panel.",
    ),
    (
        "shell.redline_links",
        "Every redline link points at a page on disk.",
    ),
    (
        "rewrite.chart",
        "The Rewrite panel includes the interval chart.",
    ),
    (
        "rewrite.axis",
        "The 25% axis tick is not labelled as the candidate floor.",
    ),
    (
        "rewrite.row_honesty",
        f"An interval at or above the {ELEVATED:g}% elevated floor is not labelled as no anomaly.",
    ),
    (
        "rewrite.status_copy",
        "The Rewrite heading matches the recorded rewrite status.",
    ),
    (
        "rewrite.framing_agreement",
        "Framing does not cite a confirmed rewrite unless Rewrite shows that episode.",
    ),
    (
        "rewrite.saved_confirmation",
        "A saved confirmed rewrite is shown, or the verdict is explicitly withheld.",
    ),
)


@dataclass(frozen=True)
class Item:
    check: str
    status: str  # pass, fail, skip
    detail: str


@dataclass(frozen=True)
class PageReport:
    stem: str
    title: str
    items: tuple[Item, ...]

    @property
    def failures(self) -> tuple[Item, ...]:
        return tuple(item for item in self.items if item.status == "fail")


def slugify(title: str) -> str:
    return title.replace(" ", "_").replace("/", "_").replace("\\", "_")


def primary_pages(article_dir: Path = ARTICLE_DIR) -> list[Path]:
    return sorted(
        path for path in article_dir.glob("*.html") if not P_PAGE_RE.search(path.name)
    )


def load_rewrite_status(path: Path = STATUS_PATH) -> dict[str, dict]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    return {slugify(title): record for title, record in raw.items() if isinstance(record, dict)}


def panel(page_html: str, slug: str) -> str:
    marker = f'id="panel-{slug}"'
    start = page_html.find(marker)
    if start < 0:
        return ""
    open_end = page_html.find(">", start)
    rest = page_html[open_end + 1 :]
    nxt = PANEL_OPEN_RE.search(rest)
    body = rest[: nxt.start()] if nxt else rest
    end = body.find("</main>")
    return body[:end] if end >= 0 else body


def visible_text(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def heading(fragment: str) -> str:
    match = re.search(r"<h2>(.*?)</h2>", fragment, re.S)
    return visible_text(match.group(1)) if match else ""


def interval_rows(rewrite_html: str) -> list[tuple[str, float, str]]:
    rows = []
    for match in ROW_RE.finditer(rewrite_html):
        body = match.group(2)
        loss_match = LOSS_RE.search(visible_text(body))
        if not loss_match:
            continue
        date_match = re.search(r'class="drift-date"[^>]*>([^<]+)', body)
        state_match = re.search(r'class="drift-state">(.*?)</span>', body, re.S)
        date = date_match.group(1).strip() if date_match else "?"
        state = visible_text(state_match.group(1)) if state_match else ""
        rows.append((date, float(loss_match.group(1)), state))
    return rows


def expected_status_marker(reason: str) -> str | None:
    """Phrase the current renderer uses for a recorded unavailable reason."""
    if reason.startswith("artifact withheld"):
        return "Exact rewrite verdict is withheld"
    if reason == "stale exact confirmation":
        return "Rewrite analysis needs refresh"
    if reason.startswith("loaded ") and reason.endswith("expected snapshots"):
        return "incomplete source coverage"
    if reason == "too few snapshots":
        return "Too few snapshots for rewrite analysis"
    if reason == "candidate artifact could not be materialized":
        return "Before-and-after evidence is unavailable"
    return None


def load_saved_confirmation(stem: str) -> dict | None:
    """Prefer the article shard, matching the site build. Absent files return None."""
    shard = SHARD_FINDINGS / stem / "findings" / f"{stem}.l1-confirmation.json"
    canon = CANON_FINDINGS / f"{stem}.l1-confirmation.json"
    path = shard if shard.is_file() else canon if canon.is_file() else None
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _item(check: str, ok: bool, detail: str, *, skip: bool = False) -> Item:
    if skip:
        return Item(check, "skip", detail)
    return Item(check, "pass" if ok else "fail", detail)


def check_page(path: Path, status_by_slug: dict[str, dict]) -> PageReport:
    page_html = path.read_text(encoding="utf-8", errors="replace")
    title_match = re.search(r"<h1>(.*?)</h1>", page_html, re.S)
    title = visible_text(title_match.group(1)) if title_match else path.stem
    rewrite = panel(page_html, "diff")
    framing = panel(page_html, "framing")
    record = status_by_slug.get(path.stem) or {}
    state = record.get("state") or ""
    reason = record.get("reason") or ""
    items = [
        _check_disclaimer(page_html),
        _check_tabs(page_html),
        _check_redline_links(page_html, path.parent),
        _check_chart(rewrite),
        _check_axis(rewrite),
        _check_row_honesty(rewrite),
        _check_status_copy(rewrite, state, reason),
        _check_framing_agreement(rewrite, framing),
        _check_saved_confirmation(path.stem, rewrite),
    ]
    return PageReport(path.stem, title, tuple(items))


def _check_disclaimer(page_html: str) -> Item:
    return _item(
        "shell.disclaimer",
        DISCLAIMER in page_html,
        "Disclaimer is present." if DISCLAIMER in page_html else "Missing the non-accusatory disclaimer.",
    )


def _check_tabs(page_html: str) -> Item:
    tabs = re.findall(r'id="tab-([^"]+)"', page_html)
    panels = re.findall(r'id="panel-([^"]+)"', page_html)
    problems = []
    if "overview" not in tabs or "diff" not in tabs:
        problems.append("Overview and Rewrite tabs are required.")
    if tabs != panels:
        problems.append(f"Tab ids {tabs} do not match panel ids {panels}.")
    selected = re.findall(r'aria-selected="true"', page_html)
    if len(selected) != 1:
        problems.append(f"{len(selected)} tabs are selected; expected 1.")
    return _item("shell.tabs", not problems, " ".join(problems) or "Tabs and panels match.")


def _check_redline_links(page_html: str, article_dir: Path) -> Item:
    missing = []
    for href in re.findall(r'href="([^"]+\.p\d+\.html)"', page_html):
        if not (article_dir / href).is_file():
            missing.append(href)
    if missing:
        return _item("shell.redline_links", False, "Missing redline page(s): " + ", ".join(missing))
    return _item("shell.redline_links", True, "Redline links resolve.")


def _check_chart(rewrite: str) -> Item:
    ok = 'class="drift-profile"' in rewrite or 'class="drift-plot"' in rewrite
    return _item(
        "rewrite.chart",
        ok,
        "Interval chart is present." if ok else "Rewrite panel has no interval chart.",
    )


def _check_axis(rewrite: str) -> Item:
    axis = re.search(r'class="drift-axis".*?</div>', rewrite, re.S)
    if axis is None:
        return _item("rewrite.axis", False, "Interval axis is missing.")
    if "candidate floor" in axis.group(0):
        return _item(
            "rewrite.axis",
            False,
            'Axis still says "25% candidate floor". Elevated loss starts at '
            f"{ELEVATED:g}%, so that label contradicts the rows.",
        )
    return _item("rewrite.axis", True, "Axis ticks are unlabelled percentages.")


def _check_row_honesty(rewrite: str) -> Item:
    bad = [
        f"{date} loss {loss:.1f}% is labelled {state!r}"
        for date, loss, state in interval_rows(rewrite)
        if loss >= ELEVATED and "no anomaly threshold crossed" in state
    ]
    if bad:
        shown = "; ".join(bad[:6])
        extra = f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""
        return _item("rewrite.row_honesty", False, shown + extra)
    return _item("rewrite.row_honesty", True, "No elevated row is labelled as no anomaly.")


def _check_status_copy(rewrite: str, state: str, reason: str) -> Item:
    if not state:
        return _item("rewrite.status_copy", False, "No rewrite_status.json entry for this article.")
    marker = expected_status_marker(reason) if state == "unavailable" else None
    page_heading = heading(rewrite) or "(no Rewrite heading)"
    if state == "unavailable" and marker and marker not in rewrite:
        return _item(
            "rewrite.status_copy",
            False,
            f"Recorded state is unavailable ({reason}). Expected {marker!r} but the heading is {page_heading!r}.",
        )
    if state == "finding" and "Rewrite analysis is not available" in rewrite:
        return _item(
            "rewrite.status_copy",
            False,
            "rewrite_status says a finding is available, but Rewrite says analysis is not available.",
        )
    if state == "unavailable" and not marker:
        return _item(
            "rewrite.status_copy",
            True,
            f"Unavailable reason {reason!r} has no fixed heading to check. Page heading: {page_heading}.",
        )
    return _item("rewrite.status_copy", True, f"Heading agrees with {state}: {reason or 'no reason'}.")


def _check_framing_agreement(rewrite: str, framing: str) -> Item:
    windows = CONFIRMED_WINDOW_RE.findall(framing)
    if not windows:
        return _item("rewrite.framing_agreement", True, "Framing does not cite a confirmed rewrite window.")
    visible = visible_text(rewrite).lower()
    shows_episode = "confirmed rewrite episode" in visible or "confirmed candidate window" in visible
    cited = ", ".join(f"{start} → {end}" for start, end in windows)
    if not shows_episode:
        page_heading = heading(rewrite) or "(no Rewrite heading)"
        return _item(
            "rewrite.framing_agreement",
            False,
            f"Framing cites a confirmed rewrite ({cited}) but Rewrite does not show that episode. "
            f"Heading: {page_heading!r}.",
        )
    return _item("rewrite.framing_agreement", True, f"Rewrite shows the confirmed window framing cites ({cited}).")


def _check_saved_confirmation(stem: str, rewrite: str) -> Item:
    saved = load_saved_confirmation(stem)
    if saved is None:
        return _item(
            "rewrite.saved_confirmation",
            True,
            "No local confirmation file. This check runs only where the operator corpus is present.",
            skip=True,
        )
    episodes = saved.get("confirmed_episodes") or []
    if saved.get("status") != "confirmed" or not episodes:
        return _item(
            "rewrite.saved_confirmation",
            True,
            f"Saved confirmation status is {saved.get('status')!r}.",
        )
    visible = visible_text(rewrite).lower()
    if "confirmed rewrite episode" in visible or "confirmed candidate window" in visible:
        return _item("rewrite.saved_confirmation", True, "Rewrite shows the saved confirmed episode.")
    withheld = (
        "Exact rewrite verdict is withheld" in rewrite
        or "Rewrite analysis needs refresh" in rewrite
        or "incomplete source coverage" in rewrite
    )
    strongest = max(episodes, key=lambda episode: episode.get("pwr_mass") or 0)
    drop = 100 * (strongest.get("durable_spine_drop") or 0)
    window = f"{strongest.get('candidate_start')} → {strongest.get('candidate_end')}"
    summary = f"Saved confirmation: {window}, {drop:.1f}% durable-spine drop."
    if withheld:
        return _item(
            "rewrite.saved_confirmation",
            True,
            summary + " The page explicitly withholds that verdict.",
        )
    return _item(
        "rewrite.saved_confirmation",
        False,
        summary + " Rewrite does not show it and does not explicitly withhold it.",
    )


def scan(article_dir: Path = ARTICLE_DIR, status_path: Path = STATUS_PATH) -> list[PageReport]:
    status_by_slug = load_rewrite_status(status_path)
    return [check_page(path, status_by_slug) for path in primary_pages(article_dir)]


def format_report(reports: list[PageReport], *, failures_only: bool = False) -> str:
    lines = [f"{check} — {rule}" for check, rule in RULES]
    lines.append("")
    failing_pages = [report for report in reports if report.failures]
    counts = {check: 0 for check, _rule in RULES}
    for report in failing_pages:
        for item in report.failures:
            counts[item.check] = counts.get(item.check, 0) + 1
    lines.append(
        f"{len(reports)} article pages, {len(failing_pages)} with at least one failed check."
    )
    for check, _rule in RULES:
        lines.append(f"  {counts[check]:3} failed  {check}")
    lines.append("")
    for report in reports:
        if failures_only and not report.failures:
            continue
        lines.append(report.title)
        shown = report.failures if failures_only else report.items
        for item in shown:
            lines.append(f"  [{item.status.upper()}] {item.check} — {item.detail}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class ArticlePageChecklist(unittest.TestCase):
    """Each published article page must satisfy the same sanity checklist."""

    @classmethod
    def setUpClass(cls):
        cls.reports = scan()

    def test_published_articles_exist(self):
        self.assertGreater(len(self.reports), 0)

    def test_each_article_page(self):
        self.assertTrue(self.reports)
        for report in self.reports:
            with self.subTest(article=report.title):
                self.assertEqual(
                    [(item.check, item.detail) for item in report.failures],
                    [],
                    format_report([report], failures_only=True),
                )


if __name__ == "__main__":
    reports = scan()
    sys.stdout.write(format_report(reports, failures_only="--failures" in sys.argv))
    raise SystemExit(1 if any(report.failures for report in reports) else 0)
