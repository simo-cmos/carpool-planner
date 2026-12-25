"""What happens to a finished plan: route links, the shared food stop, and each guest's own ride."""

from __future__ import annotations

import copy
import re
from datetime import date, datetime, timedelta, timezone
from math import inf
from typing import Any
from urllib.parse import urlencode

from core.config import ESTIMATED_AVERAGE_SPEED_KMH
from core.logging_config import LOG_INFO
from core.models import Location
from core.utils import haversine_distance

from app.database import get_setting, set_setting
from app.mapping import build_route_matrix, build_route_preview
from app.pois import FOOD_KINDS, days_open, find_food_along_routes
from app.services.common import current_workspace_key, get_cached_optimization_result, get_destination
from app.services.invites import list_trip_invites, list_trip_responses
from app.services.participants import list_participants
from app.services.workspace import FOOD_STOP_SETTING
from app.time_utils import format_minutes_as_time, time_text_to_minutes

# https://developers.google.com/maps/documentation/urls/get-started: a phone browser takes at most
# three waypoints, so with the destination one link covers four stops.
MAPS_STOPS_PER_LINK = 4

GUEST_PLAN_SETTING = "guest_plan"
FOOD_STOP_MINUTES = (15, 30, 45, 60)
# Every car stops at the same place, so it has to be near the end, where the routes meet.
FOOD_SEARCH_KM = 25.0
FOOD_ROADS_SEARCHED = 3
FOOD_PLACES_CHECKED = 12
FOOD_PLACES_OFFERED = 4
# A place that may be closed has to save this much driving to beat one that is surely open.
UNSURE_IF_OPEN_MINUTES = 3
_TIMED_STOP = re.compile(r"(\d\d:\d\d(?: \([+-]\d+d\))?) (.*)", re.DOTALL)


def pickup_place(trip: dict[str, Any], participants: list[dict[str, Any]], index: int) -> dict[str, Any]:
    """Where this person is picked up: the plan's meetup point, their own one, or home."""
    meetups = trip.get("meetup_pickup_locations") or {}
    person = participants[index]
    return (
        meetups.get(str(index))
        or meetups.get(index)
        or (person.get("pickup_location") if person.get("pickup_mode") == "meetup" else None)
        or person["location"]
    )


def _split_stop(stop: str) -> tuple[str | None, str]:
    """Split a pickup line such as "19:30 Ann" into its time and the rest."""
    match = _TIMED_STOP.fullmatch(stop)
    return (match[1], match[2]) if match else (None, stop)


def _location(place: dict[str, Any]) -> Location:
    return Location(str(place.get("name") or ""), float(place["latitude"]), float(place["longitude"]))


# --- Google Maps -------------------------------------------------------------------------------


def maps_links(
    trip: dict[str, Any], assignment: dict[str, Any], participants: list[dict[str, Any]], destination: dict[str, Any] | None
) -> list[str]:
    """Google Maps directions for one car, split so that no link has more stops than a phone accepts.

    No link names an origin, so each one starts from wherever the driver opens it.
    """
    if destination is None:
        return []
    places = [pickup_place(trip, participants, index) for index in assignment["passenger_indices"]]
    if trip.get("food_stop"):
        places.append(trip["food_stop"])
    places.append(destination)
    points = [f"{float(place['latitude']):.6f},{float(place['longitude']):.6f}" for place in places]
    links = []
    for start in range(0, len(points), MAPS_STOPS_PER_LINK):
        part = points[start:start + MAPS_STOPS_PER_LINK]
        parameters = {"api": "1", "destination": part[-1], "travelmode": "driving"}
        if part[:-1]:
            parameters["waypoints"] = "|".join(part[:-1])
        links.append(f"https://www.google.com/maps/dir/?{urlencode(parameters)}")
    return links


# --- Food stop ---------------------------------------------------------------------------------


def food_vote_tally() -> list[tuple[str, int]]:
    """Votes of the guests who are in the current trip, most wanted first."""
    in_trip = {row["id"] for row in list_participants(include_inactive=False)}
    votes: dict[str, int] = {}
    for invite in list_trip_invites():
        for response in list_trip_responses(int(invite["id"])):
            vote = response.get("food_stop_vote")
            if vote and response.get("imported_participant_id") in in_trip:
                votes[vote] = votes.get(vote, 0) + 1
    return sorted(votes.items(), key=lambda item: -item[1])


