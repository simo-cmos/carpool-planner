"""Food points-of-interest helpers for route overlays."""

from __future__ import annotations

import csv
import gzip
import json
import logging
import re
from collections import OrderedDict
from functools import cache
from math import ceil, floor
from pathlib import Path
from time import sleep
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import numpy as np

from app import database
from app.hosting import is_hosted, user_agent, wait_for_turn
from core.logging_config import LOG_DEBUG


logger = logging.getLogger(__name__)


# latitude, longitude, kind, name, opening hours
Place = tuple[float, float, str, str, str | None]


class FoodLookupUnavailable(RuntimeError):
    """Raised when no food server answered, as opposed to a genuine empty result."""


OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
# These free servers answer in two or three seconds. When busy they refuse at once or hang, and
# often take the same question moments later. So: little time for each, and a second round.
_ANSWER_SECONDS = 6
_ROUNDS = 2
_PAUSE_SECONDS = 2
_FOOD_CACHE_LIMIT = 20
# The app's own copy for Italy, made by scripts/build_food_places.py from OpenStreetMap (ODbL).
FOOD_PLACES_FILE = Path(__file__).resolve().parent / "food_places.csv.gz"
_food_overlay_cache: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()

# What the map data must say, in the name, brand, operator or cuisine, for a place to be of this kind.
# The first kind that fits wins, so chains come before the food they sell.
_KIND_WORDS = {
    "mcdonalds": "mcdonald",
    "burger_king": "burger king",
    "kfc": "kfc|kentucky fried",
    "kebab": "kebab|kebap|d[oö]ner",
    "piadina": "piadin",
    "pizza": "pizz",
    "burger": "burger",
    "cafe": "coffee|caff[eèé]",
}
FOOD_KINDS = (*_KIND_WORDS, "service_area")
_FALLBACK_NAMES = {
    "kebab": "Kebab",
    "piadina": "Piadineria",
    "pizza": "Pizzeria",
    "burger": "Burger",
    "cafe": "Café",
    "service_area": "Area di servizio",
}
# A lookup sends at most this many points per car, which keeps the free service quick.
_QUERY_POINTS = 60
_DISTANCE_POINTS = 300
# The map stays readable with this many places in each stretch of the route.
_STRETCHES = 30
_PLACES_PER_STRETCH = 4


def find_food_along_routes(
    routes: list[list[list[float]]], mode: str, max_distance_km: float = 3.0
) -> list[dict[str, Any]]:
    """Return places of one kind close to any of the routes, nearest first.

    In Italy they come from the app's own copy, elsewhere from a free server. One lookup covers every kind, so trying another kind on the same routes is instant.
    """
    routes = [route for route in routes if len(route) >= 2]
    LOG_DEBUG(f"finding food — mode={mode}, max_distance={max_distance_km}km, routes={len(routes)}")
    if not routes or mode not in {*FOOD_KINDS, "all"}:
        return []
    found = _food_overlay_cache.get(_cache_key(routes, max_distance_km))
    if found is None:
        found = _look_up_food(routes, max_distance_km)
        _remember(routes, max_distance_km, found)
    return found if mode == "all" else [place for place in found if place["kind"] == mode]


def question_for_browser(routes: list[list[list[float]]], max_distance_km: float = 3.0) -> str | None:
    """What the visitor's browser has to ask a food server first, or None if nothing.

    The food servers refuse many hosting providers, so the hosted site cannot ask for itself.
    """
    routes = [route for route in routes if len(route) >= 2]
    if not is_hosted() or not routes or _cache_key(routes, max_distance_km) in _food_overlay_cache:
        return None
    _known, covered = _own_places_near([_thin(route, _DISTANCE_POINTS) for route in routes])
    return None if covered else _build_query(routes, max_distance_km)


def remember_browser_answer(routes: list[list[list[float]]], elements: Any, max_distance_km: float = 3.0) -> None:
    """Keep what a visitor's browser found, for the same routes in the same trip only."""
    routes = [route for route in routes if len(route) >= 2]
    if routes:
        _remember(routes, max_distance_km, _look_up_food(routes, max_distance_km, _read_elements(elements)))


