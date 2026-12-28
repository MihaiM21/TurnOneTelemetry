"""
Helper functions to integrate MongoDB storage with F1 telemetry plot generation
"""

from src.ingestion.calendar import COUNTRY_CODES as _COUNTRY_CODES, country_code_from_event_name
from src.ingestion.source_policy import origins_used
from src.repositories.mongo import MongoDBManager, convert_numpy_types
from src.repositories.result_validity import mark_copied_sessions
from src.core.exceptions import (
    DataNotAvailableError as _DNAErr,
    SessionNotFoundError as _SNFErr,
    UpstreamUnavailableError as _UUErr,
)
from src.core.logging import get_logger
from typing import Dict, Any, Optional, Union
import json

logger = get_logger(__name__)

# Session type mapping from FastF1 to our standard format
SESSION_TYPE_MAP = {
    'Practice 1': 'FP1',
    'Practice 2': 'FP2',
    'Practice 3': 'FP3',
    'Qualifying': 'Q',
    'Sprint Qualifying': 'SQ',
    'Sprint': 'S',
    'Race': 'R',
    'FP1': 'FP1',
    'FP2': 'FP2',
    'FP3': 'FP3',
    'Q': 'Q',
    'SQ': 'SQ',
    'S': 'S',
    'R': 'R'
}

# Data type mapping for different plot types
DATA_TYPE_MAP = {
    'top_speed': 'top_speed',
    'top_speed_telemetry': 'top_speed_telemetry',
    'top_speed_speedtrap': 'top_speed_speedtrap',
    'throttle_comparison': 'throttle_comparison_drivers',
    'qualifying_results': 'qualifying_results',
    'lap_times_distribution': 'lap_times_distribution',
    'track_comparison': 'track_comparison_2drivers',
    'throttle_brake_comparison': 'throttle_brake_comparison_2drivers'
}

# Country code mapping for GP IDs. The table and the rule live in
# ``ingestion.calendar`` (one copy; ``Calendar`` events carry a ready ``gp_id``).
COUNTRY_CODES = _COUNTRY_CODES


def get_country_code_from_event_name(event_name: str) -> str:
    """
    Extract country code from event name using consistent mapping

    Args:
        event_name: Full event name (e.g., "Australian Grand Prix")

    Returns:
        Three-letter country code (e.g., "AUS")
    """
    return country_code_from_event_name(event_name)


def _session_source(year: int, round_nr: int, event_name: str, session_name: str,
                    event_key: Optional[int] = None) -> Optional[str]:
    """Livetiming session path for ``(year, round, session)``, or ``None`` if unknown.

    Best effort: resolution failures return ``None`` (legacy behaviour, no provenance
    recorded) rather than blocking a cache read or write.
    """
    try:
        from src.ingestion.static_client import F1StaticClient, source_token
        return source_token(F1StaticClient().get_event_session_url(
            year, event_name, session_name, round_nr=round_nr or None, event_key=event_key))
    except Exception as exc:  # provenance is an integrity aid, never a reason to fail a request
        logger.debug("No session source for %s %s %s: %s", year, round_nr, session_name, exc)
        return None


def _gp_id_for(year: int, round_nr: int, event_name: str, version: str) -> str:
    if version == 'v2':
        try:
            from src.ingestion.event_resolver import resolve_event
            info = resolve_event(year, round_nr)
            if info.gp_id and (info.name == event_name or not event_name):
                return info.gp_id
        except Exception as exc:
            logger.debug("gp_id via calendar failed for %s %s: %s", year, round_nr, exc)
    return f"{year}_{get_country_code_from_event_name(event_name)}"


def get_gp_id_from_session(session: Any) -> str:
    """
    Generate GP ID from session object

    Args:
        session: FastF1 session object

    Returns:
        GP ID string (e.g., "2025_AUS")
    """
    year = session.event['EventDate'].year
    event_name = session.event['EventName']
    
    country_code = get_country_code_from_event_name(event_name)
    
    return f"{year}_{country_code}"


def normalize_session_type(session_name: str) -> str:
    """
    Normalize session type to standard format

    Args:
        session_name: Session name from FastF1

    Returns:
        Standardized session type (FP1, FP2, Q, etc.)
    """
    return SESSION_TYPE_MAP.get(session_name, session_name)


