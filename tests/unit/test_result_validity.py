"""Stored results that must not be served: superseded calculations and copied sessions."""
from __future__ import annotations

import mongomock
import pytest

from src.repositories import result_validity as rv
from src.repositories.mongo import MongoDBManager

ORDER = {"2026_AUS": 1, "2026_CHN": 2, "2026_JPN": 3}
AUS = [{"Driver": d, "LapTime": f"1:18.{500 + i}", "Color": "#111111"} for i, d in enumerate("ABCDEFGHIJ")]
JPN = [{"Driver": d, "LapTime": f"1:28.{500 + i}", "Color": "#111111"} for i, d in enumerate("ABCDEFGHIJ")]
#: The same laps after a palette update and a re-sort: no longer byte-identical.
AUS_REWRITTEN = [{**row, "Color": "#222222"} for row in reversed(AUS)]


def _row(gp_id, data, verified=False, session="Q"):
    return rv.StoredClassification(gp_id, session, ORDER[gp_id], rv.lap_fingerprint(data), verified)


def test_later_event_with_the_same_laps_is_the_copy():
    copies = rv.find_copied_sessions([_row("2026_JPN", AUS_REWRITTEN), _row("2026_AUS", AUS), _row("2026_CHN", JPN)])
    assert copies == {("2026_JPN", "Q"): "2026_AUS"}


def test_a_verified_row_is_never_a_copy_and_outranks_the_calendar_order():
    assert rv.find_copied_sessions([_row("2026_AUS", AUS), _row("2026_JPN", AUS, verified=True)]) == {
        ("2026_AUS", "Q"): "2026_JPN"}


def test_sessions_are_compared_with_their_own_kind():
    assert rv.find_copied_sessions([_row("2026_AUS", AUS), _row("2026_JPN", AUS, session="R")]) == {}


def test_a_few_shared_laps_are_a_coincidence():
    assert rv.find_copied_sessions([_row("2026_AUS", AUS), _row("2026_JPN", AUS[:4] + JPN[4:])]) == {}


@pytest.mark.parametrize("data_type,revision", [
    ("race_gaps_leader", 2), ("corner_duel_HAM_VER", 2), ("pit_strategy", 2),
    ("lap_duel_VER_HAM", 1), ("qualifying_results", 1), ("", 1),
])
def test_revision_applies_to_parameterized_keys(data_type, revision):
    assert rv.compute_revision(data_type) == revision


# ---------------------------------------------------------------------------- through MongoDBManager

@pytest.fixture
def manager(monkeypatch):
    collection = mongomock.MongoClient()["t"]["2026_processed_data_v2"]
    m = MongoDBManager.__new__(MongoDBManager)
    m.version = "v2"
    monkeypatch.setattr(m, "_get_collection", lambda *a, **k: collection, raising=False)
    monkeypatch.setattr(rv, "_event_order", lambda year: ORDER)
    rv.reset_checks()
    for gp_id in ORDER:
        m.get_or_create_gp(2026, ORDER[gp_id], gp_id, gp_id)
    return m


def _store(m, gp_id, data_type, data, source=None):
    assert m.add_session_data(gp_id, "Q", data_type, data, year=2026, source=source)


def test_every_unverified_row_of_a_copied_session_is_refused_until_regenerated(manager):
    _store(manager, "2026_AUS", "qualifying_results", AUS)
    _store(manager, "2026_JPN", "qualifying_results", AUS_REWRITTEN)
    _store(manager, "2026_JPN", "top_speed_telemetry", [{"Driver": "A", "v": 1}])

    marked = rv.mark_copied_sessions(manager._get_collection(), 2026)

    assert marked == {("2026_JPN", "Q")}
    assert manager.get_session_data("2026_AUS", "Q", "qualifying_results", year=2026) == AUS
    assert manager.get_session_data("2026_JPN", "Q", "qualifying_results", year=2026) is None

    # Regenerating the classification removes the evidence; the other rows stay refused.
    _store(manager, "2026_JPN", "qualifying_results", JPN, source="2026/jpn/q")
    rv.reset_checks()
    rv.mark_copied_sessions(manager._get_collection(), 2026)
    assert manager.get_session_data("2026_JPN", "Q", "qualifying_results", year=2026) == JPN
    assert manager.get_session_data("2026_JPN", "Q", "top_speed_telemetry", year=2026) is None


def test_nothing_is_deleted(manager):
    _store(manager, "2026_AUS", "qualifying_results", AUS)
    _store(manager, "2026_JPN", "qualifying_results", AUS)
    rv.mark_copied_sessions(manager._get_collection(), 2026)
    doc = manager._get_collection().find_one({"gp_id": "2026_JPN"})
    assert doc["sessions"][0]["data"][0]["data"] == AUS


def test_a_failing_check_does_not_fail_the_read(monkeypatch):
    class Broken:
        def aggregate(self, *_a, **_k):
            raise RuntimeError("mongo is down")

    monkeypatch.setattr(rv, "_event_order", lambda year: ORDER)
    rv.reset_checks()
    assert rv.mark_copied_sessions(Broken(), 2026) == set()


def test_result_of_a_superseded_calculation_is_a_miss(manager):
    _store(manager, "2026_AUS", "race_gaps_leader", [{"driver": "A"}], source="s")
    assert manager.get_session_data("2026_AUS", "Q", "race_gaps_leader", year=2026) == [{"driver": "A"}]

    # As written before the revision existed.
    manager._get_collection().update_one({"gp_id": "2026_AUS"}, {"$unset": {"sessions.0.data.0.rev": ""}})
    assert manager.get_session_data("2026_AUS", "Q", "race_gaps_leader", year=2026) is None


def test_inventory_counts_refused_rows_as_missing(manager, monkeypatch):
    from src.workers import plot_inventory

    _store(manager, "2026_AUS", "qualifying_results", AUS)
    _store(manager, "2026_JPN", "qualifying_results", AUS)
    monkeypatch.setattr(plot_inventory, "MongoDBManager", lambda **k: manager)
    present = plot_inventory._existing_data_types(2026)
    assert present[("2026aus", "Q")] == {"qualifying_results"}
    assert present[("2026jpn", "Q")] == set()
