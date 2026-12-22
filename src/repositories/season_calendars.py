"""Last season schedule the API managed to build, one document per year.

The live schedule comes from sources we do not control (livetiming, locked behind F1 TV
since Oct 2026, and OpenF1), and the in-process cache dies with the server. This
collection is what a freshly started server falls back to when both are down.

Written only after a build from a live source, never from a fallback, so a bad day cannot
degrade the stored copy. Both functions fail open: MongoDB being down must not cost the
caller the schedule it already has, or the next fallback in line.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import List, Optional

from src.core.logging import get_logger
from src.ingestion.calendar import from_payload, to_payload
from src.repositories.mongo import get_mongo_client

logger = get_logger(__name__)

COLLECTION = "season_calendars"


def _collection():
    db_name = os.getenv("MONGODB_DATABASE", "T1API_DB")
    return get_mongo_client()[db_name][COLLECTION]


def store_calendar(year: int, events: List[dict]) -> bool:
    """Replace the stored schedule for ``year``. Returns ``True`` on success."""
    try:
        doc = {"_id": int(year), "saved_at": datetime.now(timezone.utc), **to_payload(year, events)}
        _collection().replace_one({"_id": doc["_id"]}, doc, upsert=True)
        return True
    except Exception:  # fail open -- see the module docstring
        logger.warning("season_calendars: write failed for %s", year, exc_info=True)
        return False


def load_calendar(year: int) -> Optional[List[dict]]:
    """The stored schedule for ``year``, or ``None`` when there is none (or MongoDB is down)."""
    try:
        doc = _collection().find_one({"_id": int(year)})
        return (from_payload(doc) or None) if doc else None
    except Exception:  # fail open -- see the module docstring
        logger.warning("season_calendars: read failed for %s", year, exc_info=True)
        return None


__all__ = ["COLLECTION", "load_calendar", "store_calendar"]
