"""Compare extracted ideas. This module does not call a model.

An idea is a thing, a relation, a value, and the source sentence. The match key
is the thing plus the relation. Position in the article is not an input.
"""

from __future__ import annotations

import re


def normalize(text):
    """Case, punctuation, and whitespace only. Judaea and Judea stay different."""
    if text is None:
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", str(text), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).casefold().strip()


def _tokens(text):
    normalized = normalize(text)
    return set(normalized.split()) if normalized else set()


def _jaccard(left, right):
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _confidence(overlap):
    return round(1 - overlap, 2)


def _key(idea):
    return (normalize(idea.get("thing")), normalize(idea.get("relation")))


def _thing(idea):
    return normalize(idea.get("thing"))


def _group(ideas):
    grouped = {}
    order = []
    for index, idea in enumerate(ideas or []):
        key = _key(idea)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append((index, idea))
    return grouped, order


def _overlap_with_other_keys(idea, other_ideas):
    """Best token overlap with the same thing under a different key."""
    thing = _thing(idea)
    key = _key(idea)
    tokens = _tokens(idea.get("value"))
    best = 0.0
    for other in other_ideas or []:
        if _thing(other) != thing or _key(other) == key:
            continue
        best = max(best, _jaccard(tokens, _tokens(other.get("value"))))
    return best


def _row(kind, idea, *, confidence, before=None, after=None, order_group, order):
    source = before or after or idea
    return {
        "kind": kind,
        "thing": source.get("thing") or "",
        "relation": source.get("relation") or "",
        "before_value": None if before is None else before.get("value") or "",
        "after_value": None if after is None else after.get("value") or "",
        "before_sentence": None if before is None else before.get("sentence") or "",
        "after_sentence": None if after is None else after.get("sentence") or "",
        "confidence": confidence,
        "_order_group": order_group,
        "_order": order,
    }


def compare_ideas(before, after):
    """Return added, removed, and changed idea rows.

    The same key and the same normalized value is omitted, wherever the sentences
    sit. A changed row is emitted only when each side has exactly one unmatched
    value for that key. Any other leftover stays an addition or a removal, so two
    values are not collapsed and a naming miss is not forced into one change.
    """
    before = list(before or [])
    after = list(after or [])
    before_groups, before_order = _group(before)
    after_groups, after_order = _group(after)
    keys = []
    seen = set()
    for key in before_order + after_order:
        if key not in seen:
            seen.add(key)
            keys.append(key)

    pending = []
    for key in keys:
        unmatched_before = []
        unused_after = list(after_groups.get(key, []))
        for index, idea in before_groups.get(key, []):
            value = normalize(idea.get("value"))
            match_at = next(
                (
                    position
                    for position, (_, other) in enumerate(unused_after)
                    if normalize(other.get("value")) == value
                ),
                None,
            )
            if match_at is None:
                unmatched_before.append((index, idea))
            else:
                unused_after.pop(match_at)

        if len(unmatched_before) == 1 and len(unused_after) == 1:
            before_index, before_idea = unmatched_before[0]
            _after_index, after_idea = unused_after[0]
            overlap = _jaccard(_tokens(before_idea.get("value")), _tokens(after_idea.get("value")))
            pending.append(_row(
                "changed",
                before_idea,
                confidence=_confidence(overlap),
                before=before_idea,
                after=after_idea,
                order_group=0,
                order=before_index,
            ))
            continue

        for index, idea in unmatched_before:
            pending.append(_row(
                "removed",
                idea,
                confidence=_confidence(_overlap_with_other_keys(idea, after)),
                before=idea,
                order_group=0,
                order=index,
            ))
        for index, idea in unused_after:
            pending.append(_row(
                "added",
                idea,
                confidence=_confidence(_overlap_with_other_keys(idea, before)),
                after=idea,
                order_group=1,
                order=index,
            ))

    pending.sort(key=lambda item: (item["_order_group"], item["_order"], item["kind"]))
    for item in pending:
        del item["_order_group"]
        del item["_order"]
    return pending