# --------------------------------------------------------------------------- #
# Season-scope storage
#
# Season-wide V2 payloads (teammate battle, season form, season/career radar)
# are not tied to a Grand Prix, but they still go in the same
# ``{year}_processed_data_v2`` collection so there is one storage shape and one
# reader. They are addressed by the sentinel identifier ``"season"``, which
# ``src/services/analysis/v2/_season_helpers.season_cached_or_generate`` already
# passes to ``cached_or_generate``. Before this branch existed the read path
# fell through to ``resolve_event(year, "season")`` and could never resolve, so
# the Mongo tier was dead for every season feature.
# --------------------------------------------------------------------------- #
SEASON_IDENTIFIER = "season"
SEASON_SESSION_TYPE = "Season"


def is_season_identifier(identifier: Union[int, str]) -> bool:
    return isinstance(identifier, str) and identifier.strip().lower() == SEASON_IDENTIFIER


def season_gp_id(year: int) -> str:
    """Synthetic ``gp_id`` for the season-scope document of ``year``."""
    return f"{year}_SEASON"


def store_season_data_to_mongo(year: int, data_type: str, data: Any,
                               db_manager: Optional[MongoDBManager] = None,
                               version: str = 'v2') -> bool:
    """Store a season-wide payload under the year's synthetic season document.

    Mirrors :func:`store_data_dict_to_mongo` (same document shape, same
    ``add_session_data`` entrypoint) but skips event resolution, since a season
    payload spans every round.
    """
    should_close = False
    try:
        data = convert_numpy_types(data)
        year = int(year)

        if db_manager is None:
            db_manager = MongoDBManager(year=year, version=version)
            should_close = True

        gp_id = season_gp_id(year)
        db_manager.get_or_create_gp(year, 0, SEASON_SESSION_TYPE, gp_id)

        return db_manager.add_session_data(
            gp_id=gp_id,
            session_type=SEASON_SESSION_TYPE,
            data_type=data_type,
            data=data,
            year=year,
        )
    except Exception as e:
        logger.exception("Error storing season data to MongoDB: %s", e)
        return False
    finally:
        if should_close and db_manager:
            db_manager.close()


def store_plot_data_to_mongo(session: Any, data_type: str, json_file_path: str,
                             db_manager: Optional[MongoDBManager] = None) -> bool:
    """
    Store plot data to MongoDB

    Args:
        session: FastF1 session object
        data_type: Type of plot data (from DATA_TYPE_MAP keys)
        json_file_path: Path to the JSON file with plot data
        db_manager: Optional existing MongoDBManager instance

    Returns:
        True if successful, False otherwise
    """
    should_close = False

    try:
        # Extract session information
        year = int(session.event['EventDate'].year)
        round_nr = int(session.event['RoundNumber'])
        gp_name = session.event['EventName'].replace(' ', '')
        gp_id = get_gp_id_from_session(session)
        session_type = normalize_session_type(session.name)

        # Create DB manager if not provided, passing the year
        if db_manager is None:
            db_manager = MongoDBManager(year=year)
            should_close = True

        # Get session date and time
        session_date = session.event['EventDate'].strftime('%Y-%m-%d')
        session_time = session.date.strftime('%H:%M:%SZ') if hasattr(session, 'date') and session.date else None

        # Read JSON data
        with open(json_file_path, 'r') as f:
            data = json.load(f)

        # Convert numpy types in the data
        data = convert_numpy_types(data)

        # Get or create GP document
        db_manager.get_or_create_gp(year, round_nr, gp_name, gp_id)

        # Map data_type to standard format
        standard_data_type = DATA_TYPE_MAP.get(data_type, data_type)

        # Add session data
        success = db_manager.add_session_data(
            gp_id=gp_id,
            session_type=session_type,
            data_type=standard_data_type,
            data=data,
            date=session_date,
            time=session_time,
            year=year,
        )

        return success

    except Exception as e:
        logger.exception("Error storing plot data to MongoDB: %s", e)
        return False

    finally:
        if should_close and db_manager:
            db_manager.close()


