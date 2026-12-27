"""One session clock for streams that come from different origins.

Features join streams on ``_timestamp`` (seconds since a session origin): a lap window
from TimingData selects samples from CarData. Each origin counts from its own moment --
for the 2026 Singapore weekend livetiming's archive and OpenF1 are 456 s apart in the race
and 4612 s in qualifying -- so a lap from one and telemetry from the other silently select
the wrong part of the session. These helpers measure the difference and move a stream.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

#: Streams whose entries carry ``_timestamp``. The rest hold absolute times or none.
CLOCKED_STREAMS = frozenset({
    "timing_data", "timing_app_data", "track_status", "weather_data", "car_data", "position_data",
    "lap_count", "session_status", "timing_stats", "pit_lane_time_collection", "tyre_stint_series",
    "extrapolated_clock", "team_radio", "championship_prediction", "top_three", "session_data",
})
#: Clocked streams whose samples also carry UTC, so they can be placed on any clock.
SAMPLED_STREAMS = frozenset({"car_data", "position_data"})

_MIN_COMMON_LAPS = 5
_MAX_SPREAD_S = 2.0


def _seconds(entry: Dict[str, Any]) -> float:
    from src.services.analysis.v2._helpers import parse_f1_time

    return parse_f1_time(entry.get("_timestamp", ""))


def _format(seconds: float) -> str:
    millis = max(0, int(round(seconds * 1000)))
    minutes, ms = divmod(millis, 60_000)
    return f"{minutes // 60:02d}:{minutes % 60:02d}:{ms / 1000:06.3f}"


def shift(entries: List[Dict[str, Any]], seconds: float, *, drop_early: bool) -> List[Dict[str, Any]]:
    """``entries`` moved ``seconds`` later (new dicts; the input is shared and stays as it is).

    What would fall before the clock's zero is dropped for samples and kept at zero for
    state messages, whose content still applies when the clock starts.
    """
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or "_timestamp" not in entry:
            out.append(entry)
            continue
        at = _seconds(entry) + seconds
        if at < 0 and drop_early:
            continue
        out.append({**entry, "_timestamp": _format(at)})
    return out


def utc_origin(entries: List[Dict[str, Any]]) -> Optional[float]:
    """POSIX time of a sampled stream's clock zero, read as the telemetry helpers read it."""
    for entry in entries:
        samples = entry.get("Entries") or entry.get("Position") or []
        at = _seconds(entry)
        if at <= 0 or not isinstance(samples, list) or not samples:
            continue
        stamp = samples[0].get("Utc") or samples[0].get("Timestamp")
        if stamp:
            return _posix(stamp) - at
    return None


def _posix(stamp: str) -> float:
    """POSIX seconds of an ISO time with any number of fractional digits (Python 3.10)."""
    head, dot, rest = str(stamp).replace("Z", "+00:00").partition(".")
    if dot:
        digits = len(rest) - len(rest.lstrip("0123456789"))
        head = f"{head}.{(rest[:digits] + '000000')[:6]}{rest[digits:]}"
    parsed = datetime.fromisoformat(head)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _lap_times(entries: List[Dict[str, Any]]) -> Dict[tuple, float]:
    laps = {}
    for entry in entries:
        for num, line in (entry.get("Lines") or {}).items():
            last = line.get("LastLapTime") if isinstance(line, dict) else None
            if isinstance(last, dict) and last.get("Value"):
                laps[(str(num), last["Value"])] = _seconds(entry)
    return laps


def offset_between(clock: List[Dict[str, Any]], other: List[Dict[str, Any]]) -> Optional[float]:
    """Seconds to add to ``other``'s times to put them on ``clock``'s, from laps both report.

    ``None`` when too few laps match or they disagree: then the two must not be combined.
    """
    here, there = _lap_times(clock), _lap_times(other)
    diffs = [here[lap] - there[lap] for lap in here if lap in there]
    if len(diffs) < _MIN_COMMON_LAPS:
        return None
    middle = statistics.median(diffs)
    if statistics.median(abs(d - middle) for d in diffs) > _MAX_SPREAD_S:
        return None
    return middle


def scheduled_start(session_info: Dict[str, Any]) -> Optional[datetime]:
    """The session's scheduled start in UTC, from a SessionInfo payload."""
    raw = str(session_info.get("GmtOffset") or "00:00:00")
    sign = -1 if raw.startswith("-") else 1
    try:
        hours, minutes = (int(p) for p in raw.lstrip("+-").split(":")[:2])
        local = datetime.fromisoformat(str(session_info["StartDate"]))
    except (KeyError, ValueError):
        return None
    return (local - sign * timedelta(hours=hours, minutes=minutes)).replace(tzinfo=timezone.utc)


__all__ = ["CLOCKED_STREAMS", "SAMPLED_STREAMS", "offset_between", "scheduled_start", "shift", "utc_origin"]
