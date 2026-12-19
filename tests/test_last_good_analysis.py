"""Synthetic regressions: a failed or withheld run keeps the last good dated analysis.

Principles under test: every analysis carries the date and inputs it used; a later run that
cannot complete (network reset, withheld/stale receipt) never deletes or relabels the previous
good result as "no finding"; one article's failure never aborts the export loop.
"""
import contextlib
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from viewer import export_l3

from wikidrift import l5_factcheck as factcheck_mod
from wikidrift import l5_framing_lite as fl
from wikidrift import l5_sources as sources_mod
from wikidrift import lexical as lexical_mod
from wikidrift import pipeline

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "viewer"))
import build  # noqa: E402

PRIOR_DATE = "2026-11-20"
PRIOR_STAMP = f"{PRIOR_DATE}T08:00:00Z"
NEW_STAMP = "2026-11-29T12:00:00Z"
HORIZON = {"snapshot_date": "2026-01-01", "snapshot_revid": 900}


def _candidate(start, before, after, **extra):
    return {
        "candidate_start": start,
        "candidate_end": f"{int(start[:4]) + 1}{start[4:]}",
        "candidate_before_revid": before,
        "candidate_after_revid": after,
        "decision": "confirmed",
        "durable_spine_drop": 0.75,
        "peak_pct": 42.0,
        "pwr_mass": 500,
        **extra,
    }


def _confirmation(article, *candidates, **extra):
    return {
        "article": article,
        "status": "confirmed",
        "run_ts": "2026-11-28T09:00:00Z",
        "schema_version": export_l3.drift.CONFIRMATION_SCHEMA_VERSION,
        "corpus_horizon": HORIZON,
        "thresholds": export_l3.config.confirmation_thresholds(),
        "evaluated_candidates": list(candidates),
        **extra,
    }


def _prior_pivot(start, before, after, text="prior"):
    return {
        "start": start,
        "end": f"{int(start[:4]) + 1}{start[4:]}",
        "peak_pct": 42.0,
        "pwr_mass": 500,
        "before_rev": before,
        "after_rev": after,
        "status": "confirmed",
        "metric": "persistence_weighted_loss",
        "before_text": f"{text} before",
        "after_text": f"{text} after",
        "authors_before": {},
        "authors_after": {},
        "analysed_at": PRIOR_STAMP,
    }


def _write_prior(data_dir, article, *pivots, dated=True):
    payload = {"article": article, "corpus_horizon": HORIZON, "pivots": list(pivots)}
    if dated:
        payload["analysed_at"] = PRIOR_STAMP
    path = pathlib.Path(data_dir) / f"{export_l3.config.slugify(article)}.pivots.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@contextlib.contextmanager
def _export_env(data_dir, confirmations, prose_at, trust=None):
    """Patch every network/corpus edge of export so only the pivot logic runs."""
    trust = trust or {"status": "published", "reason": None}
    with mock.patch.object(export_l3, "DATA", pathlib.Path(data_dir)), \
            mock.patch.object(export_l3, "_now_iso", return_value=NEW_STAMP), \
            mock.patch.object(export_l3.drift, "load_confirmation",
                              side_effect=lambda article: confirmations[article]), \
            mock.patch.object(export_l3, "_confirmation_trust", return_value=trust), \
            mock.patch.object(export_l3, "_current_horizon", return_value=("2026-01-01", 900)), \
            mock.patch.object(export_l3.provenance, "tokens_at", return_value=[{"str": "word"}]), \
            mock.patch.object(export_l3, "_revision_authors", return_value={}), \
            mock.patch.object(export_l3, "prose_at", side_effect=prose_at):
        yield


def _reset_connection(_revision):
    raise ConnectionResetError(104, "Connection reset by peer")


