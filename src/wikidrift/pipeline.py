"""L1 → L2 orchestration for one article, following the pre-rank router.

Closes the methodology's "adjudicate the routed leads" gap: `prerank` raises `addition→L2` / `churn→L2`
for reframe-by-addition/churn (vectors the removal metric is structurally blind to), but nothing consumed
them — L2 had to be run by hand. This pipeline chains the layers and, when the router routes to L2,
actually runs L2 on that article.

Layers by cost (so the default stays offline and keyless):
  L1 drift + pre-rank router — offline (cached corpus); always run.
    L2.5 lexical drift         — offline term-distribution lead; always run.
  M-score corroborator       — Action API, no LLM; opt-in (`--mscore`).
  L2 stance                  — LLM (needs an LLM key; default Anthropic, --provider/--model/--base-url for a
                               cheaper/local backend); opt-in (`--llm`).

Cross-language stance comparison and fact divergence are available as standalone instruments
(`wikidrift crosslingual` / `wikidrift factcheck`) but are not part of the pipeline — they address
born-biased detection (a separate problem from drift/pivot detection) and add significant cost and
language-selection complexity. See METHODOLOGY.md §7 for the known-limits note.

Every output is a LEAD for a researcher, never a published verdict.
"""
import datetime as dt

import duckdb

from . import (
    config,
    drift,
    framing_trajectory,
    l5_factcheck,
    l5_sources,
    lexical,
    mscore,
    prerank,
    process_context,
    provenance,
    stance,
)
from .corpus import Corpus

SOURCE_CHECK_MAX_AGE = dt.timedelta(days=7)
EPISODE_ANALYSIS_SCHEMA_VERSION = 1
EPISODE_RECORD_FIELDS = {
    "episode_id", "episode_index", "episode_window", "analysis_status", "reason",
    "analysed_at", "last_attempt",
}


def _snap_count(con, article):
    return Corpus(con).snapshot_count(article)


def _pipeline_entities(article, l2_summary):
    """Self-determined entity focus for pipeline orchestration.

    Prefer entities actually used by L2 in this run; otherwise fall back to the article title itself.
    This keeps pipeline routing controversy-agnostic and avoids curated topic priors in the default path.
    """
    ents = list((l2_summary or {}).get("entities") or [])
    if ents:
        return ents
    title = (article or "").strip()
    return [title] if title else []


def _pivot_window(verdict):
    """Top coarse L1 episode as explicit candidate context for downstream evidence collection."""
    episodes = (verdict or {}).get("episodes") or []
    if not episodes:
        return None
    top = episodes[0]
    return {"start": top["start"], "end": top["end"], "pwr_mass": top["pwr_mass"],
            "status": "candidate"}


def confirmation_is_fresh(confirmation, current_horizon):
    """Whether an L1 confirmation result matches the current corpus and threshold contract."""
    if not confirmation or not current_horizon:
        return False
    schema_version = confirmation.get("schema_version")
    if schema_version is not None and schema_version != drift.CONFIRMATION_SCHEMA_VERSION:
        return False
    if schema_version is None and confirmation.get("run_ts"):
        return False
    return drift.confirmation_horizon_and_thresholds_match(confirmation, current_horizon)


def _source_adequacy(source_state, current_horizon, now=None):
    """Normalize explicit source metadata into a status and adequacy reason."""
    state = source_state or {}
    status = state.get("source_status", "unchecked")
    if status in {"partial", "unavailable"}:
        return status, state.get("reason")
    if status != "current_complete":
        return status, None

    checked_at = state.get("source_checked_at")
    if checked_at:
        try:
            checked = dt.datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            return "stale", "source check timestamp is invalid"
        current_time = now or dt.datetime.now(dt.timezone.utc)
        if current_time - checked > SOURCE_CHECK_MAX_AGE:
            return "stale", f"source check expired after {SOURCE_CHECK_MAX_AGE.days} days"

    return status, None


