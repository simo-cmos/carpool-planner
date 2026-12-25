"""Finding food places near the road and reading their opening hours."""

from __future__ import annotations

import gzip
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from app import pois
from app.pois import FoodLookupUnavailable, days_open, find_food_along_routes, spread_along_route

EVERY_DAY = set(range(7))
NORTH_ROAD = [[44.0 + step / 100, 11.0] for step in range(101)]
EAST_ROAD = [[44.0, 12.0 + step / 100] for step in range(101)]


def _node(latitude: float, longitude: float, **tags: str) -> dict[str, object]:
    return {"type": "node", "lat": latitude, "lon": longitude, "tags": tags}


class FoodSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        pois._food_overlay_cache.clear()
        self.queries: list[str] = []
        self._use_own_copy("")
        for name in ("wait_for_turn", "sleep"):
            waiting = patch(f"app.pois.{name}")
            waiting.start()
            self.addCleanup(waiting.stop)

    def _use_own_copy(self, rows: str) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        copy = Path(folder.name) / "food.csv.gz"
        copy.write_bytes(gzip.compress(rows.encode()))
        chosen = patch("app.pois.FOOD_PLACES_FILE", copy)
        chosen.start()
        pois._own_places.cache_clear()
        self.addCleanup(pois._own_places.cache_clear)
        self.addCleanup(chosen.stop)

    def test_own_copy_answers_without_a_food_server(self) -> None:
        rows = [f"{44 + step / 10:.4f},11.0100,cafe,Bar {step},\n" for step in range(11)]
        self._use_own_copy("".join(rows) + '44.5000,11.0200,pizza,"Da ""Test"", Modena",Tu-Su 18:00-23:00\n')
        [pizza] = self._search([], "pizza")
        self.assertEqual((pizza["name"], pizza["opening_hours"]), ('Da "Test", Modena', "Tu-Su 18:00-23:00"))
        self.assertEqual(len(self._search([], "cafe")), 11)
        self.assertEqual(self.queries, [])

    def test_a_road_that_leaves_the_own_copy_asks_a_food_server_too(self) -> None:
        self._use_own_copy("44.0000,11.0100,cafe,Home bar,\n")
        abroad = _node(44.9, 11.01, amenity="cafe", name="Border bar")
        self.assertEqual(len(self._search([abroad], "cafe")), 2)
        self.assertEqual(len(self.queries), 1)
        pois._food_overlay_cache.clear()
        with patch("app.pois.urlopen", side_effect=OSError("504")):
            self.assertEqual([place["name"] for place in find_food_along_routes([NORTH_ROAD], "cafe")], ["Home bar"])

    def test_hosted_site_lets_the_browser_ask_outside_italy(self) -> None:
        self._use_own_copy("44.0000,11.0100,cafe,Home bar,\n")
        self.assertIsNone(pois.question_for_browser([NORTH_ROAD]))  # a local install asks for itself
        with patch.dict("os.environ", {"DMPROJECT_HOSTED": "1"}), patch("app.pois.urlopen") as asked:
            self.assertIn("around:3000", pois.question_for_browser([NORTH_ROAD]))
            bad = ["x", {"lat": "north", "lon": 1}, {"lat": 44.9, "lon": 11.0, "tags": "cafe"}, {"lat": 44.9}]
            pois.remember_browser_answer([NORTH_ROAD], [*bad, _node(44.9, 11.01, amenity="cafe", name="Border bar")])
            self.assertIsNone(pois.question_for_browser([NORTH_ROAD]))
            names = [place["name"] for place in find_food_along_routes([NORTH_ROAD], "cafe")]
            self.assertEqual(names, ["Border bar", "Home bar"])
            with patch.object(pois.database, "trip_database") as trip:  # another visitor
                trip.get.return_value = Path("other.db")
                self.assertIsNotNone(pois.question_for_browser([NORTH_ROAD]))
            with self.assertRaises(FoodLookupUnavailable):
                find_food_along_routes([EAST_ROAD], "cafe")
        asked.assert_not_called()

    def _search(self, places, mode: str, routes=None):
        def answer(request, timeout):
            self.queries.append(parse_qs(request.data.decode())["data"][0])
            return io.BytesIO(json.dumps({"elements": places}).encode())

        with patch("app.pois.urlopen", side_effect=answer):
            return find_food_along_routes(routes or [NORTH_ROAD], mode)

    def test_places_are_sorted_into_kinds(self) -> None:
        for tags, kind in (
            ({"brand": "McDonald's", "cuisine": "burger"}, "mcdonalds"),
            ({"name": "Burger King Modena"}, "burger_king"),
            ({"amenity": "restaurant", "cuisine": "pizza"}, "pizza"),
            ({"amenity": "restaurant", "cuisine": "regional;italian_pizza"}, "pizza"),
            ({"amenity": "fast_food", "name": "Istanbul Döner & Pizza"}, "kebab"),
            ({"amenity": "fast_food", "name": "La Piadineria"}, "piadina"),
            ({"amenity": "fast_food", "cuisine": "burger"}, "burger"),
            ({"amenity": "cafe"}, "cafe"),
            ({"highway": "services", "name": "Secchia Ovest"}, "service_area"),
            ({"amenity": "restaurant", "cuisine": "sushi"}, None),
        ):
            self.assertEqual(pois.classify_food(tags), kind, tags)

    def test_sit_down_pizzerias_near_the_road_are_found(self) -> None:
        found = self._search(
            [
                _node(44.5, 11.02, amenity="restaurant", name="Da Test", cuisine="pizza", opening_hours="24/7"),
                _node(44.5, 11.01, amenity="fast_food", name="Pizza Test"),
                _node(44.5, 11.50, amenity="restaurant", name="Far Pizza"),
                _node(44.5, 11.01, amenity="fast_food", name="Kebab Test"),
            ],
            "pizza",
        )
        self.assertEqual([place["name"] for place in found], ["Pizza Test", "Da Test"])
        self.assertAlmostEqual(found[0]["distance_to_route_km"], 0.8, delta=0.05)
        self.assertEqual(found[1]["opening_hours"], "24/7")

    def test_two_cars_do_not_create_a_road_between_them(self) -> None:
        between = _node(44.5, 11.5, amenity="fast_food", name="Between Pizza")
        self.assertEqual(self._search([between], "pizza", [NORTH_ROAD, EAST_ROAD]), [])

    def test_query_covers_every_car_and_stays_short(self) -> None:
        long_road = [[44.0 + step / 10_000, 11.0] for step in range(5000)]
        self._search([], "pizza", [long_road, EAST_ROAD])
        [query] = self.queries
        self.assertEqual(query.count("around:3000"), 6)
        self.assertLess(len(query), 8000)
        for wanted in ("pizz", "kebab", '"highway"="services"'):
            self.assertIn(wanted, query)

    def test_another_kind_on_the_same_road_needs_no_new_lookup(self) -> None:
        places = [_node(44.5, 11.0, amenity="cafe", name="Bar Test"), _node(44.6, 11.0, highway="services")]
        self.assertEqual(len(self._search(places, "cafe")), 1)
        self.assertEqual(self._search(places, "service_area")[0]["name"], "Area di servizio")
        self.assertEqual(len(self._search(places, "all")), 2)
        self.assertEqual(len(self.queries), 1)

    def test_busy_servers_are_asked_again(self) -> None:
        good = json.dumps({"elements": [_node(44.5, 11.0, amenity="cafe", name="Bar Test")]}).encode()
        half = json.dumps({"elements": [], "remark": "runtime error: Query timed out"}).encode()
        for refusals in ([OSError("504"), io.BytesIO(half)], [OSError("504")] * 5):
            pois._food_overlay_cache.clear()
            with patch("app.pois.urlopen", side_effect=[*refusals, io.BytesIO(good)]):
                self.assertEqual(len(find_food_along_routes([NORTH_ROAD], "cafe")), 1)
        pois._food_overlay_cache.clear()
        with patch("app.pois.urlopen", side_effect=OSError("504")) as asked, self.assertRaises(FoodLookupUnavailable):
            find_food_along_routes([NORTH_ROAD], "cafe")
        self.assertEqual(asked.call_count, 6)

    def test_map_keeps_places_along_the_whole_route(self) -> None:
        city = [_node(44.1 + n / 10_000, 11.0, amenity="cafe", name=f"City {n}") for n in range(50)]
        village = _node(44.9, 11.02, amenity="cafe", name="Village")
        shown = spread_along_route(self._search([*city, village], "cafe"))
        self.assertIn("Village", [place["name"] for place in shown])
        self.assertLess(len(shown), 10)


    def test_the_copy_in_the_repository_can_be_read(self) -> None:
        pois._own_places.cache_clear()
        real = Path(pois.__file__).with_name("food_places.csv.gz")
        with patch("app.pois.FOOD_PLACES_FILE", real):
            places, covered = pois._own_places_near([[[44.6462, 10.9252], [44.5055, 11.3247]]])
        self.assertTrue(covered)
        self.assertEqual({place[2] for place in places}, set(pois.FOOD_KINDS))