class NetworkFailureKeepsPriorPivots(unittest.TestCase):
    def test_connection_reset_keeps_prior_pivots_and_reports_their_date(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            prior = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110))
            before_bytes = prior.read_bytes()
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection):
                status = export_l3.export_pivots("Example")

            self.assertEqual(prior.read_bytes(), before_bytes)
            self.assertEqual(status["state"], "unavailable")
            self.assertEqual(status["last_analysed"], PRIOR_STAMP)
            self.assertEqual(status["retained_pivots"], 1)
            self.assertEqual(status["attempted_at"], NEW_STAMP)
            self.assertIn("ConnectionResetError", status["reason"])

    def test_failed_run_status_renders_as_last_analysed_not_unavailable(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            pivots_path = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110))
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection):
                status = export_l3.export_pivots("Example")
            pivots = json.loads(pivots_path.read_text(encoding="utf-8"))

        findings = build.Findings(
            pivots={"Example": pivots}, rewrite_status={"Example": status},
        )
        page = build.article_page("Example", findings)

        self.assertIn(f"Last analysed {PRIOR_DATE}", page)
        self.assertIn("A newer run did not replace it", page)
        self.assertIn("ConnectionResetError", page)
        self.assertIn("2024-01-01", page)
        self.assertNotIn("No candidate rewrite window", page)
        self.assertNotIn("Rewrite analysis is not available", page)

    def test_one_failing_pair_is_carried_over_and_the_rest_refresh(self):
        confirmation = _confirmation(
            "Example", _candidate("2022-01-01", 10, 20), _candidate("2024-01-01", 90, 110),
        )

        def flaky(revision):
            if revision in {90, 110}:
                raise ConnectionResetError(104, "Connection reset by peer")
            return f"fresh {revision}"

        with tempfile.TemporaryDirectory() as data_dir:
            path = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110))
            with _export_env(data_dir, {"Example": confirmation}, flaky):
                status = export_l3.export_pivots("Example")
            exported = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(status["state"], "finding")
        self.assertEqual(exported["analysed_at"], NEW_STAMP)
        self.assertEqual(exported["inputs"]["confirmation_run_ts"], "2026-11-28T09:00:00Z")
        by_start = {pivot["start"]: pivot for pivot in exported["pivots"]}
        self.assertEqual(by_start["2022-01-01"]["before_text"], "fresh 10")
        self.assertEqual(by_start["2022-01-01"]["analysed_at"], NEW_STAMP)
        carried = by_start["2024-01-01"]
        self.assertEqual(carried["before_text"], "prior before")
        self.assertEqual(carried["analysed_at"], PRIOR_STAMP)
        self.assertEqual(carried["carried_over"]["analysed_at"], PRIOR_STAMP)
        self.assertIn("ConnectionResetError", carried["carried_over"]["reason"])
        self.assertEqual(status["partial_failures"][0]["pair"], "90→110")
        self.assertTrue(status["partial_failures"][0]["carried_over"])

    def test_all_pairs_failing_never_rewrites_the_file_as_a_new_analysis(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            path = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110))
            before_bytes = path.read_bytes()
            with _export_env(data_dir, {"Example": confirmation}, lambda revision: ""):
                status = export_l3.export_pivots("Example")
            self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(status["state"], "unavailable")
        self.assertEqual(status["last_analysed"], PRIOR_STAMP)

    def test_fresh_result_is_dated_and_records_its_inputs(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            with _export_env(data_dir, {"Example": confirmation}, lambda revision: f"text {revision}"):
                status = export_l3.export_pivots("Example")
            exported = json.loads((pathlib.Path(data_dir) / "Example.pivots.json").read_text(encoding="utf-8"))

        self.assertEqual(exported["analysed_at"], NEW_STAMP)
        self.assertEqual(exported["pivots"][0]["analysed_at"], NEW_STAMP)
        self.assertEqual(exported["inputs"]["corpus_horizon"], HORIZON)
        self.assertEqual(exported["inputs"]["candidates_evaluated"], 1)
        self.assertEqual(exported["inputs"]["thresholds"], export_l3.config.confirmation_thresholds())
        self.assertEqual(status["analysed_at"], NEW_STAMP)
        self.assertEqual(status["inputs"], exported["inputs"])

    def test_withheld_and_stale_runs_report_the_retained_date(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            path = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110))
            before_bytes = path.read_bytes()
            withheld = {"status": "quarantined", "reason": "stable endpoint receipt is missing"}
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection, trust=withheld):
                withheld_status = export_l3.export_pivots("Example")
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection), \
                    mock.patch.object(export_l3, "_current_horizon", return_value=("2026-02-01", 999)):
                stale_status = export_l3.export_pivots("Example")
            self.assertEqual(path.read_bytes(), before_bytes)

        self.assertEqual(withheld_status["last_analysed"], PRIOR_STAMP)
        self.assertIn("stable endpoint receipt is missing", withheld_status["reason"])
        self.assertEqual(stale_status["last_analysed"], PRIOR_STAMP)
        self.assertEqual(stale_status["reason"], "stale exact confirmation")

    def test_prior_pivots_without_a_recorded_date_say_so(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            path = _write_prior(data_dir, "Example", _prior_pivot("2024-01-01", 90, 110), dated=False)
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection):
                status = export_l3.export_pivots("Example")
            pivots = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(status["last_analysed"])
        pivots["pivots"][0].pop("analysed_at")

        page = build.article_page("Example", build.Findings(
            pivots={"Example": pivots}, rewrite_status={"Example": status},
        ))
        self.assertIn("Last analysed on an unrecorded date", page)

    def test_unavailable_run_without_prior_pivots_reports_no_retained_analysis(self):
        confirmation = _confirmation("Example", _candidate("2024-01-01", 90, 110))
        with tempfile.TemporaryDirectory() as data_dir:
            with _export_env(data_dir, {"Example": confirmation}, _reset_connection):
                status = export_l3.export_pivots("Example")
            self.assertFalse((pathlib.Path(data_dir) / "Example.pivots.json").exists())
        self.assertEqual(status["state"], "unavailable")
        self.assertNotIn("last_analysed", status)
        self.assertNotIn("retained_pivots", status)


