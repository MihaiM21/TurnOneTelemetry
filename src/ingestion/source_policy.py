"""Where F1 data may come from, and how every stored copy says so.

One question, one place: :func:`read_order` lists the origins a request may use, best
first. The public API never uses F1 TV: since October 2026 the files under livetiming's
``/static/<year>/`` need a paid F1 TV subscription, whose terms allow private viewing only.

==========  =======================================================================
Origin      Meaning
==========  =======================================================================
``archive`` livetiming files cached while the archive was still open. Read only: they
            cannot be downloaded again, so nothing may overwrite or delete them.
``feed``    our own recording of the public live feed
``openf1``  rebuilt from api.openf1.org
``fia``     the FIA's timing documents
``f1tv``    fetched with an F1 TV token. Private: only with ``F1TV_PRIVATE_MODE``, which
            a production server refuses to start with.
==========  =======================================================================

A stored stream or session bundle carries a tag, ``{origin}:{session path}``. Entries
written before tags existed have the bare path; they are ``archive`` if they are older
than the day the archive closed, and otherwise of unknown origin and not used.

A computed result carries ``origins``, the origins of every stream it was built from.
They are collected while it is computed (:func:`note_origin`, :func:`origin_scope`).
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from src.core.config import settings

ARCHIVE = "archive"
FEED = "feed"
OPENF1 = "openf1"
FIA = "fia"
F1TV = "f1tv"

#: The archive started to answer 401 between 14 Oct 2026 18:30 UTC and the next evening.
ARCHIVE_CLOSED_AT = datetime(2026, 10, 14, 18, 0)

#: Least independent origin last: a bundle built from several is filed under the last one.
_RANK = (ARCHIVE, FIA, FEED, OPENF1, F1TV)


def private_mode() -> bool:
    """True only on the owner's own machine (``F1TV_PRIVATE_MODE``)."""
    return bool(settings.f1tv_private_mode)


def read_order() -> Tuple[str, ...]:
    """The origins this process may read, best first."""
    order = tuple(settings.data_sources_list)
    if not settings.openf1_fallback:
        order = tuple(o for o in order if o != OPENF1)
    return (F1TV, *order) if private_mode() else order


# --------------------------------------------------------------------------- tags

def tag(origin: str, source: str) -> str:
    """Provenance of a stored entry: ``tag("openf1", "2026/.../2026-12-06_Race")``."""
    return f"{origin}:{source}"


def origin_of(stored_source: Optional[str]) -> Optional[str]:
    """The origin a stored tag names, or ``None`` for an untagged (older) entry."""
    head, sep, _ = str(stored_source or "").partition(":")
    return head if sep and head in _RANK else None


def stored_filter(source_tag: str, source_field: str, written_field: str) -> Dict[str, Any]:
    """Mongo filter for the entries that satisfy ``source_tag``.

    ``archive:X`` also matches the untagged ``X`` written while the archive was open.
    An untagged entry written later can only have come through a token: never matched.
    """
    origin, _, source = source_tag.partition(":")
    if origin != ARCHIVE:
        return {source_field: source_tag}
    return {"$or": [
        {source_field: source_tag},
        {source_field: source, written_field: {"$lt": ARCHIVE_CLOSED_AT}},
    ]}


def combined_origin(origins: Iterable[str]) -> Optional[str]:
    """The origin to file something under that was built from ``origins``."""
    used = set(origins)
    return next((o for o in reversed(_RANK) if o in used), None)


# --------------------------------------------------------------------------- computed results

_SESSION_DATE = re.compile(r"/(\d{4}-\d{2}-\d{2})_[^/]*/?$")


def _held_after_closing(source: Optional[str]) -> bool:
    match = _SESSION_DATE.search(str(source or ""))
    return match is not None and match.group(1) >= ARCHIVE_CLOSED_AT.strftime("%Y-%m-%d")


def result_is_allowed(entry: Dict[str, Any]) -> bool:
    """Whether a stored result may be served, judging by where its data came from.

    A result without ``origins`` predates them. For a session held after the archive
    closed that means it may have been computed from F1 TV data, so it is recomputed.
    """
    if private_mode():
        return True
    origins = entry.get("origins")
    if origins:
        return F1TV not in origins
    return not _held_after_closing(entry.get("source"))


# ``{session path: origins of the streams served for it}`` for the work in progress.
_USED: ContextVar[Optional[Dict[str, Set[str]]]] = ContextVar("data_origins_used", default=None)


def note_origin(source: Optional[str], *origins: str) -> None:
    """Record that data of ``source`` (a session path) was served from ``origins``."""
    if not source:
        return
    used = _USED.get()
    if used is None:
        used = {}
        _USED.set(used)
    used.setdefault(source, set()).update(o for o in origins if o)


def origins_used(source: Optional[str]) -> List[str]:
    """Origins noted for ``source`` in the current scope, best first."""
    noted = (_USED.get() or {}).get(source or "", set())
    return [o for o in _RANK if o in noted]


@contextmanager
def origin_scope() -> Iterator[Dict[str, Set[str]]]:
    """Collect origins for one piece of work; on exit they are added to the outer scope.

    Yields the live ``{session path: origins}`` mapping. A thread that computes many
    results needs one scope per result, or each inherits the origins of the ones before.
    """
    outer = _USED.get()
    used: Dict[str, Set[str]] = {}
    token = _USED.set(used)
    try:
        yield used
    finally:
        _USED.reset(token)
        if outer is not None:
            for source, origins in used.items():
                outer.setdefault(source, set()).update(origins)


__all__ = [
    "ARCHIVE", "ARCHIVE_CLOSED_AT", "F1TV", "FEED", "FIA", "OPENF1",
    "combined_origin", "note_origin", "origin_of", "origin_scope", "origins_used",
    "private_mode", "read_order", "result_is_allowed", "stored_filter", "tag",
]