class OpeningHoursTests(unittest.TestCase):
    def _open(self, hours: str | None, start: str, minutes: int = 30) -> set[int] | None:
        hour, minute = map(int, start.split(":"))
        return days_open(hours, hour * 60 + minute, hour * 60 + minute + minutes)

    def test_everyday_patterns(self) -> None:
        for hours, start, expected in (
            ("24/7", "03:00", EVERY_DAY),
            ("Mo-Su 12:00-15:00,19:00-23:00", "20:00", EVERY_DAY),
            ("Mo-Su 12:00-15:00,19:00-23:00", "16:00", set()),
            ("12:00-15:00, 19:00-24:00", "23:30", EVERY_DAY),
            ("Tu-Su 19:00-23:00", "20:00", {1, 2, 3, 4, 5, 6}),
            ("Mo-Sa 06:00-21:00; Su 06:00-13:00", "20:00", {0, 1, 2, 3, 4, 5}),
            ("Mo-Su 19:00-23:00; Tu off", "20:00", {0, 2, 3, 4, 5, 6}),
            ("Mo-Fr 12:00-15:00, Mo-Su 19:00-23:00", "13:00", {0, 1, 2, 3, 4}),
            ("Fr-Mo 19:00-23:00", "20:00", {4, 5, 6, 0}),
            ("Mo,We,PH 19:00-23:00", "20:00", {0, 2}),
        ):
            self.assertEqual(self._open(hours, start), expected, (hours, start))

    def test_stop_must_fit_before_closing(self) -> None:
        self.assertEqual(self._open("Mo-Su 18:00-20:15", "20:00"), set())

    def test_opening_past_midnight(self) -> None:
        self.assertEqual(self._open("Sa 18:00-02:00", "23:45"), {5})
        self.assertEqual(self._open("Sa 18:00-02:00", "00:30"), {6})  # the night after Saturday
        self.assertEqual(days_open("Sa 18:00-02:00", -15, 15), {5})  # 23:45 the day before

    def test_anything_else_is_unknown_instead_of_guessed(self) -> None:
        for hours in (None, "", "Mo off", "Mar-Oct 12:00-23:00", "Mo-Su 18:00+", 'Mo-Sa 11:00-15:00 "su prenotazione"', "sunrise-sunset"):
            self.assertIsNone(self._open(hours, "20:00"), hours)


if __name__ == "__main__":
    unittest.main()
