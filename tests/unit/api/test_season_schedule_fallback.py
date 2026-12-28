"""The season schedule must survive its sources.

Since 14-15 Oct 2026 livetiming answers 401 for every ``/static/<year>/`` object, and
``GET /api/v2/seasons/{year}/events`` turned that into a 500 in production. The route now
serves the last schedule it managed to build (MongoDB, then the committed snapshot) and
answers a retryable 503 only when there is none.
"""
from __future__ import annotations

import re

import pytest
import responses

from src.core.config import settings
from src.ingestion import openf1_client, reference, static_client
from src.repositories import season_calendars

#: These tests exercise the archive client itself, which only private mode may use.
pytestmark = pytest.mark.usefixtures("archive_open")

LIVETIMING = "https://livetiming.formula1.com/static"
OPENF1_ANY = re.compile(r"https://api\.openf1\.org/.*")
YEAR = 2026
#: A meeting no committed file knows, so a test can tell where an answer came from.
LIVE_KEY = 9901


def _meeting(key: int, name: str, day: str) -> dict:
    return {
        "Key": key, "Number": 1, "Code": f"C{key}", "Name": name, "OfficialName": name.upper(),
        "Location": "Testville", "Country": {"Name": "Testland"}, "Circuit": {"Key": 990, "ShortName": "Testring"},
        "Sessions": [
            {"Key": key * 10, "Number": 1, "Name": "Qualifying", "Type": "Qualifying", "GmtOffset": "02:00:00",
             "StartDate": f"{day}T15:00:00", "EndDate": f"{day}T16:00:00", "Path": f"{YEAR}/x/{day}_Qualifying/"},
        ],
    }


def _restart():
    """Forget everything held in process memory, as a redeployed server would."""
    with reference._CALENDAR_CACHE._lock:
        reference._CALENDAR_CACHE._store.clear()
    static_client.clear_index_cache()
    openf1_client.clear_cache()


@pytest.fixture
def get(client, disable_rate_limit, auth_headers, monkeypatch):
    monkeypatch.setattr(reference, "_current_year", lambda: YEAR)
    _restart()
    yield lambda path: client.get(f"/api/v2/seasons/{path}", headers=auth_headers())
    _restart()


@pytest.fixture
def upstream():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def _livetiming_works(mock, *meetings, year=YEAR):
    mock.upsert(responses.GET, f"{LIVETIMING}/{year}/Index.json", json={"Year": year, "Meetings": list(meetings)})


def _livetiming_locked(mock, year=YEAR):
    mock.upsert(responses.GET, f"{LIVETIMING}/{year}/Index.json", status=401)


def _keys(resp) -> set:
    return {e["key"] for e in resp.json()["events"]}


# --------------------------------------------------------------------------- the production failure

@pytest.mark.parametrize("year", [2025, 2026])
def test_locked_archive_still_lists_the_season(get, upstream, year):
    """The exact production request: a fresh server, livetiming answers 401."""
    _livetiming_locked(upstream, year)
    resp = get(f"{year}/events")
    assert resp.status_code == 200, resp.text
    held = [e for e in resp.json()["events"] if e["kind"] == "race" and e["status"] != "cancelled"]
    assert len(held) >= 23
    # Without a key a client cannot ask for the event's sessions or results.
    assert all(isinstance(e["key"], int) for e in held)


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_no_source_failure_becomes_a_500(get, upstream, status):
    upstream.add(responses.GET, f"{LIVETIMING}/{YEAR}/Index.json", status=status)
    assert get(f"{YEAR}/events").status_code == 200


def test_openf1_down_as_well_still_lists_the_season(get, upstream, monkeypatch):
    monkeypatch.setattr(settings, "openf1_fallback", True)
    monkeypatch.setattr(openf1_client.time, "sleep", lambda s: None)
    _livetiming_locked(upstream)
    upstream.add(responses.GET, OPENF1_ANY, status=503)
    resp = get(f"{YEAR}/events")
    assert resp.status_code == 200
    assert 1279 in _keys(resp)  # Australia


# --------------------------------------------------------------------------- the last known schedule

def test_last_built_schedule_is_served_after_a_restart(get, upstream):
    _livetiming_works(upstream, _meeting(LIVE_KEY, "Test Grand Prix", "2026-03-08"))
    before = get(f"{YEAR}/events").json()
    assert LIVE_KEY in {e["key"] for e in before["events"]}

    _restart()
    _livetiming_locked(upstream)
    after = get(f"{YEAR}/events")
    assert after.status_code == 200
    assert after.json() == before


