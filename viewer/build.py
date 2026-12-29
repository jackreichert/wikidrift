"""viewer/build.py — static findings-site generator for GitHub Pages.

Reads frozen findings JSON (no tool, no API, no keys) and renders a static site into `docs/`.
Family chrome matches encyclopediae.org (Source Sans, light header, dark footer).

Run:    python viewer/build.py
Deploy: GitHub Pages serves `/docs`; CNAME = wikidrift.encyclopediae.org
"""
import argparse
import datetime as dt
import difflib
import html
import itertools
import json
import pathlib
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

import duckdb
import markdown as _md

from wikidrift import pipeline, trust
from wikidrift.config import (
    ELEVATED,
    MIN_COARSE_SPAN_SECONDS,
    MIN_PAIR_DROP_SHARE,
    unnamed_rewrite_kind,
)
from wikidrift.corpus import Corpus

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIND = ROOT / ".planning" / "spikes" / "data" / "findings"
ARTICLES = ROOT / ".planning" / "spikes" / "data" / "articles"
DATA = pathlib.Path(__file__).resolve().parent / "data"
SITE = ROOT / "docs"
CUSTOM_DOMAIN = "wikidrift.encyclopediae.org"
SITE_ORIGIN = f"https://{CUSTOM_DOMAIN}"
EXCLUDE_ARTICLES = {"Demo Topic"}  # test fixtures — never ship

VIEWER = pathlib.Path(__file__).resolve().parent

# Concise point-of-use microcopy; the linked glossary remains the full definition.
GLOSSARY_TERMS = {
    "persistence-weighted-loss": (
        "persistence-weighted-loss",
        "The share of wording lost, weighted so text that survived more snapshots counts more.",
    ),
    "pwr-mass": (
        "persistence-weighted-loss",
        "The absolute persistence-weighted amount of text lost.",
    ),
    "durable-spine": (
        "durable-spine",
        "The more persistent half of the wording present at the start of a candidate window.",
    ),
    "durable-spine-drop": (
        "durable-spine",
        "The percentage-point decline in durable-spine survival across the whole candidate window.",
    ),
    "rewrite-episode": (
        "rewrite-episode",
        "A bounded window in which established wording was substantially replaced.",
    ),
    "peak-interval": (
        "rewrite-episode",
        "The snapshot interval with the largest persistence-weighted loss in a wider episode.",
    ),
    "coarse-scan": (
        "coarse-exact",
        "A snapshot comparison that finds candidate windows for closer inspection.",
    ),
    "exact-check": (
        "coarse-exact",
        "A revision-level test of whether a candidate window's durable spine collapsed.",
    ),
    "redline": (
        "redline-receipt",
        "A before-and-after view showing wording removed and added.",
    ),
    "receipt": (
        "redline-receipt",
        "A structured record of the evidence inspected, measurements made, and decision reached.",
    ),
    "snapshot": (
        "snapshot-mature-token",
        "An article version selected near a sampling date for interval comparison.",
    ),
    "mature-interval": (
        "snapshot-mature-token",
        "An interval measured after the article has enough tracked text for persistence analysis.",
    ),
    "token": (
        "snapshot-mature-token",
        "One tracked unit of text, usually a word or punctuation mark.",
    ),
}
_GLOSSARY_DESCRIPTION_IDS = itertools.count(1)


def _asset(rel):
    """Read a static template/asset (HTML/CSS/JS) that lives beside build.py, verbatim."""
    return (VIEWER / rel).read_text(encoding="utf-8")


def _md_asset(stem):
    """Compile a Markdown template to HTML. Raw HTML blocks pass through unchanged."""
    text = (VIEWER / f"templates/{stem}.md").read_text(encoding="utf-8")
    return _md.markdown(text, extensions=["extra"])


def _glossary_term(term, label=None):
    """Link a public metric label to its glossary entry with an accessible tooltip."""
    anchor, definition = GLOSSARY_TERMS[term]
    visible_label = label or term.replace("-", " ")
    description_id = f"glossary-description-{next(_GLOSSARY_DESCRIPTION_IDS)}"
    return (
        f'<a class="glossary-term" href="../glossary.html#{anchor}" '
        f'data-tooltip="{esc(definition)}" aria-describedby="{description_id}">'
        f'{esc(visible_label)}</a>'
        f'<span class="sr-only" id="{description_id}">{esc(definition)}</span>'
    )

# Editor tints for the (opt-in) blame overlay — light backgrounds, dark text (AA-safe).
BLAME_PALETTE = ["#f6dede", "#dde6f4", "#dfeede", "#f4eccf", "#e7ddf2", "#d5ecec",
                 "#f4e2cf", "#e4e4e6", "#efdde8", "#dcecdf"]
VCLASS = {"contradict": "c", "differ": "d", "agree": "a", "insufficient": "i"}

# Short section intros (article pages). No glossary required — explain in place.
WHAT = {
    "diff": 'The biggest overhaul windows in the English article. Open one to read what was removed '
            'and what replaced it. A large rewrite means the text changed a lot — not that someone '
            'did something wrong.',
    "blame": 'Who introduced each part of the current opening paragraph. Each color is one Wikipedia account.',
    "sources": 'How the article\'s own footnotes changed across the rewrite: which websites and books '
               'were cited more or less. We only show the mix — we do <b>not</b> rate sources as good or bad.',
    "lexical": 'Words that became more common or less common between the compared versions. Handy for '
               'noticing a shift in topic or tone — not a score of bias.',
    "ideas": 'Ideas extracted from the two ends of a window. Grouping can miss or merge a claim. '
             'The score is not importance, and the layer does not decide what the change means.',
    "framing": 'How the opening of the article presents the topic in different languages. '
               'Disagreement is a reason to read carefully, not a final answer.',
    "facts": 'Simple factual questions checked in several languages. Editions may agree, differ, '
             'contradict, or not say enough to tell. That is not a claim about who is right.',
    "stance": 'How each language\'s opening treats the subject: more critical, neutral, or sympathetic. '
              'Click a cell to see the short quote that drove the label.',
}
# Topic grouping for the index filter.
CATEGORY = {
    # Israel–Palestine / Jewish-history thesis cluster
    "Zionism": "Israel–Palestine", "Nakba": "Israel–Palestine", "Hamas": "Israel–Palestine",
    "Israeli–Palestinian conflict": "Israel–Palestine", "Palestinian political violence": "Israel–Palestine",
    "Gaza war": "Israel–Palestine", "Gaza genocide": "Israel–Palestine", "Palestine": "Israel–Palestine",
    "UNRWA": "Israel–Palestine", "Anti-Zionism": "Israel–Palestine", "History of Zionism": "Israel–Palestine",
    "Racial conceptions of Jewish identity in Zionism": "Israel–Palestine",
    "Genetic studies of Jews": "Israel–Palestine", "Bar Kokhba Revolt": "Israel–Palestine",
    "Rafah offensive": "Israel–Palestine",
    # Holocaust in Poland
    "Warsaw concentration camp": "Holocaust in Poland", "Jedwabne pogrom": "Holocaust in Poland",
    "Naliboki massacre": "Holocaust in Poland",
    "Rescue of Jews by Poles during the Holocaust": "Holocaust in Poland",
    "Collaboration in German-occupied Poland": "Holocaust in Poland",
    # Political figures, parties, ideology, and territorial conflicts
    "Xi Jinping": "Politics & ideology", "Ilhan Omar": "Politics & ideology",
    "Elizabeth Warren": "Politics & ideology",
    "Democratic Party (United States)": "Politics & ideology",
    "Republican Party (United States)": "Politics & ideology",
    "Democratic Socialists of America": "Politics & ideology",
    "Socialism": "Politics & ideology", "Capitalism": "Politics & ideology",
    "Fascism and ideology": "Politics & ideology",
    "United Nations General Assembly observers": "Politics & ideology",
    "Genocide of indigenous peoples": "Politics & ideology",
    "Ted Cruz": "Politics & ideology", "Marjorie Taylor Greene": "Politics & ideology",
    "Boris Johnson": "Politics & ideology", "Jeremy Corbyn": "Politics & ideology",
    "Narendra Modi": "Politics & ideology", "Rahul Gandhi": "Politics & ideology",
    "Jair Bolsonaro": "Politics & ideology", "Luiz Inácio Lula da Silva": "Politics & ideology",
    "Russo-Ukrainian war (2022–present)": "Politics & ideology",
    "Kashmir conflict": "Politics & ideology",
    "Nagorno-Karabakh conflict": "Politics & ideology",
    "The Troubles": "Politics & ideology",
    "Western Sahara conflict": "Politics & ideology",
    "Christopher Columbus": "Politics & ideology", "Winston Churchill": "Politics & ideology",
    "Che Guevara": "Politics & ideology", "Holodomor": "Politics & ideology",
    # Contested religion / industry / public-health (same filter chip as Abortion / Climate)
    "Abortion": "Cross-domain", "Climate change": "Cross-domain",
    "Catholic Church": "Cross-domain", "Islam": "Cross-domain",
    "Scientology": "Cross-domain", "Falun Gong": "Cross-domain",
    "Tesla, Inc.": "Cross-domain", "ExxonMobil": "Cross-domain", "Purdue Pharma": "Cross-domain",
    "COVID-19 lab leak theory": "Cross-domain",
    "Genetically modified food controversies": "Cross-domain",
    "Nuclear power debate": "Cross-domain",
    # Quiet controls (+ Ainu kept as Other to match prior LLM cache)
    "Photosynthesis": "Science (control)", "Water": "Science (control)", "Chess": "Science (control)",
    "Brontosaurus": "Science (control)",
    "Mitochondria": "Science (control)", "Jupiter": "Science (control)",
    "Violin": "Science (control)", "Pythagorean theorem": "Science (control)",
    "Ainu people": "Other",
}
DEFAULT_CATEGORY = "Other"
CATEGORY_CACHE = FIND / "topic_categories.json"
CATEGORY_OPTIONS = [
    "Israel–Palestine",
    "Holocaust in Poland",
    "Politics & ideology",
    "Science (control)",
    "Cross-domain",
    "Other",
]


def _category_for(article, categories):
    return categories.get(article, DEFAULT_CATEGORY)


def _load_category_cache(path):
    data = load(path) if path else None
    if not isinstance(data, dict):
        return {}
    cats = data.get("categories")
    if not isinstance(cats, dict):
        return {}
    out = {}
    for k, v in cats.items():
        if isinstance(k, str) and isinstance(v, str) and v in CATEGORY_OPTIONS:
            out[k] = v
    return out


def _save_category_cache(path, categories):
    payload = {"version": 1, "categories": dict(sorted(categories.items()))}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _llm_category_client(provider=None, model=None, base_url=None):
    from wikidrift import llm as llm_backend
    return llm_backend.make_client(provider=provider, model=model, base_url=base_url)


def _llm_categorize_topic(client, article):
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["category"],
        "properties": {
            "category": {"type": "string", "enum": CATEGORY_OPTIONS}
        },
    }
    prompt = (
        "Classify this Wikipedia topic title into one category for website filtering. "
        "Return JSON only.\n"
        f"Topic: {article}\n"
        f"Allowed categories: {', '.join(CATEGORY_OPTIONS)}\n"
        "Use 'Other' when uncertain."
    )
    return client.complete_json(schema, prompt, max_tokens=128)["category"]


def resolve_categories(articles, use_llm=False, refresh=False, cache_path=CATEGORY_CACHE,
                       provider=None, model=None, base_url=None):
    categories = {a: CATEGORY.get(a, DEFAULT_CATEGORY) for a in articles}
    if not use_llm:
        return categories

    cache = _load_category_cache(cache_path)
    uncategorized = [article for article in articles if article not in CATEGORY]
    categories.update({article: cache[article] for article in uncategorized if article in cache})
    needed = [article for article in uncategorized if refresh or article not in cache]
    if not needed:
        return categories

    client = _llm_category_client(provider=provider, model=model, base_url=base_url)
    for article in needed:
        try:
            cat = _llm_categorize_topic(client, article)
        except Exception as e:  # noqa: BLE001
            print(f"category fallback [{article}]: {e}")
            cat = CATEGORY.get(article, DEFAULT_CATEGORY)
        categories[article] = cat
        cache[article] = cat
    _save_category_cache(cache_path, cache)
    return categories


def load(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def esc(s):
    return html.escape(str(s))


def slugify(a):
    # Collapse path separators (subpage titles, or a crafted 'article' field in a findings file) so a page
    # can't be written outside docs/article/ (CWE-22). Mirrors wikidrift.config.slugify.
    return a.replace(" ", "_").replace("/", "_").replace("\\", "_")


# ---- load all findings ------------------------------------------------------
@dataclass
class Findings:
    """All findings the site renders, keyed by article. One object instead of a positional 10-tuple, so
    adding a findings kind is one field here + one accessor in article_page — not an edit to a tuple and
    an 11-arg signature at three call sites (where a swapped pair would silently render the wrong tab)."""
    receipts: dict = field(default_factory=dict)
    stances: dict = field(default_factory=dict)
    factchecks: dict = field(default_factory=lambda: {})
    diver: dict = field(default_factory=lambda: {"static": {}, "pivot_relative": {}})
    mscore: dict = field(default_factory=dict)
    diffs: dict = field(default_factory=dict)
    blames: dict = field(default_factory=dict)
    pivots: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    lexical: dict = field(default_factory=dict)
    ideas: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)
    framings: dict = field(default_factory=dict)
    confirmations: dict = field(default_factory=dict)
    rewrite_status: dict = field(default_factory=dict)
    trust_report: dict = field(default_factory=lambda: {"published": [], "withheld": []})

    l4: dict = field(default_factory=dict)

    def articles(self):
        """Every public article with a renderable finding (excludes test fixtures)."""
        analyzed = {
            article for article, confirmation in self.confirmations.items()
            if confirmation.get("status") in {"confirmed", "not_confirmed"}
        }
        names = (set(self.pivots) | set(self.diffs) | set(self.lexical) | set(self.ideas)
                 | set(self.sources) | set(self.profiles) | analyzed)
        return sorted(a for a in names if a not in EXCLUDE_ARTICLES)


def _finding_dirs():
    """Return legacy findings first so current article shards take precedence."""
    directories = [FIND]
    if ARTICLES.exists():
        directories.extend(
            article_dir / "findings"
            for article_dir in sorted(ARTICLES.iterdir())
            if article_dir.is_dir() and article_dir.name != "_shared"
        )
    return [directory for directory in directories if directory.exists()]


def _artifact_trust(directory, article, finding, artifact_kind):
    database = directory.parent / "provenance.duckdb"
    if not database.is_file():
        return trust.resolve_artifact_trust(None, article, finding, artifact_kind)
    try:
        con = duckdb.connect(str(database), read_only=True)
        try:
            return trust.resolve_artifact_trust(con, article, finding, artifact_kind)
        finally:
            con.close()
    except (duckdb.Error, OSError) as exc:
        return {
            "status": "withheld",
            "reason": f"trust evidence is unavailable: {type(exc).__name__}",
            "endpoint_policy_version": None,
        }


def _record_trust(report, finding_path, article, artifact_kind, decision):
    bucket = "published" if decision["status"] == "published" else "withheld"
    report[bucket].append({
        "article": article,
        "artifact_kind": artifact_kind,
        "path": finding_path.name,
        **decision,
    })


def _load_article_findings(directories, suffix, trust_report=None):
    findings = {}
    for directory in directories:
        for finding_path in directory.glob(f"*.{suffix}.json"):
            finding = load(finding_path)
            article = finding.get("article") if isinstance(finding, dict) else None
            if article and article not in EXCLUDE_ARTICLES:
                if trust_report is not None:
                    decision = _artifact_trust(directory, article, finding, suffix)
                    _record_trust(trust_report, finding_path, article, suffix, decision)
                    if decision["status"] != "published":
                        continue
                findings[article] = finding
    return findings


def _load_confirmations(directories, trust_report):
    """Load confirmations, checking freshness when the corresponding local corpus is available."""
    confirmations = {}
    for directory in directories:
        for finding_path in directory.glob("*.l1-confirmation.json"):
            confirmation = load(finding_path)
            article = confirmation.get("article") if isinstance(confirmation, dict) else None
            if not article or article in EXCLUDE_ARTICLES:
                continue
            decision = _artifact_trust(directory, article, confirmation, "l1-confirmation")
            _record_trust(trust_report, finding_path, article, "l1-confirmation", decision)
            if decision["status"] != "published":
                reason = (
                    "stale exact confirmation"
                    if decision["status"] == "stale"
                    else f"artifact withheld: {decision['reason']}"
                )
                confirmations[article] = {
                    **confirmation,
                    "status": "unavailable",
                    "reason": reason,
                    "trust_status": decision["status"],
                    "confirmed_episodes": [],
                }
                continue
            database = directory.parent / "provenance.duckdb"
            if database.is_file():
                try:
                    con = duckdb.connect(str(database), read_only=True)
                    try:
                        horizon = Corpus(con).latest_snapshot(article)
                    finally:
                        con.close()
                    is_fresh = pipeline.confirmation_is_fresh(confirmation, horizon)
                except (duckdb.Error, OSError):
                    is_fresh = False
                if not is_fresh:
                    confirmation = {
                        **confirmation,
                        "status": "unavailable",
                        "reason": "stale exact confirmation",
                        "confirmed_episodes": [],
                    }
            confirmations[article] = confirmation
    return confirmations


def gather():
    finding_dirs = _finding_dirs()
    trust_report = {"published": [], "withheld": []}
    receipts = _load_article_findings(finding_dirs, "receipts")
    stances = _load_article_findings(finding_dirs, "stance", trust_report)
    sources = _load_article_findings(finding_dirs, "sources")
    lexical = _load_article_findings(finding_dirs, "lexical", trust_report)
    # Ideas are an optional reading. A missing file is "not run", not a withheld finding.
    ideas = _load_article_findings(finding_dirs, "ideas")
    profiles = _load_article_findings(finding_dirs, "profile")
    framings = _load_article_findings(finding_dirs, "framing")
    confirmations = _load_confirmations(finding_dirs, trust_report)
    factchecks = {}
    for directory in finding_dirs:
        for finding_path in directory.glob("*.factcheck.json"):
            finding = load(finding_path)
            article = finding.get("article") if isinstance(finding, dict) else None
            if article and article not in EXCLUDE_ARTICLES:
                label = "now" if not finding.get("asof") else finding["asof"][:10]
                factchecks.setdefault(article, {})[label] = finding
    diver = {"static": {}, "pivot_relative": {}}
    mscore, l4map = {}, {}
    if FIND.exists():
        fdiv = load(FIND / "divergence.json") or {}
        for k, v in (fdiv.get("static") or {}).items():
            if k not in EXCLUDE_ARTICLES:
                diver["static"][k] = v
        for k, v in (fdiv.get("pivot_relative") or {}).items():
            if k not in EXCLUDE_ARTICLES:
                diver["pivot_relative"][k] = v
        raw_m = load(FIND / "mscore.json") or {}
        mscore.update({k: v for k, v in raw_m.items() if k not in EXCLUDE_ARTICLES})
        l4raw = load(FIND / "l4_discovery.json") or {}
        seed = l4raw.get("seed")

        def _l4_title(item):
            if isinstance(item, str):
                return item
            if isinstance(item, dict):
                return item.get("article") or item.get("title") or item.get("candidate")
            return None

        for x in l4raw.get("retrofit_leads") or []:
            t = _l4_title(x)
            if t and t not in EXCLUDE_ARTICLES:
                l4map[t] = {"seed": seed, "class": "retrofit lead"}
        for x in l4raw.get("born_in_contested") or []:
            t = _l4_title(x)
            if t and t not in EXCLUDE_ARTICLES:
                l4map.setdefault(t, {"seed": seed, "class": "born-in-contested"})
        for row in l4raw.get("retest") or []:
            if not isinstance(row, dict):
                continue
            t = _l4_title(row)
            if t and t not in EXCLUDE_ARTICLES:
                l4map.setdefault(t, {"seed": seed, "class": row.get("class") or row.get("label") or "L4 candidate"})
    diffs, blames, pivots = {}, {}, {}
    rewrite_status = load(DATA / "rewrite_status.json") or {}
    if DATA.exists():
        for f in DATA.glob("*.diff.json"):
            d = load(f)
            if d:
                diffs[d["article"]] = d
        for f in DATA.glob("*.blame.json"):
            d = load(f)
            if d:
                blames[d["article"]] = d
        for f in DATA.glob("*.pivots.json"):
            d = load(f)
            if d:
                pivots[d["article"]] = d
    return Findings(receipts=receipts, stances=stances, factchecks=factchecks, diver=diver, mscore=mscore,
                    diffs=diffs, blames=blames, pivots=pivots, sources=sources, lexical=lexical,
                    ideas=ideas,
                    profiles=profiles, framings=framings, confirmations=confirmations,
                    rewrite_status=rewrite_status, trust_report=trust_report, l4=l4map)