def _cache_key(routes: list[list[list[float]]], max_distance_km: float) -> str:
    # With the trip, because a browser's answer must never reach another visitor.
    trip = str(database.trip_database.get())
    return json.dumps([trip, round(max_distance_km, 2), [_thin(route, _DISTANCE_POINTS) for route in routes]])


def _remember(routes: list[list[list[float]]], max_distance_km: float, found: list[dict[str, Any]]) -> None:
    _food_overlay_cache[_cache_key(routes, max_distance_km)] = found
    while len(_food_overlay_cache) > _FOOD_CACHE_LIMIT:
        _food_overlay_cache.popitem(last=False)


def _look_up_food(
    routes: list[list[list[float]]], max_distance_km: float, from_browser: list[Place] | None = None
) -> list[dict[str, Any]]:
    """Find and measure every known place near the routes."""
    lines = [_thin(route, _DISTANCE_POINTS) for route in routes]
    known, covered = _own_places_near(lines)
    if from_browser is not None:
        known = [*known, *from_browser]
    elif not covered:
        try:
            known = [*known, *_read_elements(_ask_overpass(_build_query(routes, max_distance_km)))]
        except FoodLookupUnavailable:
            if not known:
                raise
            logger.warning("Food servers unavailable: showing only the places in the app's own copy")
    if not known:
        return []
    # By route, so that each place gets the route it is closest to.
    distances, positions = zip(*(_distances_to_line(known, line) for line in lines))
    nearest_route = np.argmin(distances, axis=0)
    points: dict[tuple[str, float, float], dict[str, Any]] = {}
    for index, (latitude, longitude, kind, name, opening_hours) in enumerate(known):
        route_index = int(nearest_route[index])
        distance_km = float(distances[route_index][index])
        if distance_km > max_distance_km:
            continue
        points.setdefault(
            (kind, round(latitude, 4), round(longitude, 4)),
            {
                "name": name or _FALLBACK_NAMES.get(kind, "Food"),
                "kind": kind,
                "latitude": latitude,
                "longitude": longitude,
                "distance_to_route_km": round(distance_km, 2),
                "opening_hours": opening_hours,
                "stretch": (route_index, int(positions[route_index][index] * _STRETCHES)),
            },
        )
    return sorted(points.values(), key=lambda point: (point["distance_to_route_km"], point["name"].lower()))


@cache
def _own_places() -> dict[tuple[int, int], list[str]]:
    """The rows of the app's own copy, by square of a tenth of a degree. Read once, parsed when needed."""
    squares: dict[tuple[int, int], list[str]] = {}
    if FOOD_PLACES_FILE.exists():
        with gzip.open(FOOD_PLACES_FILE, "rt", encoding="utf-8") as rows:
            for row in rows:
                latitude, longitude, _rest = row.split(",", 2)
                squares.setdefault((floor(float(latitude) * 10), floor(float(longitude) * 10)), []).append(row)
    return squares


def _own_places_near(lines: list[list[list[float]]]) -> tuple[list[Place], bool]:
    """Places of the own copy around the routes, and whether the copy covers all of each route."""
    squares = _own_places()
    crossed = set()
    for line in lines:
        for (lat1, lon1), (lat2, lon2) in zip(line, line[1:]):
            # Steps shorter than a square, so a long straight stretch skips none.
            steps = ceil(max(abs(lat2 - lat1), abs(lon2 - lon1)) * 20) or 1
            for step in range(steps + 1):
                share = step / steps
                crossed.add((floor((lat1 + (lat2 - lat1) * share) * 10), floor((lon1 + (lon2 - lon1) * share) * 10)))

    def around(square: tuple[int, int]) -> list[tuple[int, int]]:
        return [(square[0] + down, square[1] + right) for down in (-1, 0, 1) for right in (-1, 0, 1)]

    nearby = {square for middle in crossed for square in around(middle)}
    rows = [row for square in sorted(nearby) for row in squares.get(square, [])]
    places = [
        (float(latitude), float(longitude), kind, name, hours or None)
        for latitude, longitude, kind, name, hours in csv.reader(rows)
    ]
    return places, all(any(square in squares for square in around(middle)) for middle in crossed)