def _plan_signature(trip: dict[str, Any]) -> list[list[Any]]:
    return [[assignment["driver_index"], list(assignment["passenger_indices"])] for assignment in trip["assignments"]]


def _last_stops(trip: dict[str, Any], participants: list[dict[str, Any]]) -> list[Location]:
    """The place each car reaches just before the destination."""
    stops = []
    for assignment in trip["assignments"]:
        riders = assignment["passenger_indices"]
        place = pickup_place(trip, participants, riders[-1]) if riders else participants[assignment["driver_index"]]["location"]
        stops.append(_location(place))
    return stops


def _roads_near_the_end(last_stops: list[Location], destination: Location) -> list[list[list[float]]]:
    """The last stretch of road of the cars that come from furthest away."""
    starts = {(place.latitude, place.longitude): place for place in last_stops}.values()
    furthest = sorted(starts, key=lambda place: -haversine_distance(place, destination))
    roads = []
    for start in furthest[:FOOD_ROADS_SEARCHED]:
        road = build_route_preview([start, destination])["geometry"]
        close = [
            point for point in road if haversine_distance(Location("", point[0], point[1]), destination) <= FOOD_SEARCH_KM
        ]
        roads.append(close if len(close) >= 2 else road[-2:])
    return roads


def _open_during_visit(opening_hours: str | None, start_min: float, end_min: float) -> str:
    """'open', 'closed' or 'unknown' on the day of the trip; without a date it can also be 'some_days'."""
    days = days_open(opening_hours, start_min, end_min)
    if days is None:
        return "unknown"
    trip_date = (get_destination() or {}).get("trip_date")
    if trip_date:
        # The date is the day of arrival; a visit before midnight can be on the day before.
        visit_day = date.fromisoformat(trip_date) + timedelta(days=int(start_min // 1440))
        return "open" if visit_day.weekday() in days else "closed"
    return "open" if len(days) == 7 else "some_days" if days else "closed"


def food_stop_roads() -> list[list[list[float]]]:
    """The last stretch of every car, where a food stop is searched. Empty without a plan."""
    optimization = get_cached_optimization_result()
    if optimization is None or not optimization.get("best_result"):
        return []
    last_stops = _last_stops(optimization["best_result"], optimization["participants"])
    return _roads_near_the_end(last_stops, _location(optimization["destination"]))


def choose_food_stop(kind: str, minutes: int) -> dict[str, Any]:
    """Pick the place of this kind that costs all cars together the least extra time.

    The next best ones are kept with it, so the organizer can switch without a new search.
    """
    if kind not in FOOD_KINDS or minutes not in FOOD_STOP_MINUTES:
        raise ValueError("Choose what to eat and how long to stop.")
    optimization = get_cached_optimization_result()
    if optimization is None or not optimization.get("best_result"):
        raise ValueError("Run the plan before adding a food stop.")
    trip = optimization["best_result"]
    destination = _location(optimization["destination"])
    last_stops = _last_stops(trip, optimization["participants"])
    arrivals = [time_text_to_minutes(car.get("destination_arrival_time")) for car in trip["assignments"]]
    arrival = min((value for value in arrivals if value is not None), default=None)

    candidates = []
    found_closed = False
    for place in find_food_along_routes(_roads_near_the_end(last_stops, destination), kind):
        if haversine_distance(_location(place), destination) > FOOD_SEARCH_KM:
            continue
        state = "unknown"
        if arrival is not None:
            leave = arrival - haversine_distance(_location(place), destination) / ESTIMATED_AVERAGE_SPEED_KMH * 60
            state = _open_during_visit(place.get("opening_hours"), leave - minutes, leave)
        if state == "closed":
            found_closed = True
        else:
            candidates.append(place | {"open": state})
    if found_closed and not candidates:
        raise ValueError(
            "The places of this kind near the end of the route are closed when you would stop there."
            " Try another kind or arrival time."
        )

    def straight_detour(place: dict[str, Any]) -> float:
        spot = _location(place)
        return sum(haversine_distance(stop, spot) + haversine_distance(spot, destination) for stop in last_stops)

    candidates = sorted(candidates, key=straight_detour)[:FOOD_PLACES_CHECKED]
    roads = build_route_matrix([*last_stops, destination, *(_location(place) for place in candidates)])
    end = len(last_stops)

    def extra(table: str, car: int, spot: int) -> float:
        cells = roads[table]
        legs = (cells[car][spot], cells[spot][end], cells[car][end])
        return inf if None in legs else max(legs[0] + legs[1] - legs[2], 0.0)

    options = []
    for spot, place in enumerate(candidates, start=end + 1):
        cars = [
            {
                "extra_km": extra("distance_km", car, spot),
                "extra_min": extra("duration_min", car, spot),
                "to_destination_min": roads["duration_min"][spot][end],
            }
            for car in range(end)
        ]
        total = sum(car["extra_min"] for car in cars)
        if total < inf:
            doubt = 0 if place["open"] == "open" else UNSURE_IF_OPEN_MINUTES
            fields = {key: place.get(key) for key in ("name", "latitude", "longitude", "opening_hours")}
            options.append((total + doubt, len(options), fields | {"cars": cars}))
    if not options:
        raise ValueError("No place of this kind near the end of the route. Try another one.")
    best, *others = [option for _, _, option in sorted(options)[:FOOD_PLACES_OFFERED]]
    choice = {
        "workspace_key": current_workspace_key(),
        "signature": _plan_signature(trip),
        "driver_set_name": trip["driver_set_name"],
        "kind": kind,
        "minutes": minutes,
        **best,
        "others": others,
    }
    set_setting(FOOD_STOP_SETTING, choice)
    LOG_INFO(f"food stop chosen — {kind}, {len(options)} places compared")
    return choice


def switch_food_stop(position: int) -> None:
    """Use one of the other places found with the current one, which takes its spot in the list."""
    choice = get_setting(FOOD_STOP_SETTING, None)
    others = (choice or {}).get("others") or []
    if not 0 <= position < len(others):
        raise ValueError("Choose what to eat and how long to stop.")
    picked = others[position]
    others[position] = {key: choice[key] for key in picked}
    set_setting(FOOD_STOP_SETTING, choice | picked | {"others": others})


def remove_food_stop() -> None:
    """Go back to the plan without a stop."""
    set_setting(FOOD_STOP_SETTING, None)


def _earlier(time_text: str | None, minutes: float) -> str | None:
    value = time_text_to_minutes(time_text)
    return format_minutes_as_time(value - minutes) if value is not None else time_text


def _earlier_stop(stop: str, minutes: float) -> str:
    """Shift a pickup line; one without a time stays as it is."""
    time_text, name = _split_stop(stop)
    return f"{_earlier(time_text, minutes)} {name}" if time_text else stop


def _add_stop_to_trip(trip: dict[str, Any], choice: dict[str, Any], participants: list[dict[str, Any]]) -> None:
    """Keep the arrival time and leave earlier by the detour plus the time spent eating."""
    too_early = []
    visits = []
    for assignment, car in zip(trip["assignments"], choice["cars"]):
        shift = car["extra_min"] + choice["minutes"]
        old_km = assignment["route_distance_km"]
        assignment["outbound_departure_time"] = _earlier(assignment["outbound_departure_time"], shift)
        assignment["pickup_schedule"] = [_earlier_stop(stop, shift) for stop in assignment.get("pickup_schedule") or []]
        assignment["route_distance_km"] = old_km + car["extra_km"]
        assignment["route_duration_min"] = (assignment["route_duration_min"] or 0.0) + shift
        assignment["ride_minutes"] = [minutes + shift for minutes in assignment.get("ride_minutes") or []]
        extra_fuel = assignment["fuel_cost_eur"] * car["extra_km"] / old_km if old_km else 0.0
        assignment["fuel_cost_eur"] += extra_fuel
        assignment["route_cost_eur"] += extra_fuel
        assignment["cost_per_person_eur"] = assignment["route_cost_eur"] / (1 + len(assignment["passenger_indices"]))
        trip["total_distance_km"] += car["extra_km"]
        trip["total_cost_eur"] += extra_fuel
        arrival = time_text_to_minutes(assignment.get("destination_arrival_time"))
        car_time = arrival - car["to_destination_min"] - choice["minutes"] if arrival is not None else None
        assignment["food_stop_time"] = format_minutes_as_time(car_time)
        if car_time is not None:
            visits.append(car_time)

        starts = [assignment["outbound_departure_time"], *(_split_stop(stop)[0] for stop in assignment["pickup_schedule"])]
        for index, start in zip([assignment["driver_index"], *assignment["passenger_indices"]], starts):
            earliest = participants[index].get("outbound_earliest_time_min")
            start_min = time_text_to_minutes(start)
            if earliest is not None and start_min is not None and start_min < earliest - 1:
                too_early.append(participants[index]["name"])
    rides = [minutes for assignment in trip["assignments"] for minutes in assignment["ride_minutes"]]
    trip["longest_ride_min"] = max(rides, default=0.0)
    trip["food_stop"] = {key: choice[key] for key in ("kind", "minutes", "name", "latitude", "longitude")} | {
        "opening_hours": choice.get("opening_hours"),
        "open": (
            _open_during_visit(choice.get("opening_hours"), min(visits), max(visits) + choice["minutes"])
            if visits
            else "unknown"
        ),
        "others": [
            {"name": other["name"], "extra_min": max((car["extra_min"] for car in other["cars"]), default=0.0)}
            for other in choice.get("others") or []
        ],
        "extra_min": max((car["extra_min"] for car in choice["cars"]), default=0.0),
        "too_early": too_early,
    }


def current_plan() -> dict[str, Any] | None:
    """The saved plan with the chosen food stop applied, which is what every page shows."""
    optimization = get_cached_optimization_result()
    choice = get_setting(FOOD_STOP_SETTING, None)
    if optimization is None or not isinstance(choice, dict) or not optimization.get("best_result"):
        return optimization
    if choice["workspace_key"] != current_workspace_key() or choice["signature"] != _plan_signature(optimization["best_result"]):
        return optimization
    optimization = copy.deepcopy(optimization)
    cost_before = optimization["best_result"]["total_cost_eur"]
    for trip in [optimization["best_result"], *optimization["trip_results"]]:
        if trip["driver_set_name"] == choice["driver_set_name"] and _plan_signature(trip) == choice["signature"]:
            _add_stop_to_trip(trip, choice, optimization["participants"])
    impact = optimization.get("impact")
    if impact:
        km_before = impact["km_saved"]
        impact["km_saved"] = km_before - sum(car["extra_km"] for car in choice["cars"])
        impact["co2_saved_kg"] *= impact["km_saved"] / km_before if km_before else 1.0
        impact["cost_saved_eur"] -= optimization["best_result"]["total_cost_eur"] - cost_before
    return optimization


def add_food_stop_to_map(payload: dict[str, Any], optimization: dict[str, Any] | None) -> dict[str, Any]:
    """Draw the chosen plan's routes through the food stop."""
    if optimization is None:
        return payload
    for route_set in payload.get("route_sets") or []:
        trip = optimization["trip_results"][route_set["route_set_index"]]
        stop = trip.get("food_stop")
        if not stop:
            continue
        route_set["food_stop"] = stop
        for route, assignment in zip(route_set["routes"], trip["assignments"]):
            people = optimization["participants"]
            driver = people[assignment["driver_index"]]
            places = [driver.get("home_location") or driver["location"]]
            places += [pickup_place(trip, people, index) for index in assignment["passenger_indices"]]
            preview = build_route_preview([_location(place) for place in [*places, stop, optimization["destination"]]])
            route.update(geometry=preview["geometry"], distance_km=preview["distance_km"], duration_min=preview["duration_min"])
        minutes = [route["duration_min"] for route in route_set["routes"]]
        totals = {
            "total_distance_km": sum(route["distance_km"] for route in route_set["routes"]),
            "total_duration_min": None if None in minutes else sum(minutes),
        }
        route_set.update(totals)
        if route_set["selected"] and payload.get("summary"):
            payload["summary"].update(totals)
    return payload


# --- The plan as guests see it -----------------------------------------------------------------


def _build_guest_plan() -> dict[str, Any] | None:
    """Freeze the recommended plan, so guests keep one answer while the organizer tries others."""
    optimization = current_plan()
    if optimization is None or not optimization.get("best_result"):
        return None
    trip = optimization["best_result"]
    participants = optimization["participants"]
    destination = get_destination() or {}
    # The plan lists people in the order build_domain_state reads them.
    rows = sorted(list_participants(include_inactive=False), key=lambda row: row["id"])
    cars = []
    for assignment in trip["assignments"]:
        driver = rows[assignment["driver_index"]]
        schedule = assignment.get("pickup_schedule") or []
        riders = []
        for order, index in enumerate(assignment["passenger_indices"]):
            row, place = rows[index], pickup_place(trip, participants, index)
            at_home = place["latitude"] == row["latitude"] and place["longitude"] == row["longitude"]
            stop = schedule[order] if order < len(schedule) else ""
            riders.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "time": _split_stop(stop)[0],
                    "place": (row["address_text"] or row["location_name"]) if at_home else place["name"],
                }
            )
        cars.append(
            {
                "driver_id": driver["id"],
                "driver": driver["name"],
                "departure": assignment.get("outbound_departure_time"),
                "arrival": assignment.get("destination_arrival_time"),
                "return": assignment.get("return_departure_time"),
                "food_time": assignment.get("food_stop_time"),
                "cost_per_person_eur": assignment["cost_per_person_eur"],
                "riders": riders,
                "maps_links": maps_links(trip, assignment, participants, destination or None),
            }
        )
    return {
        "destination": destination.get("name"),
        "trip_date": destination.get("trip_date"),
        "destination_address": destination.get("address_text"),
        "food_stop": {"name": trip["food_stop"]["name"]} if trip.get("food_stop") else None,
        "cars": cars,
    }