# ---- shared fragments -------------------------------------------------------
def oldid(lang, revid):
    # esc() both fields: lang/revid are structural (a Wikidata site code + an int) in normal runs, but a
    # findings file is the same untrusted-input boundary as the content fields, so don't skip escaping here.
    return f"https://{esc(lang)}.wikipedia.org/w/index.php?oldid={esc(revid)}"


def _version_records(rec, framing):
    """Return versions aligned with the newest completed cross-language comparison.

    Temporal framing supplies exact before/after snapshots. Static framing has no revision receipts,
    so its language list filters the older receipt artifact when one exists.
    """
    rec = rec or {}
    framing = framing or {}
    editions = framing.get("editions_compared") or []
    snapshots = framing.get("snapshots") or {}
    if _framing_result_available(framing) and snapshots and editions:
        records = []
        for lang in editions:
            for phase in ("before", "after"):
                version = (snapshots.get(phase) or {}).get(lang)
                if version and version.get("revid"):
                    records.append((lang, phase, version))
        if records:
            return records

    current_langs = set(editions) if _framing_result_available(framing) and editions else None
    return [
        (lang, None, version)
        for lang, version in rec.get("editions", {}).items()
        if version.get("present") and version.get("revid") and (current_langs is None or lang in current_langs)
    ]


def receipts_section(rec, framing=None):
    rec = rec or {}
    rows = []
    for lang, phase, e in _version_records(rec, framing):
        link = (
            f'<a href="{oldid(lang, e["revid"])}" target="_blank" rel="noopener">'
            f'open version {esc(e["revid"])}</a>'
        )
        text_length = e.get("prose_chars")
        if text_length is None:
            text_length = len(e.get("lead") or "")
        rows.append(
            f"<tr><td><b>{esc(lang)}</b></td><td>{esc(phase or 'saved')}</td>"
            f"<td>{esc(e.get('title', ''))}</td>"
            f"<td>{link}</td><td>{esc(e.get('timestamp', ''))}</td>"
            f"<td>{text_length:,}</td></tr>"
        )
    qid = rec.get("qid")
    wikidata = (
        ' Wikidata item: <a href="https://www.wikidata.org/wiki/' + esc(qid) + '" target="_blank" '
        f'rel="noopener">{esc(qid)}</a>.'
        if qid else ""
    )
    return (
        '<h2>Versions we used</h2>'
        '<p class="lead">These are the exact public Wikipedia versions behind the checks on this page. '
        f'Open any link to read the original.{wikidata}</p>'
        '<div class="tablewrap"><table><thead><tr>'
        '<th scope="col">language</th><th scope="col">comparison point</th>'
        '<th scope="col">article title</th>'
        '<th scope="col">version</th><th scope="col">when</th>'
        '<th scope="col">text used (chars)</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>'
    )


def fact_section(article, fcs):
    if not fcs:
        return ""
    episode_records = [
        episode
        for finding in fcs.values()
        if isinstance(finding, dict)
        for episode in (finding.get("episodes") or [])
    ]
    if episode_records:
        return _episode_analysis_section(
            episode_records,
            "facts",
            lambda episode: _fact_results({(episode.get("asof") or "unknown")[:10]: episode}),
        )
    return _fact_results(fcs)


def _fact_results(fcs):
    """Render one or more legacy dated fact-check results."""
    times = sorted(fcs, key=lambda t: (t == "now", t))  # dated first, 'now' last
    first = fcs[times[0]]
    adj0 = (first.get("claim") or {}).get("adjudication") or []
    if not adj0:
        return ""
    order = [q["question"] for q in adj0]
    verdict_by = {
        t: {q["question"]: q for q in ((fcs[t].get("claim") or {}).get("adjudication") or [])}
        for t in times
    }
    sev = {"contradict": 3, "differ": 2, "insufficient": 1, "agree": 0}
    # Plain summary counts (latest snapshot)
    latest = times[-1]
    counts = Counter((verdict_by[latest].get(q) or {}).get("verdict", "insufficient") for q in order)
    v_plain = {
        "agree": "agree",
        "differ": "differ",
        "contradict": "contradict",
        "insufficient": "not enough said",
    }
    summary = (
        f'<p class="brief-sum">On the latest check, <b>{len(order)}</b> questions produced: '
        f'{counts.get("contradict", 0)} contradict · {counts.get("differ", 0)} compatible difference · '
        f'{counts.get("agree", 0)} agree · {counts.get("insufficient", 0)} not enough said.</p>'
    )
    thead = "".join(
        f'<th scope="col">{esc("today" if t == "now" else t)}</th>' for t in times
    )
    rows = []
    for q in order:
        cells = []
        for t in times:
            a = verdict_by[t].get(q)
            if a:
                v = a["verdict"]
                label = v_plain.get(v, v)
                if v == "agree":
                    cells.append(f'<td class="muted" style="font-size:.82rem">{esc(label)}</td>')
                else:
                    cells.append(
                        f'<td><span class="badge v-{VCLASS.get(v, "i")}">{esc(label)}</span></td>'
                    )
            else:
                cells.append("<td>—</td>")
        worst = max(
            (verdict_by[t][q] for t in times if q in verdict_by[t]),
            key=lambda a: sev.get(a["verdict"], 0),
            default=None,
        )
        note = (worst or {}).get("note", "")
        rows.append(
            f'<tr><th scope="row">{esc(q)}</th>{"".join(cells)}</tr>'
            f'<tr class="noterow"><td colspan="{len(times) + 1}" class="muted">{esc(note)}</td></tr>'
        )
    dating = _analysis_dating(first)
    return (
        f'<h2>Do the languages agree on basic facts?</h2>'
        f'<p class="lead">{WHAT["facts"]}</p>{dating}{summary}'
        f'<div class="tablewrap"><table class="grid"><thead><tr><th scope="col">question</th>{thead}</tr>'
        f'</thead><tbody>{"".join(rows)}</tbody></table></div>'
        '<p class="muted">These checks are starting points for a reader. They do not decide who is right.</p>'
    )


_EPISODE_TITLES = {
    "lexical": "Which words grew or shrank?",
    "ideas": "Which ideas changed?",
    "sources": "How the footnotes changed",
    "framing": "How did language editions frame this event?",
    "facts": "Do the languages agree on basic facts?",
}


def _episode_analysis_section(records, layer, render):
    """Render plural event results chronologically with synchronized visible controls."""
    if not records:
        return ""

    def chronological_key(record):
        window = record.get("episode_window")
        window = window if isinstance(window, dict) else {}
        timestamp = (
            window.get("start")
            or window.get("before_timestamp")
            or window.get("after_timestamp")
            or window.get("end")
        )
        return (timestamp is None, timestamp or "")

    records = sorted(records, key=chronological_key)

    def render_record(record):
        if record.get("analysis_status") != "unavailable":
            return render(record)
        title = _EPISODE_TITLES.get(layer, f"{layer.title()} analysis")
        return (
            f'<h2>{esc(title)}</h2>'
            f'<p class="episode-unavailable">Analysis unavailable for this event: '
            f'{esc(record.get("reason") or "no evidence was returned")}.</p>'
        )

    if len(records) == 1:
        return render_record(records[0])

    controls = []
    views = []
    seen_episode_ids = set()
    for index, record in enumerate(records):
        window = record.get("episode_window")
        window = window if isinstance(window, dict) else {}
        before_revid = window.get("before_revid")
        after_revid = window.get("after_revid")
        episode_id = record.get("episode_id")
        if not episode_id:
            episode_id = (
                f"{before_revid}-{after_revid}"
                if before_revid is not None and after_revid is not None
                else f"{layer}-event-{index + 1}"
            )
        if episode_id in seen_episode_ids:
            episode_id = f"{layer}-event-{index + 1}"
        seen_episode_ids.add(episode_id)
        start = window.get("start")
        end = window.get("end")
        timestamp = window.get("after_timestamp") or ""
        date = (
            f"{start} → {end}"
            if start and end
            else timestamp[:10] or end or f"Event {index + 1}"
        )
        # Window dates name the durable rewrite. Revision ids are only a fallback
        # when the receipt has no window.
        revisions = (
            ""
            if start and end
            else f" · rev {before_revid} → {after_revid}"
            if before_revid is not None and after_revid is not None else ""
        )
        unavailable = record.get("analysis_status") == "unavailable"
        state = '<span class="episode-state">Unavailable</span>' if unavailable else ""
        control_id = f"episode-{layer}-{index + 1}"
        view_id = f"episode-view-{layer}-{index + 1}"
        controls.append(
            f'<input class="episode-radio" type="radio" name="episode-{layer}" '
            f'id="{control_id}" value="{esc(episode_id)}" data-episode-control '
            f'aria-controls="{view_id}"{" checked" if index == 0 else ""}>'
            f'<label class="episode-option" for="{control_id}">'
            f'<span class="episode-number">Event {index + 1}</span>'
            f'{state}<span class="episode-date">{esc(date + revisions)}</span></label>'
        )
        content = render_record(record)
        views.append(
            f'<section class="episode-view" id="{view_id}" '
            f'data-episode-view="{esc(episode_id)}"'
            f'{"" if index == 0 else " hidden"}>{content}</section>'
        )
    return (
        f'<fieldset class="episode-switcher" role="radiogroup" '
        f'data-episode-switcher data-episode-layer="{layer}">'
        '<legend>Confirmed window</legend>'
        f'<div class="episode-options">{"".join(controls)}</div>'
        '<span class="episode-count" data-episode-status aria-live="polite">'
        f'Event 1 of {len(records)}</span></fieldset>'
        f'{"".join(views)}'
    )


def mscore_section(article, mscore):
    m = mscore.get(article)
    if not m:
        return ""
    rpr = m.get("refined_per_rev", 0)
    contested = rpr >= 5
    cls = "warn" if contested else "ok"
    if contested:
        read = (
            "Editors spent a lot of energy undoing each other’s work (lots of reverts). "
            "A loud fight does not prove anyone is biased."
        )
        label = "lots of edit fighting"
    else:
        read = (
            "The page was not dominated by back-and-forth undoing. "
            "A quiet rewrite can still matter — it just means few people fought it on the page."
        )
        label = "little edit fighting"
    try:
        revs = f'{m["raw"]["revs"]:,}'
    except (KeyError, TypeError):
        revs = "—"
    return (
        f'<div class="signal-card {"hot" if contested else "cool"}">'
        f'<div class="signal-label">How much did editors fight over it?</div>'
        f'<div class="signal-value"><span class="pill {cls}">{esc(label)}</span></div>'
        f'<p class="signal-note">{esc(read)} '
        f'<span class="muted">About {revs} recorded revisions in the measure.</span></p></div>'
    )


# ---- diff (compact, authored) ----------------------------------------------
def _sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def _author_of(text, wmap):
    if not wmap:
        return None
    eds = [wmap[w] for w in re.findall(r"[a-z]{3,}", text.lower()) if w in wmap]
    return Counter(eds).most_common(1)[0][0] if eds else None


def redline(before_text, after_text, wa=None, wb=None):
    """In-context 'tracked changes' over stripped PROSE — reads like the article. Deletions struck,
    insertions highlighted and colored by the editor who added them (best-match, not per-token)."""
    b, a = _sentences(before_text), _sentences(after_text)
    sm = difflib.SequenceMatcher(None, b, a, autojunk=False)
    colors, parts = {}, []

    def col(who):
        if not who or who == "?":
            return None
        colors.setdefault(who, BLAME_PALETTE[len(colors) % len(BLAME_PALETTE)])
        return colors[who]

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            parts.append(f'<span class="eq">{esc(" ".join(b[i1:i2]))} </span>')
            continue
        if i2 > i1:
            who = _author_of(" ".join(b[i1:i2]), wb)
            tt = f' title="was written by {esc(who)}"' if who else ""
            parts.append(f'<del{tt}>{esc(" ".join(b[i1:i2]))}</del> ')
        if j2 > j1:
            who = _author_of(" ".join(a[j1:j2]), wa)
            c = col(who)
            st = f' style="--au:{c}"' if c else ""
            tt = f' title="added by {esc(who)}"' if who else ""
            parts.append(f'<ins{st}{tt}>{esc(" ".join(a[j1:j2]))}</ins> ')
    legend = ""
    if colors:
        chips = " ".join(
            f'<span class="chip" style="background:{c}">{esc(n)}</span>'
            for n, c in list(colors.items())[:12]
        )
        legend = (
            f'<p class="legend">Highlight colors show which account likely added that new text: {chips}</p>'
        )
    return f'<div class="redline">{"".join(parts)}</div>{legend}'


def _text_chunks(before, after, cap=800):
    b, a = _sentences(before), _sentences(after)
    sm = difflib.SequenceMatcher(None, b, a, autojunk=False)
    out, n = [], 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if n >= cap:
            out.append({"t": "trunc"})
            break
        out.append({"t": tag, "rem": " ".join(b[i1:i2]), "add": " ".join(a[j1:j2])})
        n += 1
    return out


def diff_rows(chunks, lbl_b="before", lbl_a="after"):
    rows = [f'<div class="drow head"><div class="dl">{esc(lbl_b)}</div><div class="dr">{esc(lbl_a)}</div></div>']
    for c in chunks:
        t = c.get("t")
        if t == "equal":
            continue
        if t == "trunc":
            rows.append(
                '<div class="drow"><div class="dfull muted">This was a near-total rewrite — most of the '
                'article changed, so only the first several hundred changes are shown here. Open the full '
                'Wikipedia versions from the <b>Versions</b> tab to read everything.</div></div>'
            )
            continue
        rem, add = c.get("rem", ""), c.get("add", "")
        left = f'<div class="dl del"><span class="mk">−</span>{esc(rem)}</div>' if rem else '<div class="dl empty"></div>'
        right = f'<div class="dr add"><span class="mk">+</span>{esc(add)}</div>' if add else '<div class="dr empty"></div>'
        rows.append(f'<div class="drow">{left}{right}</div>')
    if len(rows) == 1:
        rows.append('<div class="drow"><div class="dfull muted">No prose-level changes at this point.</div></div>')
    return f'<div class="authdiff" role="table" aria-label="before and after, side by side">{"".join(rows)}</div>'


def diff_section(diff):
    return (
        f'<h2>What changed</h2><p class="lead">{WHAT["diff"]}</p>'
        f'<p class="muted"><del>Struck-out text</del> was removed · <ins>highlighted text</ins> was added · '
        f'{esc(diff["before"]["date"])} compared with today.</p>'
        + redline(diff["before"]["text"], diff["after"]["text"])
    )


def _carried_label(pivot):
    carried = pivot.get("carried_over")
    if not isinstance(carried, dict):
        return ""
    return f" · {_last_analysed_phrase(_stamp_date(carried.get('analysed_at')))}"


def _pivot_links(pv, slug):
    pivs = pv.get("pivots") or []
    items = []
    for i, p in enumerate(pivs):
        pct = p.get("peak_pct")
        if pct is not None:
            pct_s = _pwr_read(pct)
        else:
            pct_s = "high persistence-weighted loss"
        items.append(
            f'<li><a class="pv-link" href="{slug}.p{i}.html">'
            f'<span><b>{esc(p["start"])} → {esc(p["end"])}</b>'
            f'<span class="muted"> · {esc(pct_s)}{esc(_carried_label(p))}</span></span>'
            f'<span class="f-go" aria-hidden="true">→</span></a></li>'
        )
    return "".join(items)


def render_pivots(pv, slug):
    pivs = pv.get("pivots") or []
    n = len(pivs)
    return (
        f'<h2>Which candidate rewrite windows stood out?</h2>'
        f'<p class="lead">{WHAT["diff"]}</p>'
        f'{_analysed_stamp(pv)}'
        f'<p class="brief-sum">The coarse PWR scan found <b>{n}</b> candidate window{"s" if n != 1 else ""}. '
        f'Open one to read the old wording next to the new wording.</p>'
        f'<ul class="pvlinks">{_pivot_links(pv, slug)}</ul>'
    )


def _pivot_page_dating(pivot, pv, retained):
    carried = pivot.get("carried_over")
    if isinstance(carried, dict):
        return _retained_notice({
            "date": _stamp_date(carried.get("analysed_at")),
            "reason": carried.get("reason") or "no reason was recorded",
        })
    if retained:
        return _retained_notice(retained)
    return _analysed_stamp({"analysed_at": pivot.get("analysed_at") or (pv or {}).get("analysed_at")})


def _record_display_status(record, fallback):
    """Map a receipt to the redline title. Endpoint pairs stay confirmed, with their own label."""
    kind = unnamed_rewrite_kind(record)
    if kind == "spread":
        return "confirmed_distributed"
    if kind == "too_short":
        return "confirmed_unnamed"
    decision = record.get("decision") or record.get("status")
    if kind == "endpoints" and decision in {None, "confirmed"}:
        return "confirmed_endpoints"
    return decision or fallback


def _pivot_display_status(pivot, confirmation):
    """Prefer the current receipt when a saved redline still says the window was rejected."""
    window = (pivot.get("start"), pivot.get("end"))
    if confirmation and confirmation.get("status") != "unavailable":
        for candidate in confirmation.get("evaluated_candidates") or []:
            if (candidate.get("candidate_start"), candidate.get("candidate_end")) == window:
                return _record_display_status(candidate, _pivot_status(pivot))
        for episode in _display_episodes(confirmation):
            if (episode.get("candidate_start"), episode.get("candidate_end")) == window:
                return _record_display_status(episode, _pivot_status(pivot))
    return _record_display_status(pivot, _pivot_status(pivot))


