"""viewer/export_l3.py — export L3 render data (before/after diff + blame) for the viewer.

Uses the wikidrift package over PUBLIC APIs only (Action + WikiWho) — no ANTHROPIC key — to emit
per-article JSON the static site renders:

  <slug>.diff.json  — same-language before/after-pivot prose (the rewrite made visible as a diff).
  <slug>.blame.json — WhoColor-style authorship of the current lead: each span attributed to the
                      editor + origin date, via WikiWho token o_rev_id joined to the revision timeline.

Fulfills L3 (spike 003, highlight-overlay). Writes to viewer/data/. Run: python viewer/export_l3.py
"""
import datetime as dt
import json
import pathlib
import sys
import uuid
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import duckdb  # noqa: E402

from wikidrift import config, drift, provenance, trust  # noqa: E402
from wikidrift.corpus import Corpus  # noqa: E402
from wikidrift.l5_crosslingual import fetch_asof  # noqa: E402
from wikidrift.pipeline import confirmation_is_fresh  # noqa: E402
from wikidrift.stance import prose_at  # noqa: E402

DATA = pathlib.Path(__file__).resolve().parent / "data"
BLAME_TOKENS = 1500                        # blame the lead only (full-article is a v2 paginated view)

# Simple before/after diff fallback (articles with no L1 pivot). None = auto (2yr before onset).
DIFF = {"Warsaw concentration camp": "2018-06-01"}
BLAME = ["Zionism"]


