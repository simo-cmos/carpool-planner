"""The plan after it is made: guest pages, the shared food stop, and links that work on a phone."""

from __future__ import annotations

import json
import os
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

TEST_DATA_DIR = Path(__file__).resolve().parent / ".tmp-db"
TEST_DATA_DIR.mkdir(exist_ok=True)
os.environ["DMPROJECT_DATA_DIR"] = str(TEST_DATA_DIR)

from fastapi.testclient import TestClient

from app.database import execute, get_setting, init_db
from app.main import app
from app.pois import FoodLookupUnavailable
from app.services import clear_all_data, list_participants, list_saved_destinations, list_trip_invites, list_trip_responses
from app.services.rides import choose_food_stop, current_plan, food_vote_tally, guest_plan_status, maps_links
from app.time_utils import time_text_to_minutes

DESTINATION = {"name": "Harbour Hall", "latitude": "44.60", "longitude": "11.00", "target_arrival_time": "20:00"}


def _place(name: str, latitude: float, longitude: float, hours: str | None = "24/7") -> dict[str, object]:
    return {"name": name, "kind": "pizza", "latitude": latitude, "longitude": longitude, "opening_hours": hours}


def _straight_line(stops):
    """Stand-in for the road service: straight lines at 60 km/h."""
    from core.utils import haversine_distance

    distance = sum(haversine_distance(a, b) for a, b in zip(stops, stops[1:]))
    return {
        "geometry": [[stop.latitude, stop.longitude] for stop in stops],
        "distance_km": distance,
        "duration_min": distance,
        "source": "test",
    }


def _straight_matrix(stops):
    from core.utils import haversine_distance

    table = [[haversine_distance(a, b) for b in stops] for a in stops]
    return {"distance_km": table, "duration_min": table}


