"""Every tuned threshold, in one small, frequently-edited file — the VOLATILE axis of config, kept apart
from the stable endpoints/paths/provider tables so a recalibration diff doesn't touch API contracts.

Values are unchanged from the spikes that validated them (005-analyzer, 008-prerank, 009-benchmark).
"""
import datetime as dt

# --- L1 drift engine thresholds (from 005-analyzer) -------------------------
MIN_COHORT = 500        # refine: min durable-spine tokens needed to binary-search a drop
MIN_MATURE = 1000       # exact-check floor: top persistence half can still satisfy MIN_COHORT
MAG_FLOOR = 25.0        # min persistence-weighted loss % in an interval to consider a PIVOT
CONFIRM_DROP = 0.20     # binary search must confirm the durable spine declined by >= this fraction
MIN_PAIR_SECONDS = 300  # exact pair must span at least this long inside a coarse multi-week window
MIN_COARSE_SPAN_SECONDS = 30 * 86400  # coarse window length that triggers the pair-span floor
# Inside a coarse window of at least MIN_COARSE_SPAN_SECONDS, the exact pair found by the binary search must
# carry at least this share of the window's durable-spine drop to be reported as its localisation. A pair
# holding less (e.g. a +87 byte, 44 minute step inside an 18-month window) is a mid-window artifact, not
# where the loss happened. When the window drop still meets CONFIRM_DROP, the window stays a confirmed
# rewrite and the pair stays unnamed (unnamed_rewrite_kind). A pair under MIN_PAIR_SECONDS is also unnamed
# when its share is at least this floor: the window is confirmed, and the edit is too short to name.
# A share below this floor is described as spread across the window, including when the pair is also short.
# Deliberately NOT in confirmation_thresholds(): adding it would mark every saved receipt stale; receipts
# carrying exact_pair_drop and exact timestamps are re-checked against it at display time instead.
MIN_PAIR_DROP_SHARE = 0.05
CREEP_MEAN = 8.0        # sustained mean weighted-loss above this (no single pivot) = CREEP
DURABLE_Q = 0.50        # refine cohort = tokens present at interval start above this persistence quantile
RECENT_YEARS = 3.0      # episodes ending within this of the horizon are tagged "recent" (else "standing")
ELEVATED = 15.0         # per-interval loss % that starts/extends an episode (build_episodes)
GAIN_FLOOR = 15.0       # provisional recall-first persistent-gain candidate floor
REPLACEMENT_FLOOR = 10.0  # provisional floor when persistent loss and gain occur together
EXTREME_CHANGE = 50.0   # extreme percentage escalates priority even when absolute mass is small
REVIEW_MASS_FLOOR = 10_000  # medium-priority review tier; never suppresses a candidate

# --- metadata pre-ranker thresholds (from 008-prerank) ----------------------
BIN_DAYS = 180          # calendar bin width for byte-delta binning
MIN_REVS = 50           # too little history to pre-rank meaningfully
SMOOTH_K = 5            # rolling-median half-window (revisions) — rejects transient blank/restore
LEAD_FLOOR = 50_000     # min peak-bin bytes to raise a lead (calibrate as roster grows)
ANOMALY_MIN = 5.0       # min × the article's own baseline to raise a lead
GROWTH_RATIO = 3.0      # addition lead: peak-added bin must be this-× removed (added >> removed)
# Relative-anomaly churn lead (Session 03 — the Palestinian-political-violence gap): a medium removal that is
# hugely anomalous vs the article's OWN baseline signals reframe-by-churn (remove some, add more) that the
# absolute LEAD_FLOOR misses and L1's ratio gate reads HEALTHY. Route to L2, not the PWR engine.
CHURN_ANOMALY = 10.0    # removal anomaly (× own baseline) to raise a churn→L2 lead even below LEAD_FLOOR
CHURN_MIN_BYTES = 15_000  # but require a non-trivial absolute removal (keeps PPV ~20.8k; drops a clean-control FP)

ROLLING_WINDOW_MONTHS = 12
ROLLING_TOLERANCE_DAYS = 35  # accommodate sparse snapshot cadence around the target window length
ROLLING_DROP = 20.0      # candidate only; revision-level CONFIRM_DROP remains the precision gate


def _as_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _parse_time(value):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _window_drop(record):
    drop = _as_number(record.get("durable_spine_drop"))
    if drop is None:
        drop = _as_number(record.get("interval_drop"))
    return drop


def _pair_share(record):
    """Share of the window drop carried by the exact pair, or None when it was not measured."""
    pair = _as_number(record.get("exact_pair_drop"))
    if pair is None:
        pair = _as_number(record.get("pair_drop"))
    window = _window_drop(record)
    if pair is None or window is None or window <= 0:
        return None
    return pair / window


def _coarse_span_seconds(record):
    start = _parse_time(str(record.get("candidate_start") or "")[:10])
    end = _parse_time(str(record.get("candidate_end") or "")[:10])
    if start is None or end is None:
        return None
    return (end - start).total_seconds()