def _now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _describe_error(exc):
    message = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _write_json_atomic(path, obj, **dump_kwargs):
    """Replace *path* only once the new JSON is fully written, so a crash never truncates it."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(obj, ensure_ascii=False, **dump_kwargs), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _load_prior_pivots(output):
    """The last good pivots export at *output*, or None when absent, unreadable, or empty."""
    try:
        prior = json.loads(pathlib.Path(output).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(prior, dict) and isinstance(prior.get("pivots"), list) and prior["pivots"]:
        return prior
    return None


def _load_confirmation_artifact(findings_dir, article):
    """Load an L1 confirmation from *findings_dir*, or {} if missing/unreadable."""
    path = pathlib.Path(findings_dir) / drift.confirmation_name(article)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _confirmation_preference_score(confirmation):
    """Rank a confirmation for export: threshold contract first, then run_ts, then schema."""
    if not confirmation:
        return (0, "", 0)
    thresholds = confirmation.get("thresholds") or {}
    contract_match = 1 if thresholds == config.confirmation_thresholds() else 0
    run_ts = confirmation.get("run_ts") or ""
    schema = confirmation.get("schema_version") or 0
    return (contract_match, run_ts, schema)


def _prefer_fresher_source(article, options):
    """Choose findings_dir by fresher confirmation; keep a usable shard DB when present."""
    databases = [opt["database"] for opt in options if opt["database"].is_file()]
    database = databases[-1] if databases else options[-1]["database"]

    best = options[0]
    best_score = _confirmation_preference_score(
        _load_confirmation_artifact(best["findings_dir"], article)
    )
    for option in options[1:]:
        score = _confirmation_preference_score(
            _load_confirmation_artifact(option["findings_dir"], article)
        )
        if score > best_score:
            best = option
            best_score = score
    return {"findings_dir": best["findings_dir"], "database": database}


def published_article_sources(findings_dir=None, articles_dir=None):
    """Return each exportable article's owning paths.

    When both canonical findings and an article shard exist, prefer the *fresher*
    L1 confirmation (threshold contract match, then newer ``run_ts``) rather than
    blindly preferring the shard — stale shards previously caused export to mark
    rewrite unavailable and delete pivots.
    """
    use_default_shards = findings_dir is None and articles_dir is None
    findings_dir = pathlib.Path(findings_dir or config.FINDINGS)
    directories = [findings_dir]
    if use_default_shards:
        articles_dir = config.ARTICLES_DIR
    if articles_dir:
        articles_dir = pathlib.Path(articles_dir)
        if articles_dir.exists():
            directories.extend(
                article_dir / "findings"
                for article_dir in sorted(articles_dir.iterdir())
                if article_dir.is_dir() and article_dir.name != "_shared"
            )

    locations = {}
    for directory in directories:
        if not directory.exists():
            continue
        paths = list(directory.glob("*.profile.json"))
        paths.extend(directory.glob("*.l1-confirmation.json"))
        for path in paths:
            try:
                article = json.loads(path.read_text(encoding="utf-8")).get("article")
            except (OSError, json.JSONDecodeError):
                continue
            if article:
                locations.setdefault(article, []).append({
                    "findings_dir": directory,
                    "database": directory.parent / "provenance.duckdb",
                })
    sources = {
        article: _prefer_fresher_source(article, options)
        for article, options in locations.items()
    }
    return dict(sorted(sources.items()))


def published_articles(findings_dir=None, articles_dir=None):
    """Return the article names eligible for L3 export."""
    return list(published_article_sources(findings_dir, articles_dir))


def _before_date(article):
    con = duckdb.connect(str(config.DB), read_only=True)
    try:
        eps = drift.verdict_dict(con, article).get("episodes", [])
    finally:
        con.close()
    if eps:
        start = min(eps, key=lambda e: e["age_years"])["start"]      # YYYY-MM-DD
        return f"{int(start[:4]) - 2}{start[4:]}", f"L1 pivot onset {start} − 2yr"
    return "2022-07-01", "fallback (L1=HEALTHY)"


def export_diff(article, before=None, lang="en"):
    src = "override"
    if before is None:
        before, src = _before_date(article)
    rb, tsb, _, pb = fetch_asof(lang, article, f"{before}T00:00:00Z")
    ra, tsa, _, pa = fetch_asof(lang, article, None)
    out = {"article": article, "lang": lang, "before_source": src, "analysed_at": _now_iso(),
           "before": {"revid": rb, "ts": tsb, "date": before, "text": pb},
           "after": {"revid": ra, "ts": tsa, "text": pa}}
    _write_json_atomic(DATA / f"{config.slugify(article)}.diff.json", out)
    print(f"  diff {article}: before {before} ({len(pb):,} chars) vs now ({len(pa):,} chars)")


def export_blame(article):
    con = duckdb.connect(str(config.DB), read_only=True)
    try:
        corpus = Corpus(con)
        latest = corpus.latest_snap_rev(article)
        users = {rid: (u, ts) for rid, ts, u in corpus.revision_rows(article)}
    finally:
        con.close()
    if not latest:
        print(f"  blame {article}: no snapshot"); return
    rev = latest[0]
    toks = provenance.tokens_at(article, rev)[:BLAME_TOKENS]
    spans, cur = [], None
    for t in toks:
        orev, s = t["o_rev_id"], t.get("str", "")
        u, ts = users.get(orev, ("?", None))
        if cur and cur["o_rev_id"] == orev:
            cur["text"] += " " + s
        else:
            cur = {"o_rev_id": orev, "editor": u, "o_time": (ts or "")[:10], "text": s}
            spans.append(cur)
    out = {"article": article, "revid": rev, "tokens": len(toks), "spans": spans,
           "analysed_at": _now_iso()}
    _write_json_atomic(DATA / f"{config.slugify(article)}.blame.json", out)
    print(f"  blame {article}: {len(toks)} tokens (lead) → {len(spans)} authored spans, rev {rev}")


def _top(names):
    names = [n for n in names if n and n != "?"]
    return Counter(names).most_common(1)[0][0] if names else "?"


def _word_authors(toks, authors):
    """{lowercased word -> dominant editor} from word tokens only (skips markup/refs/punctuation),
    so the readable prose diff can be annotated with who added/wrote each passage (best-match)."""
    counts = {}
    for t in toks:
        s = t.get("str", "")
        if len(s) < 3 or not s.isalpha():
            continue
        counts.setdefault(s.lower(), Counter())[authors.get(t.get("o_rev_id"), "?")] += 1
    return {w: c.most_common(1)[0][0] for w, c in counts.items()}


def _report_missing_authorship(article, revision, tokens):
    if not tokens:
        print(f"  authorship {article} revision {revision}: unavailable; redline retained")


def _current_horizon(article, database=None):
    con = duckdb.connect(str(database or config.DB), read_only=True)
    try:
        return Corpus(con).latest_snapshot(article)
    finally:
        con.close()


def _confirmation_trust(article, confirmation, database=None):
    con = duckdb.connect(str(database or config.DB), read_only=True)
    try:
        return trust.resolve_artifact_trust(con, article, confirmation, "l1-confirmation")
    finally:
        con.close()


def _revision_authors(article, database=None):
    con = duckdb.connect(str(database or config.DB), read_only=True)
    try:
        return Corpus(con).revision_editor(article)
    finally:
        con.close()


def _authorship_for(article, before_revid, after_revid):
    before_tokens = provenance.tokens_at(article, before_revid)
    after_tokens = provenance.tokens_at(article, after_revid)
    _report_missing_authorship(article, before_revid, before_tokens)
    _report_missing_authorship(article, after_revid, after_tokens)
    return before_tokens, after_tokens


def _exact_pivot(article, episode, authors):
    """Materialize one exact episode; returns (pivot or None, pair label)."""
    before_revid = episode.get("before_revid")
    after_revid = episode.get("after_revid")
    pair = f"{before_revid}→{after_revid}"
    before_text = prose_at(before_revid)
    after_text = prose_at(after_revid)
    if not before_text or not after_text:
        return None, pair
    before_tokens, after_tokens = _authorship_for(article, before_revid, after_revid)
    return {
        "start": episode.get("candidate_start") or episode.get("before_timestamp", "")[:10],
        "end": episode.get("candidate_end") or episode.get("after_timestamp", "")[:10],
        "peak_pct": round(100 * (episode.get("durable_spine_drop") or 0), 2),
        "pwr_mass": episode.get("pwr_mass"),
        "before_rev": before_revid,
        "after_rev": after_revid,
        "status": "confirmed",
        "metric": "exact_durable_spine_drop",
        "duration_seconds": episode.get("duration_seconds"),
        "attribution": episode.get("attribution"),
        "attribution_unavailable": episode.get("attribution_unavailable"),
        "before_text": before_text,
        "after_text": after_text,
        "authors_before": _word_authors(before_tokens, authors),
        "authors_after": _word_authors(after_tokens, authors),
    }, pair


def _materialize_candidate_revision_pair(candidate):
    """Fetch revision ids and prose, retrying exact ids when a confirmed coarse pair is empty."""
    before_revid = candidate.get("candidate_before_revid")
    after_revid = candidate.get("candidate_after_revid")
    before_text = prose_at(before_revid)
    after_text = prose_at(after_revid)
    if (not before_text or not after_text) and candidate.get("decision") == "confirmed":
        exact_before = candidate.get("exact_before_revid")
        exact_after = candidate.get("exact_after_revid")
        if exact_before and exact_after and (exact_before, exact_after) != (before_revid, after_revid):
            before_revid, after_revid = exact_before, exact_after
            before_text = prose_at(before_revid)
            after_text = prose_at(after_revid)
    return before_revid, after_revid, before_text, after_text


def _candidate_pivot(article, candidate, authors):
    """Materialize one evaluated coarse candidate; returns (pivot or None, pair label)."""
    before_revid, after_revid, before_text, after_text = _materialize_candidate_revision_pair(candidate)
    pair = f"{before_revid}→{after_revid}"
    if not before_text or not after_text:
        return None, pair
    before_tokens, after_tokens = _authorship_for(article, before_revid, after_revid)
    decision = candidate.get("decision") or "rejected"
    kind = config.unnamed_rewrite_kind(candidate)
    if kind == "spread":
        status = "confirmed_distributed"
        decision = "confirmed_distributed"
    elif kind == "too_short":
        status = "confirmed_unnamed"
        decision = "confirmed_unnamed"
    elif decision == "confirmed":
        status = "confirmed"
    else:
        status = "rejected"
    unnamed = status in {"confirmed_distributed", "confirmed_unnamed"}
    return {
        "start": candidate.get("candidate_start"),
        "end": candidate.get("candidate_end"),
        "peak_pct": candidate.get("peak_pct"),
        "pwr_mass": candidate.get("pwr_mass"),
        "before_rev": before_revid,
        "after_rev": after_revid,
        "status": status,
        "decision": decision,
        "rejection_reason": None if unnamed else candidate.get("rejection_reason"),
        "localisation_failure": candidate.get("localisation_failure"),
        "exact_pair_drop": candidate.get("exact_pair_drop"),
        "durable_spine_drop": candidate.get("durable_spine_drop"),
        "metric": "persistence_weighted_loss",
        "before_text": before_text,
        "after_text": after_text,
        "authors_before": _word_authors(before_tokens, authors),
        "authors_after": _word_authors(after_tokens, authors),
    }, pair


def _planned_window(item):
    return (
        item.get("candidate_start") or (item.get("before_timestamp") or "")[:10] or None,
        item.get("candidate_end") or (item.get("after_timestamp") or "")[:10] or None,
    )


def _planned_pair(item):
    before = item.get("candidate_before_revid") or item.get("before_revid")
    after = item.get("candidate_after_revid") or item.get("after_revid")
    return f"{before}→{after}"


def _collect_pivots(article, items, materialize, authors, prior=None):
    """Materialize every item independently; one failing pair never aborts its siblings.

    A pair whose text could not be fetched (network error or empty revision) falls back to the
    same window in the *prior* export, flagged ``carried_over`` with its original date, so a
    transient outage does not erase an analysis that was already good.
    """
    prior_by_window = {}
    for pivot in (prior or {}).get("pivots") or []:
        prior_by_window.setdefault((pivot.get("start"), pivot.get("end")), pivot)
    prior_date = (prior or {}).get("analysed_at")
    pivots, unavailable_pairs, failures = [], [], []
    for item in items:
        try:
            pivot, pair = materialize(article, item, authors)
            error = None if pivot else "revision text unavailable"
        except Exception as exc:  # noqa: BLE001 — a single pair must not abort the export loop
            pivot, pair, error = None, _planned_pair(item), _describe_error(exc)
            print(f"  pivots {article}: pair {pair} failed ({error})")
        if pivot:
            pivot["analysed_at"] = None
            pivots.append(pivot)
            continue
        unavailable_pairs.append(pair)
        previous = prior_by_window.get(_planned_window(item))
        failures.append({"pair": pair, "error": error, "carried_over": bool(previous)})
        if previous:
            pivots.append({
                **previous,
                "carried_over": {"analysed_at": previous.get("analysed_at") or prior_date, "reason": error},
            })
    return pivots, unavailable_pairs, failures


def _candidate_pivots(article, confirmation, database=None, prior=None):
    """Materialize each evaluated coarse candidate as an inspectable redline."""
    authors = _revision_authors(article, database)
    return _collect_pivots(
        article, confirmation.get("evaluated_candidates") or [], _candidate_pivot, authors, prior,
    )


def _exact_pivots(article, confirmation, database=None, prior=None):
    authors = _revision_authors(article, database)
    return _collect_pivots(
        article, confirmation.get("confirmed_episodes") or [], _exact_pivot, authors, prior,
    )


def _analysis_inputs(confirmation):
    """The inputs a dated result was computed from, so a later reader can tell what it reflects."""
    return {
        "confirmation_run_ts": confirmation.get("run_ts"),
        "confirmation_status": confirmation.get("status"),
        "corpus_horizon": confirmation.get("corpus_horizon"),
        "thresholds": confirmation.get("thresholds"),
        "candidates_evaluated": len(confirmation.get("evaluated_candidates") or []),
        "episodes_confirmed": len(confirmation.get("confirmed_episodes") or []),
    }


def _unavailable_export(output, article, state, reason, confirmation=None):
    """Record why this run produced no replacement, without touching the last good pivots.

    Stale/withheld confirmations and network failures used to wipe or silently skip redlines.
    The pivots file is never removed here; when one exists its date is surfaced as
    ``last_analysed`` so the UI can say what is being shown and why it was not refreshed.
    """
    attempted_at = _now_iso()
    status = {"state": state, "reason": reason}
    if state == "none":
        status["analysed_at"] = attempted_at
        status["inputs"] = _analysis_inputs(confirmation or {})
        print(f"  pivots {article}: {state} (L1={reason})")
        return status
    status["attempted_at"] = attempted_at
    prior = _load_prior_pivots(output)
    if prior:
        status["retained_pivots"] = len(prior["pivots"])
        status["last_analysed"] = prior.get("analysed_at")
        when = prior.get("analysed_at") or "an unrecorded date"
        print(f"  pivots {article}: {state} (L1={reason}); kept last analysis from {when}")
    else:
        print(f"  pivots {article}: {state} (L1={reason})")
    return status


def _export_candidate_pivots(article, confirmation, output, database=None):
    trust_decision = _confirmation_trust(article, confirmation, database)
    if trust_decision["status"] != "published":
        return _unavailable_export(
            output,
            article,
            "unavailable",
            f"artifact withheld: {trust_decision['reason']}",
        )
    horizon = _current_horizon(article, database)
    if not confirmation_is_fresh(confirmation, horizon):
        return _unavailable_export(output, article, "unavailable", "stale exact confirmation")
    prior = _load_prior_pivots(output)
    candidates = confirmation.get("evaluated_candidates") or []
    if candidates:
        pivots, unavailable_pairs, failures = _candidate_pivots(article, confirmation, database, prior)
    elif confirmation.get("status") == "confirmed":
        pivots, unavailable_pairs, failures = _exact_pivots(article, confirmation, database, prior)
    else:
        # TODO(keep-last-good): defer retiring old pivots when a valid new "not_confirmed" lands;
        # today this path records state "none" without rewriting pivots, and the UI treats that as
        # no rewrite finding.
        return _unavailable_export(
            output,
            article,
            "none",
            confirmation.get("reason") or confirmation.get("status"),
            confirmation,
        )
    fresh = [pivot for pivot in pivots if not pivot.get("carried_over")]
    if not fresh:
        pairs = ", ".join(unavailable_pairs) or "none recorded"
        detail = next((failure["error"] for failure in failures if failure["error"]), None)
        reason = f"candidate pair could not be materialized: {pairs}"
        if detail:
            reason += f" ({detail})"
        return _unavailable_export(output, article, "unavailable", reason, confirmation)
    analysed_at = _now_iso()
    for pivot in fresh:
        pivot["analysed_at"] = analysed_at
    inputs = _analysis_inputs(confirmation)
    _write_json_atomic(output, {
        "article": article,
        "analysed_at": analysed_at,
        "inputs": inputs,
        "corpus_horizon": confirmation.get("corpus_horizon"),
        "pivots": pivots,
        "unavailable_pairs": unavailable_pairs,
        "failed_pairs": failures,
    })
    carried = sum(1 for pivot in pivots if pivot.get("carried_over"))
    note = f" ({carried} carried over from the previous analysis)" if carried else ""
    print(f"  pivots {article}: {len(pivots)} candidate redline(s){note}")
    status = {
        "state": "finding",
        "reason": "candidate redlines available",
        "analysed_at": analysed_at,
        "inputs": inputs,
    }
    if failures:
        status["partial_failures"] = failures
    return status


def _export_legacy_coarse_pivots(article, output):
    """Withhold frozen coarse candidates that predate compatible evidence receipts."""
    return _unavailable_export(
        output,
        article,
        "unavailable",
        "legacy coarse pivot lacks compatible evidence receipt",
    )


def _load_confirmation(article, findings_dir=None):
    if findings_dir is None:
        return drift.load_confirmation(article)
    return _load_confirmation_artifact(findings_dir, article)


def export_pivots(article, findings_dir=None, database=None):
    output = DATA / f"{config.slugify(article)}.pivots.json"
    confirmation = _load_confirmation(article, findings_dir)
    if confirmation:
        return _export_candidate_pivots(article, confirmation, output, database)
    return _export_legacy_coarse_pivots(article, output)


def export_pivots_safely(article, **source):
    """Export one article; any failure is recorded as its status and never raised to the roster loop."""
    try:
        return export_pivots(article, **source)
    except Exception as exc:  # noqa: BLE001 — one article's failure must not strand the rest of the roster
        reason = f"export failed: {_describe_error(exc)}"
        return _unavailable_export(DATA / f"{config.slugify(article)}.pivots.json", article, "unavailable", reason)


def _load_rewrite_status(path):
    try:
        prior = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return prior if isinstance(prior, dict) else {}


def export_roster(article_sources):
    """Export every article, then merge into rewrite_status.json.

    Entries from earlier runs for articles outside this roster are preserved, not dropped.
    Returns ``(statuses, failed)`` for this run, where *failed* lists articles whose export raised.
    """
    statuses = {}
    failed = []
    for article, source in article_sources.items():
        status = export_pivots_safely(article, **source)
        statuses[article] = status
        if str(status.get("reason", "")).startswith("export failed:"):
            failed.append(article)
    status_path = DATA / "rewrite_status.json"
    merged = {**_load_rewrite_status(status_path), **statuses}
    _write_json_atomic(status_path, dict(sorted(merged.items())), indent=2)
    return statuses, failed


def main():
    # Exit 1 on partial failure: any recorded uncaught article failure, or any article that
    # failed to refresh while at least one other article succeeded.
    print("exporting L3 pivot timelines + authored diffs (WikiWho)...")
    article_sources = published_article_sources()
    print(f"  export roster: {len(article_sources)} article(s) from profiles and confirmations")
    statuses, failed = export_roster(article_sources)
    have_pivots = {article for article, status in statuses.items() if status["state"] == "finding"}
    print("exporting L3 simple diff fallback...")
    for article, before in DIFF.items():
        if article in have_pivots:
            continue
        try:
            export_diff(article, before)
        except Exception as exc:  # noqa: BLE001 — keep the previous diff on disk when a fetch fails
            print(f"  diff {article}: not refreshed, previous export kept ({_describe_error(exc)})")
    if failed:
        print(f"  {len(failed)} article(s) failed and kept their last analysis: {', '.join(failed)}")
    succeeded = {
        article for article, status in statuses.items()
        if status.get("state") in {"finding", "none"}
    }
    failed_refresh = {
        article for article, status in statuses.items()
        if status.get("state") == "unavailable"
    }
    print("done -> viewer/data/")
    if failed or (succeeded and failed_refresh):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