def _read_elements(elements: Any) -> list[Place]:
    """Read the answer of a food server, leaving out what is none of the kinds or makes no sense."""
    places = []
    for element in elements if isinstance(elements, list) else []:
        try:
            tags = {str(key): str(value)[:200] for key, value in (element.get("tags") or {}).items()}
            at = element.get("center") or element
            latitude, longitude = float(at["lat"]), float(at["lon"])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        kind = classify_food(tags)
        if kind is not None and abs(latitude) <= 90 and abs(longitude) <= 180:
            places.append((latitude, longitude, kind, tags.get("name") or tags.get("brand") or "", tags.get("opening_hours")))
    return places


def spread_along_route(places: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the nearest few places of every stretch, so one city does not bury the rest."""
    kept: list[dict[str, Any]] = []
    per_stretch: dict[Any, int] = {}
    for place in places:
        stretch = place["stretch"]
        per_stretch[stretch] = per_stretch.get(stretch, 0) + 1
        if per_stretch[stretch] <= _PLACES_PER_STRETCH:
            kept.append(place)
    return kept


def _thin(line: list[list[float]], limit: int) -> list[list[float]]:
    """Return at most `limit` points of a line, always with both ends."""
    step = max(1, -(-(len(line) - 1) // (limit - 1)))
    return [*line[:-1:step], line[-1]]


def _build_query(routes: list[list[list[float]]], max_distance_km: float) -> str:
    """Ask for every kind at once, and only near the road instead of in a box around it."""
    parts = []
    words = "|".join(_KIND_WORDS.values())
    for route in routes:
        line = ",".join(f"{latitude:.4f},{longitude:.4f}" for latitude, longitude in _thin(route, _QUERY_POINTS))
        near = f"(around:{round(max_distance_km * 1000)},{line})"
        parts.append(
            f'nwr{near}["amenity"~"^(fast_food|restaurant|cafe)$"][~"^(name|brand|operator|cuisine)$"~"{words}",i];'
            f'nwr{near}["amenity"="cafe"];'
            f'nwr{near}["highway"="services"];'
        )
    return f"[out:json][timeout:25];({''.join(parts)});out center tags;"


def _ask_overpass(query: str) -> list[dict[str, Any]]:
    """Send one query, trying the next server when one is busy."""
    if is_hosted():
        raise FoodLookupUnavailable("the visitor's browser asks instead")
    last_error: Exception | None = None
    for attempt in range(_ROUNDS * len(OVERPASS_URLS)):
        overpass_url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        if attempt and attempt % len(OVERPASS_URLS) == 0:
            sleep(_PAUSE_SECONDS)
        request = Request(
            overpass_url, data=urlencode({"data": query}).encode("utf-8"), headers={"User-Agent": user_agent()}
        )
        try:
            wait_for_turn("overpass")
            with urlopen(request, timeout=_ANSWER_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
            # A server that runs out of time still answers 200, with a remark and half the places.
            if "error" in str(payload.get("remark", "")):
                raise RuntimeError(payload["remark"])
            return payload.get("elements", [])
        except Exception as exc:
            last_error = exc
            logger.warning("Food lookup failed via %s: %s", overpass_url, exc)
    raise FoodLookupUnavailable(str(last_error))


def classify_food(tags: dict[str, str]) -> str | None:
    """Classify an OSM place into one of the supported kinds."""
    if tags.get("highway") == "services":
        return "service_area"
    text = " ".join(tags.get(key) or "" for key in ("name", "brand", "operator", "cuisine")).lower().replace("_", " ")
    for kind, words in _KIND_WORDS.items():
        if re.search(words, text):
            return kind
    return "cafe" if tags.get("amenity") == "cafe" else None


def _distances_to_line(places: list[Place], line: list[list[float]]) -> tuple[np.ndarray, np.ndarray]:
    """For each place, its distance in km to the line and how far along that is, from 0 to 1."""
    latitudes = np.array([place[0] for place in places])
    longitudes = np.array([place[1] for place in places])
    lon_factors = 111.32 * np.maximum(0.2, np.abs(np.cos(np.radians(latitudes))))
    best_squared, best_position = np.full(len(places), np.inf), np.zeros(len(places))
    # Everything is relative to the place, so the distance is just the length of (x, y).
    x1, y1 = (line[0][1] - longitudes) * lon_factors, (line[0][0] - latitudes) * 111.32
    for index in range(1, len(line)):
        x2, y2 = (line[index][1] - longitudes) * lon_factors, (line[index][0] - latitudes) * 111.32
        dx, dy = x2 - x1, y2 - y1
        length_squared = dx * dx + dy * dy
        share = np.clip(-(x1 * dx + y1 * dy) / np.where(length_squared, length_squared, 1), 0, 1)
        squared = (x1 + share * dx) ** 2 + (y1 + share * dy) ** 2
        closer = squared < best_squared
        best_squared[closer] = squared[closer]
        best_position[closer] = (index - 1 + share[closer]) / (len(line) - 1)
        x1, y1 = x2, y2
    return np.sqrt(best_squared), best_position


# --- Opening hours -----------------------------------------------------------------------------

_DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
_DAY = "(?:Mo|Tu|We|Th|Fr|Sa|Su|PH)"
_SPAN = r"\d{1,2}:\d\d\s*-\s*\d{1,2}:\d\d"
_RULE = re.compile(
    rf"(?P<days>{_DAY}(?:\s*-\s*{_DAY})?(?:\s*,\s*{_DAY}(?:\s*-\s*{_DAY})?)*)?\s*:?\s*"
    rf"(?P<times>{_SPAN}(?:\s*,\s*{_SPAN})*|off|closed|24/7)"
)


def _days_in(text: str | None) -> set[int]:
    """Days of a rule such as "Mo-Fr,Su", 0 for Monday. No days means every day."""
    if not text:
        return set(range(7))
    days: set[int] = set()
    for part in re.split(r"\s*,\s*", text):
        ends = [day for day in re.split(r"\s*-\s*", part) if day in _DAYS]  # public holidays are not a weekday
        if ends:
            first, last = _DAYS.index(ends[0]), _DAYS.index(ends[-1])
            days |= {(first + step) % 7 for step in range((last - first) % 7 + 1)}
    return days


def days_open(opening_hours: str | None, start_min: float, end_min: float) -> set[int] | None:
    """Weekdays (0 is Monday) on which a place is open for the whole visit, or None if unknown.

    Covers the everyday part of https://wiki.openstreetmap.org/wiki/Key:opening_hours. Anything
    else, such as seasons, counts as unknown rather than guessed.
    """
    if not opening_hours:
        return None
    week: dict[int, list[tuple[int, int]]] = {}
    position = 0
    for rule in _RULE.finditer(opening_hours):
        gap = opening_hours[position:rule.start()]
        if gap.strip(" ;,"):
            return None
        position = rule.end()
        days = _days_in(rule["days"])
        spans = []
        if rule["times"] == "24/7":
            spans = [(0, 1440)]
        elif rule["times"] not in {"off", "closed"}:
            for span in re.findall(_SPAN, rule["times"]):
                opens, closes = (int(clock[:-3]) * 60 + int(clock[-2:]) for clock in re.split(r"\s*-\s*", span))
                spans.append((opens, closes if closes > opens else closes + 1440))
        for day in days:
            # After ";" a rule replaces earlier ones for its days; after "," it adds to them.
            week[day] = [*week.get(day, []), *spans] if "," in gap else spans
    if not position or opening_hours[position:].strip(" ;,"):
        return None
    if not any(week.values()):
        return None  # only says when it is closed
    shift = -(start_min // 1440) * 1440
    start, end = start_min + shift, end_min + shift
    return {
        day
        for day in range(7)
        if any(opens <= start and end <= closes for opens, closes in week.get(day, []))
        or any(opens <= start + 1440 and end + 1440 <= closes for opens, closes in week.get((day - 1) % 7, []))
    }
