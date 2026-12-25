"""Food points-of-interest helpers for route overlays."""

from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from math import cos, inf, radians
from pathlib import Path
from time import sleep
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.hosting import user_agent, wait_for_turn
from core.logging_config import LOG_DEBUG


logger = logging.getLogger(__name__)


class FoodLookupUnavailable(RuntimeError):
    """Raised when every Overpass mirror fails, as opposed to a genuine empty result."""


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
_FOOD_CACHE_LIMIT = 12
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

    One lookup covers every kind, so trying another kind on the same routes is instant.
    """
    routes = [route for route in routes if len(route) >= 2]
    LOG_DEBUG(f"finding food — mode={mode}, max_distance={max_distance_km}km, routes={len(routes)}")
    if not routes or mode not in {*FOOD_KINDS, "all"}:
        return []
    lines = [_thin(route, _DISTANCE_POINTS) for route in routes]
    cache_key = json.dumps([round(max_distance_km, 2), lines])
    found = _food_overlay_cache.get(cache_key)
    if found is None:
        found = _look_up_food(routes, lines, max_distance_km)
        _food_overlay_cache[cache_key] = found
        while len(_food_overlay_cache) > _FOOD_CACHE_LIMIT:
            _food_overlay_cache.popitem(last=False)
    _food_overlay_cache.move_to_end(cache_key)
    return found if mode == "all" else [place for place in found if place["kind"] == mode]


def _look_up_food(
    routes: list[list[list[float]]], lines: list[list[list[float]]], max_distance_km: float
) -> list[dict[str, Any]]:
    """Fetch, classify and measure every known place near the routes."""
    points: dict[tuple[str, float, float], dict[str, Any]] = {}
    for element in _ask_overpass(_build_query(routes, max_distance_km)):
        tags = element.get("tags") or {}
        at = element.get("center") or element
        kind = classify_food(tags)
        if at.get("lat") is None or at.get("lon") is None or kind is None:
            continue
        latitude, longitude = float(at["lat"]), float(at["lon"])
        distance_km, route_index, position = min(
            (distance, index, along)
            for index, line in enumerate(lines)
            for distance, along in [_nearest_on_line(latitude, longitude, line)]
        )
        if distance_km > max_distance_km:
            continue
        points.setdefault(
            (kind, round(latitude, 4), round(longitude, 4)),
            {
                "name": tags.get("name") or tags.get("brand") or _FALLBACK_NAMES.get(kind, "Food"),
                "kind": kind,
                "latitude": latitude,
                "longitude": longitude,
                "distance_to_route_km": round(distance_km, 2),
                "opening_hours": tags.get("opening_hours"),
                "stretch": (route_index, int(position * _STRETCHES)),
            },
        )
    return sorted(points.values(), key=lambda point: (point["distance_to_route_km"], point["name"].lower()))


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


def _nearest_on_line(lat: float, lon: float, line: list[list[float]]) -> tuple[float, float]:
    """Distance in km from a point to a line, and how far along the line that is, from 0 to 1."""
    lat_factor = 111.32
    lon_factor = 111.32 * max(0.2, abs(cos(radians(lat))))
    best_squared, best_position = inf, 0.0
    # Everything is relative to the point, so the distance is just the length of (x, y).
    x1, y1 = (line[0][1] - lon) * lon_factor, (line[0][0] - lat) * lat_factor
    for index in range(1, len(line)):
        x2, y2 = (line[index][1] - lon) * lon_factor, (line[index][0] - lat) * lat_factor
        dx, dy = x2 - x1, y2 - y1
        length_squared = dx * dx + dy * dy
        share = max(0.0, min(1.0, -(x1 * dx + y1 * dy) / length_squared)) if length_squared else 0.0
        squared = (x1 + share * dx) ** 2 + (y1 + share * dy) ** 2
        if squared < best_squared:
            best_squared, best_position = squared, (index - 1 + share) / (len(line) - 1)
        x1, y1 = x2, y2
    return best_squared**0.5, best_position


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
