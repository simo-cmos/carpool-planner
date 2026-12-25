"""The example trip: a finished plan to explore before entering anything.

On the hosted site every new visitor starts with it, as their own copy.
"""

from __future__ import annotations

import logging
import threading
from contextvars import copy_context
from pathlib import Path
from typing import Any

from core.logging_config import LOG_INFO
from app.database import fetch_all, get_setting, set_setting
from app.services.common import (
    EXAMPLE_TRIP_SETTING,
    backup_current_workspace,
    forget_example_trip,
    get_destination,
    get_workspace_backup,
    is_example_trip,
    load_workspace_snapshot,
)
from app.services.invites import list_trip_responses
from app.services.participants import list_participants
from app.services.planner import build_map_payload
from app.services.rides import add_food_stop_to_map, current_plan, share_plan_with_guests
from app.services.workspace import import_workspace_backup

logger = logging.getLogger(__name__)

# Made by scripts/generate_demo_data.py with real road distances.
EXAMPLE_FILE = Path(__file__).resolve().parents[2] / "demo" / "demo-workspace.json"
# Whose guest page the tour opens: a rider who walks to a meetup spot.
EXAMPLE_GUEST = "Luca"
_ADDED_TABLES = ("trip_invites", "saved_meetup_spots", "saved_destinations")
_drawing = threading.Lock()


def _row_ids() -> dict[str, set[int]]:
    return {table: {row["id"] for row in fetch_all(f"SELECT id FROM {table}")} for table in _ADDED_TABLES}


def load_example_trip() -> None:
    """Open the example with its plan, food stop, guest replies and shared rides."""
    LOG_INFO("loading the example trip")
    earlier_backup = get_workspace_backup() if is_example_trip() else None
    replaces_a_trip = bool(list_participants()) or get_destination() is not None
    forget_example_trip()
    before = _row_ids()
    import_workspace_backup(EXAMPLE_FILE.read_text(encoding="utf-8"))
    added = {table: sorted(ids - before[table]) for table, ids in _row_ids().items()}
    set_setting(EXAMPLE_TRIP_SETTING, added)
    share_plan_with_guests()
    if earlier_backup or not replaces_a_trip:
        # Undo should lead to the visitor's own trip, never to another copy of the example.
        set_setting("workspace_backup", earlier_backup)


def leave_example_trip() -> None:
    """Start an empty trip. What the visitor added on the side, such as a saved crew, stays."""
    LOG_INFO("leaving the example trip")
    if get_workspace_backup() is None:  # otherwise it holds the trip from before the example
        backup_current_workspace("leave_example_trip")
    forget_example_trip()
    load_workspace_snapshot({})


def example_guest() -> dict[str, Any] | None:
    """The reply whose page shows what a guest sees, while it is still there."""
    invite_ids = (get_setting(EXAMPLE_TRIP_SETTING, None) or {}).get("trip_invites") or []
    in_trip = {person["id"] for person in list_participants(include_inactive=False)}
    replies = [reply for invite_id in invite_ids for reply in list_trip_responses(invite_id)]
    return next(
        (reply for reply in replies if reply["name"] == EXAMPLE_GUEST and reply["imported_participant_id"] in in_trip),
        None,
    )


def draw_example_in_background() -> None:
    """Fetch the example's roads now, so its map is ready when the visitor opens it.

    The road service takes one question per second, and the answers are kept for later visitors.
    """

    def draw() -> None:
        if not _drawing.acquire(blocking=False):
            return
        try:
            add_food_stop_to_map(build_map_payload(include_routes=True), current_plan())
        except Exception as error:  # the map page asks again by itself
            logger.warning("Example map was not prepared: %s", type(error).__name__)
        finally:
            _drawing.release()

    threading.Thread(target=copy_context().run, args=(draw,), daemon=True).start()


__all__ = [
    "draw_example_in_background",
    "example_guest",
    "is_example_trip",
    "leave_example_trip",
    "load_example_trip",
]
