"""Make app/food_places.csv.gz, the app's own copy of the food places in Italy.

The free servers that answer such questions are often too busy, and refuse some hosting
providers. The workflow "Food places" runs this on an OpenStreetMap extract:

    osmium tags-filter italy-latest.osm.pbf nwr/amenity=cafe,restaurant,fast_food nwr/highway=services -o food.osm.pbf
    osmium export food.osm.pbf -f geojsonseq -o food.geojsonseq
    python scripts/build_food_places.py food.geojsonseq

Data © OpenStreetMap contributors, ODbL: https://www.openstreetmap.org/copyright
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.pois import FOOD_PLACES_FILE, classify_food  # noqa: E402


def _middle(coordinates: list) -> tuple[float, float]:
    """Centre of the box around a point, line or area, as latitude and longitude."""
    points, waiting = [], [coordinates]
    while waiting:
        item = waiting.pop()
        if isinstance(item[0], (int, float)):
            points.append(item)
        else:
            waiting.extend(item)
    longitudes, latitudes = zip(*(point[:2] for point in points))
    return (min(latitudes) + max(latitudes)) / 2, (min(longitudes) + max(longitudes)) / 2


def main(source: str) -> None:
    places = set()
    with open(source, encoding="utf-8") as lines:
        for line in lines:
            feature = json.loads(line.strip("\x1e\n"))
            tags = feature["properties"]
            kind = classify_food(tags)
            if kind is None:
                continue
            latitude, longitude = _middle(feature["geometry"]["coordinates"])
            name = " ".join((tags.get("name") or tags.get("brand") or "").split())
            hours = " ".join((tags.get("opening_hours") or "").split())
            places.add((f"{latitude:.4f}", f"{longitude:.4f}", kind, name, hours))
    text = io.StringIO()
    # Sorted, so places in one area are next to each other and a refresh changes little.
    csv.writer(text, lineterminator="\n").writerows(sorted(places))
    FOOD_PLACES_FILE.write_bytes(gzip.compress(text.getvalue().encode("utf-8"), 9, mtime=0))
    print(f"{len(places)} places, {FOOD_PLACES_FILE.stat().st_size // 1024} kB")


if __name__ == "__main__":
    main(sys.argv[1])