def test_an_empty_index_neither_replaces_nor_overwrites_the_last_schedule(get, upstream):
    _livetiming_works(upstream, _meeting(LIVE_KEY, "Test Grand Prix", "2026-03-08"))
    get(f"{YEAR}/events")

    _restart()
    _livetiming_works(upstream)  # 200, no meetings
    assert LIVE_KEY in _keys(get(f"{YEAR}/events"))

    _restart()
    _livetiming_locked(upstream)
    assert LIVE_KEY in _keys(get(f"{YEAR}/events"))


def test_a_recovered_source_takes_over_again(get, upstream):
    _livetiming_works(upstream, _meeting(LIVE_KEY, "Test Grand Prix", "2026-03-08"))
    get(f"{YEAR}/events")
    _restart()
    _livetiming_works(upstream, _meeting(LIVE_KEY + 1, "Test Grand Prix", "2026-03-08"))
    keys = _keys(get(f"{YEAR}/events"))
    assert LIVE_KEY + 1 in keys and LIVE_KEY not in keys


def test_a_fallback_answer_is_never_stored_as_the_last_schedule(get, upstream):
    _livetiming_locked(upstream)
    get(f"{YEAR}/events")
    assert season_calendars.load_calendar(YEAR) is None


def test_mongo_down_does_not_break_the_schedule(get, upstream, monkeypatch):
    def _boom():
        raise RuntimeError("mongo is down")

    monkeypatch.setattr(season_calendars, "_collection", _boom)
    _livetiming_works(upstream, _meeting(LIVE_KEY, "Test Grand Prix", "2026-03-08"))
    assert LIVE_KEY in _keys(get(f"{YEAR}/events"))
    _restart()
    _livetiming_locked(upstream)
    assert get(f"{YEAR}/events").status_code == 200


# --------------------------------------------------------------------------- nothing to serve

def test_nothing_to_serve_is_a_clear_retryable_503(get, upstream, monkeypatch):
    monkeypatch.setattr(reference, "_current_year", lambda: 2031)
    _livetiming_locked(upstream, 2031)
    for path in ("2031/events", "2031/events/1/sessions"):
        resp = get(path)
        assert resp.status_code == 503, resp.text
        assert int(resp.headers["Retry-After"]) > 0
        body = resp.json()
        assert body["error"] == "upstream_unavailable"
        assert "2031" in body["detail"] and "no saved copy" in body["detail"]
        # Operator hints belong in the log, not in a public answer.
        assert "F1_PROXY" not in resp.text and "livetiming.formula1.com" not in resp.text


# --------------------------------------------------------------------------- one event's sessions

def test_sessions_of_a_past_season_come_from_the_saved_schedule(get, upstream):
    _livetiming_locked(upstream, 2025)
    resp = get("2025/events/1256/sessions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["event_name"], body["event_key"]) == ("Japanese Grand Prix", 1256)
    race = body["sessions"][-1]
    assert race["name"] == "Race"
    assert race["start_date"] == "2025-04-06T14:00:00"  # track-local, as livetiming states it
    assert race["path"] == "2025/2025-04-06_Japanese_Grand_Prix/2025-04-06_Race/"


def test_sessions_are_identical_before_and_after_the_source_fails(get, upstream):
    _livetiming_works(upstream, _meeting(LIVE_KEY, "Test Grand Prix", "2026-03-08"))
    get(f"{YEAR}/events")
    before = get(f"{YEAR}/events/{LIVE_KEY}/sessions")
    assert before.status_code == 200 and before.json()["sessions"][0]["key"] == LIVE_KEY * 10

    _restart()
    _livetiming_locked(upstream)
    assert get(f"{YEAR}/events/{LIVE_KEY}/sessions").json() == before.json()


def test_an_outage_is_not_probed_again_for_every_event(get, upstream):
    """A client lists ~24 events in a row; each probe costs ~20 s of OpenF1 retries."""
    _livetiming_locked(upstream, 2025)
    for key in (1254, 1255, 1256, 1257):
        assert get(f"2025/events/{key}/sessions").status_code == 200
    assert len(upstream.calls) == 1
