"""
Ergast Standings Client
=======================
Fetches drivers and constructors championship standings from the jolpi.ca
Ergast mirror. The original ergast.com is being retired; jolpi.ca preserves
the same response shape under a maintained host.

Used as the fallback source for the V2 standings endpoints, behind the
livetiming-based primary path in F1StaticClient, and as the only source of the
season features (form guide, teammate battle, season and career radar).

Jolpica allows 4 requests a second and 500 an hour per IP, and one season is ten
pages, so every answer is kept (:class:`_PageCache`, in process and in Redis):

* a fresh copy is served without a request -- a finished season's results do not
  change, a running season's are re-read every half hour;
* a 429 is waited out when Jolpica asks for a short pause, and remembered, so
  the requests behind it do not pile on;
* when Jolpica refuses or is down, the last good copy is served however old it is.
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import requests

from src.core.cache.redis_cache import get_sync_cache
from src.core.exceptions import SessionNotFoundError, UpstreamUnavailableError
from src.core.logging import get_logger

logger = get_logger(__name__)


# What callers see. The address, status and headers go to the log only.
_UNAVAILABLE = "Season results are temporarily unavailable from their source. Try again in a few minutes."

_FRESH_CURRENT_S = 1800.0
_FRESH_PAST_S = 30 * 86400.0
_KEEP_S = 90 * 86400            # how long Redis keeps a page to fall back on
_MAX_PAGES = 256

_MAX_ATTEMPTS = 3
_MAX_WAIT_S = 8.0               # a longer pause is not worth holding a request for
_DEFAULT_PAUSE_S = 2.0
_MAX_PER_SECOND = 4


class _PageCache:
    """``url -> (saved_at, payload)``: a bounded in-process copy in front of Redis."""

    def __init__(self) -> None:
        self._pages: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _redis_key(url: str) -> str:
        return "t1api:v2:jolpica:" + url.split("/ergast/f1/", 1)[-1]

    def get(self, url: str) -> Optional[Tuple[float, Dict[str, Any]]]:
        with self._lock:
            if url in self._pages:
                self._pages.move_to_end(url)
                return self._pages[url]
        hit = get_sync_cache().get_json(self._redis_key(url))
        if not isinstance(hit, dict) or "payload" not in hit:
            return None
        page = (float(hit.get("saved_at") or 0.0), hit["payload"])
        self._remember(url, page)
        return page

    def put(self, url: str, payload: Dict[str, Any]) -> None:
        page = (time.time(), payload)
        self._remember(url, page)
        get_sync_cache().set_json(
            self._redis_key(url), {"saved_at": page[0], "payload": payload}, ttl=_KEEP_S
        )

    def _remember(self, url: str, page: Tuple[float, Dict[str, Any]]) -> None:
        with self._lock:
            self._pages[url] = page
            self._pages.move_to_end(url)
            while len(self._pages) > _MAX_PAGES:
                self._pages.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._pages.clear()


class _Pace:
    """Process-wide request pacing: the burst limit, and any pause Jolpica asked for."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recent: Deque[float] = deque(maxlen=_MAX_PER_SECOND)
        self._paused_until = 0.0

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._paused_until = max(self._paused_until, time.monotonic() + seconds)

    def wait_turn(self) -> bool:
        """Sleep until a request may go out. ``False`` when that is too far away to wait for."""
        with self._lock:
            now = time.monotonic()
            at = max(now, self._paused_until)
            if len(self._recent) == self._recent.maxlen:
                at = max(at, self._recent[0] + 1.0)
            if at - now > _MAX_WAIT_S:
                return False
            self._recent.append(at)
        if at > now:
            time.sleep(at - now)
        return True

    def reset(self) -> None:
        with self._lock:
            self._recent.clear()
            self._paused_until = 0.0


_PAGES = _PageCache()
_PACE = _Pace()


def reset_state() -> None:
    """Forget cached pages and pacing (tests)."""
    _PAGES.clear()
    _PACE.reset()


def _retry_after_s(resp: requests.Response) -> float:
    """Seconds Jolpica asked us to wait (``Retry-After`` in seconds), or a short default."""
    try:
        return max(0.0, float(resp.headers.get("Retry-After", "")))
    except ValueError:
        return _DEFAULT_PAUSE_S


