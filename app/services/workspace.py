"""Workspace export and import helpers."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from core.logging_config import LOG_INFO
from app.database import all_or_nothing, execute, execute_insert, fetch_all, fetch_one, get_setting, set_setting
from app.hosting import MAX_PEOPLE_PER_TRIP, is_hosted, new_invite_token
from app.services.common import (
    backup_current_workspace,
    check_coordinates,
    current_workspace_key,
    current_workspace_snapshot,
    forget_example_trip,
    get_cached_optimization_result,
    load_workspace_snapshot,
)
from app.services.destinations import list_saved_destinations, save_destination_favorite
from app.services.invites import generate_token, list_trip_responses
from app.services.meetup_spots import list_saved_meetup_spots, save_meetup_spot

FOOD_STOP_SETTING = "food_stop"
BACKUP_FORMAT = "dmproject-workspace"
BACKUP_VERSION = 1


def export_workspace_backup() -> str:
    """Serialize the whole local workspace into a restorable JSON backup."""
    LOG_INFO("exporting full workspace backup")
    return json.dumps(
        {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "workspace": current_workspace_snapshot(),
            "plan": get_cached_optimization_result(),
            "food_stop": get_setting(FOOD_STOP_SETTING, None),
            "invites": _export_invites(),
            "destinations": list_saved_destinations(),
            "meetup_spots": list_saved_meetup_spots(),
            "groups": [
                dict(row)
                for row in fetch_all("SELECT name, snapshot_json FROM saved_groups ORDER BY id ASC")
            ],
            "history": [
                dict(row)
                for row in fetch_all(
                    """
                    SELECT trip_name, trip_date, preset_name, notes, snapshot_json, result_json, created_at
                    FROM trip_history
                    ORDER BY id ASC
                    """
                )
            ],
        },
        indent=2,
    )


_INVITE_COLUMNS = (
    "token", "trip_name", "destination_name", "destination_address_text", "destination_latitude",
    "destination_longitude", "target_arrival_time", "trip_date", "deadline_at", "notes", "status", "created_at",
)
_RESPONSE_COLUMNS = (
    "response_token", "status", "name", "address_text", "location_name", "latitude", "longitude",
    "pickup_mode", "pickup_location_name", "pickup_address_text", "pickup_latitude", "pickup_longitude",
    "pickup_flexible", "has_car", "vehicle_type", "fuel_type", "consumption_l_per_100km", "total_seats",
    "role_tag", "outbound_earliest_time", "outbound_latest_time", "return_earliest_time",
    "return_latest_time", "food_stop_vote", "imported_participant_id", "created_at", "updated_at",
)


def _export_invites() -> list[dict[str, Any]]:
    """Return every invite together with the replies it received."""
    return [
        {column: row[column] for column in _INVITE_COLUMNS}
        | {
            "responses": [
                {column: response[column] for column in _RESPONSE_COLUMNS}
                for response in list_trip_responses(int(row["id"]))
            ]
        }
        for row in fetch_all("SELECT * FROM trip_invites ORDER BY id ASC")
    ]


def _insert(table: str, values: dict[str, Any]) -> int:
    """Insert a row whose column names come from the constants above."""
    return execute_insert(
        f"INSERT INTO {table}({', '.join(values)}) VALUES({', '.join('?' * len(values))})",
        values.values(),
    )


def _import_invites(invites: list[dict[str, Any]], new_ids: dict[int, int]) -> int:
    """Add invites and replies that are not here yet. Hosted trips need new link tokens."""
    imported = 0
    for invite in invites:
        already_here = fetch_one(
            "SELECT 1 FROM trip_invites WHERE token = ? OR (trip_name = ? AND created_at = ?)",
            (invite["token"], invite["trip_name"], invite["created_at"]),
        )
        if already_here is not None:
            continue
        values = {column: invite.get(column) for column in _INVITE_COLUMNS}
        if is_hosted():
            values["token"] = new_invite_token(generate_token(12))
        elif "-" in str(values["token"]):  # a hosted token means nothing on this machine
            values["token"] = generate_token(12)
        invite_id = _insert("trip_invites", values)
        for response in invite.get("responses") or []:
            values = {column: response.get(column) for column in _RESPONSE_COLUMNS}
            person_id = new_ids.get(values["imported_participant_id"])
            values["imported_participant_id"] = person_id
            if person_id is None:
                values["status"] = "submitted"
            if fetch_one("SELECT 1 FROM trip_responses WHERE response_token = ?", (values["response_token"],)):
                values["response_token"] = generate_token(16)
            _insert("trip_responses", {"invite_id": invite_id} | values)
        imported += 1
    return imported


def import_workspace_backup(payload_json: str) -> dict[str, int]:
    """Restore a backup produced by export_workspace_backup()."""
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as error:
        raise ValueError("That file is not valid JSON.") from error
    workspace = payload.get("workspace") if isinstance(payload, dict) else None
    if not isinstance(workspace, dict) or "participants" not in workspace:
        raise ValueError("That file is not a Drivers Manager workspace backup.")

    if is_hosted() and any(
        len(people) > MAX_PEOPLE_PER_TRIP
        for people in [workspace["participants"], *(invite.get("responses") or [] for invite in payload.get("invites") or [])]
    ):
        raise ValueError("That backup has too many people for the shared version.")

    try:
        with all_or_nothing():
            return _load_backup(payload, workspace)
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        raise ValueError("That trip file is damaged, so nothing was changed.") from error


def _load_backup(payload: dict[str, Any], workspace: dict[str, Any]) -> dict[str, int]:
    """Replace the current trip and add the saved invites, places, crews and past trips."""
    LOG_INFO("importing workspace backup")
    backup_current_workspace("import_workspace_backup")
    forget_example_trip()
    for person in workspace["participants"]:
        check_coordinates(float(person["latitude"]), float(person["longitude"]))
    for spot in payload.get("meetup_spots") or []:
        check_coordinates(float(spot["latitude"]), float(spot["longitude"]))
        save_meetup_spot(
            name=spot["name"],
            address_text=spot.get("address_text"),
            latitude=float(spot["latitude"]),
            longitude=float(spot["longitude"]),
            is_free_parking=bool(spot.get("is_free_parking")),
            has_ev_charging=bool(spot.get("has_ev_charging")),
            notes=spot.get("notes"),
        )
    new_ids = load_workspace_snapshot(workspace)
    if isinstance(payload.get("plan"), dict):
        # People keep their order on import, so the saved plan still fits them.
        set_setting("optimization_cache", {"workspace_key": current_workspace_key(), "payload": payload["plan"]})
        if isinstance(payload.get("food_stop"), dict):
            set_setting(FOOD_STOP_SETTING, payload["food_stop"] | {"workspace_key": current_workspace_key()})
    invite_count = _import_invites(payload.get("invites") or [], new_ids)

    destinations: list[dict[str, Any]] = payload.get("destinations") or []
    for destination in destinations:
        save_destination_favorite(
            name=destination["name"],
            address_text=destination.get("address_text"),
            latitude=float(destination["latitude"]),
            longitude=float(destination["longitude"]),
            target_arrival_time=destination.get("target_arrival_time"),
        )

    groups: list[dict[str, Any]] = payload.get("groups") or []
    for group in groups:
        execute(
            """
            INSERT INTO saved_groups(name, snapshot_json)
            VALUES(?, ?)
            ON CONFLICT(name) DO UPDATE SET snapshot_json = excluded.snapshot_json
            """,
            (group["name"], group["snapshot_json"]),
        )

    history: list[dict[str, Any]] = payload.get("history") or []
    for entry in history:
        execute(
            """
            INSERT INTO trip_history(trip_name, trip_date, preset_name, notes, snapshot_json, result_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry["trip_name"],
                entry.get("trip_date"),
                entry.get("preset_name"),
                entry.get("notes"),
                entry["snapshot_json"],
                entry["result_json"],
                entry.get("created_at"),
            ),
        )

    return {
        "participants": len(workspace.get("participants", [])),
        "destinations": len(destinations),
        "groups": len(groups),
        "history": len(history),
        "invites": invite_count,
    }