def _pair_span_seconds(record):
    before = _parse_time(record.get("exact_before_timestamp") or record.get("before_timestamp"))
    after = _parse_time(record.get("exact_after_timestamp") or record.get("after_timestamp"))
    if before is not None and after is not None:
        return (after - before).total_seconds()
    return _as_number(record.get("duration_seconds"))


def _is_endpoint_pair(record, coarse_seconds, pair_seconds):
    """True when the saved pair is the two snapshot ends of the window, not a step inside it."""
    start = str(record.get("candidate_start") or "")[:10]
    end = str(record.get("candidate_end") or "")[:10]
    before = str(record.get("exact_before_timestamp") or record.get("before_timestamp") or "")[:10]
    after = str(record.get("exact_after_timestamp") or record.get("after_timestamp") or "")[:10]
    if len(start) == 10 and len(end) == 10 and before == start and after == end:
        return True
    if (
        coarse_seconds is not None
        and pair_seconds is not None
        and coarse_seconds >= MIN_COARSE_SPAN_SECONDS
        and pair_seconds >= coarse_seconds - 86400
    ):
        return True
    return False


def unnamed_rewrite_kind(record):
    """Why a durable window is confirmed while its edit stays unnamed.

    ``spread`` — the closest pair carries less than MIN_PAIR_DROP_SHARE of a drop that still
    meets CONFIRM_DROP. Say the rewrite is spread across the window.
    ``too_short`` — that pair carries at least the share floor but lasts under MIN_PAIR_SECONDS.
    Confirm the window and do not name the edit. A missing pair drop is not treated as spread;
    an already confirmed pair under five minutes is still too short to name.
    ``endpoints`` — the saved pair is the two ends of the window. Label that comparison; do not
    call it one edit. This does not promote a rejected receipt.
    None — the edit can be named, or the window drop is below the confirmation floor.

    A saved ``rejected`` receipt is reclassified from its measured drop, share, and timestamps.
    A drop below CONFIRM_DROP stays unresolved.
    """
    if not isinstance(record, dict):
        return None
    decision = record.get("decision") or record.get("status")
    measured = _measured_unnamed_kind(record, decision)
    if decision == "confirmed_distributed":
        if measured:
            return measured
        if record.get("localisation_failure") == "pair_span":
            return "too_short"
        return "spread"
    if decision == "confirmed_unnamed":
        return measured or "too_short"
    return measured


def _measured_unnamed_kind(record, decision):
    drop = _window_drop(record)
    if drop is None or drop < CONFIRM_DROP:
        return None
    coarse = _coarse_span_seconds(record)
    if coarse is None or coarse < MIN_COARSE_SPAN_SECONDS:
        return None
    share = _pair_share(record)
    span = _pair_span_seconds(record)
    failure = record.get("localisation_failure")
    # A low share wins even when the pair is also shorter than five minutes.
    if share is not None and share < MIN_PAIR_DROP_SHARE:
        return "spread"
    if failure == "pair_share" and share is None:
        return "spread"
    if span is not None and span < MIN_PAIR_SECONDS and share is not None and share >= MIN_PAIR_DROP_SHARE:
        return "too_short"
    if failure == "pair_span" and share is not None and share >= MIN_PAIR_DROP_SHARE:
        return "too_short"
    if (
        decision == "confirmed"
        and span is not None
        and span < MIN_PAIR_SECONDS
        and share is None
    ):
        return "too_short"
    if decision in {None, "confirmed"} and _is_endpoint_pair(record, coarse, span):
        return "endpoints"
    return None


def is_distributed_rewrite(record):
    """Whether a receipt is a durable rewrite spread across the window.

    This is the low-share outcome only. A high-share pair under five minutes is
    ``unnamed_rewrite_kind`` ``too_short``, and a drop below CONFIRM_DROP stays unresolved.
    """
    return unnamed_rewrite_kind(record) == "spread"


def confirmation_thresholds():
	"""Return the L1 settings that determine whether an exact revision pair is confirmed."""
	return {
		"confirm_drop": CONFIRM_DROP,
		"durable_quantile": DURABLE_Q,
		"min_cohort": MIN_COHORT,
		"magnitude_floor": MAG_FLOOR,
		"min_pair_seconds": MIN_PAIR_SECONDS,
		"min_coarse_span_seconds": MIN_COARSE_SPAN_SECONDS,
		"rolling_window_months": ROLLING_WINDOW_MONTHS,
		"rolling_tolerance_days": ROLLING_TOLERANCE_DAYS,
		"rolling_drop": ROLLING_DROP,
	}


def sweep_thresholds():
	"""Return the additive recall-sweep contract, separate from exact-result freshness."""
	return {
		"min_confirmable_tokens": MIN_MATURE,
		"loss_floor": ELEVATED,
		"gain_floor": GAIN_FLOOR,
		"replacement_floor": REPLACEMENT_FLOOR,
		"extreme_change": EXTREME_CHANGE,
		"review_mass_floor": REVIEW_MASS_FLOOR,
		"high_mass_floor": MASS_FLOOR,
	}

# --- benchmark (from 009-benchmark) -----------------------------------------
MASS_FLOOR = 50_000     # PWR-mass above this = a substantive drift lead (age-agnostic)