def resolve_l1_state(verdict, confirmation, current_horizon, source_state=None, now=None):
    """Resolve cached coarse and exact L1 evidence into one authoritative state."""
    coarse_status = (verdict or {}).get("verdict")
    candidate_status = {
        "PIVOT?": "pivot_candidate",
        "CREEP?": "creep_candidate",
        "HEALTHY": "no_candidate",
        "SKIP": "unavailable",
    }.get(coarse_status, "unavailable")
    fresh = confirmation_is_fresh(confirmation, current_horizon)
    exact_status = confirmation.get("status") if fresh else None
    source_status, source_reason = _source_adequacy(source_state, current_horizon, now)
    qualified_partial = (
        source_status == "partial"
        and fresh
        and (confirmation or {}).get("coverage_status") == "partial"
        and exact_status in {"confirmed", "not_confirmed"}
    )
    is_source_inadequate = (
        source_status in {"partial", "stale", "unavailable"} and not qualified_partial
    )

    analysis_status = (
        "unavailable" if candidate_status == "unavailable"
        else "qualified" if qualified_partial
        else "available"
    )
    if exact_status == "unavailable" or is_source_inadequate:
        analysis_status = "unavailable"

    if is_source_inadequate:
        resolved_status = "unavailable"
        confirmation_status = "unavailable"
    elif candidate_status != "no_candidate" and exact_status in {
        "confirmed", "not_confirmed", "unavailable",
    }:
        resolved_status = exact_status
        confirmation_status = exact_status
    elif candidate_status == "no_candidate":
        resolved_status = "healthy"
        confirmation_status = "not_applicable"
    elif candidate_status == "unavailable":
        resolved_status = "unavailable"
        confirmation_status = "unavailable"
    else:
        resolved_status = "candidate"
        confirmation_status = "not_run"

    reason = None
    if is_source_inadequate:
        reason = source_reason
    elif qualified_partial:
        reason = source_reason
    elif exact_status == "unavailable":
        reason = (confirmation or {}).get("reason")

    return {
        "command_status": "completed",
        "source_status": source_status,
        "analysis_status": analysis_status,
        "candidate_status": candidate_status,
        "confirmation_status": confirmation_status,
        "confirmation_fresh": fresh,
        "semantic_role": "research_lead",
        "resolved_status": resolved_status,
        "corpus_horizon": {
            "snapshot_date": current_horizon[0],
            "snapshot_revid": current_horizon[1],
            "source_checked_at": (source_state or {}).get("source_checked_at"),
            "source_latest_revid": (source_state or {}).get("source_latest_revid"),
            "expected_snapshots": (source_state or {}).get("expected_snapshots"),
            "loaded_snapshots": (source_state or {}).get("loaded_snapshots"),
        } if current_horizon else None,
        "reason": reason,
        "confirmed_episodes": (
            (confirmation or {}).get("confirmed_episodes") or []
        ) if exact_status == "confirmed" else [],
    }


def _analysis_window(record):
    """One durable window for the follow-on checks.

    ``before_revid`` stays the closest edit. ``candidate_before_revid`` is the text at
    the start of the window, which those checks compare.
    """
    return {
        "start": record.get("candidate_start") or record.get("start"),
        "end": record.get("candidate_end") or record.get("end"),
        "pwr_mass": record.get("pwr_mass"),
        "status": "confirmed",
        "naming": config.unnamed_rewrite_kind(record),
        "candidate_before_revid": record.get("candidate_before_revid"),
        "candidate_after_revid": record.get("candidate_after_revid"),
        "before_revid": record.get("before_revid") or record.get("exact_before_revid"),
        "before_timestamp": record.get("before_timestamp") or record.get("exact_before_timestamp"),
        "after_revid": record.get("after_revid") or record.get("exact_after_revid"),
        "after_timestamp": record.get("after_timestamp") or record.get("exact_after_timestamp"),
        "durable_spine_drop": record.get("durable_spine_drop"),
    }


def _confirmed_windows(confirmation, current_horizon):
    """Return every durable window when the corpus horizon is still current.

    A named episode and an unnamed window are separate analyses. A window saved only as
    a rejected candidate still counts when the measured drop is a spread or too-short
    confirmation. Snapshot steps inside a window are not returned.
    """
    if not confirmation or confirmation.get("status") not in {"confirmed", "not_confirmed"}:
        return []
    if not confirmation_is_fresh(confirmation, current_horizon):
        return []
    windows = []
    seen = set()
    for episode in confirmation.get("confirmed_episodes") or []:
        window = _analysis_window(episode)
        key = (window["start"], window["end"])
        seen.add(key)
        windows.append(window)
    for candidate in confirmation.get("evaluated_candidates") or []:
        key = (candidate.get("candidate_start"), candidate.get("candidate_end"))
        if key in seen:
            continue
        if config.unnamed_rewrite_kind(candidate) not in {"spread", "too_short"}:
            continue
        seen.add(key)
        windows.append(_analysis_window(candidate))
    return windows


