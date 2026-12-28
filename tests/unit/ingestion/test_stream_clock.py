"""Streams from different origins end up on one clock."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.core.config import settings
from src.core.exceptions import DataNotAvailableError
from src.ingestion import stream_clock as clock
from src.ingestion.static_client import F1StaticClient
from src.services.analysis.v2 import session_store as store_module
from src.services.analysis.v2.session_store import SessionDataStore

SOURCE = "2026/2026-10-11_Singapore_Grand_Prix/2026-10-11_Race"
START = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
#: The archive's clock starts 455.5 s after OpenF1's, as measured for this race.
GAP = 455.5
INFO = {"StartDate": "2026-10-11T20:00:00", "GmtOffset": "08:00:00"}


def _timing(first_lap_at, laps=8):
    out = []
    for n in range(laps):
        value = f"1:3{n}.{100 + n}"
        out.append({"_timestamp": clock._format(first_lap_at + 95 * n),
                    "Lines": {"3": {"NumberOfLaps": n + 2, "LastLapTime": {"Value": value}}}})
    return out


def _car(clock_zero_utc, at):
    utc = datetime.fromtimestamp(clock_zero_utc + at, tz=timezone.utc).isoformat()
    return [{"_timestamp": clock._format(at), "Entries": [{"Utc": utc, "Cars": {"3": {"Channels": {"2": 300}}}}]}]


OPENF1_ZERO = START.timestamp() - 3600


def test_offset_comes_from_the_laps_both_sources_timed():
    assert clock.offset_between(_timing(5000.0), _timing(5000.0 + GAP)) == pytest.approx(-GAP, abs=0.002)


def test_too_few_or_contradicting_laps_give_no_offset():
    assert clock.offset_between(_timing(5000.0, laps=3), _timing(5100.0, laps=3)) is None
    scattered = [{**e, "_timestamp": clock._format(100.0 * i * i)} for i, e in enumerate(_timing(0.0), 1)]
    assert clock.offset_between(_timing(5000.0), scattered) is None


def test_shift_drops_early_samples_and_keeps_early_state():
    entries = [{"_timestamp": "00:00:05.000", "a": 1}, {"_timestamp": "00:01:00.250", "a": 2}]
    assert [e["a"] for e in clock.shift(entries, -10, drop_early=True)] == [2]
    assert [e["_timestamp"] for e in clock.shift(entries, -10, drop_early=False)] == ["00:00:00.000", "00:00:50.250"]
    assert entries[1]["_timestamp"] == "00:01:00.250"


def test_scheduled_start_handles_both_offset_signs():
    assert clock.scheduled_start(INFO) == START
    vegas = clock.scheduled_start({"StartDate": "2026-11-20T20:00:00", "GmtOffset": "-08:00:00"})
    assert vegas == datetime(2026, 11, 21, 4, tzinfo=timezone.utc)


def test_utc_with_seven_digits_parses():
    entry = {"_timestamp": "00:00:10.000", "Entries": [{"Utc": "2026-10-11T11:00:10.1234567Z"}]}
    assert clock.utc_origin([entry]) == pytest.approx(OPENF1_ZERO + 0.123456)


# --------------------------------------------------------------------------- in the store

@pytest.fixture
def store(monkeypatch):
    """A store whose stored copies are ``raw[(origin, stream)]``; OpenF1 is asked for the rest."""
    raw, asked = {}, {}
    monkeypatch.setattr(settings, "openf1_fallback", True)
    monkeypatch.setattr(store_module, "get_raw_stream",
                        lambda y, r, s, stream, source=None: raw.get((source.split(":")[0], stream)))
    monkeypatch.setattr(store_module, "has_raw_stream", lambda tag, stream: (tag.split(":")[0], stream) in raw)
    monkeypatch.setattr(store_module, "store_raw_stream", lambda *a, **k: True)
    monkeypatch.setattr(store_module, "load_from_openf1", lambda url, exc: asked[url.rsplit("/", 1)[1]])
    monkeypatch.setattr(F1StaticClient, "get_event_info",
                        lambda self, y, i: {"round_nr": 17, "name": "Singapore", "key": 1})
    monkeypatch.setattr(F1StaticClient, "get_event_session_url", lambda self, *a, **k: f"https://x/static/{SOURCE}/")
    s = SessionDataStore(2026, 17, "R")
    s.raw, s.asked = raw, asked
    asked["SessionInfo.json"] = INFO
    return s


def _gap_between_lap_and_sample(store):
    lap = store.timing_data()[0]
    sample = store.car_data()[0]
    return clock._seconds(sample) - clock._seconds(lap)


def test_archive_telemetry_is_moved_onto_openf1_timing(store):
    """55 cached sessions have the archive's telemetry but not its timing."""
    store.raw[("archive", "car_data")] = _car(OPENF1_ZERO + GAP, at=5000.0 - GAP)
    store.asked["TimingData.jsonStream"] = _timing(5000.0)
    assert _gap_between_lap_and_sample(store) == pytest.approx(0.0, abs=0.01)


def test_openf1_telemetry_is_moved_onto_archive_timing(store):
    store.raw[("archive", "timing_data")] = _timing(5000.0 - GAP)
    store.asked["TimingData.jsonStream"] = _timing(5000.0)
    store.asked["CarData.z.jsonStream"] = _car(OPENF1_ZERO, at=5000.0)
    assert _gap_between_lap_and_sample(store) == pytest.approx(0.0, abs=0.01)


def test_order_of_access_does_not_matter(store):
    store.raw[("archive", "car_data")] = _car(OPENF1_ZERO + GAP, at=5000.0 - GAP)
    store.asked["TimingData.jsonStream"] = _timing(5000.0)
    sample = clock._seconds(store.car_data()[0])
    assert sample - clock._seconds(store.timing_data()[0]) == pytest.approx(0.0, abs=0.01)


def test_state_stream_without_its_timing_comes_from_openf1(store):
    """Archive weather has no absolute time, so it cannot join OpenF1's timing data."""
    store.raw[("archive", "weather_data")] = [{"_timestamp": "00:10:00.000", "TrackTemp": "1"}]
    store.asked["WeatherData.jsonStream"] = [{"_timestamp": "00:17:35.500", "TrackTemp": "2"}]
    assert store.weather_data()[0]["TrackTemp"] == "2"


def test_one_origin_is_served_untouched(store):
    timing, car = _timing(5000.0), _car(OPENF1_ZERO, at=5000.0)
    store.raw[("archive", "timing_data")], store.raw[("archive", "car_data")] = timing, car
    assert store.timing_data() is timing and store.car_data() is car


def test_streams_that_cannot_be_aligned_are_not_combined(store):
    store.raw[("archive", "timing_data")] = _timing(5000.0, laps=2)
    store.asked["TimingData.jsonStream"] = _timing(5000.0, laps=2)
    store.asked["CarData.z.jsonStream"] = _car(OPENF1_ZERO, at=5000.0)
    with pytest.raises(DataNotAvailableError, match="aligned"):
        store.car_data()


def test_a_bundle_on_another_clock_is_not_used(store, monkeypatch):
    """Its lap times would select the wrong telemetry."""
    store.raw[("archive", "timing_data")] = _timing(4000.0)
    monkeypatch.setattr(store_module, "get_session_bundle",
                        lambda y, r, s, source=None: {"clock": "openf1", "lap_times": "wrong clock"}
                        if source.startswith("openf1") else None)
    monkeypatch.setattr(store, "is_session_complete", lambda: False)
    assert store.lap_times() != "wrong clock"