class FailingArticleDoesNotStopTheLoop(unittest.TestCase):
    def test_connection_reset_in_one_article_still_exports_the_others(self):
        confirmations = {
            "Alpha": _confirmation("Alpha", _candidate("2020-01-01", 1, 2)),
            "Broken": _confirmation("Broken", _candidate("2021-01-01", 3, 4)),
            "Omega": _confirmation("Omega", _candidate("2022-01-01", 5, 6)),
        }

        def prose(revision):
            if revision in {3, 4}:
                raise ConnectionResetError(104, "Connection reset by peer")
            return f"text {revision}"

        sources = {name: {} for name in confirmations}
        with tempfile.TemporaryDirectory() as data_dir:
            broken_prior = _write_prior(data_dir, "Broken", _prior_pivot("2021-01-01", 3, 4))
            stale_status = pathlib.Path(data_dir) / "rewrite_status.json"
            stale_status.write_text(json.dumps({
                "Retired": {"state": "finding", "reason": "candidate redlines available"},
            }), encoding="utf-8")
            with _export_env(data_dir, confirmations, prose):
                statuses, failed = export_l3.export_roster(sources)
            alpha = (pathlib.Path(data_dir) / "Alpha.pivots.json").exists()
            omega = (pathlib.Path(data_dir) / "Omega.pivots.json").exists()
            broken = json.loads(broken_prior.read_text(encoding="utf-8"))
            written = json.loads(stale_status.read_text(encoding="utf-8"))

        self.assertTrue(alpha)
        self.assertTrue(omega)
        self.assertEqual(statuses["Alpha"]["state"], "finding")
        self.assertEqual(statuses["Omega"]["state"], "finding")
        self.assertEqual(statuses["Broken"]["state"], "unavailable")
        self.assertEqual(statuses["Broken"]["last_analysed"], PRIOR_STAMP)
        self.assertEqual(broken["analysed_at"], PRIOR_STAMP)
        self.assertEqual(failed, [])
        self.assertEqual(sorted(written), ["Alpha", "Broken", "Omega", "Retired"])
        self.assertEqual(written["Retired"]["state"], "finding")

    def test_unexpected_exception_is_recorded_per_article_and_the_loop_continues(self):
        confirmations = {
            "Alpha": _confirmation("Alpha", _candidate("2020-01-01", 1, 2)),
            "Omega": _confirmation("Omega", _candidate("2022-01-01", 5, 6)),
        }

        def load(article):
            if article == "Alpha":
                raise TimeoutError("timed out")
            return confirmations[article]

        with tempfile.TemporaryDirectory() as data_dir:
            _write_prior(data_dir, "Alpha", _prior_pivot("2020-01-01", 1, 2))
            with _export_env(data_dir, confirmations, lambda revision: f"text {revision}"), \
                    mock.patch.object(export_l3.drift, "load_confirmation", side_effect=load):
                statuses, failed = export_l3.export_roster({"Alpha": {}, "Omega": {}})
            prior_still_there = (pathlib.Path(data_dir) / "Alpha.pivots.json").exists()

        self.assertEqual(failed, ["Alpha"])
        self.assertTrue(prior_still_there)
        self.assertIn("export failed: TimeoutError", statuses["Alpha"]["reason"])
        self.assertEqual(statuses["Alpha"]["last_analysed"], PRIOR_STAMP)
        self.assertEqual(statuses["Omega"]["state"], "finding")

    def test_main_keeps_previous_diff_when_fallback_fetch_fails(self):
        with tempfile.TemporaryDirectory() as data_dir, \
                mock.patch.object(export_l3, "DATA", pathlib.Path(data_dir)), \
                mock.patch.object(export_l3, "published_article_sources", return_value={}), \
                mock.patch.object(export_l3, "DIFF", {"Fallback": "2018-01-01"}), \
                mock.patch.object(export_l3, "fetch_asof", side_effect=ConnectionResetError("reset")), \
                mock.patch.object(export_l3, "_before_date", return_value=("2018-01-01", "override")):
            previous = pathlib.Path(data_dir) / "Fallback.diff.json"
            previous.write_text('{"article": "Fallback", "analysed_at": "2026-11-20T00:00:00Z"}', encoding="utf-8")
            export_l3.main()
            kept = previous.read_text(encoding="utf-8")
        self.assertIn("2026-11-20", kept)