def pivot_page(article, p, i, pv=None, retained=None, confirmation=None):
    slug = slugify(article)
    status = _pivot_display_status(p, confirmation)
    title = {
        "confirmed": "Confirmed candidate redline",
        "confirmed_distributed": "Confirmed rewrite, spread across the window",
        "confirmed_unnamed": "Confirmed rewrite; the sharpest edit is too short to name",
        "confirmed_endpoints": "Confirmed rewrite, compared at the two ends",
        "rejected": "Rejected candidate redline",
    }.get(status, "Candidate redline")
    exact_status = {
        "confirmed": "Exact checking confirmed a rewrite within this broad window",
        "confirmed_distributed": (
            "Exact checking confirmed a rewrite spread across this window. "
            "No single edit carries enough of the drop to be the event"
        ),
        "confirmed_unnamed": (
            "Exact checking confirmed a rewrite in this window. "
            "The sharpest edit is shorter than five minutes, so it is not named as the event"
        ),
        "confirmed_endpoints": (
            "Exact checking compared the two ends of this window. That comparison is not one edit"
        ),
        "rejected": "Exact checking rejected this candidate",
    }.get(status, "Exact decision unavailable")
    body = (
        f'<div class="page-intro"><p class="kicker"><a href="{slug}.html">← {esc(article)}</a></p>'
        f'<h1>{title} · {esc(p["start"])} → {esc(p["end"])}</h1>'
        f'<p class="summary">The {_glossary_term("peak-interval")} measured '
        f'{_pwr_read(p.get("peak_pct"))}. '
        f'Read it like tracked changes: <del>struck-out text</del> was removed; '
        f'<ins>highlighted text</ins> was added (color hints which account added it).</p>'
        f'<p class="disclaimer">{exact_status}. This is the coarse candidate window, not the exact event pair. '
        f'Something to inspect — not a finished judgment.</p>'
        f'{_pivot_page_dating(p, pv, retained)}</div>'
        f'<div class="workspace">'
        + redline(p["before_text"], p["after_text"], p.get("authors_after"), p.get("authors_before"))
        + '</div>'
    )
    return render_page(
        title=f"{article} rewrite {p['start']} — WikiDrift",
        body=body, root="../", path=f"article/{slug}.p{i}.html",
        description=f"Before and after text for {article} ({p['start']} → {p['end']}).",
        active="findings",
    )


def blame_section(blame):
    editors = list(dict.fromkeys(s["editor"] for s in blame["spans"]))
    colors = {e: BLAME_PALETTE[i % len(BLAME_PALETTE)] for i, e in enumerate(editors)}
    spans = "".join(
        f'<span class="bl" style="background:{colors[s["editor"]]}" '
        f'title="{esc(s["editor"])} · {esc(s["o_time"])}">{esc(s["text"])} </span>' for s in blame["spans"])
    cnt = Counter(s["editor"] for s in blame["spans"])
    legend = " ".join(f'<span class="chip" style="background:{colors[e]}">{esc(e)} ({n})</span>'
                      for e, n in cnt.most_common(8))
    return (f'<h2>Who wrote the opening</h2><p class="lead">{WHAT["blame"]}</p>'
            f'<p class="muted">Colored by the editor who introduced each part (current revision; hover for '
            f'editor + date). Opening section only.</p><div class="blame">{spans}</div><p class="legend">{legend}</p>')


# ---- headline (plain language) ---------------------------------------------
def _fact_counts(fcs):
    """Return the latest fact-check verdict counts without collapsing evidence states."""
    if not fcs:
        return Counter()
    times = sorted(fcs, key=lambda t: (t == "now", t))
    latest = fcs[times[-1]]
    adj = (latest.get("claim") or {}).get("adjudication") or []
    return Counter(q.get("verdict", "insufficient") for q in adj)


def _pivot_status(pivot):
    """Legacy exports came from verdict_dict and are therefore coarse candidates."""
    return pivot.get("status") or "candidate"


def _pwr_read(pct):
    return f"{pct:.0f}% persistence-weighted loss" if pct is not None else "high persistence-weighted loss"


def _fact_read(counts):
    labels = (
        ("contradict", "contradiction", "contradictions"),
        ("differ", "compatible difference", "compatible differences"),
        ("agree", "agree", "agree"),
        ("insufficient", "not enough", "not enough"),
    )
    parts = []
    for key, singular, plural in labels:
        count = counts.get(key, 0)
        if count:
            parts.append(f"{count} {singular if count == 1 else plural}")
    return " · ".join(parts)


def _top_pivot(article, f):
    pivs = (f.pivots.get(article) or {}).get("pivots") or []
    if not pivs:
        return None
    return max(pivs, key=lambda p: int(p.get("pwr_mass") or 0))


def _rewrite_info(article, f):
    """Return rewrite state and reason without inferring a negative result from missing files."""
    confirmation = f.confirmations.get(article) or {}
    status = confirmation.get("status")
    if status == "confirmed":
        return "finding", None
    # TODO(keep-last-good): defer retiring old pivots when a valid new "not_confirmed" lands;
    # for now a not_confirmed receipt still resolves to "none" (no rewrite finding).
    if status == "not_confirmed":
        return "none", None
    if status == "unavailable":
        source_state = confirmation.get("source_state") or {}
        if source_state.get("source_status") == "partial":
            reason = source_state.get("reason") or confirmation.get("reason")
        elif confirmation.get("coarse_verdict") == "SKIP":
            reason = "too few snapshots"
        else:
            reason = confirmation.get("reason")
        return "unavailable", reason
    if article in f.pivots or article in f.diffs:
        return "finding", None
    recorded = f.rewrite_status.get(article)
    if isinstance(recorded, dict) and recorded.get("state") in {"none", "unavailable"}:
        return recorded["state"], recorded.get("reason")
    if isinstance(recorded, str) and recorded in {"none", "unavailable"}:
        return recorded, None
    lexical = f.lexical.get(article) or {}
    span = str(lexical.get("span") or "").lower()
    if lexical.get("pivot") is None and "no l1 pivot" in span:
        return "none", None
    return "unavailable", None


def _healthy_scan(confirmation):
    return (confirmation.get("status") == "not_confirmed"
            and confirmation.get("coarse_verdict") == "HEALTHY"
            and not confirmation.get("evaluated_candidates"))


def _rewrite_state(article, f):
    return _rewrite_info(article, f)[0]


def _stamp_date(stamp):
    return stamp[:10] if isinstance(stamp, str) and stamp else None


def _retained_analysis(article, f):
    """The last good dated pivots kept because a newer run could not replace them, else None.

    The reason comes from the confirmation when it is withheld or stale, otherwise from the
    export's recorded status. Pivots exported before runs were dated read as an unrecorded date.
    """
    pv = f.pivots.get(article) or {}
    if not pv.get("pivots"):
        return None
    confirmation = f.confirmations.get(article) or {}
    recorded = f.rewrite_status.get(article)
    recorded = recorded if isinstance(recorded, dict) else {}
    if confirmation.get("status") == "unavailable":
        reason = _rewrite_info(article, f)[1]
    elif recorded.get("state") == "unavailable":
        reason = recorded.get("reason")
    else:
        return None
    return {
        "date": _stamp_date(pv.get("analysed_at")) or _stamp_date(recorded.get("last_analysed")),
        "reason": reason or "no reason was recorded",
    }


def _last_analysed_phrase(date):
    return f"last analysed {date}" if date else "last analysed on an unrecorded date"


def _retained_notice(retained):
    """Say which analysis is shown and why a newer run did not replace it."""
    return (
        '<p class="coverage-note retained-note"><b>'
        f'{esc(_last_analysed_phrase(retained["date"]).capitalize())}.</b> '
        f'A newer run did not replace it: {esc(retained["reason"])}. '
        'This is the previous result, not a new finding and not a finding that nothing changed.</p>'
    )


def _analysed_stamp(pv):
    date = _stamp_date((pv or {}).get("analysed_at"))
    return f'<p class="coverage-note analysed-stamp">Analysed <b>{esc(date)}</b>.</p>' if date else ""


def _unavailable_rewrite_copy(reason, has_intervals=False):
    if reason and reason.startswith("artifact withheld"):
        detail = reason.partition(":")[2].strip() or "trust requirements were not met"
        lead = (
            "The interval chart below shows measured loss. The exact revision-level verdict"
            if has_intervals else "The exact revision-level verdict"
        )
        return (
            "Exact rewrite verdict is withheld",
            f"{lead} is withheld ({detail}). This is missing receipts, not a finding that no "
            "rewrite occurred and not a confirmation of one.",
        )
    if reason == "too few snapshots":
        return (
            "Too few snapshots for rewrite analysis",
            "The saved token corpus does not contain enough snapshots to run L1 for this article. "
            "This is insufficient coverage, not a finding that no rewrite occurred.",
        )
    if reason == "legacy coarse pivot lacks compatible evidence receipt":
        return (
            "Evidence missing for an older candidate",
            "The older scan identified a possible rewrite, but its evidence record cannot verify the comparison.",
        )
    if reason == "candidate artifact could not be materialized" or (
        reason and reason.startswith("candidate pair could not be materialized:")
    ):
        return (
            "Before-and-after evidence is unavailable",
            "L1 found a candidate interval, but its exact revision text could not be exported. "
            "The candidate should not be interpreted without that evidence.",
        )
    if reason == "stale exact confirmation":
        return (
            "Rewrite analysis needs refresh",
            "The saved exact result does not match the current local corpus or detector thresholds. "
            "It is withheld until refreshed, rather than shown as a current finding.",
        )
    if reason and reason.startswith("loaded ") and reason.endswith(" expected snapshots"):
        return (
            "Rewrite analysis has incomplete source coverage",
            f"The exact rewrite detector {reason} from the public revision history. It withholds "
            "the result rather than treating gaps in readable history as evidence.",
        )
    return (
        "Rewrite analysis is not available",
        "No current rewrite result is available for this article. This is missing coverage, "
        "not a finding that no rewrite occurred.",
    )


def _lex_label(jsd):
    if jsd >= 0.35:
        return "wording changed a lot"
    if jsd >= 0.15:
        return "wording shifted clearly"
    if jsd >= 0.08:
        return "wording shifted a little"
    return None


def _merge_pair_measurement(episode, candidate):
    """Copy pair measurements onto an episode so a saved confirmation can be re-read."""
    merged = dict(episode)
    if not candidate:
        return merged
    for key in (
        "exact_pair_drop", "pair_drop", "durable_spine_drop", "interval_drop",
        "exact_before_timestamp", "exact_after_timestamp", "localisation_failure",
    ):
        if merged.get(key) is None and candidate.get(key) is not None:
            merged[key] = candidate[key]
    if not merged.get("before_timestamp") and candidate.get("exact_before_timestamp"):
        merged["before_timestamp"] = candidate["exact_before_timestamp"]
    if not merged.get("after_timestamp") and candidate.get("exact_after_timestamp"):
        merged["after_timestamp"] = candidate["exact_after_timestamp"]
    return merged


def _present_episode(episode, candidate=None):
    """Apply the display-time naming rule without rewriting the saved receipt."""
    merged = _merge_pair_measurement(episode, candidate)
    if not merged.get("status") and not merged.get("decision"):
        merged["status"] = "confirmed"
    kind = unnamed_rewrite_kind(merged)
    if kind == "spread":
        merged["status"] = "confirmed_distributed"
        merged["localisation_failure"] = merged.get("localisation_failure") or "pair_share"
    elif kind == "too_short":
        merged["status"] = "confirmed_unnamed"
        merged["localisation_failure"] = merged.get("localisation_failure") or "pair_span"
    elif kind == "endpoints":
        merged["naming"] = "endpoints"
    return merged


def _episode_from_candidate(candidate, kind):
    return _present_episode({
        "candidate_start": candidate.get("candidate_start"),
        "candidate_end": candidate.get("candidate_end"),
        "durable_spine_drop": candidate.get("durable_spine_drop"),
        "exact_pair_drop": candidate.get("exact_pair_drop"),
        "pwr_mass": candidate.get("pwr_mass"),
        "peak_pct": candidate.get("peak_pct"),
        "status": "confirmed_distributed" if kind == "spread" else "confirmed_unnamed",
        "localisation_failure": "pair_share" if kind == "spread" else "pair_span",
        "source": candidate.get("source"),
        "before_timestamp": candidate.get("exact_before_timestamp"),
        "after_timestamp": candidate.get("exact_after_timestamp"),
        "exact_before_timestamp": candidate.get("exact_before_timestamp"),
        "exact_after_timestamp": candidate.get("exact_after_timestamp"),
    })


def _display_episodes(confirmation):
    """Confirmed episodes, including unnamed windows saved under the old rejection label.

    A withheld receipt keeps its stored episodes only. Promoting a candidate there would
    publish a verdict the trust check removed. A low share says the rewrite is spread
    across the window. A high share under five minutes confirms the window and does not
    name the edit. Neither case is invented when the pair drop was not measured on a
    receipt that was never confirmed.
    """
    if not confirmation or confirmation.get("status") == "unavailable":
        return list((confirmation or {}).get("confirmed_episodes") or [])
    by_window = {}
    for candidate in confirmation.get("evaluated_candidates") or []:
        window = (candidate.get("candidate_start"), candidate.get("candidate_end"))
        by_window.setdefault(window, candidate)
    episodes = []
    seen = set()
    for episode in confirmation.get("confirmed_episodes") or []:
        window = (episode.get("candidate_start"), episode.get("candidate_end"))
        seen.add(window)
        episodes.append(_present_episode(episode, by_window.get(window)))
    for candidate in confirmation.get("evaluated_candidates") or []:
        window = (candidate.get("candidate_start"), candidate.get("candidate_end"))
        if window in seen:
            continue
        kind = unnamed_rewrite_kind(candidate)
        if kind not in {"spread", "too_short"}:
            continue
        seen.add(window)
        episodes.append(_episode_from_candidate(candidate, kind))
    return episodes


def _episode_kind(episode):
    if episode.get("status") == "confirmed_distributed" or episode.get("naming") == "spread":
        measured = unnamed_rewrite_kind(episode)
        return measured or "spread"
    if episode.get("status") == "confirmed_unnamed":
        measured = unnamed_rewrite_kind(episode)
        return measured or "too_short"
    if episode.get("naming") == "endpoints":
        return "endpoints"
    return unnamed_rewrite_kind(episode)


def _episode_is_distributed(episode):
    return _episode_kind(episode) == "spread"


def _chart_decision(record):
    """Chart label for one candidate or episode. Endpoints stay a confirmed window."""
    kind = unnamed_rewrite_kind(record)
    if record.get("status") in {"confirmed_distributed", "confirmed_unnamed"}:
        kind = _episode_kind(record)
    if kind == "spread":
        return "confirmed_distributed"
    if kind == "too_short":
        return "confirmed_unnamed"
    return record.get("decision") or record.get("status")


def _window_counts_as_confirmed(item):
    if unnamed_rewrite_kind(item) in {"spread", "too_short"}:
        return True
    return item.get("decision") in {"confirmed", "confirmed_distributed", "confirmed_unnamed"}


def _unnamed_suffix(episode):
    kind = _episode_kind(episode)
    if kind == "spread":
        return ", spread across the window"
    if kind == "too_short":
        return ", and the sharpest edit is too short to name"
    return ""


def headline(article, f):
    """One-sentence plain-language lead for index cards and article intros."""
    bits = []
    confirmation = f.confirmations.get(article) or {}
    confirmed_episodes = _display_episodes(confirmation)
    retained = _retained_analysis(article, f) if confirmation.get("status") == "unavailable" else None
    top = _top_pivot(article, f) if retained or not confirmation else None
    if confirmed_episodes:
        strongest = max(confirmed_episodes, key=lambda episode: episode.get("pwr_mass") or 0)
        count = len(confirmed_episodes)
        drop = 100 * (strongest.get("durable_spine_drop") or 0)
        shown = f"{drop:.1f}"
        detail = {
            "spread": " The loss was spread across the period.",
            "too_short": " The sharpest change took less than five minutes, so no single edit is named.",
        }.get(_episode_kind(strongest), "")
        when = "During the largest rewrite" if count > 1 else "During that period"
        bits.append(
            f"{count} confirmed rewrite episode{'s' if count != 1 else ''}. "
            f"{when}, the share of long-standing wording that survived fell by {shown} percentage points."
            f"{detail}"
        )
    elif top:
        pct = top.get("peak_pct")
        start = top.get("start") or "?"
        n = len((f.pivots.get(article) or {}).get("pivots") or [])
        confirmed = _pivot_status(top) == "confirmed"
        kind = "confirmed" if confirmed else "candidate"
        if n > 1:
            core = (
                f"{n} candidate rewrite windows stood out; the largest by persistence-weighted mass "
                f"began around {start} ({_pwr_read(pct)} at the peak)"
            )
        else:
            core = (
                f"Long-lived wording was substantially replaced around {start} "
                f"({kind} window; {_pwr_read(pct)} at the peak)"
            )
        if retained:
            core = f"{_last_analysed_phrase(retained['date']).capitalize()}: {core[0].lower()}{core[1:]}"
        bits.append(core)
    elif article in f.diffs:
        bits.append("Before-and-after comparison of two English versions")

    jsd = lexical_score(article, f)
    lab = _lex_label(jsd)
    if lab:
        if top or article in f.diffs:
            bits.append(lab)
        else:
            span = (f.lexical.get(article) or {}).get("span") or ""
            whole = "no L1 pivot" in span or "whole history" in span
            if whole and jsd >= 0.25:
                bits.append(
                    "The wording changed a lot over the full lifetime of the page "
                    "(no single overhaul date stood out)"
                )
            else:
                bits.append(lab[0].upper() + lab[1:])

    fact_counts = _fact_counts(f.factchecks.get(article) or {})
    n_tot = sum(fact_counts.values())
    n_contra = fact_counts.get("contradict", 0)
    n_differ = fact_counts.get("differ", 0)
    if n_contra:
        if n_contra == 1:
            bits.append(f"editions give conflicting answers to 1 of {n_tot} factual questions")
        else:
            bits.append(f"editions give conflicting answers to {n_contra} of {n_tot} factual questions")
    if n_differ:
        if n_differ == 1:
            bits.append(f"editions differ in detail on 1 of {n_tot} questions without contradicting each other")
        else:
            bits.append(f"editions differ in detail on {n_differ} of {n_tot} questions without contradicting each other")

    fr = f.framings.get(article) or {}
    divs = _framing_divergences(fr)
    if divs:
        if any(d.get("verdict") == "contradict" for d in divs):
            bits.append("the opening paragraphs in different languages make conflicting claims")
        else:
            bits.append("the opening paragraphs in different languages emphasize different details")

    if not bits:
        src = f.sources.get(article)
        if src and (src.get("added") or src.get("dropped")):
            return "The mix of cited sources changed."
        if confirmation.get("status") == "unavailable":
            return _unavailable_rewrite_copy(_rewrite_info(article, f)[1])[0] + "."
        return "Open the overview to see which checks have results for this article."

    if len(bits) == 1:
        s = bits[0]
        return s if s[0].isupper() else s[0].upper() + s[1:].rstrip(".") + "."
    head, second = bits[:2]
    if not head[0].isupper():
        head = head[0].upper() + head[1:]
    if not second[0].isupper():
        second = second[0].upper() + second[1:]
    return head.rstrip(".") + ". " + second.rstrip(".") + "."


