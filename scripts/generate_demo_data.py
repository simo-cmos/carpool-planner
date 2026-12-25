"""Make the example trip in demo/demo-workspace.json, which the app opens with one click.

The hosted site shows it to every new visitor, so it holds a finished plan and food stop. They
have to come from real roads: the script loads the trip into a running copy of the app, has it
planned there, and saves the exported file.

    python scripts/generate_demo_data.py https://carpool.matteobrunetti.eu
    python scripts/generate_demo_data.py            # a local copy; this replaces its current trip

Every person here is fictional and every coordinate is a public place: a station, a square, a
park. Never regenerate this file from a real trip.
"""

from __future__ import annotations

import json
import sys
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

OUTPUT = Path(__file__).resolve().parent.parent / "demo" / "demo-workspace.json"
BOUNDARY = "carpool-example-trip"

# name, place, latitude, longitude, (seats, fuel, l/100km) or None, habit score, food vote
PEOPLE = [
    ("Giulia", "Piazza Prampolini, Reggio Emilia", 44.6980, 10.6308, (5, "hybrid", 4.3), 6.0, "pizza"),
    ("Chiara", "Stazione, Reggio Emilia", 44.69783, 10.64251, None, 5.0, "kebab"),
    ("Marco", "Piazza Carducci, Rio Saliceto", 44.8105, 10.80314, None, 5.0, "kebab"),
    ("Sofia", "Piazza dei Martiri, Carpi", 44.78346, 10.88527, (4, "electric", 0.0), 7.0, "pizza"),
    ("Luca", "Parco Ferrari, Modena", 44.64981, 10.90734, None, 5.0, "kebab"),
    ("Elena", "Stazione, Modena", 44.6536, 10.9305, None, 5.0, "kfc"),
    ("Davide", "Castello di Formigine", 44.57527, 10.84608, (5, "diesel", 4.9), 3.0, "kebab"),
]
# The planner uses only the ones that save the cars a detour.
MEETUP_SPOTS = [
    ("Stazione Mediopadana, Reggio Emilia", 44.72458, 10.65478),
    ("Stazione di Carpi", 44.7822, 10.89187),
    ("Policlinico, Modena", 44.63675, 10.94217),
    ("Autostazione, Modena", 44.65088, 10.91927),
]
ARRIVAL = "22:30"
DESTINATION = {
    "name": "Link, Bologna",
    "address_text": "Via Fantoni 21, Bologna",
    "latitude": 44.51243,
    "longitude": 11.41544,
    "target_arrival_time": ARRIVAL,
}
OTHER_DESTINATIONS = [
    {"name": "Piazza Maggiore, Bologna", "address_text": "Piazza Maggiore, Bologna", "latitude": 44.49366, "longitude": 11.34305},
    {"name": "Locomotiv Club, Bologna", "address_text": "Via Sebastiano Serlio 25/2, Bologna", "latitude": 44.50732, "longitude": 11.35231},
    {"name": "Estragon, Bologna", "address_text": "Via Stalingrado 83, Bologna", "latitude": 44.52187, "longitude": 11.3708},
]
FOOD_KIND, FOOD_MINUTES = "kebab", 30
CREATED_AT = "2026-12-25 10:00:00"


def trip_to_plan() -> dict:
    """The trip before planning, in the format of an exported trip file."""
    people, replies = [], []
    for number, (name, place, latitude, longitude, car, habit, vote) in enumerate(PEOPLE, start=1):
        seats, fuel, consumption = car or (None, None, None)
        person = {
            "name": name,
            "address_text": place,
            "location_name": place,
            "latitude": latitude,
            "longitude": longitude,
            "pickup_mode": "home",
            "pickup_flexible": 1,
            "has_car": int(car is not None),
            "vehicle_type": "car",
            "fuel_type": fuel,
            "consumption_l_per_100km": consumption,
            "total_seats": seats,
            "role_tag": "standard",
        }
        people.append(person | {"id": number, "habit_score": habit, "priority_rank": number})
        replies.append(
            person
            | {
                "response_token": f"example-{name.lower()}",
                "status": "imported",
                "food_stop_vote": vote,
                "imported_participant_id": number,
                "created_at": CREATED_AT,
                "updated_at": CREATED_AT,
            }
        )
    invite = {
        # A dash marks a token that every import replaces, so no two trips share a link.
        "token": "example-link",
        "trip_name": DESTINATION["name"],
        "destination_name": DESTINATION["name"],
        "destination_address_text": DESTINATION["address_text"],
        "destination_latitude": DESTINATION["latitude"],
        "destination_longitude": DESTINATION["longitude"],
        "target_arrival_time": ARRIVAL,
        "status": "open",
        "created_at": CREATED_AT,
        "responses": replies,
    }
    return {
        "format": "dmproject-workspace",
        "version": 1,
        "workspace": {"participants": people, "destination": DESTINATION, "pickup_order_rules": [], "ride_together_rules": []},
        "invites": [invite],
        "destinations": [place | {"target_arrival_time": ARRIVAL} for place in OTHER_DESTINATIONS],
        "groups": [],
        "history": [],
        "meetup_spots": [
            {
                "name": name,
                "address_text": name,
                "latitude": latitude,
                "longitude": longitude,
                "is_free_parking": 0,
                "has_ev_charging": 0,
                "notes": None,
            }
            for name, latitude, longitude in MEETUP_SPOTS
        ],
    }


def plan_on(site: str, trip: dict) -> dict:
    """Load the trip into a running app, plan it there with a food stop, and return the export."""
    opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def send(path: str, body: bytes | None = None, content_type: str = "application/x-www-form-urlencoded") -> bytes:
        with opener.open(Request(site + path, data=body, headers={"Content-Type": content_type}), timeout=120) as response:
            return response.read()

    upload = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="backup_file"; filename="trip.json"\r\n'
        f"Content-Type: application/json\r\n\r\n{json.dumps(trip)}\r\n--{BOUNDARY}--\r\n"
    )
    send("/workspace/import", upload.encode(), f"multipart/form-data; boundary={BOUNDARY}")
    send("/optimization", b"")
    send("/food-stop", urlencode({"kind": FOOD_KIND, "minutes": FOOD_MINUTES}).encode())
    return json.loads(send("/workspace/export"))


def main() -> None:
    site = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    trip = trip_to_plan()
    planned = plan_on(site, trip)
    plan, food_stop = planned["plan"], planned["food_stop"]
    if plan["roads_estimated"]:
        sys.exit("The road service did not answer, so the plan is only a guess. Try again in a minute.")
    if plan["best_result"]["plan_variant"] != "meetup":
        sys.exit("The best plan uses no meetup spot, so it would not show that feature.")
    food_stop.pop("workspace_key")
    OUTPUT.write_text(json.dumps(trip | {"plan": plan, "food_stop": food_stop}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUTPUT.name}: {plan['best_result']['total_distance_km']:.0f} km, food at {food_stop['name']}")


if __name__ == "__main__":
    main()