class DatedStaleResultIsLabelled(unittest.TestCase):
    def _findings(self, confirmation, pivots):
        return build.Findings(
            confirmations={"Example": confirmation},
            pivots={"Example": pivots} if pivots else {},
        )

    def _pivots(self):
        return {"article": "Example", "analysed_at": PRIOR_STAMP,
                "pivots": [_prior_pivot("2024-01-01", 90, 110)]}

    def test_stale_confirmation_shows_last_analysed_date_and_reason(self):
        findings = self._findings(
            {"article": "Example", "status": "unavailable", "reason": "stale exact confirmation"},
            self._pivots(),
        )
        page = build.article_page("Example", findings)

        self.assertIn(f"Last analysed {PRIOR_DATE}", page)
        self.assertIn("A newer run did not replace it: stale exact confirmation", page)
        self.assertIn("Rewrite analysis needs refresh", page)
        self.assertNotIn("Which candidate rewrite windows stood out?", page)
        self.assertNotIn(".p0.html", page)
        self.assertNotIn("No candidate rewrite window was confirmed", page)

    def test_withheld_receipt_keeps_feature_visible_with_the_withholding_reason(self):
        findings = self._findings(
            {"article": "Example", "status": "unavailable",
             "reason": "artifact withheld: current endpoint is unstable"},
            self._pivots(),
        )
        page = build.article_page("Example", findings)

        self.assertIn(f"Last analysed {PRIOR_DATE}", page)
        self.assertIn("current endpoint is unstable", page)
        self.assertIn("Exact rewrite verdict is withheld", page)
        self.assertIn(f"Last analysed {PRIOR_DATE}", build.headline("Example", findings))

    def test_retained_analysis_keeps_the_rewrite_layer_available(self):
        findings = self._findings(
            {"article": "Example", "status": "unavailable", "reason": "stale exact confirmation"},
            self._pivots(),
        )
        flags = {name: available for name, available, _ in build._layer_flags("Example", findings)}
        self.assertTrue(flags["Rewrite"])

    def test_without_prior_pivots_the_unavailable_copy_is_unchanged(self):
        findings = self._findings(
            {"article": "Example", "status": "unavailable", "reason": "stale exact confirmation"}, None,
        )
        page = build.article_page("Example", findings)
        self.assertIn("Rewrite analysis needs refresh", page)
        self.assertNotIn("Last analysed", page)

    def test_fresh_pivots_show_their_analysis_date_without_a_failure_notice(self):
        findings = build.Findings(pivots={"Example": self._pivots()})
        page = build.article_page("Example", findings)
        self.assertIn(f"Analysed <b>{PRIOR_DATE}</b>", page)
        self.assertNotIn("A newer run did not replace it", page)

    def test_pivot_page_marks_a_carried_over_pair_with_its_original_date(self):
        pivot = {**_prior_pivot("2024-01-01", 90, 110),
                 "carried_over": {"analysed_at": PRIOR_STAMP, "reason": "ConnectionResetError: reset"}}
        page = build.pivot_page("Example", pivot, 0, {"analysed_at": NEW_STAMP})
        self.assertIn(f"Last analysed {PRIOR_DATE}", page)
        self.assertIn("ConnectionResetError: reset", page)