def _fresh_for_s(url: str) -> float:
    match = re.search(r"/f1/(\d{4})[/.]", url)
    past = match is not None and int(match.group(1)) < datetime.now(timezone.utc).year
    return _FRESH_PAST_S if past else _FRESH_CURRENT_S


class ErgastStandingsClient:
    BASE_URL = "https://api.jolpi.ca/ergast/f1"
    DEFAULT_TIMEOUT = 30

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "T1API/standings (+https://t1f1.com)",
        })

    def _get_json(self, url: str) -> Dict[str, Any]:
        """A Jolpica answer: a fresh copy, else a request, else the last good copy."""
        page = _PAGES.get(url)
        if page is not None and time.time() - page[0] < _fresh_for_s(url):
            return page[1]
        try:
            payload = self._fetch(url)
        except UpstreamUnavailableError:
            if page is None:
                raise
            logger.warning("Jolpica unavailable; serving %s saved %.0f min ago", url, (time.time() - page[0]) / 60)
            return page[1]
        _PAGES.put(url, payload)
        return payload

    def _fetch(self, url: str) -> Dict[str, Any]:
        problem = "paused after a 429"
        for _attempt in range(_MAX_ATTEMPTS):
            if not _PACE.wait_turn():
                break
            logger.info("Ergast fetch: %s", url)
            try:
                resp = self.session.get(url, timeout=self.DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                problem = f"network failure: {exc}"
                break
            if resp.status_code == 429:
                pause = _retry_after_s(resp)
                problem = f"429, asked to wait {pause:.0f} s"
                _PACE.pause(pause)
                continue
            if resp.status_code == 404:
                raise SessionNotFoundError(reason="No championship data exists for that season or round.")
            if not resp.ok:
                problem = f"HTTP {resp.status_code}"
                break
            try:
                return resp.json()
            except ValueError as exc:
                problem = f"not JSON: {exc}"
                break
        logger.warning("Jolpica request failed (%s): %s", problem, url)
        raise UpstreamUnavailableError(source="ergast", reason=_UNAVAILABLE)

    @staticmethod
    def _standings_lists(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        # Ergast wraps the actual list in MRData.StandingsTable.StandingsLists[0].
        try:
            return payload["MRData"]["StandingsTable"]["StandingsLists"]
        except (KeyError, TypeError) as exc:
            raise UpstreamUnavailableError(
                source="ergast",
                reason=f"Unexpected Ergast payload shape: {exc}",
            ) from exc

    def fetch_drivers_standings(
        self, year: int, round_nr: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        suffix = f"/{round_nr}" if round_nr is not None else ""
        url = f"{self.BASE_URL}/{year}{suffix}/driverstandings/?format=json"
        payload = self._get_json(url)
        lists = self._standings_lists(payload)
        if not lists:
            return []

        items = lists[0].get("DriverStandings", [])
        normalized: List[Dict[str, Any]] = []
        for item in items:
            driver = item.get("Driver", {}) or {}
            constructors = item.get("Constructors", []) or []
            team = constructors[0].get("name") if constructors else None
            full_name = " ".join(
                part for part in (driver.get("givenName"), driver.get("familyName")) if part
            ).strip()
            normalized.append({
                "position": int(item.get("position", 0) or 0),
                "points": float(item.get("points", 0) or 0),
                "wins": int(item.get("wins", 0) or 0),
                "driver_code": driver.get("code") or driver.get("driverId", ""),
                "driver_name": full_name or driver.get("driverId", ""),
                "team": team or "",
                "nationality": driver.get("nationality"),
            })
        return normalized

    def fetch_constructors_standings(
        self, year: int, round_nr: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        suffix = f"/{round_nr}" if round_nr is not None else ""
        url = f"{self.BASE_URL}/{year}{suffix}/constructorstandings/?format=json"
        payload = self._get_json(url)
        lists = self._standings_lists(payload)
        if not lists:
            return []

        items = lists[0].get("ConstructorStandings", [])
        normalized: List[Dict[str, Any]] = []
        for item in items:
            constructor = item.get("Constructor", {}) or {}
            normalized.append({
                "position": int(item.get("position", 0) or 0),
                "points": float(item.get("points", 0) or 0),
                "wins": int(item.get("wins", 0) or 0),
                "team": constructor.get("name", ""),
                "nationality": constructor.get("nationality"),
            })
        return normalized