def share_plan_with_guests() -> None:
    """Let every guest see their own ride on the page they got after replying."""
    plan = _build_guest_plan()
    if plan is None:
        raise ValueError("Run the plan before sharing it with guests.")
    set_setting(GUEST_PLAN_SETTING, {"shared_at": datetime.now(timezone.utc).isoformat(), "plan": plan})
    LOG_INFO(f"plan shared with guests — {len(plan['cars'])} cars")


def hide_plan_from_guests() -> None:
    """Take the rides off the guests' pages."""
    set_setting(GUEST_PLAN_SETTING, None)


def guest_plan_status() -> str:
    """'hidden', 'current', or 'outdated' when the plan changed after it was shared."""
    shared = get_setting(GUEST_PLAN_SETTING, None)
    if not isinstance(shared, dict):
        return "hidden"
    return "current" if shared["plan"] == _build_guest_plan() else "outdated"


def ride_for_response(response: dict[str, Any]) -> dict[str, Any] | None:
    """One guest's ride, holding only what that guest needs.

    A driver sees where to pick people up. A rider sees names, but nobody else's address.
    """
    shared = get_setting(GUEST_PLAN_SETTING, None)
    if not isinstance(shared, dict):
        return None
    plan = shared["plan"]
    people_now = {row["id"] for row in list_participants()}
    if not any(car["driver_id"] in people_now for car in plan["cars"]):
        return None  # another trip was loaded since
    base = {key: plan[key] for key in ("destination", "destination_address", "trip_date", "food_stop")}
    person_id = response.get("imported_participant_id")
    for car in plan["cars"]:
        details = base | {key: car[key] for key in ("driver", "arrival", "return", "food_time", "cost_per_person_eur")}
        if person_id is not None and car["driver_id"] == person_id:
            return details | {
                "role": "driver",
                "departure": car["departure"],
                "riders": [{key: rider[key] for key in ("name", "time", "place")} for rider in car["riders"]],
                "maps_links": car["maps_links"],
            }
        for rider in car["riders"]:
            if person_id is not None and rider["id"] == person_id:
                return details | {
                    "role": "rider",
                    "time": rider["time"],
                    "place": rider["place"],
                    "others": [other["name"] for other in car["riders"] if other["id"] != person_id],
                }
    return base | {"role": "none"}
