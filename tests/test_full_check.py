"""Faults found in the full check of 24 December 2026: each one lost data, broke a page or misled people."""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

TEST_DATA_DIR = Path(__file__).resolve().parent / ".tmp-db"
TEST_DATA_DIR.mkdir(exist_ok=True)
os.environ["DMPROJECT_DATA_DIR"] = str(TEST_DATA_DIR)

from fastapi.testclient import TestClient

from app import mapping
from app.database import execute, init_db
from app.main import app
from app.services import clear_all_data, list_participants, list_trip_invites
from app.services.rides import current_plan
from app.services.participants import import_participants_csv
from core.models import Location

STOPS = [Location("A", 44.5, 11.0), Location("B", 44.6, 11.1)]


def _no_network(*_args, **_kwargs):
    raise OSError("no network in tests")


class FullCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        init_db()
        for table in ("trip_responses", "trip_invites", "trip_history", "app_settings"):
            execute(f"DELETE FROM {table}")
        clear_all_data()
        mapping._ROUTE_MATRIX_CACHE.clear()
        mapping._ROUTE_PREVIEW_CACHE.clear()
        patcher = patch("app.mapping.urlopen", side_effect=_no_network)
        self.road_service = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def _trip(self, arrival: str = "20:00") -> None:
        self.client.post(
            "/destination",
            data={"name": "Hall", "latitude": "44.60", "longitude": "11.00", "target_arrival_time": arrival},
        )
        self.client.post(
            "/participants",
            data={
                "name": "Ann", "latitude": "44.0", "longitude": "11.0", "has_car": "true",
                "total_seats": "5", "fuel_type": "gasoline",
            },
        )
        self.client.post("/participants", data={"name": "Bob", "latitude": "44.3", "longitude": "11.0"})

    def test_arrival_after_midnight_leaves_the_evening_before(self) -> None:
        self._trip(arrival="00:30")
        self.client.post("/optimization")
        car = current_plan()["best_result"]["assignments"][0]
        self.assertEqual(car["destination_arrival_time"], "00:30")
        self.assertRegex(car["outbound_departure_time"], r"^2\d:\d\d \(-1d\)$")

    def test_guessed_roads_are_announced(self) -> None:
        self._trip()
        self.client.post("/optimization")
        for page in ("/plan?tab=results", "/share"):
            self.assertIn("The road service did not answer", self.client.get(page).text)

    def test_guessed_roads_are_replaced_once_the_service_is_back(self) -> None:
        self.assertTrue(mapping.build_route_matrix(STOPS)["estimated"])
        mapping.build_route_matrix(STOPS)
        self.assertEqual(self.road_service.call_count, 1)  # a guess stands in for a moment
        with patch("app.mapping.monotonic", return_value=mapping.monotonic() + mapping.ESTIMATE_SECONDS + 1):
            mapping.build_route_matrix(STOPS)
        self.assertEqual(self.road_service.call_count, 2)

    def test_damaged_trip_file_changes_nothing(self) -> None:
        self._trip()
        good = json.loads(self.client.get("/workspace/export").text)
        for damage in ({"name": "Cid"}, {"name": "Cid", "latitude": 900, "longitude": 11}):
            good["workspace"]["participants"] = [damage]
            response = self.client.post(
                "/workspace/import", files={"backup_file": ("trip.json", json.dumps(good), "application/json")}
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("nothing was changed", response.text)
            self.assertEqual([person["name"] for person in list_participants()], ["Ann", "Bob"])

    def test_guest_cannot_send_a_point_off_the_map(self) -> None:
        self._trip()
        self.client.post("/invites", data={"trip_name": "Party"})
        link = f"/invite/{list_trip_invites()[0]['token']}"
        for latitude in ("nan", "inf", "500"):
            response = self.client.post(link, data={"name": "Cid", "latitude": latitude, "longitude": "11"})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(list_trip_invites()[0]["response_count"], 0)

    def test_empty_fields_do_not_read_none(self) -> None:
        self._trip()
        person = list_participants()[0]
        self.assertNotIn('value="None"', self.client.get(f"/participants/{person['id']}/edit").text)
        self.client.post("/invites", data={"trip_name": "Party"})
        link = f"/invite/{list_trip_invites()[0]['token']}"
        page = self.client.post(link, data={"name": "Cid", "latitude": "44.2", "longitude": "11"})
        edit = re.search(r'href="(/invite/[^"]*response_token=[^"]+)"', page.text)[1]
        self.assertNotIn('value="None"', self.client.get(edit).text)

    def test_language_switch_works_on_a_failed_form_and_stays_on_this_site(self) -> None:
        page = self.client.post("/participants/paste", data={"people": "x"}).text
        target = re.search(r'name="redirect_to" value="([^"]*)"', page)[1]
        self.assertEqual(self.client.post("/language", data={"language": "en", "redirect_to": target}).status_code, 200)
        away = self.client.post(
            "/language", data={"language": "en", "redirect_to": "//example.org"}, follow_redirects=False
        )
        self.assertEqual(away.headers["location"], "/")

    def test_hosted_csv_respects_the_people_limit(self) -> None:
        rows = "\n".join(f"p{number},44.{number},11" for number in range(41))
        with patch("app.services.participants.is_hosted", return_value=True), self.assertRaisesRegex(ValueError, "full"):
            import_participants_csv(f"name,latitude,longitude\n{rows}")
        self.assertEqual(list_participants(), [])


if __name__ == "__main__":
    unittest.main()