def _confirmed_window(confirmation, current_horizon):
    """Return the primary exact window for compatibility with scalar consumers."""
    windows = _confirmed_windows(confirmation, current_horizon)
    return windows[0] if windows else None


def _episode_id(window):
    """Stable identity for one exact event across downstream artifacts."""
    return f"{window['before_revid']}-{window['after_revid']}"


def _episode_record(window, index, result=None, error=None):
    """Attach exact-event identity and availability; episode indexes are one-based."""
    record = dict(result or {})
    record.update({
        "episode_id": _episode_id(window),
        "episode_index": index,
        "episode_window": window,
        "analysis_status": "unavailable" if error else "available",
        "analysed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    })
    if error:
        record["reason"] = str(error)
    return record


def _episode_artifact(article, records):
    """Build a plural artifact while retaining primary-result fields for older consumers."""
    primary = next(
        (record for record in records if record.get("analysis_status") == "available"),
        records[0] if records else {},
    )
    primary_result = {
        key: value for key, value in primary.items() if key not in EPISODE_RECORD_FIELDS
    }
    return {
        **primary_result,
        "article": article,
        "analysed_at": primary.get("analysed_at"),
        "schema_version": EPISODE_ANALYSIS_SCHEMA_VERSION,
        "analysis_scope": "confirmed_episodes",
        "episode_count": len(records),
        "episodes": records,
    }


def _layer_record_failed(layer, record):
    """Whether this run's episode result should yield to a prior good analysis for *layer*."""
    if record.get("analysis_status") == "unavailable" or bool(record.get("error")):
        return True
    if layer == "framing":
        return record.get("outcome") in {"error", "insufficient"}
    if layer == "lexical":
        return (
            record.get("adequate") is False
            or record.get("mode") in {"not_applicable", "insufficient_baseline"}
        )
    if layer == "sources":
        return not (isinstance(record.get("before"), dict) and isinstance(record.get("after"), dict))
    if layer == "factcheck":
        diagnostics = record.get("diagnostics") or {}
        effective = diagnostics.get("effective_langs") or []
        min_count = diagnostics.get("min_edition_count") or 2
        if len(effective) < min_count:
            return True
        adj = (record.get("claim") or {}).get("adjudication")
        return adj is None
    return False


def _is_good_prior_episode(layer, record):
    """A saved episode worth keeping: completed for this layer and dated."""
    if not isinstance(record, dict):
        return False
    if record.get("analysis_status") == "unavailable":
        return False
    if _layer_record_failed(layer, {**record, "analysis_status": "available"}):
        return False
    return bool(record.get("run_ts") or record.get("analysed_at"))


def _carry_forward_layer(slug, layer, records):
    """Keep each event's last good *layer* analysis when this run could not refresh it.

    Matches by episode id, so an event that no longer exists (a newer exact result replaced it)
    is dropped while a transient failure keeps its dated comparison plus the reason it was not
    refreshed.
    """
    prior = config.load_findings(f"{slug}.{layer}.json")
    prior_by_id = {
        record.get("episode_id"): record
        for record in prior.get("episodes") or []
        if _is_good_prior_episode(layer, record)
    }
    carried = []
    for record in records:
        previous = prior_by_id.get(record.get("episode_id")) if _layer_record_failed(layer, record) else None
        if previous:
            reason = (
                record.get("reason")
                or record.get("error")
                or record.get("adequacy_reason")
                or record.get("summary")
                or "no comparison was produced"
            )
            previous = {
                **previous,
                "last_attempt": {"attempted_at": record.get("analysed_at"), "reason": reason},
            }
            carried.append(previous)
            print(f"  {layer} episode {record.get('episode_id')}: kept last good analysis ({reason})")
        else:
            carried.append(record)
    return carried


def analyze_confirmed_episodes(
    article,
    windows,
    client=None,
    lexical_layer=True,
    sources=True,
    framing=False,
    facts=False,
    lexical_options=None,
    source_options=None,
    framing_options=None,
    factcheck_options=None,
):
    """Run downstream evidence independently for every exact confirmed episode."""
    if not windows:
        return {}

    layer_records = {}
    if lexical_layer:
        layer_records["lexical"] = []
    if sources:
        layer_records["sources"] = []
    if framing:
        layer_records["framing"] = []
    if facts:
        layer_records["factcheck"] = []
    lexical_options = lexical_options or {}
    source_options = source_options or {}
    framing_options = framing_options or {}
    factcheck_options = factcheck_options or {}

    for index, window in enumerate(windows, start=1):
        lexical_result = None

        def run_layer(layer, analyze, *, window=window, index=index):
            try:
                result = analyze()
                if not isinstance(result, dict) or not result:
                    raise ValueError("analyzer returned no evidence")
                record = _episode_record(window, index, result=result)
            except Exception as exc:  # noqa: BLE001 — one event must not suppress its siblings
                print(f"  {layer} episode {_episode_id(window)} unavailable: {exc}")
                result = None
                record = _episode_record(window, index, error=exc)
            layer_records[layer].append(record)
            return result

        if lexical_layer:
            lexical_result = run_layer(
                "lexical",
                lambda window=window: lexical.lexical_drift(
                    article, mode="pivot_relative", window=window, persist=False,
                    **lexical_options,
                ),
            )
        if sources:
            run_layer(
                "sources",
                lambda window=window: l5_sources.sources_over_time(
                    article, window=window, persist=False, **source_options,
                ),
            )
        if framing:
            from . import l5_framing_lite
            run_layer(
                "framing",
                lambda window=window: l5_framing_lite.framing_lite(
                    article, pivot_window=window, client=client, persist=False,
                    **framing_options,
                ),
            )
        if facts:
            run_layer(
                "factcheck",
                lambda window=window, lexical_result=lexical_result: l5_factcheck.factcheck(
                    article,
                    ts=(
                        f"{window['end']}T00:00:00Z"
                        if window.get("end") else window["after_timestamp"]
                    ),
                    client=client,
                    context={"lexical": lexical_result or {}},
                    persist=False,
                    **factcheck_options,
                ),
            )

    artifacts = {}
    slug = config.slugify(article)
    for layer, records in layer_records.items():
        records = _carry_forward_layer(slug, layer, records)
        artifact = _episode_artifact(article, records)
        config.write_findings(f"{slug}.{layer}.json", artifact)
        artifacts[layer] = artifact
    return artifacts


def framing_windows(article):
    """Return all framing contexts allowed by the authoritative L1 state."""
    if not config.DB.exists():
        return []
    con = duckdb.connect(str(config.DB), read_only=True)
    try:
        if _snap_count(con, article) < 3:
            return []
        corpus = Corpus(con)
        horizon = corpus.latest_snapshot(article)
        confirmation = drift.load_confirmation(article)
        verdict = drift.verdict_dict(con, article)
        source_state = provenance.load_source_state(con, article)
        state = resolve_l1_state(verdict, confirmation, horizon, source_state)
        if state["resolved_status"] in {"confirmed", "not_confirmed"}:
            windows = _confirmed_windows(confirmation, horizon)
            if state["resolved_status"] == "confirmed" or windows:
                return windows
        if state["resolved_status"] == "candidate":
            candidate = _pivot_window(verdict)
            return [candidate] if candidate else []
        return []
    finally:
        con.close()


def framing_window(article):
    """Return the primary framing context for compatibility with scalar consumers."""
    windows = framing_windows(article)
    return windows[0] if windows else None


def _corroboration(result):
    """Count how many independent layers corroborate an anomaly — a lead count, not a verdict.
    Each signal is an independent instrument; agreement adds confidence without compounding errors."""
    signals = []
    l1 = result.get("l1") or ""
    l1_state = result.get("l1_state") or {}
    confirmation_status = l1_state.get("confirmation_status")
    if confirmation_status == "confirmed":
        signals.append("l1_pivot")
    elif confirmation_status not in {"not_confirmed", "unavailable", "not_applicable"} and (
        l1 and not l1.startswith(("HEALTHY", "SKIP", "n/a"))
    ):
        signals.append("l1_pivot")
    l2 = result.get("l2") or {}
    shifts = (l2.get("shifts") if isinstance(l2, dict) else None) or {}
    if isinstance(shifts, dict) and any(
        isinstance(shift, dict) and shift.get("shifted") for shift in shifts.values()
    ):
        signals.append("l2_shift")
    lex = result.get("lexical") or {}
    lexical_records = lex.get("episodes") if isinstance(lex, dict) else None
    lexical_records = lexical_records if isinstance(lexical_records, list) else [lex]
    if any(
        isinstance(record, dict)
        and record.get("analysis_status", "available") == "available"
        and record.get("mode") == "pivot_relative"
        and record.get("adequate") is True
        and (record.get("js_divergence") or 0) > 0.05
        for record in lexical_records
    ):
        signals.append("lexical_drift")
    m = result.get("mscore") or {}
    if isinstance(m, dict):
        refined = m.get("refined") or {}
        if isinstance(refined, dict) and refined.get("M"):
            signals.append("mscore_contested")
    fr = result.get("framing") or result.get("l5") or {}
    if isinstance(fr, dict):
        framing_records = fr.get("episodes")
        framing_records = framing_records if isinstance(framing_records, list) else [fr]
        divergences = [
            divergence
            for record in framing_records
            if isinstance(record, dict) and record.get("analysis_status", "available") == "available"
            for divergence in (record.get("divergences") or [])
        ]
        if any(d.get("verdict") == "contradict" for d in divergences):
            signals.append("framing_contradict")
        elif any(d.get("verdict") in ("differ", "absent_en", "absent_other")
                 for d in divergences):
            signals.append("framing_differ")
    return {"count": len(signals), "signals": signals}


def _run_l1(article):
    """Load or fetch L1 evidence and resolve the authoritative state for one article."""
    con = duckdb.connect(str(config.DB), read_only=True)
    if _snap_count(con, article) < 3:
        con.close()
        print("(no cached snapshots — running full L1 analyze)\n")
        drift.analyze(article)
        con = duckdb.connect(str(config.DB), read_only=True)
    verdict = drift.verdict_dict(con, article) if _snap_count(con, article) >= 3 else None
    label = drift.candidate_verdict(con, article)[1] if verdict else "n/a (too few snapshots)"
    horizon = Corpus(con).latest_snapshot(article) if verdict else None
    confirmation = drift.load_confirmation(article)
    source_state = provenance.load_source_state(con, article)
    l1_state = resolve_l1_state(verdict, confirmation, horizon, source_state=source_state)
    confirmed_windows = []
    if l1_state["confirmation_status"] == "confirmed":
        confirmed_windows = _confirmed_windows(confirmation, horizon)
        pivot_window = confirmed_windows[0] if confirmed_windows else None
    elif l1_state["resolved_status"] == "candidate":
        pivot_window = _pivot_window(verdict)
    else:
        pivot_window = None
    if l1_state["resolved_status"] == "confirmed":
        episode_count = len(l1_state["confirmed_episodes"])
        label = f"CONFIRMED — {episode_count} exact episode(s)"
    elif l1_state["resolved_status"] == "not_confirmed":
        label = "NOT_CONFIRMED — exact analysis rejected the coarse candidate"
    elif l1_state["resolved_status"] == "unavailable":
        reason = l1_state["reason"] or "insufficient cached evidence"
        label = f"UNAVAILABLE — {reason}"
    print(f"\nL1 drift verdict: {label}")
    return {
        "con": con,
        "label": label,
        "l1_state": l1_state,
        "confirmed_windows": confirmed_windows,
        "pivot_window": pivot_window,
    }


def _route(con, article, l1_state):
    """Run the metadata pre-rank router when L1 evidence is available."""
    leads = []
    if l1_state["analysis_status"] == "unavailable":
        print(f"router: unavailable ({l1_state['reason'] or 'L1 evidence unavailable'})")
    else:
        try:
            leads = prerank.prerank(con, article).get("leads", [])
        except Exception as e:                              # noqa: BLE001 — degrade if metadata missing
            print(f"router: unavailable ({e})")
    print(f"router leads: {', '.join(leads) if leads else '(no structural anomaly)'}")
    return leads


def _adjudicate_l2(article, leads, *, llm, additive, client):
    """Trace additive trajectories and optionally adjudicate L2 stance for routed leads."""
    l2_leads = [lead for lead in leads if lead.endswith("→L2")]
    trajectory = None
    if additive and "addition→L2" in l2_leads:
        print("\n→ tracing persistent additions across exact stable revisions:\n")
        try:
            trajectory = framing_trajectory.analyze_article(article, mode="formative")
        except Exception as e:                              # noqa: BLE001
            trajectory = {
                "article": article,
                "mode": "formative",
                "status": "unavailable",
                "semantic_role": "framing_change_lead",
                "framing_change_lead": False,
                "reason": str(e),
                "events": [],
            }
            print(f"  additive trajectory unavailable: {e}")
    l2_done = False
    l2_summary = None
    if l2_leads:
        if llm:
            print(f"\n→ adjudicating routed lead(s) {l2_leads} with L2 stance:\n")
            try:
                l2_summary = stance.stance_over_time(
                    article, entities=_pipeline_entities(article, None), client=client,
                )
                l2_done = True
            except Exception as e:                          # noqa: BLE001
                print(f"  L2 skipped: {e}")
        else:
            print(f"→ routed to L2 {l2_leads}: re-run with --llm to adjudicate (needs an LLM key).")
    return l2_leads, l2_done, l2_summary, trajectory


def _run_confirmed_downstream(
    article, confirmed_windows, pivot_window, *, client, framing, facts, factcheck_max_langs,
):
    """Collect lexical/sources/framing/facts evidence for confirmed episodes or the fallback path."""
    lex = None
    sources_result = None
    framing_result = None
    facts_result = None
    if confirmed_windows:
        print(f"\n→ analyzing {len(confirmed_windows)} confirmed episode(s) independently:")
        episode_artifacts = analyze_confirmed_episodes(
            article, confirmed_windows, client=client, framing=framing, facts=facts,
            factcheck_options={"max_langs": factcheck_max_langs},
        )
        lex = episode_artifacts["lexical"]
        sources_result = episode_artifacts["sources"]
        framing_result = episode_artifacts.get("framing")
        facts_result = episode_artifacts.get("factcheck")
        return lex, sources_result, framing_result, facts_result

    try:
        print()
        lex = lexical.lexical_drift(
            article, mode="not_applicable", window=pivot_window,
        )
    except Exception as e:                              # noqa: BLE001
        print(f"lexical drift skipped: {e}")

    # With no confirmed event, framing remains a candidate/static instrument rather than event evidence.
    if framing:
        try:
            from . import l5_framing_lite
            framing_result = l5_framing_lite.framing_lite(
                article, pivot_window=pivot_window, client=client,
            )
        except Exception as e:                          # noqa: BLE001
            print(f"Cross-language lead comparison skipped: {e}")
    return lex, sources_result, framing_result, facts_result


def _print_consolidated(
    article, label, leads, l2_leads, l2_done, l2_summary, trajectory, m,
    lex, framing_result, sources_result, facts_result, process_receipts, *, process=False,
):
    """Print the researcher-facing consolidated lead summary."""
    print("\n── CONSOLIDATED LEAD (not a verdict) ──")
    print(f"  L1 drift : {label}")
    print(f"  router   : {', '.join(leads) if leads else 'no structural anomaly'}")
    if l2_leads:
        shifted_entities = [
            entity for entity, shift in ((l2_summary or {}).get("shifts") or {}).items()
            if isinstance(shift, dict) and shift.get("shifted")
        ]
        if not l2_done:
            l2_read = "PENDING (--llm) — a reframe-by-addition/churn is a semantic call"
        elif shifted_entities:
            l2_read = f"endpoint shift detected for {', '.join(shifted_entities)}"
        else:
            l2_read = "adjudicated — no endpoint shift detected"
        print(f"  L2 stance: {l2_read}")
    if trajectory:
        if trajectory.get("status") == "available":
            summary = trajectory.get("summary") or {}
            print(
                "  additive : "
                f"{summary.get('standing_additions', 0)} standing / "
                f"{summary.get('transient_additions', 0)} transient addition(s)"
            )
        else:
            print(f"  additive : unavailable — {trajectory.get('reason', 'unknown reason')}")
    if m is not None:
        refined = m.get("refined", {}).get("M") if isinstance(m.get("refined"), dict) else m.get("refined")
        read = "low ⇒ not fought-over" if not refined else "contested (controversy ≠ malice)"
        print(f"  M-score  : refined M={refined} — {read}")
    if lex is not None and isinstance(lex, dict):
        print(
            f"  lexical  : {lex.get('mode', 'unknown')}"
            f"; JS divergence={lex.get('js_divergence', 'n/a')}"
        )
    if framing_result:
        n = len(framing_result.get("divergences") or [])
        mode = "static" if not framing_result.get("pivot_window") else "pivot-corroborator"
        print(f"  framing  : {n} divergence(s) [{mode}] — see findings/{article.replace(' ','_')}.framing.json")
    else:
        print("  L5 framing: run via `wikidrift framing` or `wikidrift pipeline --framing` (separate instrument)")
    if sources_result:
        print(f"  citations : {sources_result.get('episode_count', 1)} exact episode comparison(s)")
    if facts_result:
        print(f"  facts     : {facts_result.get('episode_count', 1)} as-of episode check(s)")
    if process:
        print(f"  process   : {len(process_receipts)} exact-event receipt(s) [descriptive only]")


def run(article, llm=False, corroborate=False, framing=False, facts=False, additive=False, process=False,
    provider=None, model=None, base_url=None, factcheck_max_langs=None):
    """Orchestrate the layers for one article. Returns a consolidated result dict.

    provider/model/base_url select the LLM backend for the opt-in L2 + framing layers (see llm.py).
    The cross-language lead comparison (L5) is opt-in via --framing. It uses matched historical revisions when
    L1 supplies a candidate window and falls back to a current static comparison otherwise."""
    article = provenance.resolve_article_title(article).canonical_title

    # Fail before LLM client setup when the active DATA_DIR has no DuckDB (common after shard
    # migrate left findings behind but provenance.duckdb was deleted / never restored from R2).
    try:
        config.require_corpus_db()
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc

    # Build the LLM client ONCE and share it across L2 + L5 (was threaded as 3 loose params into each verb).
    # NB the `llm` parameter here is the bool opt-in flag, so import the module under an alias.
    client = None
    if llm or framing or facts:
        from . import llm as llm_backend
        client = llm_backend.make_client(provider, model, base_url)
    print(f"=== WIKIDRIFT PIPELINE — {article} ===")

    l1 = _run_l1(article)
    con = l1["con"]
    label = l1["label"]
    l1_state = l1["l1_state"]
    confirmed_windows = l1["confirmed_windows"]
    pivot_window = l1["pivot_window"]

    leads = _route(con, article, l1_state)
    con.close()

    l2_leads, l2_done, l2_summary, trajectory = _adjudicate_l2(
        article, leads, llm=llm, additive=additive, client=client,
    )

    m = None
    if corroborate:
        try:
            m = mscore.run([article]).get(article)
        except Exception as e:                              # noqa: BLE001
            print(f"M-score skipped: {e}")

    lex, sources_result, framing_result, facts_result = _run_confirmed_downstream(
        article, confirmed_windows, pivot_window,
        client=client, framing=framing, facts=facts, factcheck_max_langs=factcheck_max_langs,
    )

    process_receipts = []
    if process:
        for episode in l1_state["confirmed_episodes"]:
            process_receipts.append(process_context.retrieve_process_context(article, episode))

    _print_consolidated(
        article, label, leads, l2_leads, l2_done, l2_summary, trajectory, m,
        lex, framing_result, sources_result, facts_result, process_receipts,
        process=process,
    )
    result = {"article": article, "l1": label, "l1_state": l1_state,
              "leads": leads, "l2_adjudicated": l2_done,
              "l2": l2_summary, "trajectory": trajectory,
              "mscore": m, "lexical": lex, "sources": sources_result,
              "l5": framing_result, "facts": facts_result,
              "process_context": process_receipts}
    corr = _corroboration(result)
    print(f"  corroboration: {corr['count']} signal(s) — {corr['signals'] or '(none)'}")
    return result
