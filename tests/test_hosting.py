"""Hosted mode: visitors must never reach each other's trips, and trips must expire."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

TEST_DATA_DIR = Path(__file__).resolve().parent / ".tmp-db"
TEST_DATA_DIR.mkdir(exist_ok=True)
os.environ["DMPROJECT_DATA_DIR"] = str(TEST_DATA_DIR)

from app import database, geocoding, hosting
from app.main import app

DESTINATION = {"name": "Arena", "latitude": "44.49", "longitude": "11.34"}


def person(name: str, *, driver: bool = False, latitude: float = 44.6) -> dict[str, str]:
    data = {"name": name, "location_name": f"{name} home", "latitude": str(latitude), "longitude": "11.2"}
    return data | ({"has_car": "true", "fuel_type": "gasoline", "total_seats": "4"} if driver else {})


class FakeStore(BaseHTTPRequestHandler):
    """Stands in for deploy/trip-store."""

    trips: dict[str, bytes] = {}
    status = 0

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.send_response(self.status or status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        body = self.trips.get(self.path)
        self._answer(200 if body else 404, body or b"")

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self.status:
            self.trips[self.path] = body
        self._answer(204)

    def log_message(self, *_args) -> None:
        pass


class HostedModeTests(unittest.TestCase):
    def setUp(self) -> None:
        database.init_db()  # the database file of an earlier run may miss new columns
        environment = patch.dict(os.environ, {"DMPROJECT_HOSTED": "1", "DMPROJECT_PUBLIC_URL": "https://carpool.example"})
        environment.start()
        self.addCleanup(environment.stop)
        for patcher in (
            patch("app.mapping.urlopen", side_effect=OSError("offline")),
            patch("app.main.urlopen", side_effect=OSError("offline")),
            patch("app.hosting.wait_for_turn"),
            patch("app.hosting._open_example"),  # tests/test_example.py covers it
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for module in ("mapping", "geocoding", "pois"):
            patcher = patch(f"app.{module}.wait_for_turn")
            patcher.start()
            self.addCleanup(patcher.stop)
        self._clear_local_trips()
        self.addCleanup(self._clear_local_trips)
        app.middleware_stack = None  # fresh rate limits

    def _clear_local_trips(self) -> None:
        for path in list(hosting._trips_dir().glob("*.db")):
            hosting._delete_local(path.stem)

    def visitor(self) -> TestClient:
        return TestClient(app, base_url="https://carpool.example")

    def people(self, client: TestClient) -> list[str]:
        return [entry["name"] for entry in client.get("/workspace/export").json()["workspace"]["participants"]]

    def invite_path(self, client: TestClient) -> str:
        client.post("/destination", data=DESTINATION)
        client.post("/invites", data={"trip_name": "Concert"})
        return "/invite/" + client.get("/workspace/export").json()["invites"][0]["token"]

    def _expire_all(self) -> None:
        FakeStore.trips.clear()  # the real store drops its copy with a timer
        for path in hosting._trips_dir().glob("*.db"):
            with hosting._using_trip(path.stem):
                database.set_setting(hosting.LAST_CHANGE_SETTING, time.time() - 25 * 3600)

    def test_visitors_have_separate_trips(self) -> None:
        first, second = self.visitor(), self.visitor()
        first.post("/participants", data=person("Ada"))
        second.post("/participants", data=person("Bruno"))
        self.assertEqual(self.people(first), ["Ada"])
        self.assertEqual(self.people(second), ["Bruno"])

    def test_the_trip_id_in_a_guest_link_does_not_open_the_trip(self) -> None:
        organizer = self.visitor()
        path = self.invite_path(organizer)
        organizer.post("/participants", data=person("Ada"))
        stranger = self.visitor()
        stranger.cookies.set(hosting.TRIP_COOKIE_NAME, path.split("/")[2].split("-")[0])
        self.assertEqual(self.people(stranger), [])

    def test_a_guest_reply_reaches_the_organizer_only(self) -> None:
        organizer, guest = self.visitor(), self.visitor()
        path = self.invite_path(organizer)
        self.assertEqual(guest.get(path).status_code, 200)
        self.assertEqual(guest.post(path, data=person("Gina"), follow_redirects=False).status_code, 303)
        self.assertNotIn(hosting.TRIP_COOKIE_NAME, guest.cookies)
        self.assertIn("Gina", organizer.get("/invites/1").text)
        self.assertEqual(guest.get("/workspace/export").json()["invites"], [])

    def test_guest_links_use_the_public_address(self) -> None:
        organizer = self.visitor()
        path = self.invite_path(organizer)
        page = organizer.get("/share").text
        self.assertIn(f"https://carpool.example{path}", page)
        self.assertNotIn("start-tunnel", page)

    def test_unknown_guest_links_are_not_found(self) -> None:
        for token in ("nope", "0" * 20 + "-abc", "../../etc"):
            self.assertEqual(self.visitor().get(f"/invite/{token}").status_code, 404)

    def test_passwords_and_public_addresses_cannot_be_set(self) -> None:
        client = self.visitor()
        for path in ("/settings/security", "/settings/public-share-url", "/settings/public-share-url/guest", "/login"):
            self.assertEqual(client.post(path, data={"new_password": "longenough"}).status_code, 404)

    def test_an_expired_trip_and_its_guest_link_are_gone(self) -> None:
        organizer = self.visitor()
        path = self.invite_path(organizer)
        self._expire_all()
        self.assertEqual(self.visitor().get(path).status_code, 404)
        self.assertEqual(organizer.get("/workspace/export").json()["invites"], [])

    def test_the_sweep_deletes_expired_files_and_keeps_current_ones(self) -> None:
        self.visitor().post("/participants", data=person("Ada"))
        self._expire_all()
        self.visitor().post("/participants", data=person("Bruno"))
        hosting.sweep()
        self.assertEqual(len(list(hosting._trips_dir().glob("*.db"))), 1)

    def test_viewing_does_not_extend_a_trip_but_changing_does(self) -> None:
        client = self.visitor()
        client.post("/participants", data=person("Ada"))
        trip_id = next(hosting._trips_dir().glob("*.db")).stem
        with hosting._using_trip(trip_id):
            database.set_setting(hosting.LAST_CHANGE_SETTING, 0.0)
        with patch.dict(os.environ, {"DMPROJECT_TRIP_TTL_HOURS": "1000000"}):
            client.get("/plan")
            with hosting._using_trip(trip_id):
                self.assertEqual(database.get_setting(hosting.LAST_CHANGE_SETTING), 0.0)
            client.post("/participants", data=person("Bruno"))
            with hosting._using_trip(trip_id):
                self.assertGreater(database.get_setting(hosting.LAST_CHANGE_SETTING), time.time() - 60)

    def test_limits(self) -> None:
        client = self.visitor()
        self.assertEqual(client.post("/workspace/import", files={"backup_file": b"x" * 1_100_000}).status_code, 413)
        chunks = (b"x" * 100_000 for _ in range(12))
        # Without a length header the parser stops at the limit and reports a bad request.
        answer = client.post("/workspace/import", content=chunks, headers={"content-type": "multipart/form-data; boundary=x"})
        self.assertIn(answer.status_code, (400, 413))
        with patch.object(hosting, "MAX_PEOPLE_PER_TRIP", 1), patch("app.main.MAX_PEOPLE_PER_TRIP", 1):
            client.post("/participants", data=person("Ada"))
            self.assertEqual(client.post("/participants", data=person("Bruno")).status_code, 400)
        statuses = [client.post("/language", data={"language": "it"}, follow_redirects=False).status_code for _ in range(70)]
        self.assertIn(429, statuses)

    def test_pages_are_not_cached_and_the_cookie_is_protected(self) -> None:
        response = self.visitor().get("/")
        self.assertEqual(response.headers["cache-control"], "no-store")
        for flag in ("HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(flag, response.headers["set-cookie"])
        self.assertEqual(self.visitor().get("/privacy").status_code, 200)

    def test_backup_brings_back_rules_plan_invites_and_replies(self) -> None:
        organizer = self.visitor()
        path = self.invite_path(organizer)
        self.visitor().post(path, data=person("Gina"))
        for index, name in enumerate(("Ada", "Bruno", "Carla")):
            organizer.post("/participants", data=person(name, driver=name == "Ada", latitude=44.6 + index / 50))
        ids = {entry["name"]: entry["id"] for entry in organizer.get("/workspace/export").json()["workspace"]["participants"]}
        organizer.post("/pickup-rules", data={"before_participant_id": ids["Carla"], "after_participant_id": ids["Bruno"]})
        organizer.post("/optimization")
        backup = organizer.get("/workspace/export")
        self.assertIsNotNone(backup.json()["plan"])

        later = self.visitor()
        later.post("/participants", data=person("Zoe"))  # so the reloaded people get different ids
        answer = later.post("/workspace/import", files={"backup_file": backup.content}, follow_redirects=False)
        self.assertEqual(answer.status_code, 303)
        restored = later.get("/workspace/export").json()
        names = {entry["id"]: entry["name"] for entry in restored["workspace"]["participants"]}
        rule = restored["workspace"]["pickup_order_rules"][0]
        self.assertEqual((names[rule["before_id"]], names[rule["after_id"]]), ("Carla", "Bruno"))
        self.assertEqual(restored["plan"], backup.json()["plan"])
        self.assertEqual(restored["invites"][0]["responses"][0]["name"], "Gina")
        new_path = "/invite/" + restored["invites"][0]["token"]
        self.assertNotEqual(new_path, path)
        self.assertEqual(self.visitor().get(new_path).status_code, 200)

    def test_address_searches_are_remembered_outside_the_database(self) -> None:
        match = {"display_name": "Via Roma, Bologna", "lat": "44.49", "lon": "11.34", "address": {"road": "Via Roma", "house_number": "1", "city": "Bologna"}}
        geocoding._SUGGESTION_CACHE = hosting.MemoryCache()
        with patch("app.geocoding.wait_for_turn"), patch("app.geocoding.urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = json.dumps([match]).encode()
            for query in ("Via Roma", "via  roma"):
                results = self.visitor().get("/api/search-address", params={"query": query}).json()["results"]
                self.assertEqual(results[0]["label"], "Via Roma 1, Bologna")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(list(hosting._trips_dir().glob("*.db")), [])


class TripStoreTests(HostedModeTests):
    """Everything above again with the external store, plus what only it can do."""

    def setUp(self) -> None:
        FakeStore.trips = {}
        FakeStore.status = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeStore)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        super().setUp()
        os.environ["DMPROJECT_STORE_URL"] = f"http://127.0.0.1:{server.server_port}"

    def test_a_trip_survives_a_wiped_disk(self) -> None:
        organizer = self.visitor()
        path = self.invite_path(organizer)
        self._clear_local_trips()
        self.assertEqual(self.visitor().get(path).status_code, 200)
        self._clear_local_trips()
        self.assertEqual(len(organizer.get("/workspace/export").json()["invites"]), 1)

    def test_an_unreachable_store_never_replaces_a_trip_with_an_empty_one(self) -> None:
        organizer = self.visitor()
        organizer.post("/participants", data=person("Ada"))
        self._clear_local_trips()
        FakeStore.status = 500
        self.assertEqual(organizer.post("/participants", data=person("Bruno")).status_code, 503)
        FakeStore.status = 0
        self.assertEqual(self.people(organizer), ["Ada"])

    def test_a_failed_copy_is_retried(self) -> None:
        organizer = self.visitor()
        FakeStore.status = 500
        organizer.get("/healthz")
        FakeStore.status = 0
        organizer.get("/")
        FakeStore.status = 500
        organizer.post("/participants", data=person("Ada"))
        self.assertEqual(FakeStore.trips, {})
        FakeStore.status = 0
        hosting.sweep()
        self._clear_local_trips()
        self.assertEqual(self.people(organizer), ["Ada"])


if __name__ == "__main__":
    unittest.main()