def store_data_dict_to_mongo(year: int, round_nr: int, session_name: str,
                             event_name: str, data_type: str, data: list,
                             session_date: Optional[str] = None,
                             session_time: Optional[str] = None,
                             db_manager: Optional[MongoDBManager] = None,
                             version: str = 'v1',
                             source: Optional[str] = None) -> bool:
    """
    Store data directly to MongoDB without a JSON file

    Args:
        year: Race year
        round_nr: Round number
        session_name: Session name (FP1, FP2, Q, etc.)
        event_name: Event name (e.g., "Australian Grand Prix")
        data_type: Type of data
        data: Data list to store
        session_date: Optional session date
        session_time: Optional session time
        db_manager: Optional existing MongoDBManager instance
        version: Data source version ('v1' for FastF1, 'v2' for F1StaticClient)
        source: Livetiming session path this data was computed from. For v2 it is
            looked up when omitted, so every stored payload records which session it
            came from and ``get_plot_data_from_mongo`` can refuse a mismatch.

    Returns:
        True if successful, False otherwise
    """
    should_close = False

    try:
        if source is None and version == 'v2':
            source = _session_source(int(year), int(round_nr), event_name, session_name)

        # Convert numpy types in the data
        data = convert_numpy_types(data)
        year = int(year)
        round_nr = int(round_nr)

        # Create DB manager if not provided, passing the year and version
        if db_manager is None:
            db_manager = MongoDBManager(year=year, version=version)
            should_close = True

        # Create GP ID: the calendar's gp_id for v2 (disambiguates e.g. Barcelona vs
        # Madrid), the legacy name-derived code otherwise.
        gp_id = _gp_id_for(year, round_nr, event_name, version)
        gp_name = event_name.replace(' ', '')

        # Get or create GP document
        db_manager.get_or_create_gp(year, round_nr, gp_name, gp_id)

        # Normalize session type
        session_type = normalize_session_type(session_name)

        # Add session data
        success = db_manager.add_session_data(
            gp_id=gp_id,
            session_type=session_type,
            data_type=data_type,
            data=data,
            date=session_date,
            time=session_time,
            year=year,
            source=source,
            origins=origins_used(source),
        )

        return success

    except Exception as e:
        logger.exception("Error storing data to MongoDB: %s", e)
        return False

    finally:
        if should_close and db_manager:
            db_manager.close()


# Global MongoDB manager instance (optional, for reusing connections)
_global_db_manager = None


def get_global_db_manager(year: Optional[int] = None, version: str = 'v1') -> MongoDBManager:
    """
    Get or create a global MongoDB manager instance

    Args:
        year: Optional year for the collection. If None, uses current year

    Returns:
        MongoDBManager instance
    """
    global _global_db_manager

    if _global_db_manager is None:
        _global_db_manager = MongoDBManager(year=year, version=version)
    elif getattr(_global_db_manager, 'version', 'v1') != version:
        # Recreate manager when switching between v1/v2 collections.
        _global_db_manager.close()
        _global_db_manager = MongoDBManager(year=year, version=version)
    elif year is not None and _global_db_manager.get_current_year() != year:
        # Switch to different year's collection.
        _global_db_manager.set_year(year)

    return _global_db_manager


def close_global_db_manager():
    """Close the global MongoDB manager if it exists"""
    global _global_db_manager

    if _global_db_manager is not None:
        _global_db_manager.close()
        _global_db_manager = None


