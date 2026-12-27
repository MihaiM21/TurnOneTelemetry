"""Offline unit tests for Pit Strategy & Undercut (V2).

The undercut scenarios are built from synthetic lap-time / stint / pit dicts so
the gap-before / gap-after / gain math can be verified against hand-computed
values with no network, Redis, or Mongo.
"""
from __future__ import annotations

import os

import pytest

from src.core.exceptions import DataNotAvailableError
from src.services.analysis.v2 import pit_strategy as ps


# ----------------------------------------------------------------------
# Synthetic builders
# ----------------------------------------------------------------------
def _lap_records(times):
    """[(lap, time_s), ...] -> lap-time records list."""
    return [{"lap": lap, "time_s": t, "timestamp_s": 0.0} for lap, t in times]


def _drivers(*nums):
    return {n: {"tla": f"D{n}", "team": f"Team{n}"} for n in nums}


# ----------------------------------------------------------------------
# Session validation
# ----------------------------------------------------------------------
def _assert_valid_session(session_name, year, identifier):
    ps.assert_session_type(
        session_name, year, identifier,
        allowed=ps.RACE_SESSIONS, feature="Pit strategy", sessions_label="Race/Sprint",
    )


def test_assert_valid_session_rejects_qualifying():
    with pytest.raises(DataNotAvailableError):
        _assert_valid_session("Q", 2025, 1)


def test_assert_valid_session_accepts_race_and_sprint():
    _assert_valid_session("R", 2025, 1)
    _assert_valid_session("Race", 2025, 1)
    _assert_valid_session("S", 2025, 1)


def test_data_call_rejects_qualifying():
    with pytest.raises(DataNotAvailableError):
        ps.PitStrategyData()(2025, 1, "Q")


# ----------------------------------------------------------------------
# Undercut math — hand-computed scenario
# ----------------------------------------------------------------------
def _stop(num, lap, **over):
    return {"driver": f"D{num}", "num": num, "team": f"Team{num}", "lap": lap, "stop_n": 1,
            "pit_lane_time_s": 22.0, "compound_in": "MEDIUM", "compound_out": "HARD",
            "under_sc": False, "drive_through": False, **over}


def _undercut_race():
    """A (num 1) runs 2 s behind B (num 2), stops first and comes out ahead.

    Laps are 100 s. A stop costs 2 s on the in-lap and 18 s on the out-lap; the fresh
    tyre is worth 1 s a lap. A comes in after 10 laps, B after 12:

      lap       10    11    12    13    14
      A         100   102   118   99    98
      B         100   100   100   102   118
      A - B     +2    +4    +22   +19   -1
    """
    a = [(lap, 100.0) for lap in range(1, 11)] + [(11, 102.0), (12, 118.0), (13, 99.0), (14, 98.0), (15, 99.0)]
    b = [(lap, 100.0) for lap in range(1, 13)] + [(13, 102.0), (14, 118.0), (15, 99.0)]
    a[0] = (1, 102.0)
    return {"1": _lap_records(a), "2": _lap_records(b)}


def test_undercut_worked_hand_computed():
    undercuts = ps._build_undercuts([_stop("1", 10), _stop("2", 12)], _undercut_race(), _drivers("1", "2"))
    assert len(undercuts) == 1
    uc = undercuts[0]
    assert (uc["attacker"], uc["defender"], uc["lap"]) == ("D1", "D2", 10)
    assert uc["gap_before_s"] == pytest.approx(2.0, abs=1e-6)
    # Measured at the end of B's out-lap. A lap earlier it still read +19 s: A's stop alone.
    assert uc["gap_after_s"] == pytest.approx(-1.0, abs=1e-6)
    assert uc["gain_s"] == pytest.approx(3.0, abs=1e-6)
    assert uc["worked"] is True


def test_out_lap_comes_from_the_pit_out_flag():
    records = [{"lap": 12, "pit_out": True}, {"lap": 13}, {"lap": 14}, {"lap": 15, "pit_out": True}]
    assert ps._out_lap(12, records) == 15
    assert ps._out_lap(12, []) == 14