class FramingKeepsLastGoodComparison(unittest.TestCase):
    class Client:
        model = "m"
        usage_records = []

    GOOD = {
        "article": "Testland",
        "mode": "static",
        "outcome": "compared",
        "run_ts": "2026-11-20T08:00:00+00:00",
        "editions_compared": ["en", "he"],
        "divergences": [{"topic": "t", "verdict": "differ", "editions_differ": ["he"],
                         "en_says": "a", "other_says": "b"}],
        "summary": "Editions differ.",
        "llm_usage": {"calls": 2},
    }

    def _run_failing(self, prior):
        with mock.patch.object(fl, "_categorize", return_value={"category": "general", "confidence": 1.0}), \
                mock.patch.object(fl, "sitelinks", side_effect=LookupError("wikidata unavailable")), \
                mock.patch.object(fl.config, "load_findings", return_value=prior), \
                mock.patch.object(fl.config, "write_findings") as write_findings:
            result = fl.framing_lite("Testland", client=self.Client())
        return result, write_findings

    def test_failed_framing_run_keeps_prior_comparison_and_records_the_attempt(self):
        result, write_findings = self._run_failing(self.GOOD)

        self.assertEqual(result["outcome"], "error")
        name, written = write_findings.call_args.args
        self.assertEqual(name, "Testland.framing.json")
        self.assertEqual(written["divergences"], self.GOOD["divergences"])
        self.assertEqual(written["run_ts"], self.GOOD["run_ts"])
        self.assertEqual(written["last_attempt"]["reason"], "wikidata unavailable")
        self.assertEqual(written["last_attempt"]["attempted_at"], result["run_ts"])

    def test_failed_framing_run_without_a_good_prior_still_writes_the_failure(self):
        _, write_findings = self._run_failing({})
        _, written = write_findings.call_args.args
        self.assertEqual(written["error"], "wikidata unavailable")
        self.assertNotIn("last_attempt", written)

    def test_framing_tab_shows_last_analysed_date_and_reason(self):
        kept = {**self.GOOD, "last_attempt": {"attempted_at": NEW_STAMP, "reason": "wikidata unavailable"}}
        block = build.framing_lite_block(kept)
        self.assertIn(f"Last analysed {PRIOR_DATE}", block)
        self.assertIn("wikidata unavailable", block)
        self.assertIn("Editions differ.", block)

    def test_successful_framing_tab_shows_its_date(self):
        self.assertIn(f"Analysed <b>{PRIOR_DATE}</b>", build.framing_lite_block(self.GOOD))

    def test_episode_failure_carries_forward_that_events_last_good_framing(self):
        window = {"before_revid": 1, "after_revid": 2, "start": "2020-01-01", "end": "2021-01-01",
                  "after_timestamp": "2021-01-01T00:00:00Z"}
        good_record = {
            **self.GOOD, "episode_id": "1-2", "episode_index": 1, "episode_window": window,
            "analysis_status": "available", "analysed_at": self.GOOD["run_ts"],
        }
        prior = {"article": "Testland", "episodes": [good_record]}
        written = {}

        with mock.patch.object(pipeline.config, "load_findings", return_value=prior), \
                mock.patch.object(pipeline.config, "write_findings",
                                  side_effect=lambda name, obj: written.update({name: obj})), \
                mock.patch("wikidrift.l5_framing_lite.framing_lite",
                           side_effect=ConnectionResetError(104, "Connection reset by peer")):
            pipeline.analyze_confirmed_episodes(
                "Testland", [window | {"pwr_mass": 1}], lexical_layer=False, sources=False,
                framing=True,
            )

        artifact = written["Testland.framing.json"]
        record = artifact["episodes"][0]
        self.assertEqual(record["analysis_status"], "available")
        self.assertEqual(record["divergences"], self.GOOD["divergences"])
        self.assertIn("Connection reset by peer", record["last_attempt"]["reason"])
        self.assertEqual(artifact["analysed_at"], self.GOOD["run_ts"])

    def test_episode_failure_for_a_new_event_is_still_unavailable(self):
        window = {"before_revid": 7, "after_revid": 8, "start": "2020-01-01", "end": "2021-01-01",
                  "after_timestamp": "2021-01-01T00:00:00Z"}
        written = {}
        with mock.patch.object(pipeline.config, "load_findings", return_value={}), \
                mock.patch.object(pipeline.config, "write_findings",
                                  side_effect=lambda name, obj: written.update({name: obj})), \
                mock.patch("wikidrift.l5_framing_lite.framing_lite", side_effect=RuntimeError("boom")):
            pipeline.analyze_confirmed_episodes(
                "Testland", [window | {"pwr_mass": 1}], lexical_layer=False, sources=False,
                framing=True,
            )
        record = written["Testland.framing.json"]["episodes"][0]
        self.assertEqual(record["analysis_status"], "unavailable")
        self.assertTrue(record["analysed_at"])