def get_plot_data_from_mongo(year: int, identifier: Union[int, str], event_name: str, data_type: str,
                             db_manager: Optional[MongoDBManager] = None,
                             version: str = 'v1') -> Optional[dict]:
    """
    Retrieve plot data from MongoDB if it exists (lightweight - no session loading required)

    Args:
        year: Race year
        identifier: Round number, Event Key, or Official Name
        event_name: Session name (e.g., 'FP1', 'FP2', 'Q', 'R') - Note argument name corresponds to session_name historically.
        data_type: Type of plot data (from DATA_TYPE_MAP keys)
        db_manager: Optional existing MongoDBManager instance
        version: Data source version ('v1' for FastF1, 'v2' for F1StaticClient)

    Returns:
        Dict with 'data' and 'metadata' keys if found, None otherwise
    """
    should_close = False

    try:
        # Normalize session type
        session_type = normalize_session_type(event_name)
        
        # Create DB manager if not provided, using specified version
        if db_manager is None:
            db_manager = get_global_db_manager(year=year, version=version)
            should_close = False

        # Map data_type to standard format
        standard_data_type = DATA_TYPE_MAP.get(data_type, data_type)
        collection = db_manager._get_collection(year)
        round_nr = None
        gp_doc = None
        gp_id = None
        expect_source = None
        
        # Resolve GP document. SessionNotFoundError / DataNotAvailableError /
        # UpstreamUnavailableError must propagate so the API returns a proper
        # 404 / 503 instead of swallowing the failure as a cache miss.
        try:
            if version == 'v2' and is_season_identifier(identifier):
                # Season scope: no event to resolve, address the synthetic doc.
                gp_id = season_gp_id(year)
                round_nr = 0
                gp_doc = collection.find_one({"year": year, "gp_id": gp_id})
            elif version == 'v2':
                from src.ingestion.event_resolver import resolve_event
                info = resolve_event(year, identifier)
                event_full_name = info.name
                round_nr = info.round_nr
                gp_id = info.gp_id or f"{year}_{get_country_code_from_event_name(event_full_name)}"
                expect_source = _session_source(year, info.round_nr, info.name, event_name, event_key=info.key)
                gp_doc = collection.find_one({"year": year, "gp_id": gp_id})
            else:
                # Fast path for v1: find the GP directly by round number.
                round_nr = int(identifier)
                gp_doc = collection.find_one({"year": year, "round_nr": round_nr})

                # Fallback for older/mismatched data where round is missing or inconsistent.
                if not gp_doc:
                    import fastf1
                    event = fastf1.get_event(year, round_nr)
                    event_full_name = event['EventName']
                    country_code = get_country_code_from_event_name(event_full_name)
                    gp_id = f"{year}_{country_code}"
                    gp_doc = collection.find_one({"year": year, "gp_id": gp_id})
        except (_SNFErr, _DNAErr, _UUErr):
            raise
        except Exception as e:
            logger.error("Could not get event info: %s", e)
            return None

        if not gp_doc:
            logger.warning("No GP found for year=%s, identifier=%s", year, identifier)
            return None

        gp_id = gp_doc['gp_id']
        if round_nr is None:
            round_nr = gp_doc.get('round_nr')

        logger.debug(
            "Searching MongoDB cache (v%s): year=%s, round=%s, event=%s -> gp_id=%s, "
            "session_type=%s, data_type=%s", version[-1], year, round_nr, event_name, gp_id,
            session_type, standard_data_type)

        gp_name = gp_doc['name']
        logger.info("Found GP: %s (%s)", gp_id, gp_name)

        # Try to get data from MongoDB. For legacy compatibility, try both mapped and raw keys.
        data_type_candidates = [standard_data_type]
        if data_type not in data_type_candidates:
            data_type_candidates.append(data_type)

        # Compatibility for historical throttle key drift.
        if 'throttle_comparison_drivers' in data_type_candidates and 'throttle_comparison' not in data_type_candidates:
            data_type_candidates.append('throttle_comparison')
        if 'throttle_comparison' in data_type_candidates and 'throttle_comparison_drivers' not in data_type_candidates:
            data_type_candidates.append('throttle_comparison_drivers')

        if version == 'v2' and not is_season_identifier(identifier):
            mark_copied_sessions(collection, year)

        data = None
        selected_data_type = None
        for candidate_type in data_type_candidates:
            data = db_manager.get_session_data(
                gp_id=gp_id,
                session_type=session_type,
                data_type=candidate_type,
                year=year,
                expect_source=expect_source,
            )
            if data:
                selected_data_type = candidate_type
                break

        if data:
            logger.info("Retrieved %s from MongoDB cache for %s - %s", selected_data_type, gp_id,
                        session_type)
            if version == 'v2':
                from src.services.plotting.colors import refresh_payload_colors
                data = refresh_payload_colors(selected_data_type, data, year)
            # Return data with metadata so we don't need to load session
            return {
                'data': data,
                'metadata': {
                    'event_name': gp_name,
                    'session_name': event_name,
                    'year': year,
                    'round': round_nr,
                    'gp_id': gp_id
                }
            }
        else:
            logger.warning("No data found in GP %s for session_type=%s, tried_data_types=%s", gp_id,
                           session_type, data_type_candidates)
            # Let's check what sessions exist
            sessions = gp_doc.get('sessions', [])
            logger.debug("Available sessions in GP: %s", [s.get('session_type') for s in sessions])
            for session in sessions:
                if session.get('session_type') == session_type:
                    data_types = [d.get('data_type') for d in session.get('data', [])]
                    logger.debug("Available data_types in %s: %s", session_type, data_types)
            return None

    except (_SNFErr, _DNAErr, _UUErr):
        # Resolution / upstream errors must surface to the API layer.
        raise
    except Exception as e:
        logger.error("Error retrieving plot data from MongoDB: %s", e)
        return None

    finally:
        if should_close and db_manager:
            db_manager.close()