class RidesTests(unittest.TestCase):
    def setUp(self) -> None:
        init_db()
        for table in ("trip_responses", "trip_invites", "trip_history", "app_settings"):
            execute(f"DELETE FROM {table}")
        clear_all_data()
        for target, stand_in in {
            "app.services.rides.build_route_preview": _straight_line,
            "app.services.rides.build_route_matrix": _straight_matrix,
            "app.services.planner.build_route_preview": _straight_line,
            "app.services.planner.build_route_matrix": _straight_matrix,
        }.items():
            patcher = patch(target, side_effect=stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("app.main._build_share_basemap_tiles", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)
        self.pages: dict[str, str] = {}

    def _reply(self, name: str, latitude: float, **fields: str) -> None:
        token = list_trip_invites()[0]["token"]
        response = self.client.post(
            f"/invite/{token}",
            data={
                "name": name,
                "address_text": f"{name} Street 1",
                "latitude": str(latitude),
                "longitude": "11.00",
                "has_car": "false",
            }
            | fields,
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.pages[name] = response.headers["location"].replace("&saved=1", "")

    def _guest_trip(self, **driver_fields: str) -> None:
        """One driver, two riders on the way, all through the invite."""
        self.client.post("/destination", data=DESTINATION)
        self.client.post("/invites", data={"trip_name": "Harbour night"})
        self._reply("Dora", 44.90, has_car="true", total_seats="5", fuel_type="diesel", **driver_fields)
        self._reply("Remy", 44.80, food_stop_vote="pizza")
        self._reply("Sofi", 44.75, food_stop_vote="pizza")

    def _import_and_plan(self) -> None:
        self.client.post(f"/invites/{list_trip_invites()[0]['id']}/import-all")
        self.assertEqual(self.client.post("/optimization").status_code, 200)

    def _add_stop(self, places=None, minutes: int = 30):
        places = [_place("Near Pizza", 44.65, 11.00)] if places is None else places
        with patch("app.services.rides.find_food_along_routes", return_value=places):
            return self.client.post("/food-stop", data={"kind": "pizza", "minutes": str(minutes)})

    # --- What guests see ---

    def test_guests_see_nobody_else_before_the_plan_is_shared(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        page = self.client.get(self.pages["Remy"]).text
        self.assertIn("still planning", page)
        self.assertIn("Replies so far: 3", page)
        for secret in ("Dora", "Sofi", "44.9", "44.75"):
            self.assertNotIn(secret, page)

    def test_shared_plan_gives_each_guest_their_own_ride(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self.assertEqual(guest_plan_status(), "hidden")
        self.client.post("/share/guests")
        self.assertEqual(guest_plan_status(), "current")
        assignment = current_plan()["best_result"]["assignments"][0]

        rider = self.client.get(self.pages["Remy"]).text
        self.assertIn("Dora drives you", rider)
        self.assertIn("Remy Street 1", rider)
        self.assertIn("Also in the car: Sofi", rider)
        self.assertIn(assignment["pickup_schedule"][0][:5], rider)
        self.assertNotIn("Sofi Street 1", rider)
        self.assertNotIn("Dora Street 1", rider)
        self.assertNotIn("google.com/maps", rider)

        driver = self.client.get(self.pages["Dora"]).text
        self.assertIn("You drive", driver)
        self.assertIn("Remy Street 1", driver)
        self.assertIn("Sofi Street 1", driver)
        self.assertIn(assignment["outbound_departure_time"], driver)
        self.assertIn("https://www.google.com/maps/dir/", driver)

    def test_guests_keep_the_shared_plan_until_the_organizer_updates_it(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self.client.post("/share/guests")
        before = self.client.get(self.pages["Remy"]).text
        self.client.post("/destination", data=DESTINATION | {"target_arrival_time": "22:00"})
        self.assertEqual(guest_plan_status(), "outdated")
        self.client.post("/optimization")
        self.assertEqual(self.client.get(self.pages["Remy"]).text, before)
        self.assertIn("The plan changed after you showed it", self.client.get("/share").text)
        self.client.post("/share/guests")
        self.assertIn("22:00", self.client.get(self.pages["Remy"]).text)
        self.client.post("/share/guests/hide")
        self.assertIn("still planning", self.client.get(self.pages["Remy"]).text)

    def test_guest_outside_the_plan_is_told_so(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self.client.post("/share/guests")
        self._reply("Late", 44.70)
        page = self.client.get(self.pages["Late"]).text
        self.assertIn("you are not in a car yet", page)
        self.assertNotIn("Dora", page)

    def test_plan_disappears_from_guests_when_the_trip_is_cleared(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self.client.post("/share/guests")
        clear_all_data()
        self.assertNotIn("Dora", self.client.get(self.pages["Remy"]).text)

    def test_sharing_without_a_plan_explains_what_to_do(self) -> None:
        self._guest_trip()
        response = self.client.post("/share/guests")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Run the plan before sharing it with guests.", response.text)

    def test_reply_of_another_invite_does_not_open(self) -> None:
        self._guest_trip()
        self.client.post("/invites", data={"trip_name": "Other"})
        other = next(invite for invite in list_trip_invites() if invite["trip_name"] == "Other")
        reply_token = parse_qs(urlparse(self.pages["Remy"]).query)["response_token"][0]
        response = self.client.get(f"/invite/{other['token']}/preview?response_token={reply_token}")
        self.assertEqual(response.status_code, 404)

    # --- Food stop ---

    def test_only_votes_of_people_in_the_trip_count(self) -> None:
        self._guest_trip()
        self.assertEqual(food_vote_tally(), [])
        self._import_and_plan()
        self._reply("Late", 44.70, food_stop_vote="kebab")
        self.assertEqual(food_vote_tally(), [("pizza", 2)])

    def test_food_stop_keeps_the_arrival_and_moves_everything_else_earlier(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        before = current_plan()["best_result"]
        self.assertEqual(self._add_stop([_place("Side Pizza", 44.65, 11.05)]).status_code, 200)
        after = current_plan()["best_result"]
        old, new = before["assignments"][0], after["assignments"][0]
        detour = after["food_stop"]["extra_min"]
        self.assertGreater(detour, 0)
        self.assertEqual(new["destination_arrival_time"], old["destination_arrival_time"])
        shift = time_text_to_minutes(old["outbound_departure_time"]) - time_text_to_minutes(new["outbound_departure_time"])
        self.assertAlmostEqual(shift, 30 + detour, delta=1)
        for stop_before, stop_after in zip(old["pickup_schedule"], new["pickup_schedule"]):
            moved = time_text_to_minutes(stop_before[:5]) - time_text_to_minutes(stop_after[:5])
            self.assertAlmostEqual(moved, 30 + detour, delta=1)
            self.assertEqual(stop_before[5:], stop_after[5:])
        self.assertGreater(new["fuel_cost_eur"], old["fuel_cost_eur"])
        self.assertAlmostEqual(after["total_distance_km"] - before["total_distance_km"], detour, places=5)
        self.assertAlmostEqual(
            new["route_cost_eur"] - old["route_cost_eur"], after["total_cost_eur"] - before["total_cost_eur"], places=6
        )
        # Eating ends exactly in time for the last leg.
        last_leg = time_text_to_minutes(new["destination_arrival_time"]) - time_text_to_minutes(new["food_stop_time"]) - 30
        self.assertGreater(last_leg, 0)
        self.assertLess(last_leg, 15)

    def test_the_place_with_the_shortest_detour_wins(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self._add_stop([_place("Far Pizza", 44.65, 11.20), _place("Road Pizza", 44.66, 11.001), _place("Side Pizza", 44.65, 11.04)])
        self.assertEqual(current_plan()["best_result"]["food_stop"]["name"], "Road Pizza")

    def test_closed_places_are_skipped_and_doubtful_ones_say_so(self) -> None:
        self._guest_trip()  # arrives 20:00, so the stop is around 19:15
        self._import_and_plan()
        closed = _place("Lunch only", 44.65, 11.0, "Mo-Su 12:00-15:00")
        self._add_stop([closed, _place("Evening Pizza", 44.65, 11.01, "Mo-Su 18:00-23:00")])
        self.assertEqual(current_plan()["best_result"]["food_stop"]["name"], "Evening Pizza")
        self.assertEqual(self._add_stop([closed]).status_code, 400)
        self._add_stop([_place("No Monday", 44.65, 11.0, "Tu-Su 18:00-23:00")])
        self.assertIn("Closed at that time on some days", self.client.get("/plan?tab=results").text)
        self._add_stop([_place("Mystery", 44.65, 11.0, None)])
        self.assertIn("Opening hours unknown", self.client.get("/plan?tab=results").text)

    def test_with_a_date_the_food_stop_is_checked_for_that_day(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        weekdays_only = _place("Weekday Pizza", 44.65, 11.0, "Mo-Fr 18:00-23:00")
        always = _place("Daily Pizza", 44.65, 11.06)
        monday = date.today() + timedelta(days=7 - date.today().weekday())
        for day, expected in ((monday, "Weekday Pizza"), (monday + timedelta(days=5), "Daily Pizza")):
            self.client.post("/destination", data=DESTINATION | {"trip_date": day.isoformat()})
            self._add_stop([weekdays_only, always])
            stop = current_plan()["best_result"]["food_stop"]
            self.assertEqual((stop["name"], stop["open"]), (expected, "open"))
        # Moving the trip keeps the stop, and says when it no longer works.
        self._add_stop([_place("Weekend Pizza", 44.65, 11.0, "Sa-Su 18:00-23:00")])
        self.client.post("/destination", data=DESTINATION | {"trip_date": monday.isoformat()})
        self.assertIn("Closed at that time on Mon", self.client.get("/plan?tab=results").text)

    def test_visit_before_midnight_belongs_to_the_day_before_arrival(self) -> None:
        from app.services.rides import _open_during_visit

        self.client.post("/destination", data=DESTINATION | {"trip_date": "2027-01-10"})  # a Sunday
        self.assertEqual(_open_during_visit("Sa 18:00-24:00", -60, -30), "open")
        self.assertEqual(_open_during_visit("Su 18:00-24:00", -60, -30), "closed")

    def test_a_place_that_is_surely_open_wins_a_close_call(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self._add_stop([_place("Mystery", 44.65, 11.0, None), _place("Sure", 44.65, 11.005)])
        self.assertEqual(current_plan()["best_result"]["food_stop"]["name"], "Sure")

    def test_organizer_can_switch_to_another_place_and_back(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self._add_stop([_place("First", 44.65, 11.0), _place("Second", 44.65, 11.05), _place("Third", 44.65, 11.08)])
        before = current_plan()["best_result"]
        self.assertEqual([other["name"] for other in before["food_stop"]["others"]], ["Second", "Third"])
        page = self.client.post("/food-stop/switch", data={"position": "0"}).text
        self.assertIn("Food stop: Second", page)
        after = current_plan()["best_result"]
        self.assertGreater(after["total_distance_km"], before["total_distance_km"])
        self.assertEqual([other["name"] for other in after["food_stop"]["others"]], ["First", "Third"])
        self.client.post("/food-stop/switch", data={"position": "0"})
        self.assertEqual(current_plan()["best_result"], before)
        self.assertEqual(self.client.post("/food-stop/switch", data={"position": "9"}).status_code, 400)

    def test_place_far_from_the_destination_is_not_offered(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        response = self._add_stop([_place("Other town", 45.40, 11.00)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("No place of this kind near the end of the route.", response.text)
        self.assertIn("Best Plan:", response.text)

    def test_only_closed_places_are_named_as_the_reason(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        response = self._add_stop([_place("Lunch only", 44.65, 11.00, "Mo-Su 12:00-14:00")])
        self.assertEqual(response.status_code, 400)
        self.assertIn("are closed when you would stop there", response.text)
        both = [_place("Lunch only", 44.65, 11.00, "Mo-Su 12:00-14:00"), _place("Open", 44.65, 11.00)]
        self.assertEqual(self._add_stop(both).status_code, 200)

    def test_food_stop_shows_wherever_the_plan_does(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self._add_stop()
        self.client.post("/share/guests")
        for path in ("/plan?tab=results", "/share", "/share/current", self.pages["Remy"], self.pages["Dora"]):
            self.assertIn("Near Pizza", self.client.get(path).text, path)
        routes = self.client.get("/api/map-data?optimize=true").json()["route_sets"]
        with_stop = [route_set for route_set in routes if route_set.get("food_stop")]
        self.assertEqual(len(with_stop), 1)
        self.assertIn([44.65, 11.0], with_stop[0]["routes"][0]["geometry"])
        link = maps_links(
            current_plan()["best_result"],
            current_plan()["best_result"]["assignments"][0],
            current_plan()["participants"],
            {"latitude": 44.6, "longitude": 11.0},
        )[0]
        self.assertTrue(parse_qs(urlparse(link).query)["waypoints"][0].endswith("44.650000,11.000000"))

    def test_food_stop_can_be_removed_and_goes_away_with_its_plan(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        plain = current_plan()
        self._add_stop()
        self.client.post("/food-stop/remove")
        self.assertEqual(current_plan(), plain)
        self._add_stop()
        self.client.post("/destination", data=DESTINATION | {"target_arrival_time": "21:00"})
        self.client.post("/optimization")
        self.assertNotIn("food_stop", current_plan()["best_result"])

    def test_food_stop_names_people_who_would_leave_too_early(self) -> None:
        self._guest_trip(outbound_earliest_time="19:15")
        self._import_and_plan()
        self._add_stop(minutes=60)
        self.assertEqual(current_plan()["best_result"]["food_stop"]["too_early"], ["Dora"])
        self.assertIn("Earlier than they asked for", self.client.get("/plan?tab=results").text)

    def test_food_service_outage_is_explained(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        with patch("app.services.rides.find_food_along_routes", side_effect=FoodLookupUnavailable("down")):
            response = self.client.post("/food-stop", data={"kind": "pizza", "minutes": "30"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Food stops are unavailable right now.", response.text)
        self.assertNotIn("food_stop", current_plan()["best_result"])

    def test_food_stop_rejects_unknown_choices_and_a_missing_plan(self) -> None:
        with self.assertRaises(ValueError):
            choose_food_stop("sushi", 30)
        with self.assertRaises(ValueError):
            choose_food_stop("pizza", 500)
        self.assertEqual(self._add_stop().status_code, 400)

    def test_trip_file_keeps_the_food_stop(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        self._add_stop()
        backup = self.client.get("/workspace/export").text
        clear_all_data()
        self.client.post(
            "/workspace/import", files={"backup_file": ("trip.json", backup, "application/json")}
        )
        self.assertEqual(current_plan()["best_result"]["food_stop"]["name"], "Near Pizza")
        self.assertEqual(json.loads(backup)["food_stop"]["name"], "Near Pizza")

    # --- Google Maps links ---

    def test_date_is_optional_and_changing_it_keeps_the_plan(self) -> None:
        self._guest_trip()
        self._import_and_plan()
        plan = current_plan()
        for page in ("/", "/share", "/plan?tab=places", self.pages["Remy"]):
            self.assertEqual(self.client.get(page).status_code, 200)
        self.assertNotIn("Date: ", self.client.get("/share").text)
        self.client.post("/destination", data=DESTINATION | {"trip_date": "2027-01-08"})
        self.assertEqual(current_plan(), plan)
        self.assertIn("Date: Fri 8 Jan", self.client.get("/share").text)
        self.assertIn("Fri 8 Jan", self.client.get("/").text)

    def test_wrong_date_is_explained(self) -> None:
        response = self.client.post("/destination", data=DESTINATION | {"trip_date": "tomorrow"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Use a valid date, or leave it empty.", response.text)

    def test_guests_see_the_date(self) -> None:
        self.client.post("/destination", data=DESTINATION | {"trip_date": "2027-01-08"})
        self.client.post("/invites", data={"trip_name": "Harbour night"})
        invite = list_trip_invites()[0]
        self.assertIn("Fri 8 Jan", self.client.get(f"/invite/{invite['token']}").text)
        self._reply("Remy", 44.80)
        self.assertIn("Fri 8 Jan", self.client.get(self.pages["Remy"]).text)
        self.client.post("/language", data={"language": "it"})
        self.assertIn("ven 8 gen", self.client.get(self.pages["Remy"]).text)

    def test_favorites_keep_the_date_and_old_trips_lose_theirs(self) -> None:
        from app.services.common import current_workspace_snapshot, get_destination, load_workspace_snapshot

        ahead = (date.today() + timedelta(days=9)).isoformat()
        self.client.post("/destination", data=DESTINATION | {"trip_date": ahead})
        snapshot = current_workspace_snapshot()
        load_workspace_snapshot(snapshot)
        self.assertEqual(get_destination()["trip_date"], ahead)
        self.client.post("/destination/favorite", data={})
        self.client.post(f"/destination/favorite/{list_saved_destinations()[0]['id']}/apply")
        self.assertEqual(get_destination()["trip_date"], ahead)
        snapshot["destination"]["trip_date"] = (date.today() - timedelta(days=30)).isoformat()
        load_workspace_snapshot(snapshot)
        self.assertIsNone(get_destination()["trip_date"])
        del snapshot["destination"]["trip_date"]  # a trip file from before dates existed
        load_workspace_snapshot(snapshot)
        self.assertIsNone(get_destination()["trip_date"])

    def test_long_pickup_lists_split_into_links_a_phone_accepts(self) -> None:
        people = [{"location": {"latitude": 44 + n / 100, "longitude": 11.0}, "pickup_mode": "home"} for n in range(9)]
        end = {"latitude": 45.5, "longitude": 12.5}
        for count, expected in ((0, 1), (3, 1), (4, 2), (7, 2), (8, 3)):
            links = maps_links({}, {"passenger_indices": list(range(1, count + 1))}, people, end)
            self.assertEqual(len(links), expected, count)
            visited = []
            for link in links:
                query = parse_qs(urlparse(link).query)
                stops = query.get("waypoints", [""])[0].split("|") if "waypoints" in query else []
                self.assertLessEqual(len(stops), 3)
                self.assertNotIn("origin", query)
                visited += [*stops, query["destination"][0]]
            self.assertEqual(visited, [f"{44 + n / 100:.6f},11.000000" for n in range(1, count + 1)] + ["45.500000,12.500000"])

    def test_driver_message_labels_each_part_of_a_long_route(self) -> None:
        self.client.post("/destination", data=DESTINATION)
        self.client.post(
            "/participants",
            data={"name": "Dora", "location_name": "D", "latitude": "44.9", "longitude": "11", "has_car": "true", "total_seats": "7", "fuel_type": "diesel"},
        )
        for number in range(5):
            self.client.post(
                "/participants",
                data={"name": f"Rider {number}", "location_name": "R", "latitude": str(44.85 - number / 50), "longitude": "11"},
            )
        self.client.post("/optimization")
        page = self.client.get("/share").text
        self.assertIn("Route, part 1 of 2: https://www.google.com/maps/dir/", page)
        self.assertIn("Route, part 2 of 2: https://www.google.com/maps/dir/", page)

    def test_vote_is_kept_on_the_reply(self) -> None:
        self._guest_trip()
        votes = [reply["food_stop_vote"] for reply in list_trip_responses(list_trip_invites()[0]["id"])]
        self.assertEqual(sorted(vote for vote in votes if vote), ["pizza", "pizza"])
        self.assertEqual(len(list_participants()), 0)
        self.assertIsNone(get_setting("guest_plan", None))


if __name__ == "__main__":
    unittest.main()