# ---- pages ------------------------------------------------------------------
PAGE = _asset("templates/page.html")
FOOTER = _asset("templates/footer.html")

NAV_KEYS = ("findings", "about", "methodology", "glossary")
MERMAID_SCRIPT = (
    '<script src="https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js" '
    'integrity="sha384-rbtjAdnIQE/aQJGEgXrVUlMibdfTSa4PQju4HDhN3sR2PmaKFzhEafuePsl9H/9I" '
    'crossorigin="anonymous"></script>'
)


def render_page(*, title, body, root="", path="index.html", description=None, active=None):
    """Fill the family page shell (meta, nav, footer)."""
    desc = description or (
        "WikiDrift measures Wikipedia article change and cross-edition disagreement from public data. "
        "A diagnostic tool from encyclopediae.org.")
    canon = f"{SITE_ORIGIN}/{path.lstrip('/')}" if path != "index.html" else f"{SITE_ORIGIN}/"
    nav = {k: ' class="active" aria-current="page"' if k == active else "" for k in NAV_KEYS}
    scripts = MERMAID_SCRIPT if 'class="language-mermaid"' in body else ""
    rendered = PAGE.format(
        title=title, description=esc(desc), canonical=canon, root=root, body=body,
        footer=FOOTER.format(root=root), scripts=scripts,
        nav_findings=nav["findings"], nav_about=nav["about"],
        nav_methodology=nav["methodology"], nav_glossary=nav["glossary"],
    )
    return "\n".join(line.rstrip() for line in rendered.splitlines()) + "\n"


def tabs(panels):
    """panels: list of (label, html, slug). First is active by default (Overview)."""
    bar = "".join(
        f'<button class="tab{" active" if i == 0 else ""}" role="tab" id="tab-{slug}" '
        f'data-t="{i}" data-slug="{slug}" aria-controls="panel-{slug}" '
        f'tabindex="{"0" if i == 0 else "-1"}" '
        f'aria-selected="{"true" if i == 0 else "false"}">{esc(label)}</button>'
        for i, (label, _, slug) in enumerate(panels))
    pans = "".join(
        f'<section class="panel{" active" if i == 0 else ""}" role="tabpanel" id="panel-{slug}" '
        f'aria-labelledby="tab-{slug}" data-p="{i}" data-slug="{slug}">{html}</section>'
        for i, (_, html, slug) in enumerate(panels))
    return f'<div class="tabs"><div class="tabbar" role="tablist" aria-label="Article findings">{bar}</div>{pans}</div>'


def wiki_en_url(article):
    return "https://en.wikipedia.org/wiki/" + urllib.parse.quote(article.replace(" ", "_"))


def _signal_cards(article, f):
    """Story-first cards for the Overview briefing, keyed by the layer that owns them."""
    cards = {}
    confirmation = f.confirmations.get(article) or {}
    confirmed_episodes = _display_episodes(confirmation)
    retained = _retained_analysis(article, f) if confirmation.get("status") == "unavailable" else None
    top = _top_pivot(article, f) if retained or not confirmation else None
    pivs = (f.pivots.get(article) or {}).get("pivots") or [] if retained or not confirmation else []
    if retained and top:
        cards["rewrite"] = (
            f'<div class="signal-card hot">'
            f'<div class="signal-label">Rewrite ({esc(_last_analysed_phrase(retained["date"]))})</div>'
            f'<div class="signal-value">{esc(top.get("start", "?"))} → {esc(top.get("end", "?"))}</div>'
            f'<p class="signal-note">A newer run did not replace this result: {esc(retained["reason"])}. '
            f'Open <a href="#diff">Rewrite</a> to read the old and new text.</p></div>'
        )
    elif confirmed_episodes:
        strongest = max(confirmed_episodes, key=lambda episode: episode.get("pwr_mass") or 0)
        drop = 100 * (strongest.get("durable_spine_drop") or 0)
        spread = _unnamed_suffix(strongest)
        cards["rewrite"] = (
            f'<div class="signal-card hot">'
            f'<div class="signal-label">Confirmed rewrite episodes</div>'
            f'<div class="signal-value">{len(confirmed_episodes)} confirmed</div>'
            f'<p class="signal-note">Largest by persistence-weighted mass: {drop:.1f}% '
            f'durable-spine drop{spread}. See <a href="#diff">Rewrite</a> for the revision evidence.</p></div>'
        )
    elif top:
        pct = top.get("peak_pct")
        status = _pivot_status(top)
        pct_s = _pwr_read(pct)
        n = len(pivs)
        if n > 1:
            windows = "".join(
                f'<li><a href="{esc(slugify(article))}.p{i}.html">'
                f'<b>{esc(p.get("start", "?"))} → {esc(p.get("end", "?"))}</b></a>'
                f'<span>{esc(_pwr_read(p.get("peak_pct")))}</span></li>'
                for i, p in enumerate(pivs)
            )
            cards["rewrite"] = (
                f'<div class="signal-card hot">'
                f'<div class="signal-label">Candidate rewrite windows</div>'
                f'<div class="signal-value">{n} candidate windows</div>'
                f'<ul class="signal-windows">{windows}</ul>'
                f'<p class="signal-note">Open a window for its before-and-after text, or see '
                f'<a href="#diff">Rewrite</a> for the full list.</p></div>'
            )
        else:
            cards["rewrite"] = (
                f'<div class="signal-card hot">'
                f'<div class="signal-label">{"Confirmed rewrite" if status == "confirmed" else "Candidate rewrite window"}</div>'
                f'<div class="signal-value">{esc(top.get("start", "?"))} → {esc(top.get("end", "?"))}</div>'
                f'<p class="signal-note">Peak interval: {esc(pct_s)}. '
                f'Open <a href="#diff">Rewrite</a> to read the old and new text.</p></div>'
            )
    elif article in f.diffs:
        d = f.diffs[article]
        when = (d.get("before") or {}).get("date") or "a past version"
        cards["rewrite"] = (
            f'<div class="signal-card hot">'
            f'<div class="signal-label">Version comparison</div>'
            f'<div class="signal-value">{esc(when)} → today</div>'
            f'<p class="signal-note">These two selected English versions are shown side by side. '
            f'See <a href="#diff">Rewrite</a>.</p></div>'
        )
    elif _rewrite_state(article, f) == "none":
        exact_rejection = confirmation.get("status") == "not_confirmed" and not _healthy_scan(confirmation)
        cards["rewrite"] = (
            f'<div class="signal-card cool">'
            f'<div class="signal-label">Rewrite scan</div>'
            f'<div class="signal-value">No candidate window {"confirmed" if exact_rejection else "found"}</div>'
            f'<p class="signal-note">L1 ran on this article and '
            f'{"exact checking did not confirm a durable rewrite" if exact_rejection else "did not cross the candidate threshold"}. '
            f'This does not mean the article never changed.</p></div>'
        )
    else:
        unavailable_title, unavailable_note = _unavailable_rewrite_copy(_rewrite_info(article, f)[1])
        cards["rewrite"] = (
            f'<div class="signal-card cool">'
            f'<div class="signal-label">Rewrite</div>'
            f'<div class="signal-value">{esc(unavailable_title)}</div>'
            f'<p class="signal-note">{esc(unavailable_note)}</p></div>'
        )

    jsd = lexical_score(article, f)
    if article in f.lexical:
        lab = _lex_label(jsd) or "wording barely shifted"
        hot = jsd >= 0.15
        cards["wording"] = (
            f'<div class="signal-card {"hot" if hot else "cool"}">'
            f'<div class="signal-label">Wording</div>'
            f'<div class="signal-value">{esc(lab)}</div>'
            f'<p class="signal-note">{_lexical_window_note(f.lexical.get(article) or {})}'
            f'Which words grew or shrank is listed under '
            f'<a href="#lexical">Vocabulary</a>.</p></div>'
        )

    src = f.sources.get(article)
    if src:
        n_add, n_drop = len(src.get("added") or []), len(src.get("dropped") or [])
        b, a = src.get("before") or {}, src.get("after") or {}
        cards["footnotes"] = (
            f'<div class="signal-card {"hot" if (n_add + n_drop) >= 10 else "cool"}">'
            f'<div class="signal-label">Footnotes</div>'
            f'<div class="signal-value">{n_add} sites grew · {n_drop} shrank</div>'
            f'<p class="signal-note">Different websites cited: {b.get("n_domains", "—")} → '
            f'{a.get("n_domains", "—")}. We do not rate those sites. '
            f'See <a href="#sources">Citations</a>.</p></div>'
        )

    fact_counts = _fact_counts(f.factchecks.get(article) or {})
    n_tot = sum(fact_counts.values())
    if n_tot:
        n_contra = fact_counts.get("contradict", 0)
        fact_val = _fact_read(fact_counts)
        cards["facts"] = (
            f'<div class="signal-card {"hot" if n_contra else "cool"}">'
            f'<div class="signal-label">Basic facts across languages</div>'
            f'<div class="signal-value">{esc(fact_val)}</div>'
            f'<p class="signal-note">{n_tot} configured questions checked in more than one language. '
            f'See <a href="#facts">Facts</a>.</p></div>'
        )

    fr = f.framings.get(article) or {}
    divs = _framing_divergences(fr)
    if divs:
        n_c = sum(1 for d in divs if d.get("verdict") == "contradict")
        compared = [record for record in _framing_records(fr) if _framing_record_has_comparison(record)]
        temporal = all(_is_temporal_framing(record) and record.get("pivot_window") for record in compared)
        note = "Compared around the rewrite window. " if temporal else ""
        cards["openings"] = (
            f'<div class="signal-card hot">'
            f'<div class="signal-label">How openings sound</div>'
            f'<div class="signal-value">{len(divs)} clear difference{"s" if len(divs) != 1 else ""}'
            f'{f" · {n_c} contradict" if n_c else ""}</div>'
            f'<p class="signal-note">{note}'
            f'See <a href="#framing">Framing</a>.</p></div>'
        )

    return cards


def _signal_grid(html):
    if not html:
        return ""
    return f'<div class="signal-grid">{html}</div>'


def _analysis_layer(layer_id, number, name, question, state, body):
    state_class = "ran" if state == "Ran" else "missing"
    return (
        f'<li class="analysis-layer {state_class}" id="layer-{layer_id}">'
        '<div class="layer-head">'
        f'<span class="layer-id">{esc(number)}</span>'
        f'<h3>{esc(name)}</h3>'
        f'<span class="layer-state">{esc(state)}</span></div>'
        f'<p class="layer-question">{question}</p>'
        f'{body}</li>'
    )


def _stance_summary(stance):
    """One plain sentence for a saved L2 stance check. None when that check did not run."""
    if not isinstance(stance, dict):
        return None
    editions = stance.get("editions")
    if isinstance(editions, dict) and editions:
        labels = []
        for lang, edition in editions.items():
            focal = edition.get("focal") if isinstance(edition, dict) else None
            if not isinstance(focal, dict):
                continue
            for row in focal.values():
                if isinstance(row, dict) and row.get("stance"):
                    labels.append(f"{lang}: {row['stance']}")
                    break
        if labels:
            return (
                "Opening labels — " + ", ".join(labels)
                + ". A label describes the opening. It is not a verdict about who is right."
            )
    shifts = stance.get("shifts")
    if isinstance(shifts, dict) and shifts:
        moved = [
            name for name, row in shifts.items()
            if isinstance(row, dict) and row.get("shifted")
        ]
        if moved:
            return "Audited stance moved for " + ", ".join(moved) + "."
        return "A stance check ran. No audited stance transition was recorded."
    return "A stance check was saved for this article."


def _withheld_reason(f, article, kind):
    """Plain reason when a saved check was withheld, or None when no such row exists."""
    reason = None
    # Later finding directories override earlier ones, matching how a published shard replaces
    # the canonical file. Keep the last withheld row for this check.
    for row in (f.trust_report or {}).get("withheld") or []:
        if row.get("article") != article or row.get("artifact_kind") != kind:
            continue
        reason = row.get("reason") or "the saved check did not meet the publication rule"
    if reason == "stance artifact lacks revision evidence":
        return "it has no revision evidence"
    if reason == "stable endpoint receipt is missing":
        return "its revision receipt is missing"
    if reason == "current endpoint is unstable":
        return "the current revision endpoint is unstable"
    return reason


def _discovery_summary(lead):
    if not lead:
        return None
    seed = lead.get("seed") or "another article"
    return (
        f"Large deletions on {seed} pointed here. This article was then checked on its own "
        "history. Being on that trail does not, by itself, mean anything is wrong."
    )


def overview_section(article, f, layers):
    """First tab: the analysis layers, then the evidence tabs."""
    cards = _signal_cards(article, f)
    stance = _stance_summary(f.stances.get(article))
    stance_withheld = None if stance else _withheld_reason(f, article, "stance")
    discovery = _discovery_summary(f.l4.get(article))
    comparison_cards = "".join(
        cards[key] for key in ("footnotes", "facts", "openings") if cards.get(key)
    )
    vocabulary_withheld = None if cards.get("wording") else _withheld_reason(f, article, "lexical")
    comparison_withheld = [
        (label, _withheld_reason(f, article, kind))
        for label, kind in (
            ("citation comparison", "sources"),
            ("fact check", "factcheck"),
            ("framing comparison", "framing"),
        )
    ]
    comparison_withheld = [(label, reason) for label, reason in comparison_withheld if reason]
    layers_html = (
        '<ol class="analysis-layers">'
        + _analysis_layer(
            "l1", "L1", "Change",
            "Was a substantial amount of established wording replaced?",
            "Ran",
            _signal_grid(cards.get("rewrite", ""))
            + '<p class="layer-note">The Rewrite tab holds the interval chart, the exact decisions, '
            'and the redlines. Redlines are how this layer is shown. They are not a separate question.</p>',
        )
        + _analysis_layer(
            "l2", "L2", "Stance",
            "Did the opening’s stance move?",
            "Ran" if stance else "Withheld" if stance_withheld else "Not run",
            f'<p class="layer-note">{esc(stance)}</p>' if stance else
            (
                f'<p class="layer-note">A stance check was saved, but it is withheld because '
                f'{esc(stance_withheld)}. That is missing evidence, not a finding that the stance '
                'never moved.</p>'
            ) if stance_withheld else
            '<p class="layer-note">Not run. Stance runs only for an addition or churn lead, and only '
            'when the language-model option is on. Missing coverage is not a finding that the stance '
            'never moved.</p>',
        )
        + _analysis_layer(
            "l25", "L2.5", "Vocabulary",
            "Which words became more common or less common?",
            "Ran" if cards.get("wording") else "Withheld" if vocabulary_withheld else "Not available",
            _signal_grid(cards.get("wording", ""))
            + (
                "" if cards.get("wording") else
                (
                    f'<p class="layer-note">A vocabulary check was saved, but it is withheld because '
                    f'{esc(vocabulary_withheld)}. That is missing evidence, not a finding that the '
                    'wording stayed the same.</p>'
                ) if vocabulary_withheld else
                '<p class="layer-note">Not in this export. Missing coverage is not a finding that the '
                'wording stayed the same.</p>'
            ),
        )
        + _ideas_layer(article, f)
        + _analysis_layer(
            "l4", "L4", "Discovery",
            "Which other articles are worth testing on their own history?",
            "Ran" if discovery else "Not run",
            f'<p class="layer-note">{esc(discovery)}</p>' if discovery else
            '<p class="layer-note">Not run. Discovery follows editors who removed a lot of text on a '
            'source article, then each candidate is tested on its own. Missing coverage is not a '
            'finding that no related article exists.</p>',
        )
        + _analysis_layer(
            "l5", "L5", "Comparison",
            "How does this article compare with other languages, its facts, and its citations?",
            "Ran" if comparison_cards else "Withheld" if comparison_withheld else "Not available",
            _signal_grid(comparison_cards)
            + (
                "".join(
                    f'<p class="layer-note">The {esc(label)} was saved, but it is withheld because '
                    f'{esc(reason)}. That is missing evidence, not a finding that the editions agree.</p>'
                    for label, reason in comparison_withheld
                )
                or (
                    "" if comparison_cards else
                    '<p class="layer-note">No cross-language framing, fact check, or citation comparison '
                    'is in this export. Missing coverage is not a finding that the editions agree.</p>'
                )
            ),
        )
        + '</ol>'
    )
    parts = [
        '<h2>Overview</h2>',
        '<p class="lead">Each layer asks one question. A layer that did not run is missing coverage, '
        'not a finding. The tabs under this briefing hold the evidence.</p>',
        f'<a class="wiki-link" href="{esc(wiki_en_url(article))}" target="_blank" rel="noopener">'
        f'Open the live English Wikipedia article ↗</a>',
        layers_html,
    ]
    ms = mscore_section(article, f.mscore)
    if ms:
        parts.append('<h2 class="subhead">Context: did editors fight over it?</h2>')
        parts.append(ms)
    prof = profile_line(f.profiles.get(article))
    if prof:
        parts.append('<h2 class="subhead">Context: who wrote today’s text?</h2>')
        parts.append(prof)
    have = [name for name, ok, _ in layers if ok]
    missing = [name for name, ok, _ in layers if not ok]
    if have:
        parts.append(
            '<p class="coverage-note"><b>Available evidence:</b> '
            + ", ".join(f"<b>{esc(n)}</b>" for n in have)
            + ".</p>"
        )
    if missing:
        parts.append(
            '<p class="coverage-note muted"><b>Not available in this export:</b> '
            + ", ".join(esc(n) for n in missing)
            + ". Missing coverage is not a negative finding.</p>"
        )
    return "".join(p for p in parts if p)


def missing_diff_section(state="unavailable", reason=None):
    if state == "none":
        return (
            '<h2>No candidate rewrite window was found</h2>'
            '<p class="missing-note">The L1 rewrite scan ran, but no interval crossed its candidate '
            'threshold. This is a completed negative result for that detector, not a claim that the '
            'article never changed.</p>'
            + _durable_spine_explanation()
            + _interval_profile_chart({
                "coarse_verdict": "HEALTHY",
                "status": "not_confirmed",
                "interval_profile": [],
                "evaluated_candidates": [],
            })
        )
    title, note = _unavailable_rewrite_copy(reason)
    return (
        f'<h2>{esc(title)}</h2><p class="missing-note">{esc(note)}</p>'
        + _durable_spine_explanation()
        + _interval_profile_chart({
            "coarse_verdict": "SKIP" if reason == "too few snapshots" else "UNAVAILABLE",
            "status": "unavailable",
            "reason": reason,
            "interval_profile": [],
            "evaluated_candidates": [],
        })
    )


def _confirmation_horizon_note(confirmation):
    horizon = confirmation.get("corpus_horizon") or {}
    if not horizon.get("snapshot_date"):
        return ""
    return (
        '<p class="coverage-note">Snapshot corpus through '
        f'<b>{esc(horizon["snapshot_date"])}</b> '
        f'(revision {esc(horizon.get("snapshot_revid") or "unknown")}).</p>'
    )


def _format_duration(duration_seconds):
    if not isinstance(duration_seconds, (int, float)) or duration_seconds < 0:
        return "unknown"
    if duration_seconds < 3600:
        return f"{int(duration_seconds) // 60} minutes"
    return f"{duration_seconds / 3600:.1f} hours"


