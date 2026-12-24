"""Organizers can close an invite and delete a guest's reply."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

TEST_DATA_DIR = Path(__file__).resolve().parent / ".tmp-db"
TEST_DATA_DIR.mkdir(exist_ok=True)
os.environ["DMPROJECT_DATA_DIR"] = str(TEST_DATA_DIR)

from fastapi.testclient import TestClient

from app.database import execute, init_db
from app.main import app
from app.services import clear_all_data, get_current_dataset_context, list_participants, list_trip_invites, list_trip_responses


class CloseInviteTests(unittest.TestCase):
    def setUp(self) -> None:
        init_db()
        for table in ("trip_responses", "trip_invites", "trip_history", "app_settings"):
            execute(f"DELETE FROM {table}")
        clear_all_data()
        self.client = TestClient(app)
        self.client.post("/destination", data={"name": "Hall", "latitude": "44.60", "longitude": "11.00"})
        self.client.post("/invites", data={"trip_name": "Party"})
        self.invite = list_trip_invites()[0]
        self.link = f"/invite/{self.invite['token']}"
        self.admin = f"/invites/{self.invite['id']}"

    def _reply(self, name: str, **extra: str):
        return self.client.post(self.link, data={"name": name, "latitude": "44.2", "longitude": "11"} | extra)

    def _replies(self) -> list[dict]:
        return list_trip_responses(self.invite["id"])

    def test_closed_invite_takes_no_replies_but_keeps_the_guest_page(self) -> None:
        self._reply("Ann")
        token = self._replies()[0]["response_token"]
        self.client.post(f"{self.admin}/close")
        form = self.client.get(self.link)
        self.assertEqual(form.status_code, 200)
        self.assertIn("This invite is closed", form.text)
        self.assertIn('id="earlier-reply"', form.text)
        self.assertNotIn('id="guest-invite-form"', form.text)
        for refused in (self._reply("Bob"), self._reply("Eve", response_token=token)):
            self.assertEqual(refused.status_code, 400)
            self.assertIn("This invite is closed", refused.text)
        self.assertEqual([reply["name"] for reply in self._replies()], ["Ann"])
        ride = self.client.get(f"{self.link}/preview?response_token={token}")
        self.assertEqual(ride.status_code, 200)
        self.assertNotIn("Edit my details", ride.text)

        self.client.post(f"{self.admin}/reopen")
        self._reply("Bob")
        self.assertEqual(len(self._replies()), 2)

    def test_replies_waiting_in_a_closed_invite_are_still_counted(self) -> None:
        self._reply("Ann")
        self.client.post(f"{self.admin}/close")
        self.assertIn("km-marker-pending", self.client.get("/").text)
        self.client.post(f"{self.admin}/import-all")
        self.assertEqual([person["name"] for person in list_participants()], ["Ann"])

    def test_deleted_reply_is_gone_and_the_guest_is_told(self) -> None:
        self._reply("Ann")
        self._reply("Bob")
        ann = self._replies()[0]
        self.client.post(f"{self.admin}/responses/{ann['id']}/delete")
        self.assertEqual([reply["name"] for reply in self._replies()], ["Bob"])
        page = self.client.get(f"{self.link}/preview?response_token={ann['response_token']}")
        self.assertEqual(page.status_code, 404)
        self.assertIn("Your earlier reply is no longer here", page.text)
        self.assertIn("localStorage.removeItem", page.text)
        self.assertIn('id="guest-invite-form"', page.text)

    def test_deleting_an_imported_reply_keeps_the_person_and_stays_in_sync(self) -> None:
        self._reply("Ann")
        self._reply("Bob")
        self.client.post(f"{self.admin}/use-as-workspace")
        self.client.post(f"{self.admin}/responses/{self._replies()[0]['id']}/delete")
        self.assertEqual([person["name"] for person in list_participants()], ["Ann", "Bob"])
        self.assertEqual(get_current_dataset_context()["response_count"], 1)
        self.assertNotIn("New guest updates available", self.client.get("/plan?tab=people").text)

    def test_a_reply_can_only_be_deleted_through_its_own_invite(self) -> None:
        self._reply("Ann")
        self.client.post("/invites", data={"trip_name": "Other"})
        other = next(invite for invite in list_trip_invites() if invite["trip_name"] == "Other")
        reply = self._replies()[0]
        self.assertEqual(self.client.post(f"/invites/{other['id']}/responses/{reply['id']}/delete").status_code, 404)
        self.assertEqual(self.client.post("/invites/9999/close").status_code, 404)
        self.assertEqual(len(self._replies()), 1)

    def test_guest_name_is_safe_inside_the_question(self) -> None:
        self._reply('"><script>x</script>')
        page = self.client.get(self.admin).text
        self.assertNotIn("<script>x", page)
        self.assertTrue(re.search(r'data-confirm="Delete the reply from [^"]*&lt;script&gt;', page))


if __name__ == "__main__":
    unittest.main()
