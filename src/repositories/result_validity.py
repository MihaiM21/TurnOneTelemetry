"""When a stored V2 result must not be served any more.

Three independent reasons, all decided at *read* time so nothing has to be deleted
and the raw layers (GridFS streams, session bundles) are never involved:

**The calculation changed.** A feature whose maths was corrected gets a higher
number in :data:`COMPUTE_REVISIONS`. Every write records the current revision
(``data_entry["rev"]``); a stored entry with a lower one (or none, i.e. 1) is a
miss, so the feature is recomputed from the raw session and overwritten.

**The data may be private.** A result computed from F1 TV data, or of unknown origin for a
session held after livetiming closed its archive, is not for the public API
(:func:`src.ingestion.source_policy.result_is_allowed`).

**The row belongs to another event.** Before the calendar rework an event's round
was used as an index into livetiming's ``Meetings`` array, which starts with
pre-season testing. Every wrong hit therefore landed on an *earlier* meeting:
2026 Japan stored Australia's laps. Those rows carry no ``source``, and later
rewrites (colours, ordering) mean the copies are no longer byte-identical, so
they are recognised by their laps: :func:`find_copied_sessions` compares
``(driver, lap time)`` pairs, the rule the Hub's ``audit:f1`` uses.
:func:`mark_copied_sessions` records the finding on the stored session
(``copied_from``). The mark has to be durable: once the qualifying results are
regenerated the evidence is gone, while the session's other unverifiable rows
are still the wrong event's.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Iterable, List, NamedTuple, Set, Tuple

from src.core.logging import get_logger
from src.ingestion.source_policy import result_is_allowed

logger = get_logger(__name__)

# --------------------------------------------------------------------------- revisions

#: ``data_type`` (or its prefix, for parameterized keys) -> current calculation revision.
#: Bump the number when a feature's *numbers* change; anything not listed is revision 1.
COMPUTE_REVISIONS: Dict[str, int] = {
    "race_gaps": 2,        # 2026-12: gaps from line-crossing times (lap 1 was missing)
    "race_story": 2,       # 2026-12: same clock
    "pit_strategy": 2,     # 2026-12: undercuts measured after both stops are complete
    "corner_duel": 2,      # 2026-12: corner numbers, continuous delta, beneficiary
    "session_weather": 2,  # 2026-12: silent sensor is null, not 0
    "track_evolution": 2,  # 2026-12: same
}


def compute_revision(data_type: str) -> int:
    """Current revision of ``data_type`` (``corner_duel_HAM_VER`` -> ``corner_duel``'s)."""
    name = str(data_type or "")
    for prefix, revision in COMPUTE_REVISIONS.items():
        if name == prefix or name.startswith(prefix + "_"):
            return revision
    return 1


def entry_is_current(entry: Dict[str, Any]) -> bool:
    """False when a stored ``data_entry`` was computed by a superseded calculation."""
    try:
        stored = int(entry.get("rev") or 1)
    except (TypeError, ValueError):
        stored = 1
    return stored >= compute_revision(entry.get("data_type", ""))


def entry_is_usable(session: Dict[str, Any], entry: Dict[str, Any]) -> bool:
    """Whether a stored entry may be served / counted as present."""
    if not entry_is_current(entry) or not result_is_allowed(entry):
        return False
    return bool(entry.get("source")) or not session.get("copied_from")


# --------------------------------------------------------------------------- copied sessions

#: Same thresholds as the Hub's ``lib/f1/integrity.ts``.
MIN_SHARED_LAPS = 5
MIN_SHARED_FRACTION = 0.5


class StoredClassification(NamedTuple):
    """The laps stored for one event's session."""

    gp_id: str
    session_type: str
    order: int              # position of the event in its season
    laps: frozenset         # {(driver, lap time)}
    verified: bool          # the row records the session it came from


def lap_fingerprint(data: Any) -> frozenset:
    """``{(driver, lap time)}`` of a stored qualifying-results payload."""
    if not isinstance(data, list):
        return frozenset()
    return frozenset(
        (row["Driver"], row["LapTime"]) for row in data
        if isinstance(row, dict) and row.get("Driver") and row.get("LapTime")
    )


def _same_laps(a: frozenset, b: frozenset) -> bool:
    smaller = min(len(a), len(b))
    shared = len(a & b)
    return shared >= MIN_SHARED_LAPS and shared / smaller >= MIN_SHARED_FRACTION


def find_copied_sessions(rows: Iterable[StoredClassification]) -> Dict[Tuple[str, str], str]:
    """``{(gp_id, session_type): gp_id it was copied from}``.

    Only an unverified row can be a copy. Between two unverified rows the later
    event is the copy (see the module docstring); a verified row is always the original.
    """
    by_session: Dict[str, List[StoredClassification]] = {}
    for row in rows:
        by_session.setdefault(row.session_type, []).append(row)

    copies: Dict[Tuple[str, str], str] = {}
    for session_type, group in by_session.items():
        group.sort(key=lambda r: r.order)
        for row in group:
            if row.verified:
                continue
            for other in group:
                if other.gp_id == row.gp_id or not _same_laps(row.laps, other.laps):
                    continue
                if other.verified or other.order < row.order:
                    copies[(row.gp_id, session_type)] = other.gp_id
                    break
    return copies


def _event_order(year: int) -> Dict[str, int]:
    """``gp_id -> official round`` for the races of ``year``."""
    from src.ingestion.reference import get_season_events

    return {e["gp_id"]: e["round"] for e in get_season_events(year) if e.get("gp_id") and e.get("round")}


def load_classifications(collection: Any, year: int) -> List[StoredClassification]:
    """Stored qualifying results of a season, without transferring anything else."""
    order = _event_order(year)
    cursor = collection.aggregate([
        {"$match": {"year": int(year)}},
        {"$unwind": "$sessions"},
        {"$unwind": "$sessions.data"},
        {"$match": {"sessions.data.data_type": "qualifying_results"}},
        {"$project": {
            "_id": 0, "gp_id": 1, "session_type": "$sessions.session_type",
            "source": "$sessions.data.source",
            "data": "$sessions.data.data",
        }},
    ])
    rows = []
    for doc in cursor:
        gp_id = doc.get("gp_id")
        if gp_id not in order:  # an old spelling or a cancelled event: no place in the season to compare
            continue
        rows.append(StoredClassification(
            gp_id, str(doc.get("session_type")), order[gp_id],
            lap_fingerprint(doc.get("data")), bool(doc.get("source")),
        ))
    return rows


_CHECKED: Dict[int, float] = {}      # year -> monotonic time before which it need not be checked again
_CHECK_LOCK = threading.Lock()
_RECHECK_AFTER_S = 6 * 3600.0
_RETRY_AFTER_S = 60.0


def reset_checks() -> None:
    """Forget which seasons were checked (tests, or after a manual restore)."""
    with _CHECK_LOCK:
        _CHECKED.clear()


def mark_copied_sessions(collection: Any, year: int) -> Set[Tuple[str, str]]:
    """Mark a season's copied sessions in Mongo, at most once per process every few hours.

    Returns the sessions marked by this call. Never raises: if the check cannot
    run, rows are served as before and it is retried a minute later.
    """
    year = int(year)
    if _CHECKED.get(year, 0.0) > time.monotonic():
        return set()
    with _CHECK_LOCK:
        if _CHECKED.get(year, 0.0) > time.monotonic():
            return set()
        try:
            copies = find_copied_sessions(load_classifications(collection, year))
            for (gp_id, session_type), original in copies.items():
                collection.update_one(
                    {"gp_id": gp_id, "sessions.session_type": session_type},
                    {"$set": {"sessions.$.copied_from": original}},
                )
                logger.warning("Stored %s %s holds %s's laps; its unverified results will be regenerated",
                               gp_id, session_type, original)
        except Exception as exc:  # noqa: BLE001 - an integrity check must never fail a request
            logger.warning("Copied-session check failed for %s: %s", year, exc)
            _CHECKED[year] = time.monotonic() + _RETRY_AFTER_S
            return set()
        _CHECKED[year] = time.monotonic() + _RECHECK_AFTER_S
        return set(copies)


__all__ = [
    "COMPUTE_REVISIONS",
    "StoredClassification",
    "compute_revision",
    "entry_is_current",
    "entry_is_usable",
    "find_copied_sessions",
    "lap_fingerprint",
    "load_classifications",
    "mark_copied_sessions",
    "reset_checks",
]