def _revision_link(revid, timestamp, label):
    text = timestamp or revid
    return (
        f'<a href="{oldid("en", revid)}" target="_blank" rel="noopener" '
        f'aria-label="{esc(label)} exact revision: {esc(text)}">{esc(text)}</a>'
    )


def _pivot_link_indexes(pivots):
    """Map candidate windows and revision pairs to pivot page indexes."""
    by_window = {}
    by_rev = {}
    for index, pivot in enumerate((pivots or {}).get("pivots") or []):
        start, end = pivot.get("start"), pivot.get("end")
        if start and end:
            by_window[(start, end)] = index
        before_rev, after_rev = pivot.get("before_rev"), pivot.get("after_rev")
        if before_rev is not None and after_rev is not None:
            by_rev[(before_rev, after_rev)] = index
    return by_window, by_rev


def _lookup_pivot_index(by_window, by_rev, *, window=None, before_revid=None, after_revid=None):
    if window and window in by_window:
        return by_window[window]
    if before_revid is not None and after_revid is not None:
        return by_rev.get((before_revid, after_revid))
    return None


def _resolve_pivot_index(pivots, *, window=None, before_revid=None, after_revid=None):
    """Resolve a redline page index from a candidate window and/or revision pair."""
    return _lookup_pivot_index(
        *_pivot_link_indexes(pivots),
        window=window,
        before_revid=before_revid,
        after_revid=after_revid,
    )


def _candidate_window_bounds(record):
    start, end = record.get("candidate_start"), record.get("candidate_end")
    return (start, end) if start and end else None


def _confirmed_episode_for_window(episodes, window):
    if not window:
        return {}
    return next((
        item for item in episodes
        if window == (item.get("candidate_start"), item.get("candidate_end"))
    ), {})


def _redline_revision_ids(candidate, episode):
    """Prefer exact receipt revids, then the matching confirmed episode, then coarse window."""
    return (
        candidate.get("exact_before_revid")
        or episode.get("before_revid")
        or candidate.get("candidate_before_revid"),
        candidate.get("exact_after_revid")
        or episode.get("after_revid")
        or candidate.get("candidate_after_revid"),
    )


def _redline_evidence_link(slug, pivot_index, aria_label):
    if slug is None or pivot_index is None:
        return '<span class="muted">Redline unavailable</span>'
    return (
        f'<a href="{slug}.p{pivot_index}.html" aria-label="{aria_label}">'
        'View redline</a>'
    )


def _confirmation_episode_row(episode, pivots=None, slug=None):
    before_revid = episode.get("before_revid")
    after_revid = episode.get("after_revid")
    before = _revision_link(before_revid, episode.get("before_timestamp"), "Before")
    after = _revision_link(after_revid, episode.get("after_timestamp"), "After")
    drop = 100 * (episode.get("durable_spine_drop") or 0)
    duration = _format_duration(episode.get("duration_seconds"))
    window = _candidate_window_bounds(episode)
    pivot_index = _resolve_pivot_index(
        pivots,
        window=window,
        before_revid=before_revid,
        after_revid=after_revid,
    )
    evidence = _redline_evidence_link(
        slug,
        pivot_index,
        f'View redline for exact revisions {esc(before_revid)} to {esc(after_revid)}',
    )
    return (
        f'<tr><td>{before}</td><td>{after}</td><td>{drop:.1f}% durable-spine drop</td>'
        f'<td>{int(episode.get("pwr_mass") or 0):,}</td><td>{esc(duration)}</td>'
        f'<td>{evidence}</td></tr>'
    )


def _candidate_decision(candidate, required_drop):
    decision = candidate.get("decision")
    reason = candidate.get("rejection_reason")
    drop = candidate.get("durable_spine_drop")
    kind = unnamed_rewrite_kind(candidate)
    if kind == "spread":
        if isinstance(drop, (int, float)) and not isinstance(drop, bool):
            return f"Confirmed: {100 * drop:.1f}% durable-spine drop, spread across the window"
        return "Confirmed: spread across the window"
    if kind == "too_short":
        if isinstance(drop, (int, float)) and not isinstance(drop, bool):
            return (
                f"Confirmed: {100 * drop:.1f}% durable-spine drop; "
                "the sharpest edit is too short to name"
            )
        return "Confirmed: the sharpest edit is too short to name"
    if decision == "confirmed":
        if isinstance(drop, (int, float)):
            return f"Confirmed: {100 * drop:.1f}% durable-spine drop"
        return "Confirmed"
    if reason == "durable_spine_drop_below_threshold" and isinstance(drop, (int, float)):
        return (
            f'Rejected: {100 * drop:.1f}% durable-spine drop, '
            f'below the required {100 * required_drop:.1f}%'
        )
    if reason == "insufficient_revision_evidence":
        if candidate.get("localisation_failure") == "pair_share":
            return "Rejected: no exact pair carries a meaningful share of the window's durable-spine drop"
        return "Rejected: insufficient revision evidence to resolve an exact pair"
    return f'Rejected: {str(reason or "exact threshold not met").replace("_", " ")}'


def _pair_share_ratio(candidate):
    pair_drop = candidate.get("exact_pair_drop")
    window_drop = candidate.get("durable_spine_drop")
    if not isinstance(pair_drop, (int, float)) or isinstance(pair_drop, bool):
        return None
    if not isinstance(window_drop, (int, float)) or isinstance(window_drop, bool) or window_drop <= 0:
        return None
    return pair_drop / window_drop


def _pair_localisation_note(candidate):
    """Say when an exact pair should not be read as where a long window's loss happened."""
    kind = unnamed_rewrite_kind(candidate)
    decision = candidate.get("decision") or candidate.get("status")
    if kind == "spread":
        if candidate.get("localisation_failure") == "pair_share":
            return "Closest pair found; not a localisation of the window loss"
        share = _pair_share_ratio(candidate)
        if share is not None:
            return (
                f"Pair carries only {100 * max(share, 0):.1f}% of the window drop; "
                "not a localisation"
            )
        return "Closest pair found; not a localisation of the window loss"
    if kind == "too_short":
        return "Closest pair found; too short to name as the event"
    if kind == "endpoints" and decision in {None, "confirmed"}:
        return "These are the two ends of the window, not one edit"
    start, end = candidate.get("candidate_start"), candidate.get("candidate_end")
    try:
        span = (dt.date.fromisoformat(str(end)[:10]) - dt.date.fromisoformat(str(start)[:10])).days
    except ValueError:
        return ""
    if span * 86400 < MIN_COARSE_SPAN_SECONDS:
        return ""
    if candidate.get("localisation_failure"):
        return "Closest pair found; not a localisation of the window loss"
    pair_drop = candidate.get("exact_pair_drop")
    window_drop = candidate.get("durable_spine_drop")
    if not isinstance(pair_drop, (int, float)) or not isinstance(window_drop, (int, float)):
        return "Pair drop not recorded; not verified as where the window loss happened"
    if window_drop > 0 and pair_drop / window_drop < MIN_PAIR_DROP_SHARE:
        return (
            f"Pair carries only {100 * max(pair_drop, 0) / window_drop:.1f}% of the window drop; "
            "not a localisation"
        )
    return ""


def _candidate_exact_pair(candidate, episodes):
    """Render a candidate's exact pair, enriching it from the matching confirmed episode."""
    candidate_window = (candidate.get("candidate_start"), candidate.get("candidate_end"))
    candidate_pair = (candidate.get("exact_before_revid"), candidate.get("exact_after_revid"))
    episode = next((
        item for item in episodes
        if (
            (candidate_window[0]
             and candidate_window == (item.get("candidate_start"), item.get("candidate_end")))
            or (candidate_pair[0]
                and candidate_pair == (item.get("before_revid"), item.get("after_revid")))
        )
    ), {})
    before_revid = candidate.get("exact_before_revid") or episode.get("before_revid")
    after_revid = candidate.get("exact_after_revid") or episode.get("after_revid")
    if not before_revid or not after_revid:
        return ""
    before_timestamp = candidate.get("exact_before_timestamp") or episode.get("before_timestamp")
    after_timestamp = candidate.get("exact_after_timestamp") or episode.get("after_timestamp")
    before = _revision_link(before_revid, before_timestamp, "Before")
    after = _revision_link(after_revid, after_timestamp, "After")
    duration = _format_duration(episode.get("duration_seconds"))
    duration_text = f" · {esc(duration)}" if duration != "unknown" else ""
    note = _pair_localisation_note(candidate)
    if note:
        label = "Window ends" if unnamed_rewrite_kind(candidate) == "endpoints" else "Pair"
        return (
            f'<span class="candidate-pair">{label}: {before} → {after}{duration_text}'
            f'<span class="candidate-pair-note"> · {esc(note)}</span></span>'
        )
    return f'<span class="candidate-pair">Exact pair: {before} → {after}{duration_text}</span>'


def _candidate_evaluations_receipt(confirmation, pivots=None, slug=None, episodes=None):
    candidates = confirmation.get("evaluated_candidates") or []
    if not candidates:
        return ""
    candidates = sorted(
        candidates,
        key=lambda candidate: (
            candidate.get("candidate_start") is None,
            candidate.get("candidate_start") or "",
            candidate.get("candidate_end") or "",
        ),
    )
    episodes = episodes or []
    required_drop = (confirmation.get("thresholds") or {}).get("confirm_drop", 0.2)
    pivot_by_window, pivot_by_rev = _pivot_link_indexes(pivots)
    rows = []
    for candidate in candidates:
        source = "rolling second pass" if candidate.get("source") == "rolling" else "coarse interval"
        window = _candidate_window_bounds(candidate)
        episode = _confirmed_episode_for_window(episodes, window)
        before_revid, after_revid = _redline_revision_ids(candidate, episode)
        pivot_index = _lookup_pivot_index(
            pivot_by_window,
            pivot_by_rev,
            window=window,
            before_revid=before_revid,
            after_revid=after_revid,
        )
        window_label = f'{candidate.get("candidate_start")} to {candidate.get("candidate_end")}'
        evidence = _redline_evidence_link(
            slug,
            pivot_index,
            f'View redline for candidate {esc(window_label)}',
        )
        decision = esc(_candidate_decision(candidate, required_drop))
        exact_pair = _candidate_exact_pair(candidate, episodes)
        outcome = f'<span class="candidate-decision">{decision}</span>'
        if exact_pair:
            outcome += exact_pair
        rows.append(
            f'<tr><td>{esc(candidate.get("candidate_start"))} → '
            f'{esc(candidate.get("candidate_end"))}'
            f'<span class="candidate-evidence">{evidence}</span></td>'
            f'<td>{outcome}</td>'
            f'<td>{esc(source)} · {esc(_pwr_read(candidate.get("peak_pct")))} · '
            f'{int(candidate.get("pwr_mass") or 0):,} '
            f'{_glossary_term("pwr-mass", "PWR mass")}</td></tr>'
        )
    return (
        '<div class="candidate-outcome-details">'
        '<h4 id="candidate-decisions-heading">Exact candidate decisions</h4>'
        '<p class="muted">Every coarse lead and its revision-level decision, including rejected '
        f'candidates. {_glossary_term("redline", "Redlines")} compare the full candidate window.</p>'
        '<div class="tablewrap"><table class="candidate-outcomes" '
        'aria-labelledby="candidate-decisions-heading">'
        '<thead><tr><th scope="col">Candidate window</th>'
        '<th scope="col">Exact outcome</th><th scope="col">Coarse signal</th>'
        '</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div></div>'
    )


def _analysis_stage(label, state, detail, glossary_term=None):
    rendered_label = _glossary_term(glossary_term, label) if glossary_term else esc(label)
    return (
        '<li><span class="analysis-stage">'
        f'{rendered_label}</span><strong>{esc(state)}</strong><span>{esc(detail)}</span></li>'
    )


def _rewrite_analysis_path(confirmation, interval_count):
    coarse_verdict = confirmation.get("coarse_verdict")
    source_state = confirmation.get("source_state") or {}
    coarse_state, coarse_detail = {
        "PIVOT?": (
            "Candidate signal found",
            "The coarse scan found a deletion-heavy window worth exact checking.",
        ),
        "CREEP?": (
            "Gradual-change signal found",
            "The coarse scan found accumulated replacement worth closer inspection.",
        ),
        "HEALTHY": (
            "No candidate signal",
            "No measured interval crossed the detector's candidate threshold.",
        ),
        "SKIP": (
            "Not enough snapshots",
            "The saved corpus could not support the coarse interval scan.",
        ),
        "UNAVAILABLE": (
            "Unavailable",
            "No current coarse result is available in this export.",
        ),
    }.get(coarse_verdict, (
        "Not published",
        "This artifact does not include the coarse detector decision.",
    ))
    if coarse_verdict == "SKIP" and source_state.get("source_status") == "partial":
        coarse_state = "No mature covered intervals"
        coarse_detail = (
            "Readable snapshots were scored descriptively, but no mature interval remained "
            "eligible for a detector decision."
        )

    if interval_count:
        interval_state = f"{interval_count} interval{'s' if interval_count != 1 else ''} scored"
        interval_detail = "The bars below show persistence-weighted wording loss for each interval."
    elif coarse_verdict == "SKIP":
        interval_state = "Not scored"
        interval_detail = "There were too few snapshots to calculate interval-level loss."
    elif "interval_profile" not in confirmation:
        interval_state = "Legacy receipt"
        interval_detail = "This result predates interval-level receipts and needs a detector refresh."
    else:
        interval_state = "No bars available"
        interval_detail = "No interval-level measurements are available in this export."

    status = confirmation.get("status")
    candidates = confirmation.get("evaluated_candidates") or []
    episodes = _display_episodes(confirmation)
    if episodes:
        exact_state = f"{len(episodes)} rewrite episode{'s' if len(episodes) != 1 else ''} confirmed"
        if any(_episode_kind(episode) in {"spread", "too_short"} for episode in episodes):
            exact_detail = (
                "Revision-level checking confirmed the durable-spine drop. "
                "Where no single edit can be named, the window still counts and no editor is credited."
            )
        else:
            exact_detail = "Revision-level checking found the required durable wording replacement."
    elif status == "not_confirmed" and candidates:
        exact_state = "Candidates rejected"
        exact_detail = "Revision-level checking did not find the required durable replacement."
    elif status == "not_confirmed" and coarse_verdict == "HEALTHY":
        exact_state = "Not needed"
        exact_detail = "No coarse candidate was sent to revision-level checking."
    elif status == "not_confirmed":
        exact_state = "Completed, details unavailable"
        exact_detail = "The saved result is negative, but its candidate receipts were not published."
    elif status == "unavailable":
        exact_state = "Unavailable"
        exact_detail = "No current revision-level decision can be published."
    else:
        exact_state = "Not run"
        exact_detail = "No revision-level decision is available for this article."

    return (
        '<section class="analysis-path-wrap" aria-labelledby="analysis-path-title">'
        '<h4 id="analysis-path-title">How the detector reached this state</h4>'
        '<ol class="analysis-path">'
        f'{_analysis_stage("1 · Coarse scan", coarse_state, coarse_detail, "coarse-scan")}'
        f'{_analysis_stage("2 · Interval scoring", interval_state, interval_detail)}'
        f'{_analysis_stage("3 · Exact check", exact_state, exact_detail, "exact-check")}'
        '</ol></section>'
    )


def _loss_percent_text(loss):
    """Print the loss the row uses, without rounding a below-floor value up to the floor."""
    value = float(loss or 0)
    shown = round(value, 1)
    if (shown >= ELEVATED) != (value >= ELEVATED):
        return f"{value:.2f}"
    return f"{shown:.1f}"


def _interval_span_note(start, end):
    """Show that a bar covers the span between two snapshots rather than a single edit."""
    try:
        days = (dt.date.fromisoformat(str(end)[:10]) - dt.date.fromisoformat(str(start)[:10])).days
    except ValueError:
        return ""
    if days <= 0:
        return ""
    return f'<small class="drift-span">{days}-day interval</small>'


