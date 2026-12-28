"""
Custom exception hierarchy for T1API.

These are translated to HTTP responses by handlers registered in
`src/api/app.py`. Services and ingestion clients raise these instead
of swallowing errors or letting raw library exceptions bubble up.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

_INTERNAL_DETAIL = re.compile(r"https?://|\bF1_PROXY\w*|\bNetwork failure\b|HTTPSConnectionPool", re.IGNORECASE)
SOURCE_UNAVAILABLE_DETAIL = "A data source is temporarily unavailable. Try again in a few minutes."


def public_detail(reason: Any, fallback: str = SOURCE_UNAVAILABLE_DETAIL) -> str:
    """``reason`` if it may be shown to an API caller, else ``fallback``.

    Reasons are written for the log and often quote the request that failed: the
    upstream address, our proxy, a raw client error. None of that helps a caller.
    """
    text = str(reason or "").strip()
    return fallback if not text or _INTERNAL_DETAIL.search(text) else text


class T1APIError(Exception):
    """Base class for all T1API-specific errors."""


class DataNotAvailableError(T1APIError):
    """
    The requested session is real, but no data has been published yet
    (e.g. FastF1 index lag, livetiming static feed not published).

    Distinct from SessionNotFoundError: the session exists in the schedule
    but neither upstream source can supply data right now. Clients should
    retry later.
    """

    def __init__(
        self,
        year: Optional[int] = None,
        gp: Any = None,
        session: Optional[str] = None,
        source: Optional[str] = None,
        sources_tried: Optional[Iterable[str]] = None,
        reason: str = "",
    ):
        self.year = year
        self.gp = gp
        self.session = session
        self.source = source
        self.sources_tried = list(sources_tried) if sources_tried else ([source] if source else [])
        self.reason = reason
        super().__init__(
            f"Data not available for year={year} gp={gp} session={session} "
            f"(sources_tried={self.sources_tried}): {reason}"
        )


class UpstreamUnavailableError(T1APIError):
    """An upstream dependency (FastF1, livetiming.formula1.com, etc.) failed."""

    def __init__(self, source: str, reason: str = ""):
        self.source = source
        self.reason = reason
        super().__init__(f"Upstream {source!r} unavailable: {reason}")


class LivetimingAccessError(UpstreamUnavailableError):
    """livetiming refused the request: 401 (archive needs an F1 TV token) or the
    f1-proxy Worker refused it. The trigger for the OpenF1 fallback."""

    def __init__(self, reason: str = ""):
        super().__init__(source="livetiming", reason=reason)


class SessionNotFoundError(T1APIError):
    """The requested session does not exist in the schedule at all.

    Optional ``valid_rounds`` and ``suggestions`` help the client correct
    the request without making a second round-trip; they are surfaced in
    the 404 payload by the FastAPI handler in ``src/api/app.py``.
    """

    def __init__(
        self,
        year: Optional[int] = None,
        gp: Any = None,
        session: Optional[str] = None,
        reason: str = "",
        valid_rounds: Optional[Iterable[int]] = None,
        suggestions: Optional[Iterable[str]] = None,
    ):
        self.year = year
        self.gp = gp
        self.session = session
        self.reason = reason
        self.valid_rounds: list[int] = list(valid_rounds) if valid_rounds else []
        self.suggestions: list[str] = list(suggestions) if suggestions else []
        super().__init__(
            f"Session not found: year={year} gp={gp} session={session}: {reason}"
        )