def test_undercut_excluded_when_the_attacker_stops_again():
    stops = [_stop("1", 10), _stop("1", 13, stop_n=2), _stop("2", 12)]
    assert ps._build_undercuts(stops, _undercut_race(), _drivers("1", "2")) == []


def test_undercut_excluded_when_under_sc():
    """Same geometry, but the attacker's stop is under SC -> no undercut pair."""
    stops = [_stop("1", 10, under_sc=True), _stop("2", 12)]
    assert ps._build_undercuts(stops, _undercut_race(), _drivers("1", "2")) == []


def test_undercut_outside_window_excluded():
    """Defender pits 6 laps later (outside the 1-5 window) -> no pair."""
    a_times = [(lap, 100.0) for lap in range(1, 20)]
    b_times = [(lap, 99.8) for lap in range(1, 20)]
    lap_times = {"1": _lap_records(a_times), "2": _lap_records(b_times)}
    drivers = _drivers("1", "2")
    stops = [
        {"driver": "D1", "num": "1", "team": "Team1", "lap": 10, "stop_n": 1,
         "pit_lane_time_s": 22.0, "compound_in": "M", "compound_out": "H",
         "under_sc": False, "drive_through": False},
        {"driver": "D2", "num": "2", "team": "Team2", "lap": 16, "stop_n": 1,
         "pit_lane_time_s": 23.0, "compound_in": "M", "compound_out": "H",
         "under_sc": False, "drive_through": False},
    ]
    assert ps._build_undercuts(stops, lap_times, drivers) == []


# ----------------------------------------------------------------------
# Stops / drive-through / compounds
# ----------------------------------------------------------------------
def test_drive_through_detection():
    """Pit increment with same compound in/out -> drive_through, no fitted change."""
    pit_stops = {"1": [{"lap": 15, "pit_lane_time_s": 8.0, "stop_n": 1}]}
    stints = {"1": [
        {"stint_number": 1, "compound": "HARD", "start_lap": 1, "end_lap": 15,
         "lap_count": 15, "tyre_life_end": 15},
        {"stint_number": 2, "compound": "HARD", "start_lap": 16, "end_lap": 40,
         "lap_count": 25, "tyre_life_end": 25},
    ]}
    drivers = _drivers("1")
    payload = ps.build_payload_from_parts(pit_stops, stints, {}, drivers, [])
    assert len(payload["stops"]) == 1
    assert payload["stops"][0]["drive_through"] is True
    # Drive-through excluded from fastest-stop stats.
    assert payload["summary"]["fastest_stop"] is None


def test_normal_stop_compounds_and_summary():
    pit_stops = {
        "1": [{"lap": 18, "pit_lane_time_s": 22.5, "stop_n": 1}],
        "2": [{"lap": 20, "pit_lane_time_s": 21.0, "stop_n": 1}],
    }
    stints = {
        "1": [
            {"stint_number": 1, "compound": "SOFT", "start_lap": 1, "end_lap": 18,
             "lap_count": 18, "tyre_life_end": 18},
            {"stint_number": 2, "compound": "HARD", "start_lap": 19, "end_lap": 50,
             "lap_count": 31, "tyre_life_end": 31},
        ],
        "2": [
            {"stint_number": 1, "compound": "SOFT", "start_lap": 1, "end_lap": 20,
             "lap_count": 20, "tyre_life_end": 20},
            {"stint_number": 2, "compound": "MEDIUM", "start_lap": 21, "end_lap": 50,
             "lap_count": 29, "tyre_life_end": 29},
        ],
    }
    drivers = {"1": {"tla": "AAA", "team": "Alpha"},
               "2": {"tla": "BBB", "team": "Beta"}}
    payload = ps.build_payload_from_parts(pit_stops, stints, {}, drivers, [])

    s1 = next(s for s in payload["stops"] if s["driver"] == "AAA")
    assert s1["compound_in"] == "SOFT"
    assert s1["compound_out"] == "HARD"
    assert s1["drive_through"] is False

    fastest = payload["summary"]["fastest_stop"]
    assert fastest["driver"] == "BBB"
    assert fastest["pit_lane_time_s"] == 21.0
    assert len(payload["summary"]["avg_stop_by_team"]) == 2