def _interval_profile_chart(confirmation, nested=False):
    intervals = confirmation.get("interval_profile") or []
    candidates = confirmation.get("evaluated_candidates") or []
    episodes = confirmation.get("confirmed_episodes") or []
    axis = (
        '<div class="drift-axis" aria-hidden="true"><span>0%</span>'
        '<span>25%</span><span>50%</span><span>75%</span><span>100%</span></div>'
    )
    withheld = confirmation.get("status") == "unavailable" and bool(intervals)
    rows = []
    for interval in intervals:
        loss = float(interval.get("pwr_loss") or 0)
        gain_recorded = interval.get("pwr_gain") is not None
        added_recorded = interval.get("pwr_added") is not None
        gain = float(interval.get("pwr_gain") or 0)
        replacement = float(interval.get("replacement_candidate") or 0)
        confirmable = bool(interval.get("confirmable", interval.get("mature")))
        anomaly_types = interval.get("anomaly_types") or []
        eligible = interval.get("eligible", True) is not False
        interval_start = interval.get("start")
        interval_end = interval.get("end")
        candidate = next((
            item for item in candidates
            if item.get("candidate_start") and item.get("candidate_end")
            and interval_start and interval_end
            and item["candidate_start"] <= interval_start
            and interval_end <= item["candidate_end"]
        ), None)
        episode = next((
            item for item in episodes
            if item.get("candidate_start") and item.get("candidate_end")
            and interval_start and interval_end
            and item["candidate_start"] <= interval_start
            and interval_end <= item["candidate_end"]
        ), None)
        if candidate:
            candidate_decision = _chart_decision(candidate)
        elif episode:
            candidate_decision = _chart_decision(episode) or "confirmed"
        else:
            candidate_decision = None
        candidate_window = candidate or episode or {}
        candidate_range = (
            f': {candidate_window.get("candidate_start")} → '
            f'{candidate_window.get("candidate_end")}'
            if candidate_window.get("candidate_start") and candidate_window.get("candidate_end")
            else ""
        )
        is_candidate = candidate is not None or episode is not None
        elevated = loss >= ELEVATED or "loss" in anomaly_types
        if not eligible:
            state = "Excluded: missing source coverage"
        elif is_candidate and withheld:
            state = f"Elevated loss in candidate window{candidate_range}; exact verdict withheld"
        elif is_candidate:
            state = {
                "confirmed": f"Confirmed candidate window{candidate_range}",
                "confirmed_distributed": f"Confirmed rewrite, spread across the window{candidate_range}",
                "confirmed_unnamed": (
                    f"Confirmed rewrite; the sharpest edit is too short to name{candidate_range}"
                ),
                "rejected": f"Rejected candidate window{candidate_range}",
            }.get(candidate_decision, f"Candidate exact check pending{candidate_range}")
        elif withheld and (elevated or anomaly_types):
            state = "Measured anomaly: exact verdict withheld, not a finding of no rewrite"
        elif anomaly_types and not confirmable:
            state = "Descriptive anomaly: below exact-check floor"
        elif anomaly_types:
            state = "Measured anomaly: exact check pending"
        elif elevated:
            state = f"Elevated loss (at or above {ELEVATED:g}%): no exact-check result recorded"
        elif not gain_recorded:
            state = f"Loss below the {ELEVATED:g}% elevated floor; gain not recorded"
        else:
            state = "Measured: no anomaly threshold crossed"
        classes = ["drift-row"]
        if is_candidate:
            classes.append("candidate")
            if candidate_decision in {"confirmed_distributed", "confirmed_unnamed"}:
                classes.append("candidate-confirmed")
            elif candidate_decision in {"confirmed", "rejected"}:
                classes.append(f"candidate-{candidate_decision}")
        if not eligible:
            classes.append("excluded")
        if anomaly_types and not confirmable:
            classes.append("descriptive")
        added = int(interval.get("pwr_added") or 0)
        added_text = f"{added:,} added PWR" if added_recorded else "added PWR not recorded"
        added_label = f"{added:,} added" if added_recorded else "added not recorded"
        metrics = [f"Loss {_loss_percent_text(loss)}%"]
        if "gain" in anomaly_types or gain:
            metrics.append(f"Gain {gain:.1f}%")
        elif not gain_recorded:
            metrics.append("Gain not recorded")
        if "replacement" in anomaly_types or replacement:
            metrics.append(f"Replacement lead {replacement:.1f}%")
        rows.append(
            f'<li class="{" ".join(classes)}">'
            f'<span class="drift-date" title="Interval {esc(interval_start)} → {esc(interval_end)}">'
            f'{esc(interval_end)}{_interval_span_note(interval_start, interval_end)}</span>'
            '<span class="drift-track" aria-hidden="true">'
            f'<span class="drift-bar" style="width:{min(max(loss, 0), 100):.2f}%"></span></span>'
            f'<span class="drift-value">{esc(", ".join(metrics))}</span>'
            f'<span class="drift-mass" aria-label="'
            f'{int(interval.get("pwr_removed") or 0):,} removed, {added_label} '
            'persistence-weighted units">'
            f'{int(interval.get("pwr_removed") or 0):,} removed · {added_text}</span>'
            f'<span class="drift-state">{esc(state)}</span></li>'
        )
    if rows:
        plot = (
            f'{axis}'
            f'<ul class="drift-plot">{"".join(rows)}</ul>'
        )
    else:
        if confirmation.get("coarse_verdict") == "SKIP":
            empty_detail = "Too few snapshots were available to calculate interval-level loss."
        elif "interval_profile" not in confirmation:
            empty_detail = (
                "This saved result predates interval-level receipts. Refresh the detector to publish "
                "measured bars."
            )
        else:
            empty_detail = "No interval-level measurements are available in this export."
        plot = (
            f'{axis}<ul class="drift-plot"><li class="drift-row drift-row-missing">'
            '<span class="drift-date">No interval</span>'
            '<span class="drift-track" aria-hidden="true"></span>'
            '<span class="drift-value">—</span><span class="drift-mass">—</span>'
            '<strong class="drift-state">Data missing: verdict unavailable</strong></li></ul>'
            f'<p class="drift-missing-reason">{esc(empty_detail)}</p>'
        )
    withheld_note = (
        ' The exact verdict for this article is withheld, so these bars show measured loss only: '
        'they neither confirm nor rule out a rewrite.'
        if withheld else ""
    )
    heading_tag = "h4" if nested else "h3"
    return (
        '<figure class="drift-profile" aria-labelledby="drift-profile-title">'
        f'<figcaption><{heading_tag} id="drift-profile-title">'
        f'{_glossary_term("persistence-weighted-loss", "Persistence-weighted change")} by interval'
        f'</{heading_tag}>'
        '<p>Each row reports established wording lost, standing wording gained, and paired change as a '
        'replacement lead. The bar shows loss for continuity with earlier reports. '
        'Below-floor anomalies remain descriptive evidence but cannot receive exact confirmation. '
        'A coverage gap is shown descriptively but excluded from detector decisions. '
        'Candidate-window labels report the exact revision-level decision for the broader window '
        'containing that interval. '
        f'Each bar is the loss across one snapshot interval, not a single edit; loss at or above '
        f'{ELEVATED:g}% is elevated, and consecutive elevated intervals form a candidate window. '
        'This differs from the durable-spine drop, which measures a whole candidate window.'
        f'{withheld_note}</p></figcaption>'
        f'{_rewrite_analysis_path(confirmation, len(intervals))}{plot}'
        '</figure>'
    )


def _candidate_analysis(confirmation, interval_chart, candidate_receipt):
    if not candidate_receipt:
        return interval_chart
    intervals = confirmation.get("interval_profile") or []
    candidates = confirmation.get("evaluated_candidates") or []
    confirmed_count = sum(_window_counts_as_confirmed(item) for item in candidates)
    rejected_count = sum(
        item.get("decision") == "rejected" and not _window_counts_as_confirmed(item)
        for item in candidates
    )
    spread_count = sum(unnamed_rewrite_kind(item) == "spread" for item in candidates)
    short_count = sum(unnamed_rewrite_kind(item) == "too_short" for item in candidates)
    pending_count = len(candidates) - confirmed_count - rejected_count
    pending_summary = f", {pending_count} pending" if pending_count else ""
    notes = []
    if spread_count:
        notes.append(
            "A window whose loss is spread across many edits still counts as confirmed, "
            "and no single edit is named as the event."
        )
    if short_count:
        notes.append(
            "A window whose sharpest edit is shorter than five minutes still counts as confirmed, "
            "and that edit is not named as the event."
        )
    spread_note = (" " + " ".join(notes)) if notes else ""
    return (
        '<section class="candidate-analysis" aria-labelledby="candidate-outcomes-heading">'
        '<h3 id="candidate-outcomes-heading">Candidates and exact outcomes</h3>'
        '<p class="candidate-analysis-summary">'
        f'The detector scored {len(intervals)} interval rows and sent {len(candidates)} candidate '
        f'window{"s" if len(candidates) != 1 else ""} to exact checking: '
        f'{confirmed_count} confirmed, {rejected_count} rejected{pending_summary}. '
        'A candidate window can span multiple interval rows, so rows marked as candidates do not '
        f'equal the rewrite episode count.{spread_note}</p>'
        f'{interval_chart}{candidate_receipt}</section>'
    )


def _attribution_receipt(episode):
    kind = _episode_kind(episode)
    if kind == "spread":
        return (
            '<p class="coverage-note"><b>No editor is credited.</b> '
            'The rewrite is spread across the window, so the closest edit is not the event.</p>'
        )
    if kind == "too_short":
        return (
            '<p class="coverage-note"><b>No editor is credited.</b> '
            'The sharpest edit is shorter than five minutes, so it is not named as the event.</p>'
        )
    if kind == "endpoints":
        return (
            '<p class="coverage-note"><b>No editor is credited.</b> '
            'The comparison is the two ends of the window, not one edit.</p>'
        )
    attribution = episode.get("attribution")
    if not isinstance(attribution, dict):
        reason = episode.get("attribution_unavailable") or "not available"
        return (
            '<p class="coverage-note muted"><b>Exact-event attribution unavailable:</b> '
            f'{esc(reason)}.</p>'
        )
    removal_rows = attribution.get("removals_by_editor") or []
    replacement_rows = attribution.get("replacement_by_editor") or []
    details = [
        f'<b>{int(attribution.get("removed_tokens") or 0):,}</b> '
        f'{_glossary_term("token", "tokens")} removed',
        f'<b>{int(attribution.get("replacement_tokens") or 0):,}</b> surviving replacement tokens',
    ]
    if removal_rows and attribution.get("top_removal_share") is not None:
        details.append(
            f'<b>{esc(removal_rows[0].get("editor"))}</b> was associated with '
            f'<b>{100 * attribution["top_removal_share"]:.1f}%</b> of removals'
        )
    if replacement_rows and attribution.get("top_replacement_share") is not None:
        details.append(
            f'<b>{esc(replacement_rows[0].get("editor"))}</b> was the origin author of '
            f'<b>{100 * attribution["top_replacement_share"]:.1f}%</b> of surviving replacement text'
        )
    return (
        '<div class="evidence-receipt" role="note"><h3>Exact-event attribution: revisions '
        f'{esc(episode.get("before_revid"))} → {esc(episode.get("after_revid"))}</h3>'
        f'<p>{" · ".join(details)}.</p></div>'
    )


def _process_context_receipt(episode):
    context = episode.get("process_context")
    if not isinstance(context, dict):
        reason = episode.get("process_context_unavailable")
        if not reason:
            return ""
        return (
            '<p class="coverage-note muted"><b>Editorial process context unavailable:</b> '
            f'{esc(reason)}. Missing process evidence is not a negative finding.</p>'
        )

    activity = []
    for row in context.get("revision_activity") or []:
        section = f' · section “{esc(row["section"])}”' if row.get("section") else ""
        comment = f' · {esc(row["comment"])}' if row.get("comment") else ""
        activity.append(
            f'<li><a href="{esc(row.get("source_url"))}" target="_blank" rel="noopener">'
            f'revision {esc(row.get("revision_id"))}</a> · {esc(row.get("account"))}'
            f'{section}{comment}</li>'
        )
    restorations = []
    for row in context.get("revert_relationships") or []:
        target = row.get("restores_revision_id")
        target_text = f" restores the content state at revision {target}" if target else " has a revert tag"
        restorations.append(
            f'<li><a href="{esc(row.get("source_url"))}" target="_blank" rel="noopener">'
            f'revision {esc(row.get("revision_id"))}</a>{esc(target_text)}.</li>'
        )
    talk = []
    for row in context.get("talk_activity") or []:
        section = f' · section “{esc(row["section"])}”' if row.get("section") else ""
        talk.append(
            f'<li><a href="{esc(row.get("source_url"))}" target="_blank" rel="noopener">'
            f'talk revision {esc(row.get("revision_id"))}</a>{section}</li>'
        )
    operations = []
    for row in context.get("page_operations") or []:
        label = row.get("action") or row.get("type") or "page operation"
        operations.append(
            f'<li><a href="{esc(row.get("source_url"))}" target="_blank" rel="noopener">'
            f'{esc(label)}</a> · {esc(row.get("timestamp"))}</li>'
        )

    availability = context.get("availability") or {}
    talk_status = availability.get("talk_activity") or {}
    if talk_status.get("status") == "unavailable":
        talk_note = (
            '<p class="coverage-note muted"><b>Talk-page activity unavailable:</b> '
            f'{esc(talk_status.get("reason") or "retrieval unavailable")}. '
            'Missing discussion evidence is not evidence that no discussion occurred.</p>'
        )
    elif talk_status.get("status") == "not_observed":
        talk_note = (
            '<p class="coverage-note muted">No talk-page revisions were observed in the bounded '
            'retrieval window. This does not establish that no discussion occurred elsewhere.</p>'
        )
    else:
        talk_note = ""

    groups = []
    if activity:
        groups.append(f'<h4>Bounded revision activity</h4><ul>{"".join(activity)}</ul>')
    if restorations:
        groups.append(f'<h4>Restoration or revert alternatives</h4><ul>{"".join(restorations)}</ul>')
    if talk:
        groups.append(f'<h4>Talk-page activity</h4><ul>{"".join(talk)}</ul>')
    if operations:
        groups.append(f'<h4>Page operations</h4><ul>{"".join(operations)}</ul>')
    return (
        '<section class="process-context" aria-label="Editorial process context">'
        '<h3>Editorial process context</h3>'
        '<p class="muted">Descriptive public metadata for interpreting this event. It does not alter '
        'confirmation and does not establish motive, coordination, bias, or misconduct.</p>'
        f'{"".join(groups)}{talk_note}</section>'
    )


def _durable_spine_explanation():
    return (
        '<aside class="metric-definition" aria-labelledby="durable-spine-title">'
        '<h3 id="durable-spine-title">What is a '
        f'{_glossary_term("durable-spine-drop", "durable-spine drop")}?</h3>'
        f'<p>The <b>{_glossary_term("durable-spine", "durable spine")}</b> is the more persistent '
        'half of the wording present at the '
        'start of a candidate interval. The drop is the percentage-point decline in how much of '
        'that wording survives across the whole candidate window. The linked before-and-after '
        'revision pair locates the dominant step within that window; the percentage still measures '
        'the whole window. It is a different measure from the per-interval loss bars, each of which '
        'covers one snapshot interval. A pair that carries only a tiny share of the window drop is '
        'flagged rather than treated as the localisation. When the whole-window drop still reaches '
        'the confirmation floor, that window is a confirmed rewrite and the pair stays unnamed as '
        'the event. The sharpest edit, when it is shorter than five minutes, is also left unnamed, '
        'and the window still counts. A pair that is only the two ends of the window is a comparison '
        'of those ends, not one edit. The durable-spine drop measures established wording loss, '
        'not whether the resulting text is better, '
        'worse, more neutral, or less neutral.</p></aside>'
    )