class OtherLayersKeepLastGoodComparison(unittest.TestCase):
    WINDOW = {
        "before_revid": 1, "after_revid": 2, "start": "2020-01-01", "end": "2021-01-01",
        "after_timestamp": "2021-01-01T00:00:00Z", "pwr_mass": 1, "status": "confirmed",
    }

    GOOD_LEXICAL = {
        "article": "Testland", "mode": "pivot_relative", "adequate": True,
        "span": "2020-01-01 -> 2021-01-01", "js_divergence": 0.2,
        "before": {"date": "2020-01-01", "rev": 1, "tokens": 100},
        "after": {"date": "2021-01-01", "rev": 2, "tokens": 120},
        "overrepresented_after_terms": [{"term": "alpha", "before": 1, "after": 5, "log_odds": 1.2}],
        "underrepresented_after_terms": [],
        "analysed_at": PRIOR_STAMP,
    }
    GOOD_SOURCES = {
        "article": "Testland", "span": "2020-01-01 → 2021-01-01",
        "before": {"date": "2020-01-01", "rev": 1, "refs": 10, "n_domains": 4, "cite_mix": {"news": 50}},
        "after": {"date": "2021-01-01", "rev": 2, "refs": 12, "n_domains": 5, "cite_mix": {"news": 40}},
        "added": [{"domain": "example.org", "from": 0, "to": 3}],
        "dropped": [],
        "analysed_at": PRIOR_STAMP,
    }
    GOOD_FACTCHECK = {
        "article": "Testland", "asof": "2021-01-01T00:00:00Z", "langs": ["en", "he"],
        "citation": {"mean_jaccard": 0.5, "domains_per_edition": {"en": 3, "he": 2}},
        "claim": {"per_edition": {}, "adjudication": [
            {"question": "Q?", "verdict": "differ", "note": "editions differ"},
        ]},
        "diagnostics": {"min_edition_count": 2, "effective_langs": ["en", "he"], "errors": []},
        "analysed_at": PRIOR_STAMP,
    }

    def _episode_prior(self, layer, good):
        window = {k: self.WINDOW[k] for k in (
            "before_revid", "after_revid", "start", "end", "after_timestamp",
        )}
        record = {
            **good, "episode_id": "1-2", "episode_index": 1, "episode_window": window,
            "analysis_status": "available",
        }
        return {"article": "Testland", "episodes": [record]}

    def _run_episode_failure(self, layer, prior, side_effect):
        written = {}
        patches = {
            "lexical": mock.patch.object(pipeline.lexical, "lexical_drift", side_effect=side_effect),
            "sources": mock.patch.object(pipeline.l5_sources, "sources_over_time", side_effect=side_effect),
            "factcheck": mock.patch.object(pipeline.l5_factcheck, "factcheck", side_effect=side_effect),
        }
        kwargs = {
            "lexical": {"lexical_layer": True, "sources": False, "framing": False, "facts": False},
            "sources": {"lexical_layer": False, "sources": True, "framing": False, "facts": False},
            "factcheck": {"lexical_layer": False, "sources": False, "framing": False, "facts": True},
        }
        with mock.patch.object(pipeline.config, "load_findings", return_value=prior), \
                mock.patch.object(pipeline.config, "write_findings",
                                  side_effect=lambda name, obj: written.update({name: obj})), \
                patches[layer]:
            pipeline.analyze_confirmed_episodes("Testland", [self.WINDOW], **kwargs[layer])
        return written[f"Testland.{layer}.json"]

    def test_episode_failure_carries_forward_last_good_lexical(self):
        artifact = self._run_episode_failure(
            "lexical", self._episode_prior("lexical", self.GOOD_LEXICAL),
            ConnectionResetError(104, "Connection reset by peer"),
        )
        record = artifact["episodes"][0]
        self.assertEqual(record["analysis_status"], "available")
        self.assertEqual(record["js_divergence"], 0.2)
        self.assertIn("Connection reset by peer", record["last_attempt"]["reason"])
        self.assertEqual(artifact["analysed_at"], PRIOR_STAMP)

    def test_episode_failure_carries_forward_last_good_sources(self):
        artifact = self._run_episode_failure(
            "sources", self._episode_prior("sources", self.GOOD_SOURCES),
            ConnectionResetError(104, "Connection reset by peer"),
        )
        record = artifact["episodes"][0]
        self.assertEqual(record["analysis_status"], "available")
        self.assertEqual(record["added"][0]["domain"], "example.org")
        self.assertIn("Connection reset by peer", record["last_attempt"]["reason"])

    def test_episode_failure_carries_forward_last_good_factcheck(self):
        artifact = self._run_episode_failure(
            "factcheck", self._episode_prior("factcheck", self.GOOD_FACTCHECK),
            ConnectionResetError(104, "Connection reset by peer"),
        )
        record = artifact["episodes"][0]
        self.assertEqual(record["analysis_status"], "available")
        self.assertEqual(record["claim"]["adjudication"][0]["verdict"], "differ")
        self.assertIn("Connection reset by peer", record["last_attempt"]["reason"])

    def test_failed_lexical_persist_keeps_prior_and_records_the_attempt(self):
        with mock.patch.object(lexical_mod.config, "load_findings", return_value=self.GOOD_LEXICAL), \
                mock.patch.object(lexical_mod.config, "write_findings") as write_findings, \
                mock.patch.object(lexical_mod.duckdb, "connect", side_effect=RuntimeError("db missing")):
            # Force the not_applicable persist path which is a non-good write.
            lexical_mod.lexical_drift("Testland", mode="not_applicable", persist=True)
        name, written = write_findings.call_args.args
        self.assertEqual(name, "Testland.lexical.json")
        self.assertEqual(written["js_divergence"], 0.2)
        self.assertEqual(written["last_attempt"]["reason"], "fresh confirmed revision pair is required")
        self.assertTrue(written["last_attempt"]["attempted_at"])

    def test_failed_sources_persist_keeps_prior_and_records_the_attempt(self):
        with mock.patch.object(sources_mod.config, "load_findings", return_value=self.GOOD_SOURCES), \
                mock.patch.object(sources_mod.config, "write_findings") as write_findings, \
                mock.patch.object(sources_mod.duckdb, "connect", side_effect=RuntimeError("db missing")):
            kept = sources_mod.sources_over_time("Testland", persist=True)
        name, written = write_findings.call_args.args
        self.assertEqual(name, "Testland.sources.json")
        self.assertIs(kept, written)
        self.assertEqual(written["added"][0]["domain"], "example.org")
        self.assertIn("db missing", written["last_attempt"]["reason"])

    def test_failed_factcheck_persist_keeps_prior_and_records_the_attempt(self):
        with mock.patch.object(factcheck_mod, "sitelinks", return_value=("Q1", {"en": "T", "he": "T"})), \
                mock.patch.object(factcheck_mod, "fetch_asof", side_effect=ConnectionResetError("reset")), \
                mock.patch.object(factcheck_mod.config, "load_findings", return_value=self.GOOD_FACTCHECK), \
                mock.patch.object(factcheck_mod.config, "write_findings") as write_findings:
            factcheck_mod.factcheck("Testland", langs=["en", "he"], persist=True, client=object())
        name, written = write_findings.call_args.args
        self.assertEqual(name, "Testland.factcheck.json")
        self.assertEqual(written["claim"]["adjudication"][0]["verdict"], "differ")
        self.assertIn("insufficient editions fetched", written["last_attempt"]["reason"])

    def test_lexical_tab_shows_last_analysed_date_and_reason(self):
        kept = {**self.GOOD_LEXICAL, "last_attempt": {
            "attempted_at": NEW_STAMP, "reason": "Connection reset by peer",
        }}
        block = build._lexical_result(kept)
        self.assertIn(f"Last analysed {PRIOR_DATE}", block)
        self.assertIn("Connection reset by peer", block)

    def test_sources_tab_shows_last_analysed_date_and_reason(self):
        kept = {**self.GOOD_SOURCES, "last_attempt": {
            "attempted_at": NEW_STAMP, "reason": "wikitext unavailable",
        }}
        block = build._sources_result("Testland", kept)
        self.assertIn(f"Last analysed {PRIOR_DATE}", block)
        self.assertIn("wikitext unavailable", block)

    def test_factcheck_tab_shows_last_analysed_date_and_reason(self):
        kept = {**self.GOOD_FACTCHECK, "last_attempt": {
            "attempted_at": NEW_STAMP, "reason": "insufficient editions fetched",
        }}
        block = build._fact_results({"2021-01-01": kept})
        self.assertIn(f"Last analysed {PRIOR_DATE}", block)
        self.assertIn("insufficient editions fetched", block)

    def test_successful_lexical_tab_shows_its_date(self):
        self.assertIn(f"Analysed <b>{PRIOR_DATE}</b>", build._lexical_result(self.GOOD_LEXICAL))


