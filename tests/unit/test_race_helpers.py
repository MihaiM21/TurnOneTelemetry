"""Offline unit tests for the derived race helpers.

These use a minimal fake store that returns captured fixtures directly, so the
parsing logic is exercised against real 2025 Australian GP stream shapes with
no network and no Redis.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.services.analysis.v2 import _race_helpers as rh
from src.services.analysis.v2.session_store import SessionDataStore

FIXTURES = Path(__file__).parent / "fixtures"


class _FakeStore:
    """Returns parsed fixtures for the stream accessors the helpers use.

    The public ``extract_*`` helpers delegate to the store's durable derived
    accessors (``lap_times()`` etc.); this stub reproduces that seam by routing
    them straight to the ``_compute_*`` functions, so the parsing logic is
    exercised end-to-end through the same interface production uses — just
    without the MongoDB tier.
    """

    def __init__(self):
        raw = (FIXTURES / "timing_data_sample.jsonStream").read_bytes()
        self._timing = SessionDataStore._parse_stream_content(raw)
        self._track = json.loads((FIXTURES / "track_status_sample.json").read_text())

    def timing_data(self):
        return self._timing

    def track_status(self):
        return self._track

    # Derived accessors — mirror SessionDataStore's cached layer (no Mongo).
    def lap_times(self):
        return rh._compute_lap_times(self)

    def positions_by_lap(self):
        return rh._compute_positions_by_lap(self)

    def pit_stops(self):
        return rh._compute_pit_stops(self)

    def best_sectors(self):
        return rh._compute_best_sectors(self)

    def track_status_periods(self):
        return rh._compute_track_status_periods(self)


@pytest.fixture
def store():
    return _FakeStore()


def test_extract_lap_times_per_driver(store):
    laps = rh.extract_lap_times(store)
    assert set(laps.keys()) == {"1", "4"}
    d4 = laps["4"]
    # Laps are sorted ascending and carry a positive time.
    assert d4[0]["lap"] < d4[-1]["lap"]
    assert all(r["time_s"] > 0 for r in d4)
    # A representative green-flag lap time is present.
    assert any(85.0 < r["time_s"] < 95.0 for r in d4)


def test_lap_times_flag_pit_in_and_out(store):
    laps = rh.extract_lap_times(store)
    d4 = laps["4"]
    assert any(r["pit_in"] for r in d4)
    assert any(r["pit_out"] for r in d4)


def test_extract_positions_by_lap(store):
    pos = rh.extract_positions_by_lap(store)
    assert "4" in pos
    # Winner finishes P1.
    assert pos["4"][-1]["position"] == 1
    # Positions are integers, laps non-decreasing.
    laps_seq = [p["lap"] for p in pos["4"]]
    assert laps_seq == sorted(laps_seq)


def test_extract_pit_stops(store):
    pits = rh.extract_pit_stops(store)
    assert "4" in pits
    stops = pits["4"]
    assert len(stops) >= 1
    # Stop numbers increase and pit-lane times are plausible.
    assert [s["stop_n"] for s in stops] == sorted(s["stop_n"] for s in stops)
    timed = [s for s in stops if s["pit_lane_time_s"] is not None]
    assert timed and all(5.0 < s["pit_lane_time_s"] < 60.0 for s in timed)
    # No leftover private keys leak out.
    assert all("_in_ts" not in s for s in stops)


def test_get_track_status_periods_detects_sc(store):
    periods = rh.get_track_status_periods(store)
    statuses = {p["status"] for p in periods}
    assert "SC" in statuses
    assert "GREEN" in statuses
    sc = [p for p in periods if p["status"] == "SC"]
    for p in sc:
        assert p["start_lap"] >= 1
        # end_lap is None (ran to session end) or after start.
        assert p["end_lap"] is None or p["end_lap"] >= p["start_lap"]


def test_track_status_collapses_consecutive_duplicates(store):
    periods = rh.get_track_status_periods(store)
    for a, b in zip(periods, periods[1:]):
        assert a["status"] != b["status"]


def test_last_period_open_ended(store):
    periods = rh.get_track_status_periods(store)
    assert periods[-1]["end_time_s"] is None
    assert periods[-1]["end_lap"] is None


# ----------------------------------------------------------------------
# race_clock_by_lap
# ----------------------------------------------------------------------
def _laps(first_lap, start, times, jitter=()):
    """Records for consecutive laps starting at session time ``start``."""
    out, t = [], start
    for i, lap_time in enumerate(times):
        t += lap_time
        out.append({"lap": first_lap + i, "time_s": lap_time,
                    "timestamp_s": t + (jitter[i] if i < len(jitter) else 0.0)})
    return out


def test_race_clock_recovers_lap_one_from_the_start_of_lap_two():
    """Livetiming has no time for race lap 1: records start at lap 2."""
    clock = rh.race_clock_by_lap({"1": _laps(2, 1000.0, [90.0, 89.5]), "2": _laps(2, 1001.5, [90.0, 89.0])})
    assert sorted(clock["1"]) == [1, 2, 3]
    assert clock["2"][1] - clock["1"][1] == pytest.approx(1.5)
    assert clock["2"][3] - clock["1"][3] == pytest.approx(1.0)


def test_race_clock_keeps_exact_lap_times_despite_timestamp_jitter():
    clock = rh.race_clock_by_lap({"1": _laps(2, 1000.0, [90.0] * 5, jitter=[0.15, 0.0, -0.12, 0.0, 0.05])})
    laps = [clock["1"][n] for n in range(1, 7)]
    assert [b - a for a, b in zip(laps, laps[1:])] == pytest.approx([90.0] * 5)
    assert laps[0] == pytest.approx(1000.0)


def test_race_clock_survives_a_lap_without_a_time():
    """A lap that was never timed must not shift every later lap earlier."""
    records = _laps(2, 1000.0, [90.0, 90.0]) + _laps(5, 1300.0, [90.0])   # lap 4 took 120 s, untimed
    clock = rh.race_clock_by_lap({"1": records})
    assert clock["1"][3] == pytest.approx(1180.0)
    assert clock["1"][4] == pytest.approx(1300.0)
    assert clock["1"][5] == pytest.approx(1390.0)


def test_race_clock_follows_the_timestamps_across_a_stoppage():
    """Red flag: 30 minutes pass that no lap time contains."""
    records = _laps(2, 1000.0, [90.0, 90.0]) + _laps(4, 1180.0 + 1800.0, [90.0, 90.0])
    clock = rh.race_clock_by_lap({"1": records})
    assert clock["1"][3] == pytest.approx(1180.0)
    assert clock["1"][4] == pytest.approx(1180.0 + 1800.0 + 90.0)


def test_race_clock_without_timestamps_sums_lap_times():
    lap_times = {"1": [{"lap": 1, "time_s": 90.0}, {"lap": 2, "time_s": 0.0}, {"lap": 3, "time_s": 88.0}]}
    assert rh.race_clock_by_lap(lap_times)["1"] == {1: 90.0, 3: 178.0}


@pytest.mark.parametrize("raw,expected", [("28.5", 28.5), ("0", None), (0.0, None), ("", None), (None, None)])
def test_silent_temperature_sensor_is_none(raw, expected):
    assert rh.sensor_temperature(raw) == expected


# ----------------------------------------------------------------------
# best_sectors_from_entries: list-snapshot + dict-incremental + empty Value
# ----------------------------------------------------------------------
def test_best_sectors_from_list_snapshot():
    entries = [
        {"Lines": {"1": {"Sectors": [
            {"Value": "28.123"}, {"Value": "31.456"}, {"Value": "25.789"},
        ]}}},
    ]
    best = rh.best_sectors_from_entries(entries)
    assert best["1"]["s1"] == pytest.approx(28.123)
    assert best["1"]["s2"] == pytest.approx(31.456)
    assert best["1"]["s3"] == pytest.approx(25.789)


def test_best_sectors_from_dict_incremental_updates():
    entries = [
        {"Lines": {"1": {"Sectors": {"0": {"Value": "28.5"}}}}},
        {"Lines": {"1": {"Sectors": {"1": {"Value": "31.0"}}}}},
        {"Lines": {"1": {"Sectors": {"2": {"Value": "26.0"}}}}},
        # A faster sector 1 arrives later -> minimum is kept.
        {"Lines": {"1": {"Sectors": {"0": {"Value": "27.9"}}}}},
    ]
    best = rh.best_sectors_from_entries(entries)
    assert best["1"]["s1"] == pytest.approx(27.9)
    assert best["1"]["s2"] == pytest.approx(31.0)
    assert best["1"]["s3"] == pytest.approx(26.0)


def test_best_sectors_skips_empty_value():
    entries = [
        {"Lines": {"1": {"Sectors": {"0": {"Value": ""}}}}},
        {"Lines": {"1": {"Sectors": {"0": {"Value": "28.0"}}}}},
    ]
    best = rh.best_sectors_from_entries(entries)
    assert best["1"]["s1"] == pytest.approx(28.0)


def test_best_sectors_ignores_non_dict_lines():
    entries = [{"Lines": {"1": "not-a-dict"}}, {"NotLines": True}]
    assert rh.best_sectors_from_entries(entries) == {}


# ----------------------------------------------------------------------
# extract_race_control_events: Lap field vs Utc fallback
# ----------------------------------------------------------------------
class _FakeRaceControlStore:
    """Minimal store stub exposing only what extract_race_control_events needs."""

    def __init__(self, messages, session_info=None, leader_ts=None):
        self._messages = messages
        self._session_info = session_info or {}
        self._leader_ts = leader_ts or []

    def race_control(self):
        return self._messages

    def session_info(self):
        return self._session_info


def test_race_control_uses_message_lap_field():
    store = _FakeRaceControlStore(
        messages=[{"Utc": "2025-03-16T03:41:43", "Lap": 12, "Category": "Flag",
                   "Flag": "YELLOW", "Message": "YELLOW IN TRACK SECTOR 10"}],
    )
    events = rh.extract_race_control_events(store, leader_ts=[])
    assert events[0]["lap"] == 12
    assert events[0]["category"] == "Flag"
    assert events[0]["flag"] == "YELLOW"
    assert events[0]["message"] == "YELLOW IN TRACK SECTOR 10"


def test_race_control_falls_back_to_utc_mapping():
    # Session starts (local) at 15:00:00+11:00 -> UTC 04:00:00.
    session_info = {"StartDate": "2025-03-16T15:00:00", "GmtOffset": "11:00:00"}
    # Leader completes lap 1 at t=90s, lap 2 at t=180s (session-relative).
    leader_ts = [90.0, 180.0]
    # Message arrives at UTC 04:02:00 -> 120s into the session -> lap 2 in progress.
    messages = [{"Utc": "2025-03-16T04:02:00", "Category": "Other", "Message": "TRACK CLEAR"}]
    store = _FakeRaceControlStore(messages=messages, session_info=session_info)
    events = rh.extract_race_control_events(store, leader_ts=leader_ts)
    assert events[0]["lap"] == 2


def test_race_control_lap_none_when_unresolvable():
    store = _FakeRaceControlStore(
        messages=[{"Category": "Other", "Message": "NO LAP OR UTC"}],
    )
    events = rh.extract_race_control_events(store, leader_ts=[])
    assert events[0]["lap"] is None


def test_race_control_sorted_lap_none_last():
    store = _FakeRaceControlStore(messages=[
        {"Lap": 5, "Message": "B"},
        {"Message": "no-lap"},
        {"Lap": 1, "Message": "A"},
    ])
    events = rh.extract_race_control_events(store, leader_ts=[])
    laps = [e["lap"] for e in events]
    assert laps == [1, 5, None]


# ----------------------------------------------------------------------
# get_clean_fastest_lap_window: the naive min(LastLapTime) scan is unsafe
# for races (pit/SC/VSC/red-flag laps can report a deceptively short time);
# this picks the fastest lap that is neither pit-affected nor outside a
# GREEN track-status period.
# ----------------------------------------------------------------------
class _FakeCleanLapStore:
    """Minimal store stub exposing only lap_times()/track_status_periods()."""

    def __init__(self, lap_times, periods):
        self._lap_times = lap_times
        self._periods = periods

    def lap_times(self):
        return self._lap_times

    def track_status_periods(self):
        return self._periods


def test_clean_lap_window_skips_pit_affected_faster_lap():
    # Lap 2 is a pit-out lap with an artificially fast reported time; lap 5 is
    # the genuine green-flag fastest lap. Naively picking min(time_s) would
    # choose lap 2.
    lap_times = {
        "44": [
            {"lap": 1, "time_s": 95.0, "timestamp_s": 95.0, "pit_in": False, "pit_out": False},
            {"lap": 2, "time_s": 12.0, "timestamp_s": 107.0, "pit_in": False, "pit_out": True},
            {"lap": 3, "time_s": 88.0, "timestamp_s": 195.0, "pit_in": False, "pit_out": False},
            {"lap": 4, "time_s": 87.5, "timestamp_s": 282.5, "pit_in": False, "pit_out": False},
            {"lap": 5, "time_s": 85.0, "timestamp_s": 367.5, "pit_in": False, "pit_out": False},
        ]
    }
    store = _FakeCleanLapStore(lap_times, periods=[])
    window = rh.get_clean_fastest_lap_window(store, "44")
    assert window is not None
    assert window["LapTime"] == pytest.approx(85.0)
    assert window["EndTime"] == pytest.approx(367.5)
    assert window["StartTime"] == pytest.approx(367.5 - 85.0)


def test_clean_lap_window_skips_non_green_periods():
    # Lap 3 is fastest but falls inside an SC period; lap 5 is the fastest
    # lap that's fully within a GREEN period.
    lap_times = {
        "44": [
            {"lap": 1, "time_s": 95.0, "timestamp_s": 95.0, "pit_in": False, "pit_out": False},
            {"lap": 2, "time_s": 92.0, "timestamp_s": 187.0, "pit_in": False, "pit_out": False},
            {"lap": 3, "time_s": 60.0, "timestamp_s": 247.0, "pit_in": False, "pit_out": False},
            {"lap": 4, "time_s": 61.0, "timestamp_s": 308.0, "pit_in": False, "pit_out": False},
            {"lap": 5, "time_s": 85.0, "timestamp_s": 393.0, "pit_in": False, "pit_out": False},
        ]
    }
    periods = [
        {"status": "GREEN", "start_lap": 1, "end_lap": 2, "start_time_s": 0.0, "end_time_s": 190.0},
        {"status": "SC", "start_lap": 3, "end_lap": 4, "start_time_s": 190.0, "end_time_s": 310.0},
        {"status": "GREEN", "start_lap": 5, "end_lap": None, "start_time_s": 310.0, "end_time_s": None},
    ]
    store = _FakeCleanLapStore(lap_times, periods)
    window = rh.get_clean_fastest_lap_window(store, "44")
    assert window is not None
    assert window["LapTime"] == pytest.approx(85.0)


def test_clean_lap_window_returns_none_when_no_clean_lap():
    lap_times = {
        "44": [
            {"lap": 1, "time_s": 40.0, "timestamp_s": 40.0, "pit_in": False, "pit_out": True},
            {"lap": 2, "time_s": 35.0, "timestamp_s": 75.0, "pit_in": True, "pit_out": False},
        ]
    }
    store = _FakeCleanLapStore(lap_times, periods=[])
    assert rh.get_clean_fastest_lap_window(store, "44") is None


def test_clean_lap_window_returns_none_for_unknown_driver():
    store = _FakeCleanLapStore({"44": []}, periods=[])
    assert rh.get_clean_fastest_lap_window(store, "99") is None
