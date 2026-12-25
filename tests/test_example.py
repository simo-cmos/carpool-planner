"""The example trip: ready to explore for new visitors, and gone without a trace afterwards."""

from __future__ import annotations

import json
import os
import unittest
from html import escape
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

TEST_DATA_DIR = Path(__file__).resolve().parent / ".tmp-db"
TEST_DATA_DIR.mkdir(exist_ok=True)
os.environ["DMPROJECT_DATA_DIR"] = str(TEST_DATA_DIR)

from app import database, hosting
from app.main import app
from app.services.example import EXAMPLE_FILE


class ExampleTripTests(unittest.TestCase):
    def setUp(self) -> None:
        database.init_db()
        for patcher in (
            patch.dict(os.environ, {"DMPROJECT_HOSTED": "1", "DMPROJECT_PUBLIC_URL": "https://carpool.example"}),
            patch("app.mapping.urlopen", side_effect=OSError("offline")),
            patch("app.mapping.wait_for_turn"),
            patch("app.services.example.draw_example_in_background"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self._clear_local_trips()
        self.addCleanup(self._clear_local_trips)
        app.middleware_stack = None  # fresh rate limits
        self.client = TestClient(app, base_url="https://carpool.example")

    def _clear_local_trips(self) -> None:
        for path in list(hosting._trips_dir().glob("*.db")):
            hosting._delete_local(path.stem)

    def export(self) -> dict:
        return self.client.get("/workspace/export").json()

    def test_a_new_visitor_starts_with_a_finished_plan(self) -> None:
        home = self.client.get("/").text
        self.assertIn("Link, Bologna", home)
        self.assertIn("See the plan", home)
        self.assertIn("Create your own plan", home)
        trip = self.export()
        example = json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(trip["plan"], example["plan"])
        self.assertEqual(trip["plan"]["best_result"]["plan_variant"], "meetup")
        self.assertFalse(trip["plan"]["roads_estimated"])
        self.assertEqual(len(trip["meetup_spots"]), len(example["meetup_spots"]))
        results = self.client.get("/plan?tab=results").text
        self.assertIn(escape(example["food_stop"]["name"]), results)
        self.assertNotIn("Undo last replace", results)

    def test_the_guest_page_in_the_tour_shows_a_ride(self) -> None:
        home = self.client.get("/").text
        path = home.split('href="/invite/')[1].split('"')[0].replace("&amp;", "&")
        guest = TestClient(app, base_url="https://carpool.example")
        page = guest.get(f"/invite/{path}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Autostazione, Modena", page.text)
        self.assertIn("Davide", page.text)

    def test_two_visitors_get_different_invite_links(self) -> None:
        other = TestClient(app, base_url="https://carpool.example")
        self.assertNotEqual(
            self.export()["invites"][0]["token"], other.get("/workspace/export").json()["invites"][0]["token"]
        )

    def test_the_example_can_be_changed_and_planned_again(self) -> None:
        people = self.export()["workspace"]["participants"]
        self.client.post(f"/participants/{people[0]['id']}/delete")
        self.assertIsNone(self.export()["plan"])
        self.assertIn("Run the plan again", self.client.get("/").text)
        self.client.post("/optimization")
        self.assertEqual(len(self.export()["plan"]["participants"]), len(people) - 1)
        self.assertIn("See the plan", self.client.get("/").text)

    def test_your_own_plan_starts_empty(self) -> None:
        self.client.get("/")
        answer = self.client.post("/example/leave")
        self.assertIn("Your own trip is ready", answer.text)
        trip = self.export()
        self.assertEqual(trip["workspace"]["participants"], [])
        self.assertIsNone(trip["workspace"]["destination"])
        for key in ("invites", "destinations", "meetup_spots"):
            self.assertEqual(trip[key], [], key)
        self.assertIsNone(trip["food_stop"])
        self.assertNotIn("Create your own plan", self.client.get("/").text)
        # A second press, for example from an old tab, must not touch the visitor's own trip.
        self.client.post("/destination", data={"name": "Arena", "latitude": "44.49", "longitude": "11.34"})
        self.client.post("/example/leave")
        self.assertEqual(self.export()["workspace"]["destination"]["name"], "Arena")

    def test_a_trip_file_replaces_the_example_completely(self) -> None:
        mine = {"workspace": {"participants": [], "destination": {"name": "Arena", "latitude": 44.49, "longitude": 11.34}}}
        self.client.post("/workspace/import", files={"backup_file": json.dumps(mine).encode()})
        trip = self.export()
        self.assertEqual(trip["workspace"]["destination"]["name"], "Arena")
        self.assertEqual((trip["invites"], trip["meetup_spots"]), ([], []))
        self.assertNotIn("Example trip", self.client.get("/").text)

    def test_opening_the_example_again_keeps_your_own_things(self) -> None:
        self.client.post("/example/leave")
        self.client.post("/destination", data={"name": "Arena", "latitude": "44.49", "longitude": "11.34"})
        self.client.post("/meetup-spots", data={"name": "My car park", "latitude": "44.5", "longitude": "11.3"})
        for _ in range(2):
            self.client.post("/sample")
        self.assertEqual(len(self.export()["invites"]), 1)
        self.client.post("/example/leave")
        self.client.post("/workspace/restore-backup")
        self.assertEqual(self.export()["workspace"]["destination"]["name"], "Arena")
        self.assertEqual([spot["name"] for spot in self.export()["meetup_spots"]], ["My car park"])


if __name__ == "__main__":
    unittest.main()