class ExportExitsNonZeroOnPartialFailure(unittest.TestCase):
    def test_main_exits_nonzero_when_at_least_one_article_failed(self):
        confirmations = {
            "Alpha": _confirmation("Alpha", _candidate("2020-01-01", 1, 2)),
            "Omega": _confirmation("Omega", _candidate("2022-01-01", 5, 6)),
        }

        def load(article):
            if article == "Alpha":
                raise TimeoutError("timed out")
            return confirmations[article]

        with tempfile.TemporaryDirectory() as data_dir, \
                mock.patch.object(export_l3, "DATA", pathlib.Path(data_dir)), \
                mock.patch.object(export_l3, "DIFF", {}), \
                mock.patch.object(export_l3, "published_article_sources",
                                  return_value={"Alpha": {}, "Omega": {}}), \
                _export_env(data_dir, confirmations, lambda revision: f"text {revision}"), \
                mock.patch.object(export_l3.drift, "load_confirmation", side_effect=load):
            _write_prior(data_dir, "Alpha", _prior_pivot("2020-01-01", 1, 2))
            code = export_l3.main()

        self.assertEqual(code, 1)

    def test_main_exits_nonzero_when_one_article_fails_to_refresh_while_another_succeeds(self):
        confirmations = {
            "Alpha": _confirmation("Alpha", _candidate("2020-01-01", 1, 2)),
            "Broken": _confirmation("Broken", _candidate("2021-01-01", 3, 4)),
        }

        def prose(revision):
            if revision in {3, 4}:
                raise ConnectionResetError(104, "Connection reset by peer")
            return f"text {revision}"

        with tempfile.TemporaryDirectory() as data_dir, \
                mock.patch.object(export_l3, "DATA", pathlib.Path(data_dir)), \
                mock.patch.object(export_l3, "DIFF", {}), \
                mock.patch.object(export_l3, "published_article_sources",
                                  return_value={"Alpha": {}, "Broken": {}}), \
                _export_env(data_dir, confirmations, prose):
            _write_prior(data_dir, "Broken", _prior_pivot("2021-01-01", 3, 4))
            code = export_l3.main()

        self.assertEqual(code, 1)

    def test_main_exits_zero_when_every_article_refreshes(self):
        confirmations = {
            "Alpha": _confirmation("Alpha", _candidate("2020-01-01", 1, 2)),
        }
        with tempfile.TemporaryDirectory() as data_dir, \
                mock.patch.object(export_l3, "DATA", pathlib.Path(data_dir)), \
                mock.patch.object(export_l3, "DIFF", {}), \
                mock.patch.object(export_l3, "published_article_sources",
                                  return_value={"Alpha": {}}), \
                _export_env(data_dir, confirmations, lambda revision: f"text {revision}"):
            code = export_l3.main()
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