def test_under_sc_flag_from_periods():
    pit_stops = {"1": [{"lap": 25, "pit_lane_time_s": 15.0, "stop_n": 1}]}
    stints = {"1": [
        {"stint_number": 1, "compound": "MEDIUM", "start_lap": 1, "end_lap": 25,
         "lap_count": 25, "tyre_life_end": 25},
        {"stint_number": 2, "compound": "HARD", "start_lap": 26, "end_lap": 50,
         "lap_count": 25, "tyre_life_end": 25},
    ]}
    periods = [{"status": "SC", "start_lap": 24, "end_lap": 27}]
    drivers = _drivers("1")
    payload = ps.build_payload_from_parts(pit_stops, stints, {}, drivers, periods)
    assert payload["stops"][0]["under_sc"] is True


def test_free_change_red_flag():
    """Compound change with no pit stop near the boundary -> free_changes entry."""
    pit_stops = {"1": []}
    stints = {"1": [
        {"stint_number": 1, "compound": "MEDIUM", "start_lap": 1, "end_lap": 30,
         "lap_count": 30, "tyre_life_end": 30},
        {"stint_number": 2, "compound": "SOFT", "start_lap": 31, "end_lap": 50,
         "lap_count": 20, "tyre_life_end": 20},
    ]}
    drivers = _drivers("1")
    payload = ps.build_payload_from_parts(pit_stops, stints, {}, drivers, [])
    assert len(payload["free_changes"]) == 1
    fc = payload["free_changes"][0]
    assert fc["compound_in"] == "MEDIUM"
    assert fc["compound_out"] == "SOFT"
    assert fc["lap"] == 30


# ----------------------------------------------------------------------
# Plot
# ----------------------------------------------------------------------
def test_plot_renders_png(tmp_path, monkeypatch):
    payload = {
        "stops": [
            {"driver": "AAA", "team": "Alpha", "lap": 18, "stop_n": 1,
             "pit_lane_time_s": 22.5, "compound_in": "SOFT", "compound_out": "HARD",
             "under_sc": False, "drive_through": False},
            {"driver": "BBB", "team": "Beta", "lap": 20, "stop_n": 1,
             "pit_lane_time_s": 21.0, "compound_in": "SOFT", "compound_out": "MEDIUM",
             "under_sc": True, "drive_through": False},
        ],
        "undercuts": [
            {"attacker": "AAA", "defender": "BBB", "lap": 18,
             "gap_before_s": 2.0, "gap_after_s": -1.0, "gain_s": 3.0, "worked": True},
        ],
        "summary": {"fastest_stop": None, "avg_stop_by_team": []},
        "free_changes": [],
    }
    periods = [{"status": "SC", "start_lap": 19, "end_lap": 21}]

    monkeypatch.chdir(tmp_path)
    out = ps.PitStrategyPlot._render(payload, periods, 2025, "Australian Grand Prix", "Race")
    assert os.path.isfile(out)
    assert out.endswith(".png")


def test_plot_renders_png_no_undercuts(tmp_path, monkeypatch):
    payload = {
        "stops": [
            {"driver": "AAA", "team": "Alpha", "lap": 18, "stop_n": 1,
             "pit_lane_time_s": 22.5, "compound_in": "SOFT", "compound_out": "HARD",
             "under_sc": False, "drive_through": False},
        ],
        "undercuts": [],
        "summary": {"fastest_stop": None, "avg_stop_by_team": []},
        "free_changes": [],
    }
    monkeypatch.chdir(tmp_path)
    out = ps.PitStrategyPlot._render(payload, [], 2025, "Test GP", "Race")
    assert os.path.isfile(out)
