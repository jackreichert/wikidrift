"""L5 cross-language lead comparison.

With an L1 candidate window, compares matched historical lead revisions at the window endpoints
(candidate start/end), not at the short exact rewrite burst that confirmed the durable-spine drop.
Leads rarely change inside that burst; sampling the endpoints answers how openings drifted across the
window. Without a window, compares current leads as a static born-framing check. Either mode produces
research leads, not a judgment about which edition is correct.

Compares lead sections directly; distinct from the entity-stance comparison in l5_crosslingual.

Language selection (per article):
  1. Categorize via LLM (cached as {slug}.category.json) → SLATE editions for that category
    2. Add top-2 non-EN editions by byte length (MediaWiki action=query&prop=info)
  3. Deduplicate, cap at 5 total, skip stubs (< 2 kB)

Output: {slug}.framing.json in the findings directory, including oldid receipts in temporal mode.
"""
from __future__ import annotations

import datetime as dt
import re
import time
import unicodedata

import mwparserfromhell

from . import config
from .config.parsing import slugify
from .l5_crosslingual import sitelinks

_S = config.session()

MAX_LEAD_CHARS = 3000    # per-edition lead cap (keeps Haiku token budget sane)
MAX_EDITIONS = 5
MIN_EDITION_BYTES = 2000
TOP_N_BY_LENGTH = 2
MAX_DIVERGENCES = 6
MAX_SUMMARY_CHARS = 800
MAX_DESCRIPTION_CHARS = 400
MAX_EVIDENCE_CHARS = 300

CATEGORIES = ["israeli-palestinian", "polish-wwii", "general"]

# SLATE: editorially important editions per category (EN always added separately)
CATEGORY_SLATE: dict[str, list[str]] = {
    "israeli-palestinian": ["ar", "he"],
    "polish-wwii": ["pl", "de"],
    "general": [],
}

# --- JSON Schemas ----------------------------------------------------------------


def _nullable_bounded_string(max_length):
    return {
        "anyOf": [
            {"type": "string", "maxLength": max_length},
            {"type": "null"},
        ]
    }

_CATEGORIZE_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["category", "confidence", "reason"],
    "additionalProperties": False,
}

_DIVERGENCE_ITEM = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "maxLength": 100},
        "editions_differ": {
            "type": "array", "items": {"type": "string", "maxLength": 12},
        },
        "en_says": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "other_says": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "verdict": {"type": "string", "enum": ["differ", "contradict", "absent_en", "absent_other", "agree"]},
        "evidence_en": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
        "evidence_other": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
    },
    "required": ["topic", "editions_differ", "en_says", "other_says", "verdict", "evidence_en", "evidence_other"],
    "additionalProperties": False,
}

_DIVERGENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "divergences": {"type": "array", "items": _DIVERGENCE_ITEM},
        "summary": {"type": "string", "maxLength": MAX_SUMMARY_CHARS},
    },
    "required": ["divergences", "summary"],
    "additionalProperties": False,
}

_TEMPORAL_DIVERGENCE_ITEM = {
    "type": "object",
    "properties": {
        **_DIVERGENCE_ITEM["properties"],
        "temporal_read": {
            "type": "string",
            "enum": ["english_moved_away", "english_converged", "parallel_change",
                     "difference_persisted", "unclear"],
        },
        "en_before": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "en_after": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "other_before": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "other_after": {"type": "string", "maxLength": MAX_DESCRIPTION_CHARS},
        "evidence_en_before": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
        "evidence_en_after": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
        "evidence_other_before": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
        "evidence_other_after": _nullable_bounded_string(MAX_EVIDENCE_CHARS),
    },
    "required": _DIVERGENCE_ITEM["required"] + [
        "temporal_read", "en_before", "en_after", "other_before", "other_after",
        "evidence_en_before", "evidence_en_after", "evidence_other_before", "evidence_other_after",
    ],
    "additionalProperties": False,
}

_TEMPORAL_DIVERGENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "divergences": {
            "type": "array", "items": _TEMPORAL_DIVERGENCE_ITEM,
        },
        "summary": {"type": "string", "maxLength": MAX_SUMMARY_CHARS},
    },
    "required": ["divergences", "summary"],
    "additionalProperties": False,
}


