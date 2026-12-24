"""Guest invite and trip-response persistence for the lightweight intake MVP."""

from __future__ import annotations

import secrets
from typing import Any

from core.logging_config import LOG_INFO

from app.hosting import new_invite_token
from app.database import execute, execute_insert, fetch_all, fetch_one
from app.services.common import (
    backup_current_workspace,
    get_current_dataset_context,
    get_destination,
    load_workspace_snapshot,
    set_current_dataset_context,
)
from app.services.participants import get_participant, list_participants, save_participant
from core.config import FUEL_TYPE_DEFAULT_CONSUMPTION, VEHICLE_TYPES


def generate_token(length: int = 9) -> str:
    """Return a short URL-safe token."""
    return secrets.token_urlsafe(length).replace("-", "").replace("_", "")[: max(length, 6)]


def create_trip_invite(*, trip_name: str, deadline_at: str | None = None, notes: str | None = None) -> dict[str, Any]:
    """Create a shareable guest invite using the current destination snapshot."""
    destination = get_destination()
    if destination is None:
        raise ValueError("Save a destination before creating an invite.")
    token = new_invite_token(generate_token(12))
    invite_id = execute_insert(
        """
        INSERT INTO trip_invites(
            token, trip_name, destination_name, destination_address_text, destination_latitude,
            destination_longitude, target_arrival_time, trip_date, deadline_at, notes, status
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (
            token,
            trip_name.strip(),
            destination.get("name"),
            destination.get("address_text"),
            destination.get("latitude"),
            destination.get("longitude"),
            destination.get("target_arrival_time"),
            destination.get("trip_date"),
            deadline_at,
            notes,
        ),
    )
    LOG_INFO(f"created trip invite id={invite_id} token={token}")
    return get_trip_invite(invite_id) or {}


def list_trip_invites() -> list[dict[str, Any]]:
    """Return invite summaries with response counts."""
    rows = fetch_all(
        """
        SELECT i.id, i.token, i.trip_name, i.destination_name, i.destination_address_text,
               i.target_arrival_time, i.trip_date, i.deadline_at, i.notes, i.status, i.created_at,
               COUNT(r.id) AS response_count,
               SUM(CASE WHEN r.status = 'imported' THEN 1 ELSE 0 END) AS imported_count,
               MAX(r.updated_at) AS last_response_at
        FROM trip_invites i
        LEFT JOIN trip_responses r ON r.invite_id = i.id
        GROUP BY i.id
        ORDER BY i.created_at DESC, i.id DESC
        """
    )
    return [dict(row) for row in rows]


def get_trip_invite(invite_id: int) -> dict[str, Any] | None:
    """Return one invite by numeric id."""
    row = fetch_one(
        """
        SELECT id, token, trip_name, destination_name, destination_address_text,
               destination_latitude, destination_longitude, target_arrival_time, trip_date,
               deadline_at, notes, status, created_at
        FROM trip_invites
        WHERE id = ?
        """,
        (invite_id,),
    )
    return dict(row) if row is not None else None


def get_trip_invite_by_token(token: str) -> dict[str, Any] | None:
    """Return one invite by public token."""
    row = fetch_one(
        """
        SELECT id, token, trip_name, destination_name, destination_address_text,
               destination_latitude, destination_longitude, target_arrival_time, trip_date,
               deadline_at, notes, status, created_at
        FROM trip_invites
        WHERE token = ?
        """,
        (token,),
    )
    return dict(row) if row is not None else None


def set_trip_invite_open(invite_id: int, is_open: bool) -> None:
    """Start or stop taking replies. Guests who already replied keep their page either way."""
    if get_trip_invite(invite_id) is None:
        raise ValueError("Invite not found.")
    execute("UPDATE trip_invites SET status = ? WHERE id = ?", ("open" if is_open else "closed", invite_id))


def list_trip_responses(invite_id: int) -> list[dict[str, Any]]:
    """Return all guest responses for an invite."""
    rows = fetch_all(
        """
        SELECT id, invite_id, response_token, status, name, address_text, location_name,
               latitude, longitude, pickup_mode, pickup_location_name, pickup_address_text,
               pickup_latitude, pickup_longitude, pickup_flexible, has_car, vehicle_type, fuel_type,
               consumption_l_per_100km, total_seats, role_tag, outbound_earliest_time,
               outbound_latest_time, return_earliest_time, return_latest_time,
               food_stop_vote, imported_participant_id, created_at, updated_at
        FROM trip_responses
        WHERE invite_id = ?
        ORDER BY created_at ASC, id ASC
        """,
        (invite_id,),
    )
    return [dict(row) for row in rows]


def _build_participant_snapshot_from_response(response: dict[str, Any], priority_rank: int) -> dict[str, Any]:
    """Translate one guest response into the workspace snapshot format."""
    has_car = bool(response["has_car"])
    seats_value = int(response["total_seats"]) if response["total_seats"] is not None else None
    if has_car and (seats_value is None or seats_value < 2):
        seats_value = max(seats_value or 0, 2)
    return {
        "name": response["name"],
        "address_text": response["address_text"],
        "location_name": response["location_name"],
        "latitude": float(response["latitude"]),
        "longitude": float(response["longitude"]),
        "pickup_mode": (response.get("pickup_mode") or "home").strip() or "home",
        "pickup_location_name": response.get("pickup_location_name"),
        "pickup_address_text": response.get("pickup_address_text"),
        "pickup_latitude": (
            float(response["pickup_latitude"])
            if response.get("pickup_latitude") is not None
            else None
        ),
        "pickup_longitude": (
            float(response["pickup_longitude"])
            if response.get("pickup_longitude") is not None
            else None
        ),
        "has_car": has_car,
        "vehicle_type": response.get("vehicle_type") or "car",
        "fuel_type": response["fuel_type"] if has_car else None,
        "consumption_l_per_100km": (
            float(response["consumption_l_per_100km"])
            if response["consumption_l_per_100km"] is not None
            else FUEL_TYPE_DEFAULT_CONSUMPTION.get((response["fuel_type"] or "").strip(), None)
            if has_car
            else None
        ),
        "total_seats": seats_value if has_car else None,
        "habit_score": 0.0,
        "role_tag": response["role_tag"] or "standard",
        "availability_tag": "available",
        "pickup_flexible": bool(response.get("pickup_flexible", 1)),
        "priority_rank": priority_rank,
        "active_in_trip": True,
        "force_drive_alone": False,
        "outbound_earliest_time": response["outbound_earliest_time"],
        "outbound_latest_time": response["outbound_latest_time"],
        "return_earliest_time": response["return_earliest_time"],
        "return_latest_time": response["return_latest_time"],
    }


def get_trip_response(response_id: int) -> dict[str, Any] | None:
    """Return one response by id."""
    row = fetch_one(
        """
        SELECT id, invite_id, response_token, status, name, address_text, location_name,
               latitude, longitude, pickup_mode, pickup_location_name, pickup_address_text,
               pickup_latitude, pickup_longitude, pickup_flexible, has_car, vehicle_type, fuel_type,
               consumption_l_per_100km, total_seats, role_tag, outbound_earliest_time,
               outbound_latest_time, return_earliest_time, return_latest_time,
               food_stop_vote, imported_participant_id, created_at, updated_at
        FROM trip_responses
        WHERE id = ?
        """,
        (response_id,),
    )
    return dict(row) if row is not None else None


def get_trip_response_by_token(response_token: str) -> dict[str, Any] | None:
    """Return one response by guest-facing token."""
    row = fetch_one(
        """
        SELECT id, invite_id, response_token, status, name, address_text, location_name,
               latitude, longitude, pickup_mode, pickup_location_name, pickup_address_text,
               pickup_latitude, pickup_longitude, pickup_flexible, has_car, vehicle_type, fuel_type,
               consumption_l_per_100km, total_seats, role_tag, outbound_earliest_time,
               outbound_latest_time, return_earliest_time, return_latest_time,
               food_stop_vote, imported_participant_id, created_at, updated_at
        FROM trip_responses
        WHERE response_token = ?
        """,
        (response_token,),
    )
    return dict(row) if row is not None else None


def save_trip_response(
    *,
    invite_id: int,
    response_token: str | None,
    name: str,
    address_text: str | None,
    location_name: str,
    latitude: float,
    longitude: float,
    pickup_mode: str,
    pickup_location_name: str | None,
    pickup_address_text: str | None,
    pickup_latitude: float | None,
    pickup_longitude: float | None,
    pickup_flexible: bool,
    has_car: bool,
    vehicle_type: str,
    fuel_type: str | None,
    consumption_l_per_100km: float | None,
    total_seats: int | None,
    role_tag: str,
    outbound_earliest_time: str | None,
    outbound_latest_time: str | None,
    return_earliest_time: str | None,
    return_latest_time: str | None,
    food_stop_vote: str | None = None,
) -> dict[str, Any]:
    """Insert or update one guest response."""
    values = (
        invite_id,
        name.strip(),
        address_text,
        location_name,
        latitude,
        longitude,
        pickup_mode,
        pickup_location_name,
        pickup_address_text,
        pickup_latitude,
        pickup_longitude,
        int(pickup_flexible),
        int(has_car),
        vehicle_type if vehicle_type in VEHICLE_TYPES else "car",
        fuel_type,
        consumption_l_per_100km,
        total_seats,
        role_tag,
        outbound_earliest_time,
        outbound_latest_time,
        return_earliest_time,
        return_latest_time,
        food_stop_vote,
    )
    existing = get_trip_response_by_token(response_token) if response_token else None
    if existing is None:
        guest_token = generate_token(16)
        response_id = execute_insert(
            """
            INSERT INTO trip_responses(
                invite_id, response_token, status, name, address_text, location_name, latitude,
                longitude, pickup_mode, pickup_location_name, pickup_address_text, pickup_latitude,
                pickup_longitude, pickup_flexible, has_car, vehicle_type, fuel_type, consumption_l_per_100km,
                total_seats, role_tag, outbound_earliest_time, outbound_latest_time,
                return_earliest_time, return_latest_time, food_stop_vote
            )
            VALUES(?, ?, 'submitted', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (invite_id, guest_token) + values[1:],
        )
        return get_trip_response(response_id) or {}
    execute(
        """
        UPDATE trip_responses
        SET invite_id = ?, name = ?, address_text = ?, location_name = ?, latitude = ?, longitude = ?,
            pickup_mode = ?, pickup_location_name = ?, pickup_address_text = ?, pickup_latitude = ?,
            pickup_longitude = ?, pickup_flexible = ?, has_car = ?, vehicle_type = ?, fuel_type = ?,
            consumption_l_per_100km = ?, total_seats = ?, role_tag = ?, outbound_earliest_time = ?,
            outbound_latest_time = ?, return_earliest_time = ?, return_latest_time = ?,
            food_stop_vote = ?,
            status = CASE WHEN status IN ('imported', 'changed') THEN 'changed' ELSE 'submitted' END,
            updated_at = CURRENT_TIMESTAMP
        WHERE response_token = ?
        """,
        values + (existing["response_token"],),
    )
    return get_trip_response_by_token(existing["response_token"]) or {}


def import_trip_response(response_id: int) -> dict[str, Any]:
    """Import one guest response, updating the person it created if the guest replied again."""
    response = get_trip_response(response_id)
    if response is None:
        raise ValueError("Response not found.")
    linked_id = response.get("imported_participant_id")
    existing = get_participant(int(linked_id)) if linked_id else None
    if existing is not None and response["status"] == "imported":
        raise ValueError("This response was already imported.")
    participant_snapshot = _build_participant_snapshot_from_response(response, len(list_participants()) + 1)
    if existing is not None:
        # These belong to the organizer, not to the guest form.
        for key in ("habit_score", "availability_tag", "priority_rank"):
            participant_snapshot[key] = existing[key]
        participant_snapshot["active_in_trip"] = bool(existing["active_in_trip"])
        participant_snapshot["force_drive_alone"] = bool(existing["force_drive_alone"]) and participant_snapshot["has_car"]
    participant_id = save_participant(participant_id=existing["id"] if existing else None, **participant_snapshot)
    _link_response(response_id, participant_id)
    return get_trip_response(response_id) or {}


def delete_trip_response(invite_id: int, response_id: int) -> None:
    """Delete one guest reply. A person it already added to the trip stays there."""
    response = get_trip_response(response_id)
    if response is None or int(response["invite_id"]) != invite_id:
        raise ValueError("Response not found.")
    execute("DELETE FROM trip_responses WHERE id = ?", (response_id,))
    context = get_current_dataset_context()
    if (
        context is not None
        and context.get("dataset_type") == "invite"
        and context.get("dataset_id") == invite_id
        and context.get("response_count")
        and response["status"] != "submitted"
    ):
        # The trip already had this reply, so its removal is not a "new guest update".
        set_current_dataset_context(**context | {"response_count": context["response_count"] - 1})


def _link_response(response_id: int, participant_id: int) -> None:
    """Remember which participant one guest response became."""
    execute(
        """
        UPDATE trip_responses
        SET status = 'imported', imported_participant_id = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (participant_id, response_id),
    )


def import_all_trip_responses(invite_id: int) -> dict[str, int]:
    """Import every new or changed response for one invite."""
    imported = 0
    skipped = 0
    for response in list_trip_responses(invite_id):
        if response["status"] == "imported":
            skipped += 1
            continue
        import_trip_response(int(response["id"]))
        imported += 1
    return {"imported": imported, "skipped": skipped}


def load_invite_session_into_workspace(invite_id: int) -> dict[str, Any]:
    """Replace the live workspace with the latest responses from one invite session."""
    invite = get_trip_invite(invite_id)
    if invite is None:
        raise ValueError("Invite not found.")
    responses = list_trip_responses(invite_id)
    if not responses:
        raise ValueError("This invite has no guest responses yet.")
    backup_current_workspace(f"load_invite_session:{invite_id}")
    load_workspace_snapshot(
        {
            "participants": [
                _build_participant_snapshot_from_response(response, index)
                for index, response in enumerate(responses, start=1)
            ],
            "destination": {
                "name": invite["destination_name"],
                "address_text": invite.get("destination_address_text"),
                "latitude": float(invite["destination_latitude"]),
                "longitude": float(invite["destination_longitude"]),
                "target_arrival_time": invite.get("target_arrival_time"),
                "trip_date": invite.get("trip_date"),
            },
            "pickup_order_rules": [],
            "ride_together_rules": [],
        }
    )
    # Snapshots are inserted in order, so a later "import" updates these people instead of doubling them.
    for response, participant in zip(responses, sorted(list_participants(), key=lambda row: row["id"])):
        _link_response(int(response["id"]), int(participant["id"]))
    set_current_dataset_context(
        dataset_type="invite",
        dataset_id=invite_id,
        dataset_name=str(invite["trip_name"]),
        response_count=len(responses),
    )
    return invite | {"response_count": len(responses)}