def confirmation_section(confirmation, pivots=None, slug=None):
    """Render authoritative exact-confirmation episodes and revision receipts."""
    if confirmation.get("status") == "unavailable":
        source_state = confirmation.get("source_state") or {}
        reason = source_state.get("reason") if source_state.get("source_status") == "partial" else None
        reason = reason or confirmation.get("reason")
        if not reason and confirmation.get("coarse_verdict") == "SKIP":
            reason = "too few snapshots"
        title, note = _unavailable_rewrite_copy(reason, bool(confirmation.get("interval_profile")))
        return (
            f'<h2>{esc(title)}</h2><p class="missing-note">{esc(note)}</p>'
            f'{_durable_spine_explanation()}{_interval_profile_chart(confirmation)}'
        )
    episodes = _display_episodes(confirmation)
    candidate_receipt = _candidate_evaluations_receipt(confirmation, pivots, slug, episodes)
    interval_chart = _interval_profile_chart(confirmation, nested=bool(candidate_receipt))
    candidate_analysis = _candidate_analysis(confirmation, interval_chart, candidate_receipt)
    if _healthy_scan(confirmation):
        return (
            '<h2>No candidate rewrite window was found</h2>'
            '<p class="missing-note">No interval met the threshold for a closer revision check.</p>'
            f'{_durable_spine_explanation()}{candidate_analysis}'
        )
    if not episodes:
        return (
            '<h2>No candidate rewrite window was confirmed</h2>'
            '<p class="missing-note">The exact L1 check ran, but no candidate showed the required '
            'durable-spine drop. This is a completed negative result for that detector, not a claim '
            f'that the article never changed.</p>{_durable_spine_explanation()}'
            f'{candidate_analysis}'
        )
    horizon_note = _confirmation_horizon_note(confirmation)
    legacy_episode_table = ""
    if not candidate_receipt:
        rows = "".join(
            _confirmation_episode_row(episode, pivots, slug)
            for episode in episodes
        )
        legacy_episode_table = (
            '<div class="tablewrap"><table><thead><tr><th scope="col">Before</th>'
            '<th scope="col">After</th><th scope="col">Durable change</th>'
            '<th scope="col">PWR mass</th><th scope="col">Duration</th>'
            '<th scope="col">Evidence</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )
    receipts = "".join(
        _process_context_receipt(episode) + _attribution_receipt(episode)
        for episode in episodes
    )
    count = len(episodes)
    kinds = {_episode_kind(episode) for episode in episodes}
    if kinds & {"spread", "too_short", "endpoints"}:
        sentences = ["Long-lived wording was substantially replaced."]
        if "spread" in kinds:
            sentences.append(
                "Where the loss is spread across the window, no single edit is named as the event."
            )
        if "too_short" in kinds:
            sentences.append(
                "Where the sharpest edit is shorter than five minutes, that edit is not named as the event."
            )
        if "endpoints" in kinds:
            sentences.append(
                "Where the compared revisions are the two ends of the window, that comparison is not one edit."
            )
        intro = " ".join(sentences)
    else:
        intro = "Events bounded by stable revisions where long-lived wording was substantially replaced."
    return (
        f'<h2>{count} confirmed {_glossary_term("rewrite-episode", "rewrite episode")}'
        f'{"s" if count != 1 else ""}</h2>'
        f'<p>{intro}</p>'
        f'{horizon_note}{_durable_spine_explanation()}{candidate_analysis}'
        f'{legacy_episode_table}{receipts}'
        '<p class="muted">Attribution describes public revision-history associations and origin authorship. '
        'It does not establish bias, motive, or misconduct.</p>'
    )


def sources_section(article, src):
    if not src:
        return ""
    records = src.get("episodes") if isinstance(src.get("episodes"), list) else None
    if records:
        return _episode_analysis_section(
            records, "sources", lambda episode: _sources_result(article, episode),
        )
    return _sources_result(article, src)


def _sources_result(article, src):
    """Render one citation-source comparison."""
    b, a = src["before"], src["after"]
    n_add, n_drop = len(src.get("added") or []), len(src.get("dropped") or [])

    def mix(m):
        return ", ".join(f"{esc(k)} {v}%" for k, v in (m or {}).items()) or "—"

    def rows(items):
        out = "".join(
            f'<tr><td>{esc(x["domain"])}</td>'
            f'<td class="fromto">{x["from"]} → {x["to"]}</td></tr>'
            for x in items[:12]
        )
        return out or '<tr><td colspan="2" class="muted">none in top list</td></tr>'

    return (
        '<h2>How the footnotes changed</h2>'
        f'<p class="lead">{WHAT["sources"]}</p>'
        f'{_analysis_dating(src)}'
        f'<p class="brief-sum">Looking at <b>{esc(src.get("span", ""))}</b>: '
        f'<b>{n_add}</b> websites were cited more (or newly), <b>{n_drop}</b> less (or dropped). '
        f'Number of footnotes: {b.get("refs", "—")} → {a.get("refs", "—")}. '
        f'Different websites: {b.get("n_domains", "—")} → {a.get("n_domains", "—")}.</p>'
        f'<p>Mix of citation types: <b>{mix(b.get("cite_mix"))}</b> → <b>{mix(a.get("cite_mix"))}</b>.</p>'
        '<div class="srcgrid">'
        '<div class="tablewrap"><table><thead><tr><th scope="col">cited more often</th>'
        f'<th scope="col">before → after</th></tr></thead><tbody>{rows(src.get("added") or [])}</tbody></table></div>'
        '<div class="tablewrap"><table><thead><tr><th scope="col">cited less often</th>'
        f'<th scope="col">before → after</th></tr></thead><tbody>{rows(src.get("dropped") or [])}</tbody></table></div>'
        '</div>'
        '<p class="muted">Counted from the article’s own footnotes. '
        'We list domains only — we do <b>not</b> call any source trustworthy or untrustworthy.</p>'
    )


# Markup / boilerplate tokens that rarely help a human read lexical drift.
_LEX_NOISE = {
    "thumb", "alt", "left", "right", "px", "upright", "frameless", "frame", "border",
    "cite", "ref", "refs", "nbsp", "mdash", "ndash", "amp", "quot", "lt", "gt",
    "category", "file", "image", "jpg", "jpeg", "png", "svg", "webp", "http", "https",
    "www", "com", "org", "html", "php", "also", "however", "while", "which", "their",
    "there", "these", "those", "would", "could", "should", "about", "after", "before",
    "between", "through", "during", "under", "over", "into", "from", "with", "without",
    "that", "this", "than", "then", "when", "where", "what", "were", "been", "have",
    "has", "had", "are", "was", "will", "can", "may", "might", "must", "shall",
}


def _filter_lex_terms(items, limit=12):
    out = []
    for x in items or []:
        term = (x.get("term") or "").strip().lower()
        if not term or term in _LEX_NOISE or len(term) < 3:
            continue
        if term.isdigit():
            continue
        out.append(x)
        if len(out) >= limit:
            break
    return out


def _term_chips(items, kind):
    """Visual before→after chips instead of a stats table."""
    if not items:
        return f'<p class="muted">No standout {kind} terms after filtering markup noise.</p>'
    chips = []
    for x in items:
        term = esc(x.get("term", ""))
        b, a = x.get("before", 0), x.get("after", 0)
        chips.append(
            f'<li class="term-chip {kind}"><span class="term">{term}</span>'
            f'<span class="term-count">{b} → {a}</span></li>'
        )
    return f'<ul class="term-list" aria-label="{kind} terms">{"".join(chips)}</ul>'


def _lexical_comparison_span(lex, confirmation):
    span = lex.get("span", "")
    if confirmation.get("status") != "not_confirmed" or lex.get("pivot") is None:
        return span
    before = lex.get("before") or {}
    after = lex.get("after") or {}
    interval = (
        f'{before["date"]} -> {after["date"]}'
        if before.get("date") and after.get("date")
        else "the selected before-and-after versions"
    )
    return (
        f'{interval} (around L1 candidate date {lex["pivot"]}; '
        'exact checking did not confirm a durable rewrite)'
    )


_IDEAS_NOTE = (
    "These are extracted ideas, not a count; grouping can merge two claims or miss a change. "
    "The sentence is the evidence. The score is not importance. "
    "The layer does not decide what the change means."
)


def _ideas_records(record):
    if not isinstance(record, dict):
        return []
    episodes = record.get("episodes")
    if isinstance(episodes, list):
        return [episode for episode in episodes if isinstance(episode, dict)]
    if record.get("analysis_status") or isinstance(record.get("rows"), list):
        return [record]
    return []


def _ideas_available(record):
    """An episode is available only after a comparison returned rows, including an empty list."""
    return any(
        episode.get("analysis_status") == "available" and isinstance(episode.get("rows"), list)
        for episode in _ideas_records(record)
    )


def _ideas_layer(article, f):
    record = f.ideas.get(article)
    available = _ideas_available(record)
    if available:
        body = (
            f'<p class="layer-note">{esc(_IDEAS_NOTE)}</p>'
            '<p class="layer-note">The grouped changes, with both sentences when a value changed, '
            f'are on the <a href="#ideas">Ideas</a> tab. A low score stays on the page.</p>'
        )
    else:
        body = (
            f'<p class="layer-note">{esc(_IDEAS_NOTE)}</p>'
            '<p class="layer-note">This check was not run. Missing coverage is not a finding that '
            'the meaning stayed the same.</p>'
        )
    return _analysis_layer(
        "l26", "L2.6", "Ideas",
        "Which ideas changed?",
        "Ran" if available else "Not run",
        body,
    )


def _idea_score(row):
    try:
        return f"{float(row.get('confidence')):.2f}"
    except (TypeError, ValueError):
        return ""


def _idea_row(row):
    kind = {"changed": "Changed", "added": "Added", "removed": "Removed"}.get(row.get("kind"), "Changed")
    score = _idea_score(row)
    score_html = f' <span class="muted">score {esc(score)}</span>' if score else ""
    parts = [
        f'<li class="idea-row"><p><b>{esc(kind)}</b> {esc(row.get("thing") or "")}'
        f' / {esc(row.get("relation") or "")}{score_html}</p>'
    ]
    before_value = row.get("before_value")
    after_value = row.get("after_value")
    if before_value is not None or after_value is not None:
        value = ""
        if before_value is not None:
            value += f'<del>{esc(before_value)}</del> '
        if after_value is not None:
            value += f'<ins>{esc(after_value)}</ins>'
        parts.append(f"<p>{value}</p>")
    if row.get("before_sentence"):
        parts.append(f'<p>{esc(row["before_sentence"])}</p>')
    if row.get("after_sentence"):
        parts.append(f'<p>{esc(row["after_sentence"])}</p>')
    parts.append("</li>")
    return "".join(parts)


def _ideas_result(record):
    rows = record.get("rows") or []
    if rows:
        listed = f'<ol class="idea-rows">{"".join(_idea_row(row) for row in rows)}</ol>'
    else:
        listed = (
            '<p class="muted">No idea was added, removed, or changed. '
            'That is an empty comparison, not a finding that the meaning stayed the same.</p>'
        )
    return (
        '<h2>Which ideas changed?</h2>'
        f'<p class="lead">{WHAT["ideas"]}</p>'
        f'{_analysis_dating(record)}'
        f'{listed}'
    )


def ideas_section(record):
    if not _ideas_available(record):
        return ""
    return (
        f'<p class="muted">{esc(_IDEAS_NOTE)}</p>'
        + _episode_analysis_section(_ideas_records(record), "ideas", _ideas_result)
    )


def lexical_section(lex, confirmation=None):
    if not lex:
        return ""
    records = lex.get("episodes") if isinstance(lex.get("episodes"), list) else None
    if records:
        return _episode_analysis_section(
            records, "lexical", lambda episode: _lexical_result(episode, confirmation),
        )
    return _lexical_result(lex, confirmation)


def _lexical_result(lex, confirmation=None):
    """Render one lexical comparison."""
    confirmation = confirmation or {}
    over = _filter_lex_terms(lex.get("overrepresented_after_terms") or lex.get("gained_terms") or [])
    under = _filter_lex_terms(lex.get("underrepresented_after_terms") or lex.get("lost_terms") or [])
    b = lex.get("before") or {}
    a = lex.get("after") or {}
    try:
        jsd = float(lex.get("js_divergence") or 0)
    except (TypeError, ValueError):
        jsd = 0.0
    lab = _lex_label(jsd) or "small vocabulary change"
    span = _lexical_comparison_span(lex, confirmation)
    window = lex.get("episode_window") or {}
    compared = (b.get("rev"), a.get("rev"))
    exact = (window.get("before_revid"), window.get("after_revid"))
    pair_note = ""
    if exact[0] and exact[1] and compared[0] and exact != compared:
        pair_note = (
            '<p class="muted">The closest edit inside this window is a separate receipt '
            'on the Rewrite tab. This comparison is the full window.</p>'
        )
    return (
        '<h2>Which words grew or shrank?</h2>'
        f'<p class="lead">{WHAT["lexical"]}</p>'
        f'{_analysis_dating(lex)}'
        f'<p class="brief-sum">Comparing <b>{esc(span)}</b>. '
        f'Rough word count: {b.get("tokens", 0):,} → {a.get("tokens", 0):,}. '
        f'Overall: <b>{esc(lab)}</b>.</p>'
        '<p class="muted">This score is a natural-log Jensen–Shannon divergence, bounded by ln 2. '
        'The wording bands are operational.</p>'
        f'{pair_note}'
        '<div class="srcgrid">'
        f'<div><h3 class="col-h">Used more afterward</h3>{_term_chips(over, "up")}</div>'
        f'<div><h3 class="col-h">Used less afterward</h3>{_term_chips(under, "down")}</div>'
        '</div>'
        '<p class="muted">These lists rank add-one-half smoothed log-odds by their standard error. '
        'There is no background corpus in the prior. These are the standout words, '
        'not a full dictionary of the article. Boring markup words are filtered out. '
        'Treat this as a hint, not a conclusion.</p>'
    )


def profile_line(prof):
    """Readable authorship / recency context. No editor names."""
    if not prof or prof.get("reason"):
        return ""
    conc = prof.get("top10_editor_share") or 0
    if conc >= 85:
        conc_note = "most of the current text comes from a small group of accounts"
    elif conc >= 70:
        conc_note = "a fairly small group of accounts wrote much of the current text"
    else:
        conc_note = "authorship is more spread out"
    horizon = prof.get("horizon")
    horizon_note = f' Snapshot data on this page runs through <b>{esc(horizon)}</b>.' if horizon else ""
    return (
        f'<p class="profile">Half of the wording still on the page is about '
        f'<b>{prof["median_age_yrs"]} years</b> old or newer. '
        f'<b>{prof["pct_recent"]}%</b> was written in the last '
        f'{prof["recent_years"]:.0f} years. '
        f'The ten most active accounts wrote <b>{conc}%</b> of what is there now '
        f'({conc_note}; {prof["distinct_editors"]} different accounts overall). '
        f'{horizon_note}'
        f'<span class="muted">This is background only — a small group of writers is common on specialist pages.</span></p>'
    )


def _framing_records(fr):
    if not fr:
        return []
    episodes = fr.get("episodes")
    if isinstance(episodes, list):
        return episodes
    return [fr]


def _framing_record_has_comparison(record):
    if not record or record.get("error"):
        return False
    calls = (record.get("llm_usage") or {}).get("calls", 0)
    return bool(record.get("divergences")) or calls > 0


def _framing_result_available(fr):
    """A file records an available comparison only after inference produced a result."""
    if not fr:
        return False
    return any(_framing_record_has_comparison(record) for record in _framing_records(fr))


def _framing_tab_has_content(fr):
    """Whether framing_tab would render (insufficient episode receipts count; failures do not)."""
    if not fr or fr.get("error"):
        return False
    episodes = fr.get("episodes")
    if isinstance(episodes, list):
        return any(
            record.get("analysis_status", "available") == "available" and not record.get("error")
            for record in episodes
        )
    return _framing_result_available(fr)


def _framing_divergences(fr):
    return [
        divergence
        for record in _framing_records(fr)
        if _framing_record_has_comparison(record)
        for divergence in (record.get("divergences") or [])
    ]


def _framing_insufficient_note(fr):
    """Explain missing before/after lead receipts when comparison was skipped."""
    snapshots = fr.get("snapshots") or {}
    before = set(snapshots.get("before") or {})
    after = set(snapshots.get("after") or {})
    tried = sorted(before | after)
    if not tried:
        return ""
    gaps = []
    for lang in tried:
        if lang not in before:
            gaps.append(f"{lang}: no lead revision at or before the window start")
        elif lang not in after:
            gaps.append(f"{lang}: no lead revision at or after the window end")
    note = (
        "Fewer than two language editions had usable opening text at both ends of this window."
    )
    if gaps:
        note += " Partial receipts: " + "; ".join(gaps) + "."
    return note


def _temporal_change_cell(before_text, after_text, before_evidence, after_evidence):
    """Render before/after lead text; collapse when the pair is identical."""
    before = before_text or "not stated"
    after = after_text or "not stated"
    before_quote = before_evidence or "no quotation"
    after_quote = after_evidence or "no quotation"
    if before == after and before_quote == after_quote:
        return (
            f'<b>Unchanged:</b> {esc(before)}<br>'
            f'<span class="muted">&ldquo;{esc(before_quote)}&rdquo;</span>'
        )
    return (
        f'<b>Before:</b> {esc(before)}<br>'
        f'<span class="muted">&ldquo;{esc(before_quote)}&rdquo;</span><br>'
        f'<b>After:</b> {esc(after)}<br>'
        f'<span class="muted">&ldquo;{esc(after_quote)}&rdquo;</span>'
    )


def _analysis_dating(record):
    """Show Analysed <date>, or Last analysed <date> when a newer run did not replace it."""
    if not isinstance(record, dict):
        return ""
    date = _stamp_date(record.get("run_ts") or record.get("analysed_at") or record.get("asof"))
    attempt = record.get("last_attempt")
    if isinstance(attempt, dict):
        return _retained_notice({"date": date, "reason": attempt.get("reason") or "no reason was recorded"})
    return _analysed_stamp({"analysed_at": date})


def _framing_dating(fr):
    return _analysis_dating(fr)


def _rewrite_confirms_window(confirmation, pivot):
    """Whether the current rewrite receipt confirms this framing window.

    None means no receipt was passed, so the stored framing mode still chooses the label.
    """
    if confirmation is None:
        return None
    if confirmation.get("status") != "confirmed":
        return False
    start = str(pivot.get("start") or "")[:10]
    end = str(pivot.get("end") or "")[:10]
    for episode in _display_episodes(confirmation):
        episode_start = str(episode.get("candidate_start") or "")[:10]
        episode_end = str(episode.get("candidate_end") or "")[:10]
        if episode_start == start and episode_end == end:
            return True
    return False


def _is_temporal_framing(record):
    return record.get("mode") in ("candidate_relative", "pivot_relative")


def framing_lite_block(fr, confirmation=None):
    """Extra cross-language opening comparisons (when present)."""
    if not fr:
        return ""
    divs = _framing_divergences(fr)
    editions = fr.get("editions_compared") or []
    summary = fr.get("summary") or ""
    pivot = fr.get("pivot_window")
    mode = fr.get("mode") or ("pivot_informed_static" if pivot else "static")
    temporal = _is_temporal_framing(fr)
    pivot_note = ""
    if temporal and pivot:
        confirms = _rewrite_confirms_window(confirmation, pivot)
        if confirms is False:
            window_label = "L1 candidate window"
        else:
            window_label = "confirmed rewrite" if mode == "pivot_relative" else "L1 candidate window"
        pivot_note = (
            f'<p class="muted">Compared matched historical lead revisions at the endpoints of the '
            f'{window_label} from {esc(pivot.get("start", "?"))} to {esc(pivot.get("end", "?"))}.</p>'
        )
        if (confirmation or {}).get("status") == "unavailable":
            pivot_note += '<p class="muted">The rewrite verdict for this comparison is withheld.</p>'
    head = (
        f'<h3 class="col-h">Cross-language lead comparison</h3>'
        f'<p class="lead">{WHAT["framing"]}</p>'
    )
    if summary:
        head += f'<p class="brief-sum">{esc(summary)}</p>'
    head += _framing_dating(fr) + pivot_note
    if editions:
        head += f'<p class="muted">Languages compared: {esc(", ".join(editions))}.</p>'
    snapshots = fr.get("snapshots") or {}
    if temporal and snapshots:
        receipt_bits = []
        for lang in editions:
            before = (snapshots.get("before") or {}).get(lang) or {}
            after = (snapshots.get("after") or {}).get(lang) or {}
            links = []
            if before.get("revid"):
                links.append(
                    f'<a href="{oldid(lang, before["revid"])}" target="_blank" rel="noopener">'
                    f'{esc(lang)} before</a>'
                )
            if after.get("revid"):
                links.append(
                    f'<a href="{oldid(lang, after["revid"])}" target="_blank" rel="noopener">'
                    f'{esc(lang)} after</a>'
                )
            if links:
                receipt_bits.append(f'{esc(lang)}: {" / ".join(links)}')
        if receipt_bits:
            head += f'<p class="muted">Version receipts: {" · ".join(receipt_bits)}</p>'
    if not _framing_result_available(fr):
        insufficient = _framing_insufficient_note(fr)
        if insufficient:
            return head + f'<p class="muted">{esc(insufficient)}</p>'
        return head + '<p class="muted">No comparison result is available for this run.</p>'
    if not divs:
        return head + '<p class="muted">No clear differences were recorded in this check.</p>'

    verdict_cls = {
        "contradict": "v-c", "differ": "v-d", "absent_en": "v-d",
        "absent_other": "v-i", "agree": "v-a",
    }
    v_plain = {
        "contradict": "contradict",
        "differ": "differ",
        "absent_en": "missing in English",
        "absent_other": "missing elsewhere",
        "agree": "agree",
    }
    rows = ""
    temporal_plain = {
        "english_moved_away": "English moved away",
        "english_converged": "English converged",
        "parallel_change": "parallel change",
        "difference_persisted": "difference persisted",
        "unclear": "unclear change",
    }
    temporal_cls = {
        "english_moved_away": "v-c",
        "english_converged": "v-a",
        "parallel_change": "v-i",
        "difference_persisted": "v-d",
        "unclear": "v-i",
    }
    for d in divs:
        v = d.get("verdict", "differ")
        if temporal:
            temporal_read = d.get("temporal_read", "unclear")
            cls = temporal_cls.get(temporal_read, "v-i")
            en_says = _temporal_change_cell(
                d.get("en_before"), d.get("en_after"),
                d.get("evidence_en_before"), d.get("evidence_en_after"),
            )
            other_says = _temporal_change_cell(
                d.get("other_before"), d.get("other_after"),
                d.get("evidence_other_before"), d.get("evidence_other_after"),
            )
        else:
            cls = verdict_cls.get(v, "v-i")
            other_says = esc(d.get("other_says") or "")
            ev_other = d.get("evidence_other")
            if ev_other:
                other_says += f'<br><span class="muted">&ldquo;{esc(ev_other)}&rdquo;</span>'
            en_says = esc(d.get("en_says") or "")
            ev_en = d.get("evidence_en")
            if ev_en:
                en_says += f'<br><span class="muted">&ldquo;{esc(ev_en)}&rdquo;</span>'
        eds = ", ".join(d.get("editions_differ") or [])
        comparison = temporal_plain.get(temporal_read, "unclear change") if temporal else v_plain.get(v, v)
        rows += (
            f'<tr><td>{esc(d.get("topic", ""))}</td>'
            f'<td><span class="badge {cls}">{esc(comparison)}</span></td>'
            f'<td>{en_says}</td><td>{other_says}</td>'
            f'<td class="muted" style="font-size:.82rem">{esc(eds)}</td></tr>'
        )
    table = (
        f'<div class="tablewrap"><table>'
        f'<thead><tr><th scope="col">topic</th><th scope="col">how they compare</th>'
        f'<th scope="col">English {"change" if temporal else "says"}</th>'
        f'<th scope="col">other language(s) {"change" if temporal else "say"}</th>'
        f'<th scope="col">languages</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
    )
    return (
        head
          + ('' if temporal else '<p class="legend"><span class="badge v-c">contradict</span> opposite claims · '
              '<span class="badge v-d">differ</span> different emphasis · '
              '<span class="badge v-i">missing</span> only one side mentions it</p>')
        + table
        + '<p class="muted">Differences are invitations to read both sides — not a score of who is right.</p>'
    )


def framing_tab(article, f):
    """Render the current cross-language lead comparison when available."""
    fr = f.framings.get(article)
    confirmation = f.confirmations.get(article)
    records = fr.get("episodes") if isinstance(fr, dict) and isinstance(fr.get("episodes"), list) else None
    if records:
        if not any(record.get("analysis_status") == "available" for record in records):
            return ""
        return _episode_analysis_section(
            records, "framing", lambda record: framing_lite_block(record, confirmation),
        )
    if not _framing_result_available(fr):
        return ""
    return framing_lite_block(fr, confirmation)


def _layer_flags(article, f):
    has_lex = article in f.lexical
    rewrite_state = _rewrite_state(article, f)
    has_src = article in f.sources
    framing = f.framings.get(article) or {}
    has_framing = _framing_result_available(framing) or _framing_tab_has_content(framing)
    has_facts = bool(f.factchecks.get(article))
    has_rev = bool(_version_records(f.receipts.get(article), framing))
    return [
        ("Rewrite",
         rewrite_state != "unavailable" or bool(_retained_analysis(article, f)), "not available"),
        ("Vocabulary", has_lex, "not available"),
        ("Ideas", _ideas_available(f.ideas.get(article)), "not available"),
        ("Citations", has_src, "not available"),
        ("Framing", has_framing, "not available"),
        ("Facts", has_facts, "not available"),
        ("Versions", has_rev, "not available"),
    ]


def article_page(article, f, categories=None):
    categories = categories or {}
    diff, pv = f.diffs.get(article), f.pivots.get(article)
    src = f.sources.get(article)
    lex = f.lexical.get(article)
    lead = headline(article, f)
    layers = _layer_flags(article, f)
    panels = [("Overview", overview_section(article, f, layers), "overview")]
    confirmation = f.confirmations.get(article)
    retained = _retained_analysis(article, f)
    if confirmation:
        rewrite_html = confirmation_section(confirmation, pv, slugify(article))
        if retained:
            # Keep the prior date and reason. Do not link redline pages left on disk:
            # a withheld or stale verdict is not a current finding.
            rewrite_html += _retained_notice(retained)
        panels.append(("Rewrite", rewrite_html, "diff"))
    elif pv:
        chart = _interval_profile_chart({"coarse_verdict": "PIVOT?", "status": "candidate"})
        notice = _retained_notice(retained) if retained else ""
        panels.append((
            "Rewrite",
            notice + render_pivots(pv, slugify(article)) + _durable_spine_explanation() + chart,
            "diff",
        ))
    elif diff:
        chart = _interval_profile_chart({"coarse_verdict": "PIVOT?", "status": "candidate"})
        panels.append(("Rewrite", diff_section(diff) + _durable_spine_explanation() + chart, "diff"))
    else:
        rewrite_state, rewrite_reason = _rewrite_info(article, f)
        panels.append(("Rewrite", missing_diff_section(rewrite_state, rewrite_reason), "diff"))
    if lex:
        panels.append(("Vocabulary", lexical_section(lex, confirmation), "lexical"))
    idea_record = f.ideas.get(article)
    if _ideas_available(idea_record):
        panels.append(("Ideas", ideas_section(idea_record), "ideas"))
    if src:
        panels.append(("Citations", sources_section(article, src), "sources"))
    framing_html = framing_tab(article, f)
    if framing_html:
        panels.append(("Framing", framing_html, "framing"))
    fcs = f.factchecks.get(article)
    if fcs:
        panels.append(("Facts", fact_section(article, fcs), "facts"))
    rec = f.receipts.get(article)
    if _version_records(rec, f.framings.get(article)):
        panels.append(("Versions", receipts_section(rec, f.framings.get(article)), "revisions"))
    cat = _category_for(article, categories)
    body = (
        '<div class="page-intro"><a class="article-back" href="../findings.html">'
        '&larr; Back to all analyses</a>'
        f'<p class="kicker">{esc(cat)}</p><h1>{esc(article)}</h1>'
        f'<p class="summary">{esc(lead)}</p>'
        '<p class="disclaimer">Something to inspect — not a judgment of bias or bad faith.</p></div>'
        f'<div class="workspace">{tabs(panels)}</div>'
    )
    return render_page(
        title=f"{article} — WikiDrift",
        body=body, root="../", path=f"article/{slugify(article)}.html",
        description=lead, active="findings",
    )


INDEX_JS = _asset("index.js")


def _fmt_pwr(n):
    """Compact PWR-mass label: 827,154 → '827k'."""
    return f"{n // 1000}k" if n >= 1000 else str(n)


def signal_badges(article, f, score=None):
    """Short plain cues for the findings list."""
    badges = []
    pwr = pivot_score(article, f)
    top = _top_pivot(article, f)
    if top:
        tier = "high" if pwr >= 200_000 else ("med" if pwr >= 50_000 else "")
        when = top.get("start") or "rewrite"
        pct = top.get("peak_pct")
        prefix = "rewrite" if _pivot_status(top) == "confirmed" else "candidate"
        label = f"{prefix} {when}" + (f" · {_pwr_read(pct)}" if pct is not None else "")
        cls = f"sig {tier}".strip()
        badges.append(f'<span class="{cls}">{esc(label)}</span>')
    elif article in f.diffs:
        badges.append('<span class="sig med">large rewrite</span>')

    jsd = lexical_score(article, f)
    lab = _lex_label(jsd)
    if lab and article in f.lexical:
        badges.append(f'<span class="sig lex">{esc(lab)}</span>')

    fact_counts = _fact_counts(f.factchecks.get(article) or {})
    n_contra = fact_counts.get("contradict", 0)
    n_differ = fact_counts.get("differ", 0)
    if n_contra:
        fact_lbl = "1 contradiction" if n_contra == 1 else f"{n_contra} contradictions"
        badges.append(f'<span class="sig fact">{fact_lbl}</span>')
    elif n_differ:
        fact_lbl = "1 detail differs" if n_differ == 1 else f"{n_differ} details differ"
        badges.append(f'<span class="sig fact">{fact_lbl}</span>')

    fr = f.framings.get(article) or {}
    framing_divs = _framing_divergences(fr)
    if framing_divs:
        has_contradict = any(d.get("verdict") == "contradict" for d in framing_divs)
        badge_cls = "sig framing-c" if has_contradict else "sig framing"
        label = "openings contradict" if has_contradict else "openings differ"
        badges.append(f'<span class="{badge_cls}">{label}</span>')

    prof = f.profiles.get(article) or {}
    conc = prof.get("top10_editor_share") or 0
    if conc >= 85:
        badges.append('<span class="sig conc">few writers dominate</span>')
    elif conc >= 70:
        badges.append('<span class="sig conc">few main writers</span>')

    if article in f.l4:
        badges.append('<span class="sig">found via related edits</span>')
    return "".join(badges)


def _lexical_focus(lex):
    """The vocabulary result for the largest durable window, else the saved comparison."""
    episodes = lex.get("episodes") if isinstance(lex.get("episodes"), list) else None
    if not episodes:
        return lex

    def mass(record):
        window = record.get("episode_window") or {}
        try:
            return float(window.get("pwr_mass") or 0)
        except (TypeError, ValueError):
            return 0.0

    available = [record for record in episodes if record.get("analysis_status") != "unavailable"]
    return max(available or episodes, key=mass)


def _lexical_window_note(lex):
    """Name the window the overview wording card follows."""
    focus = _lexical_focus(lex)
    window = focus.get("episode_window") or {}
    start, end = window.get("start"), window.get("end")
    if not start or not end:
        return ""
    episodes = lex.get("episodes") if isinstance(lex.get("episodes"), list) else []
    if len(episodes) > 1:
        return f"Largest window: {esc(start)} → {esc(end)}. "
    return f"{esc(start)} → {esc(end)}. "


def lexical_score(article, f):
    lex = f.lexical.get(article) or {}
    focus = _lexical_focus(lex)
    try:
        return float(focus.get("js_divergence", 0) or 0)
    except Exception:
        return 0.0


def pivot_score(article, f):
    """Top PWR-mass across confirmed pivots for this article (0 if none)."""
    pv = f.pivots.get(article) or {}
    pivs = pv.get("pivots") or []
    try:
        return max((int(p.get("pwr_mass") or 0) for p in pivs), default=0)
    except Exception:
        return 0


def index_page(articles, f, categories=None):
    categories = categories or {}
    cats = sorted({_category_for(a, categories) for a in articles})
    chips = (
        '<button type="button" class="fchip active" data-cat="all" aria-pressed="true">All</button>'
        + "".join(
            f'<button type="button" class="fchip" data-cat="{esc(c)}" aria-pressed="false">{esc(c)}</button>'
            for c in cats
        )
    )
    rows = []
    for a in articles:
        h = headline(a, f)
        cat = _category_for(a, categories)
        lex_sc = lexical_score(a, f)
        pwr_sc = pivot_score(a, f)
        badges = signal_badges(a, f)
        meta_html = f'<div class="f-meta">{badges}</div>' if badges else '<div class="f-meta"></div>'
        search_blob = " ".join([
            a, h, cat,
            "rewrite" if pwr_sc or a in f.diffs else "",
            "vocabulary" if a in f.lexical else "",
            "facts" if f.factchecks.get(a) else "",
            "framing" if _framing_result_available(f.framings.get(a)) else "",
        ]).lower()
        rows.append(
            f'<a class="finding" href="article/{slugify(a)}.html" data-cat="{esc(cat)}" '
            f'data-title="{esc(a.lower())}" data-score="{pwr_sc or lex_sc}" '
            f'data-lex="{lex_sc}" data-pwr="{pwr_sc}" '
            f'data-text="{esc(search_blob)}">'
            f'<div class="f-head"><span class="kicker">{esc(cat)}</span>'
            f'<h2>{esc(a)}</h2></div>'
            f'<div class="f-body"><p>{esc(h)}</p>{meta_html}</div>'
            f'<span class="f-go" aria-hidden="true">→</span></a>'
        )
    intro = f'<div class="page-intro">{FINDINGS_BODY}</div>'
    controls = (
        '<div class="controls"><input id="q" class="search" type="search" '
        'placeholder="Search articles or terms…" aria-label="Search findings">'
        f'<div class="filters" role="group" aria-label="Filter by topic">{chips}</div>'
        '<label class="sortlab">Sort <select id="sort" class="sortsel" aria-label="Sort findings">'
        '<option value="pwr">Largest rewrite first</option>'
        '<option value="lex">Biggest wording shift</option>'
        '<option value="az" selected>A–Z</option>'
        '<option value="cat">Topic</option></select></label>'
        '<span id="count" class="count" role="status" aria-live="polite"></span></div>'
    )
    body = (
        intro + '<div class="workspace">' + controls
        + f'<div class="findings">{"".join(rows)}</div>'
        + '<p id="empty" hidden>No pages match this filter.</p>'
        + '<nav class="pager" id="pager" aria-label="Findings pages"></nav></div>' + INDEX_JS
    )
    return render_page(
        title="Findings — WikiDrift",
        body=body, path="findings.html",
        description="Browse WikiDrift findings: how Wikipedia articles changed, and how languages differ.",
        active="findings",
    )


def _unlink_unpublished_article_links(body, articles):
    published = {f"{slugify(article)}.html" for article in articles}

    def retain_or_unlink(match):
        target_path = urllib.parse.unquote(urllib.parse.urlsplit(match.group("target")).path)
        target_name = target_path.rsplit("/", 1)[-1]
        return match.group(0) if target_name in published else match.group("label")

    pattern = r'<a\b[^>]*\bhref="article/(?P<target>[^"]+)"[^>]*>(?P<label>.*?)</a>'
    return re.sub(pattern, retain_or_unlink, body)


def _summary_counts(articles, f):
    examples = ("Climate change", "Water", "Unmoved mover", "Elizabeth Warren", "Xi Jinping",
                "Democratic Socialists of America", "Socialism", "Capitalism",
                "Democratic Party (United States)", "Republican Party (United States)")
    rows = []
    for article in examples:
        if article not in articles:
            continue
        record = f.confirmations.get(article) or {}
        episodes = _display_episodes(record) if record.get("status") != "unavailable" else []
        if episodes:
            result = str(len(episodes))
        elif record.get("status") == "not_confirmed":
            result = "None confirmed"
        else:
            result = "No current result"
        rows.append(
            f'<tr><th scope="row"><a href="article/{slugify(article)}.html">{esc(article)}</a></th>'
            f'<td>{result}</td></tr>'
        )
    if not rows:
        return ""
    return (
        '<table><thead><tr><th scope="col">Selected articles</th>'
        '<th scope="col">Confirmed rewrites</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _selected_histories(articles, f):
    """Use the same interval data as Rewrite. Never plot a missing value as zero."""
    cards = []
    for title, subject in (
        ("Climate change", "Environment"),
        ("Bar Kokhba Revolt", "History"),
        ("Chess", "Games"),
    ):
        record = f.confirmations.get(title) or {}
        if title not in articles or record.get("status") not in {"confirmed", "not_confirmed"}:
            continue
        rows = record.get("interval_profile") or []
        if not rows:
            continue
        bars = []
        for row in rows:
            label = f"{row['start']} to {row['end']}"
            value = row.get("pwr_loss")
            if value is None or row.get("eligible") is False:
                bars.append(f'<i class="gap" title="{esc(label)}: excluded"></i>')
            else:
                bars.append(f'<i style="height:{float(value):.2f}%" title="{esc(label)}: {value}%"></i>')
        cards.append(
            f'<a class="history" href="article/{slugify(title)}.html">'
            f'<span class="subject">{subject}</span><h3>{title}</h3>'
            f'<div class="mini" aria-hidden="true">{"".join(bars)}</div>'
            f'<div class="years"><span>{rows[0]["start"][:4]}</span>'
            f'<span>{rows[-1]["end"][:4]}</span></div></a>'
        )
    if not cards:
        return ""
    return (
        '<section class="selected"><div class="section-head"><h2>Selected article histories</h2>'
        f'<a href="findings.html">View all {len(articles)} articles</a></div>'
        f'<div class="histories">{"".join(cards)}</div>'
        '<p class="key">Each bar shows the share of wording lost between two snapshots, '
        'giving more weight to words that lasted longer. '
        '<a href="glossary.html#persistence-weighted-loss">How to read the measure</a></p></section>'
    )


def simple_page(title, body, active, path=None):
    path = path or (f"{active}.html" if active != "about" else "index.html")
    page_title = {
        "about": "About WikiDrift",
        "methodology": "How WikiDrift works",
        "glossary": "Glossary — WikiDrift",
    }.get(active, f"{title} — WikiDrift")
    desc = {
        "about": "Explore Wikipedia rewrites, compare language editions and trace changes back to public revisions.",
        "methodology": "How WikiDrift measures rewrites and language differences — in plain language.",
        "glossary": "Glossary of terms for WikiDrift pages.",
    }.get(active, f"{title} — WikiDrift.")
    return render_page(
        title=page_title,
        body=body if active == "about" else f'<div class="prose">{body}</div>',
        path=path,
        description=desc,
        active=active,
    )


def trust_report_payload(report):
    """Return the build trust report with corpus-level publication counts."""
    withheld = report.get("withheld") or []
    counts = {
        "published": len(report.get("published") or []),
        "withheld": len(withheld),
        "quarantined": 0,
        "unstable": 0,
        "stale": 0,
        "legacy_incompatible": 0,
    }
    for item in withheld:
        status = item.get("status")
        if status in counts:
            counts[status] += 1
    return {"counts": counts, **report}


def trust_report_page(report):
    """Render specific withholding reasons for build operators and researchers."""
    payload = trust_report_payload(report)
    counts = payload["counts"]
    rows = "".join(
        "<tr>"
        f"<td>{esc(item['article'])}</td><td>{esc(item['artifact_kind'])}</td>"
        f"<td>{esc(item['status'])}</td><td>{esc(item['reason'])}</td>"
        f"<td>{esc(item['path'])}</td></tr>"
        for item in payload["withheld"]
    ) or '<tr><td colspan="5">No artifacts withheld.</td></tr>'
    body = (
        "<h1>Corpus trust report</h1>"
        f"<p>{counts['published']} published · {counts['withheld']} withheld · "
        f"{counts['quarantined']} quarantined · {counts['unstable']} unstable · "
        f"{counts['stale']} stale · {counts['legacy_incompatible']} legacy-incompatible</p>"
        "<div class=\"table-wrap\"><table><thead><tr><th>Article</th><th>Artifact</th>"
        "<th>State</th><th>Reason</th><th>File</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div>"
    )
    return simple_page("Corpus trust report", body, None, path="trust-report.html")


ABOUT_BODY = _md_asset("about")
FINDINGS_BODY = _md_asset("findings")
SUMMARY_BODY = _md_asset("summary")

GLOSSARY_BODY = _md_asset("glossary")

METHODOLOGY_BODY = _md_asset("methodology")


CSS = _asset("style.css")


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Build static WikiDrift site")
    parser.add_argument(
        "--llm-categories",
        action="store_true",
        help="Use LLM to categorize topics for index filters (cached in findings)",
    )
    parser.add_argument(
        "--refresh-categories",
        action="store_true",
        help="Refresh cached LLM categories for all topics (implies --llm-categories)",
    )
    parser.add_argument("--provider", default=None, help="LLM provider override for category classification")
    parser.add_argument("--model", default=None, help="LLM model override for category classification")
    parser.add_argument("--base-url", dest="base_url", default=None,
                        help="LLM base URL override for category classification")
    parser.add_argument("--category-cache", default=str(CATEGORY_CACHE),
                        help="Path to persisted topic-category cache JSON")
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    f = gather()
    articles = f.articles()
    use_llm_categories = args.llm_categories or args.refresh_categories
    categories = resolve_categories(
        articles,
        use_llm=use_llm_categories,
        refresh=args.refresh_categories,
        cache_path=pathlib.Path(args.category_cache),
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
    )
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "article").mkdir(exist_ok=True)
    for stale in (SITE / "article").glob("*.html"):
        stale.unlink()
    (SITE / "style.css").write_text(CSS, encoding="utf-8")
    (SITE / "site.js").write_text(_asset("site.js"), encoding="utf-8")
    (SITE / "CNAME").write_text(CUSTOM_DOMAIN + "\n", encoding="utf-8")
    (SITE / ".nojekyll").write_text("", encoding="utf-8")
    # Homepage is About; findings live at findings.html. about.html kept as an alias for old links.
    (SITE / "globe.jpg").write_bytes((VIEWER / "globe.jpg").read_bytes())
    about = ABOUT_BODY.replace("<!-- histories -->", _selected_histories(articles, f))
    about_home = simple_page("About", about, "about", path="index.html")
    (SITE / "index.html").write_text(about_home, encoding="utf-8")
    (SITE / "about.html").write_text(simple_page("About", about, "about", path="about.html"), encoding="utf-8")
    (SITE / "findings.html").write_text(index_page(articles, f, categories), encoding="utf-8")
    summary_body = _unlink_unpublished_article_links(SUMMARY_BODY, articles)
    summary_body = summary_body.replace("<!-- counts -->", _summary_counts(articles, f))
    (SITE / "summary.html").write_text(
        simple_page("Summary of findings", summary_body, None, path="summary.html"), encoding="utf-8")
    (SITE / "methodology.html").write_text(
        simple_page("How it works", METHODOLOGY_BODY, "methodology"), encoding="utf-8")
    # Still published at glossary.html so old bookmarks work; page is "Glossary."
    (SITE / "glossary.html").write_text(
        simple_page("Glossary", GLOSSARY_BODY, "glossary"), encoding="utf-8")
    trust_payload = trust_report_payload(f.trust_report)
    (SITE / "trust-report.json").write_text(
        json.dumps(trust_payload, indent=2, sort_keys=True), encoding="utf-8"
    )
    (SITE / "trust-report.html").write_text(
        trust_report_page(f.trust_report), encoding="utf-8"
    )
    for a in articles:
        (SITE / "article" / f"{slugify(a)}.html").write_text(article_page(a, f, categories), encoding="utf-8")
        if a in f.pivots:
            for i, p in enumerate(f.pivots[a]["pivots"]):
                (SITE / "article" / f"{slugify(a)}.p{i}.html").write_text(
                    pivot_page(a, p, i, f.pivots[a], _retained_analysis(a, f), f.confirmations.get(a)),
                    encoding="utf-8",
                )
    print(f"built {len(articles)} article pages + home(about)/findings/summary/methodology/glossary -> {SITE}")
    print(f"CNAME {CUSTOM_DOMAIN}")
    for a in articles:
        extras = "".join(t for t, has in (("P", a in f.pivots), ("D", a in f.diffs), ("B", a in f.blames),
                                           ("4", a in f.l4)) if has)
        print(f"  - {a}{' [' + extras + ']' if extras else ''}")


if __name__ == "__main__":
    main()