# --- helpers ---------------------------------------------------------------------

def _bound_comparison(result: dict) -> dict:
    """Enforce array limits locally because Anthropic structured outputs reject maxItems."""
    bounded = dict(result)
    divergences = []
    for divergence in (result.get("divergences") or [])[:MAX_DIVERGENCES]:
        item = dict(divergence)
        item["editions_differ"] = (divergence.get("editions_differ") or [])[:MAX_EDITIONS]
        divergences.append(item)
    bounded["divergences"] = divergences
    return bounded


def _normalized_quote(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.translate(str.maketrans({"“": '"', "”": '"', "’": "'", "–": "-", "—": "-"}))
    return re.sub(r"\s+", " ", text).strip().casefold()


def _ground_evidence(result: dict, evidence_sources: dict[str, list[str]]) -> dict:
    """Drop purported quotations that do not occur in the exact source text supplied to the model."""
    grounded = dict(result)
    divergences = []
    for divergence in result.get("divergences") or []:
        item = dict(divergence)
        for field, sources in evidence_sources.items():
            quote = item.get(field)
            if quote and not any(_normalized_quote(quote) in _normalized_quote(source) for source in sources):
                item[field] = None
        divergences.append(item)
    grounded["divergences"] = divergences
    return grounded

def _categorize(article: str, client) -> dict:
    """LLM classification of article into a topic category. Cached."""
    slug = slugify(article)
    cached = config.load_findings(f"{slug}.category.json")
    if cached:
        return cached

    prompt = (
        f'Classify the following Wikipedia article into exactly one category.\n'
        f'Categories:\n'
        f'  "israeli-palestinian" — articles about Israel, Palestine, Zionism, Gaza, Hamas, and related topics\n'
        f'  "polish-wwii" — articles about Poland, the Holocaust, WWII Polish history, and related topics\n'
        f'  "general" — everything else\n\n'
        f'Article: "{article}"\n\n'
        f'Return JSON with keys: category, confidence (0.0–1.0), reason (one sentence).'
    )
    result = client.complete_json(_CATEGORIZE_SCHEMA, prompt, max_tokens=256)
    config.write_findings(f"{slug}.category.json", result)
    return result


def _fetch_lead(lang: str, title: str) -> str:
    """Fetch the lead (intro) section of a Wikipedia article as plain text."""
    try:
        r = _S.get(config.action(lang), params={
            "action": "query", "format": "json", "formatversion": "2",
            "prop": "extracts", "exintro": 1, "explaintext": 1,
            "titles": title, "redirects": 1,
        }, timeout=20).json()
        pages = r.get("query", {}).get("pages", [])
        if pages:
            return (pages[0].get("extract") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _lead_from_wikitext(raw: str) -> str:
    """Extract plain-text lead prose from one historical revision's wikitext."""
    if not raw:
        return ""
    sections = mwparserfromhell.parse(raw).get_sections(include_lead=True, include_headings=False)
    return (sections[0].strip_code() if sections else "").strip()


def _lead_receipt_from_revision(revision, title: str) -> dict | None:
    """Build a capped lead receipt from one Action API revision payload."""
    lead = _lead_from_wikitext(revision["slots"]["main"]["content"])
    if not lead:
        return None
    return {
        "revid": revision["revid"],
        "timestamp": revision["timestamp"],
        "title": title,
        "lead": lead[:MAX_LEAD_CHARS],
    }


def _fetch_lead_revision(lang: str, title: str, timestamp: str, after: bool = False) -> dict | None:
    """Fetch the last revision <= timestamp, or the first revision >= it, with an oldid receipt."""
    params = {
        "action": "query", "format": "json", "formatversion": "2", "prop": "revisions",
        "titles": title, "rvprop": "ids|timestamp|content", "rvslots": "main",
        "rvstart": timestamp, "rvlimit": 1, "redirects": 1,
    }
    if after:
        params["rvdir"] = "newer"
    try:
        response = _S.get(config.action(lang), params=params, timeout=30).json()
        revision = response["query"]["pages"][0]["revisions"][0]
        return _lead_receipt_from_revision(revision, title)
    except Exception:  # noqa: BLE001 — one unavailable edition must not abort the whole comparison
        return None


def _fetch_lead_by_revid(lang: str, title: str, revid: int) -> dict | None:
    """Fetch one exact confirmed revision so the English evidence matches L1 precisely."""
    params = {
        "action": "query", "format": "json", "formatversion": "2", "prop": "revisions",
        "revids": revid, "rvprop": "ids|timestamp|content", "rvslots": "main",
    }
    try:
        response = _S.get(config.action(lang), params=params, timeout=30).json()
        revision = response["query"]["pages"][0]["revisions"][0]
        return _lead_receipt_from_revision(revision, title)
    except Exception:  # noqa: BLE001 — unavailable receipt degrades this edition only
        return None


def _edition_lengths(links: dict[str, str]) -> dict[str, int]:
    """Fetch byte lengths for a set of {lang: title} links via action=query&prop=info."""
    lengths: dict[str, int] = {}
    for lang, title in links.items():
        if lang == "en":
            continue
        try:
            r = _S.get(config.action(lang), params={
                "action": "query", "format": "json", "formatversion": "2",
                "prop": "info", "titles": title, "redirects": 1,
            }, timeout=10).json()
            pages = r.get("query", {}).get("pages", [])
            if pages:
                lengths[lang] = pages[0].get("length", 0)
        except Exception:  # noqa: BLE001
            lengths[lang] = 0
    return lengths


def _select_editions(category: str, links: dict[str, str], lengths: dict[str, int]) -> list[str]:
    """Build the final edition list: EN + SLATE + top-N by length, capped at MAX_EDITIONS."""
    slate = [l for l in CATEGORY_SLATE.get(category, []) if l in links]

    already = {"en"} | set(slate)
    by_length = sorted(
        [(lang, lengths.get(lang, 0)) for lang in links if lang not in already],
        key=lambda x: -x[1],
    )
    top = [lang for lang, length in by_length if length >= MIN_EDITION_BYTES][:TOP_N_BY_LENGTH]

    editions = ["en"] + slate + top
    # deduplicate, preserving order
    seen: set[str] = set()
    result = []
    for e in editions:
        if e not in seen and e in links:
            seen.add(e)
            result.append(e)
    return result[:MAX_EDITIONS]


def _edition_candidate_order(category: str, links: dict[str, str], lengths: dict[str, int]) -> list[str]:
    """Languages to try for temporal lead comparison, best-first but exhaustible.

    Static comparison caps at MAX_EDITIONS. Temporal mode walks this list until enough
    editions have matched lead revisions at both window endpoints.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for lang in _select_editions(category, links, lengths):
        if lang in links and lang not in seen:
            seen.add(lang)
            ordered.append(lang)
    for lang, length in sorted(
        ((lang, lengths.get(lang, 0)) for lang in links if lang not in seen),
        key=lambda item: -item[1],
    ):
        if length >= MIN_EDITION_BYTES:
            seen.add(lang)
            ordered.append(lang)
    return ordered


def _lead_snapshot(
    lang: str,
    title: str,
    *,
    before_ts: str,
    after_ts: str,
    endpoint_before: int | None,
    endpoint_after: int | None,
) -> tuple[dict | None, dict | None]:
    if lang == "en" and endpoint_before is not None and endpoint_after is not None:
        before = _fetch_lead_by_revid(lang, title, endpoint_before)
        after = _fetch_lead_by_revid(lang, title, endpoint_after)
    else:
        before = _fetch_lead_revision(lang, title, before_ts)
        after = _fetch_lead_revision(lang, title, after_ts, after=True)
    return before, after


def _temporal_lead_snapshots(
    article: str,
    links: dict[str, str],
    pivot_window: dict,
    category: str,
    lengths: dict[str, int],
) -> tuple[dict, list[str]]:
    """Fetch before/after lead receipts, widening edition selection when early picks lack history."""
    before_ts = f"{pivot_window['start']}T00:00:00Z"
    after_ts = f"{pivot_window['end']}T00:00:00Z"
    endpoint_before = pivot_window.get("candidate_before_revid")
    endpoint_after = pivot_window.get("candidate_after_revid")
    snapshots: dict = {"before": {}, "after": {}}
    matched_editions: list[str] = []
    for lang in _edition_candidate_order(category, links, lengths):
        if len(matched_editions) >= MAX_EDITIONS:
            break
        title = links.get(lang, article) if lang != "en" else article
        before, after = _lead_snapshot(
            lang, title, before_ts=before_ts, after_ts=after_ts,
            endpoint_before=endpoint_before, endpoint_after=endpoint_after,
        )
        if before:
            snapshots["before"][lang] = before
        if after:
            snapshots["after"][lang] = after
        print(f"  {lang}: before={'yes' if before else 'missing'}, after={'yes' if after else 'missing'}")
        if before and after and lang not in matched_editions:
            matched_editions.append(lang)
    return snapshots, matched_editions


def _compare_leads(article: str, lead_texts: dict[str, str], pivot_window: dict | None, client) -> dict:
    """LLM divergence analysis across lead sections."""
    pivot_note = ""
    if pivot_window:
        pivot_note = (
            f"\nContext: The English edition had a significant content removal event between "
            f"{pivot_window.get('start', '?')} and {pivot_window.get('end', '?')} "
            f"(PWR mass ≈ {pivot_window.get('pwr_mass', '?')}). Focus on whether other editions "
            f"still contain framing that English lost during this window.\n"
        )

    sections = "\n\n".join(
        f"=== {lang.upper()} ===\n{text[:MAX_LEAD_CHARS]}"
        for lang, text in lead_texts.items()
        if text
    )

    prompt = (
        f"You are comparing how different Wikipedia language editions describe the same topic.\n\n"
        f"Article: {article}{pivot_note}\n\n"
        f"Below are the lead (introduction) sections of the article in each edition:\n\n"
        f"{sections}\n\n"
        f"Task: Identify divergences — places where one edition includes significant claims, "
        f"context, or framing that another omits or contradicts. Focus on factual claims, "
        f"causal attributions, named entities/events, and characterizations. Ignore stylistic "
        f"differences and length variation alone.\n\n"
        f"For each genuine divergence:\n"
        f"  topic: short label (e.g. 'civilian casualties', 'cause of conflict')\n"
        f"  editions_differ: the edition codes that diverge on this topic\n"
        f"  en_says: what the EN edition says (or 'not mentioned')\n"
        f"  other_says: what the other edition(s) say (or 'not mentioned')\n"
        f"  verdict: differ | contradict | absent_en | absent_other | agree\n"
        f"  evidence_en: direct quote from EN (or null)\n"
        f"  evidence_other: direct quote from the other edition (or null)\n\n"
        f"Return at most {MAX_DIVERGENCES} strongest non-duplicative divergences. Keep descriptions "
        f"concise and quotations to the shortest passage that proves the point. "
        f"Return an empty divergences list if editions are substantively aligned. "
        f"A divergence is a lead for a researcher, never a verdict about manipulation. "
        f"Do not label any edition biased, correct, incorrect, misleading, or propagandistic."
    )
    comparison = _bound_comparison(client.complete_json(_DIVERGENCE_SCHEMA, prompt, max_tokens=4096))
    return _ground_evidence(comparison, {
        "evidence_en": [lead_texts.get("en", "")],
        "evidence_other": [text for lang, text in lead_texts.items() if lang != "en"],
    })


def _compare_temporal_leads(article: str, snapshots: dict, pivot_window: dict, client) -> dict:
    """Compare matched before/after lead revisions across editions."""
    sections = []
    complete_langs = sorted(set(snapshots["before"]) & set(snapshots["after"]), key=lambda l: (l != "en", l))
    for lang in complete_langs:
        for when in ("before", "after"):
            record = snapshots[when][lang]
            sections.append(
                f"=== {lang.upper()} {when.upper()} | revision {record['revid']} | "
                f"{record['timestamp']} ===\n{record['lead']}"
            )

    window_label = "confirmed rewrite" if pivot_window.get("status") == "confirmed" else "candidate rewrite window"
    prompt = (
        f"You are comparing matched historical lead sections from Wikipedia language editions.\n\n"
        f"Article: {article}\n"
        f"English {window_label}: {pivot_window['start']} to {pivot_window['end']} "
        f"(status: {pivot_window.get('status', 'candidate')}; "
        f"PWR mass: {pivot_window.get('pwr_mass', '?')}).\n\n"
        f"{chr(10).join(sections)}\n\n"
        f"Identify only changes supported by direct quotations. Compare how English changed from BEFORE "
        f"to AFTER with how the other editions changed over the same window. Distinguish English moving "
        f"away, English converging, parallel change, and a difference that already existed and persisted. "
        f"Do not infer missing historical text. Ignore style and length alone.\n\n"
        f"For compatibility, copy en_after to en_says, other_after to other_says, evidence_en_after to "
        f"evidence_en, and evidence_other_after to evidence_other. The before/after fields must describe "
        f"the temporal evidence explicitly. Return at most {MAX_DIVERGENCES} strongest non-duplicative "
        f"divergences; keep descriptions concise and use the shortest supporting quotations. "
        f"Return an empty list when "
        f"the supplied revisions do not support a genuine temporal or cross-edition difference. "
        f"Do not label any edition biased, correct, incorrect, misleading, or propagandistic."
    )
    comparison = _bound_comparison(client.complete_json(_TEMPORAL_DIVERGENCE_SCHEMA, prompt, max_tokens=4096))
    return _ground_evidence(comparison, {
        "evidence_en": [(snapshots["after"].get("en") or {}).get("lead", "")],
        "evidence_other": [
            record.get("lead", "") for lang, record in snapshots["after"].items() if lang != "en"
        ],
        "evidence_en_before": [(snapshots["before"].get("en") or {}).get("lead", "")],
        "evidence_en_after": [(snapshots["after"].get("en") or {}).get("lead", "")],
        "evidence_other_before": [
            record.get("lead", "") for lang, record in snapshots["before"].items() if lang != "en"
        ],
        "evidence_other_after": [
            record.get("lead", "") for lang, record in snapshots["after"].items() if lang != "en"
        ],
    })


def _is_good_framing(record):
    """A saved record worth keeping: an LLM comparison actually completed and was dated."""
    if not isinstance(record, dict) or record.get("error") or not record.get("run_ts"):
        return False
    if record.get("outcome"):
        return record["outcome"] == "compared"
    return bool(record.get("divergences")) or (record.get("llm_usage") or {}).get("calls", 0) > 0


def _prior_good_framing(name, attempt):
    """Return the previously saved good framing annotated with this failed attempt, else None.

    A run that could not compare (error, missing editions, withheld leads) must not replace a
    dated comparison that did complete; the failure is recorded beside it instead.
    """
    prior = config.load_findings(name)
    if not _is_good_framing(prior):
        return None
    reason = attempt.get("error") or attempt.get("summary") or "no comparison was produced"
    return {**prior, "last_attempt": {
        "attempted_at": attempt["run_ts"], "reason": reason, "llm_usage": attempt.get("llm_usage"),
    }}


# --- main entry point ------------------------------------------------------------

def framing_lite(
    article: str,
    pivot_window: dict | None = None,
    client=None,
    recategorize: bool = False,
    persist: bool = True,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> dict:
    """Run the cross-language lead comparison for one article. Returns and writes the findings dict.

    pivot_window: optional {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "pwr_mass": N}
    client: pre-built LLM client (shared with pipeline); built from provider/model/base_url if omitted.
    recategorize: force re-run of the category LLM call (ignore cache).
    """
    started = time.monotonic()
    if client is None:
        from . import llm as llm_backend
        client = llm_backend.make_client(provider, model, base_url)
    else:
        from . import llm as llm_backend
    usage_start = llm_backend.usage_checkpoint(client)

    if pivot_window and not (pivot_window.get("start") and pivot_window.get("end")):
        raise ValueError("pivot_window requires start and end dates")

    slug = slugify(article)
    print(f"\n=== CROSS-LANGUAGE LEAD COMPARISON — {article} ===")

    def finish(result, compared=False):
        usage = llm_backend.usage_summary(client, usage_start)
        result.update({
            "run_ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "outcome": "compared" if compared else ("error" if result.get("error") else "insufficient"),
            "model": getattr(client, "model", None),
            "llm_usage": usage,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        })
        if persist:
            kept = None if compared else _prior_good_framing(f"{slug}.framing.json", result)
            config.write_findings(f"{slug}.framing.json", kept or result)
        print(f"  LLM usage: {llm_backend.format_usage(usage)}")
        if persist:
            if kept:
                print(f"  kept last good findings/{slug}.framing.json (analysed {kept['run_ts'][:10]}); "
                      f"this run: {kept['last_attempt']['reason']}")
            else:
                print(f"  wrote findings/{slug}.framing.json")
        return result

    # 1. Categorize
    if recategorize:
        cat_file = config.FINDINGS / f"{slug}.category.json"
        if cat_file.exists():
            cat_file.unlink()
    cat = _categorize(article, client)
    category = cat.get("category", "general")
    print(f"  category: {category} (confidence={cat.get('confidence', '?'):.2f})")

    # 2. Resolve interlanguage links
    try:
        qid, links = sitelinks(article)
    except LookupError as e:
        print(f"  sitelinks: {e}")
        return finish({"article": article, "error": str(e)})
    print(f"  editions available: {len(links)}")

    # 3. Fetch byte lengths for non-EN editions
    lengths = _edition_lengths(links)

    # 4. Select editions
    editions = _select_editions(category, links, lengths)
    if "en" not in editions:
        print("  warning: English edition not available — skipping")
        return finish({"article": article, "error": "English edition unavailable"})
    if len(editions) < 2:
        print("  only one edition available — nothing to compare")
        return finish({"article": article, "editions_compared": editions, "divergences": [],
                       "summary": "Only one edition available."})
    print(f"  comparing: {editions}")

    # 5. Fetch comparable lead sections, preserving historical revision receipts when pivot context exists.
    # Sample the coarse L1 window endpoints (start/end). The exact spine-collapse burst stays on
    # pivot_window as event provenance for rewrite/attribution panels, but it usually does not move
    # the lead — using it here produced identical before/after openings on most articles.
    snapshots = None
    lead_texts: dict[str, str] = {}
    mode = "static"
    if pivot_window:
        mode = "pivot_relative" if pivot_window.get("status") == "confirmed" else "candidate_relative"
        snapshots, matched_editions = _temporal_lead_snapshots(
            article, links, pivot_window, category, lengths,
        )
        if "en" not in matched_editions or len(matched_editions) < 2:
            print("  fewer than 2 editions have matched historical leads — skipping comparison")
            return finish({"article": article, "mode": mode, "pivot_window": pivot_window,
                           "editions_compared": matched_editions, "snapshots": snapshots,
                           "divergences": [], "summary": "Insufficient matched historical content."})
        editions = matched_editions
        try:
            comparison = _compare_temporal_leads(article, snapshots, pivot_window, client)
        except Exception as exc:
            finish({"article": article, "mode": mode, "pivot_window": pivot_window,
                    "editions_compared": editions, "snapshots": snapshots,
                    "divergences": [], "error": str(exc),
                    "summary": "LLM comparison failed; no framing result was produced."})
            raise
        lead_texts = {lang: snapshots["after"][lang]["lead"] for lang in editions}
    else:
        for lang in editions:
            title = links.get(lang, article) if lang != "en" else article
            text = _fetch_lead(lang, title)
            if text:
                lead_texts[lang] = text
                print(f"  {lang}: {len(text)} chars")
            else:
                print(f"  {lang}: empty — skipping")
        if len(lead_texts) < 2:
            print("  fewer than 2 editions have content — skipping comparison")
            return finish({"article": article, "mode": mode, "editions_compared": editions,
                           "divergences": [], "summary": "Insufficient edition content."})
        try:
            comparison = _compare_leads(article, lead_texts, None, client)
        except Exception as exc:
            finish({"article": article, "mode": mode, "editions_compared": editions,
                    "lead_chars": {lang: len(text) for lang, text in lead_texts.items()},
                    "divergences": [], "error": str(exc),
                    "summary": "LLM comparison failed; no framing result was produced."})
            raise

    # 6. LLM divergence comparison
    divergences = comparison.get("divergences") or []
    print(f"  divergences: {len(divergences)} ({sum(1 for d in divergences if d.get('verdict') == 'contradict')} contradict)")

    # 7. Write findings
    out = {
        "article": article,
        "category": category,
        "mode": mode,
        "pivot_window": pivot_window,
        "editions_compared": editions,
        "lead_chars": {lang: len(text) for lang, text in lead_texts.items()},
        "snapshots": snapshots,
        "divergences": divergences,
        "summary": comparison.get("summary", ""),
    }
    return finish(out, compared=True)
