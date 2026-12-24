"""Temporary: compare today's food search with what the map data holds on real routes."""
import json, sys, time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import pois
from app.hosting import user_agent
from app.mapping import build_route_preview
from core.models import Location as L
ROUTES = {
    "modena-bologna": [L("", 44.6462, 10.9252), L("", 44.5055, 11.3247)],
    "reggio-sassuolo-bologna": [L("", 44.7009, 10.6297), L("", 44.5416, 10.7844), L("", 44.5055, 11.3247)],
    "milano-firenze": [L("", 45.4642, 9.19), L("", 43.7696, 11.2558)],
}
KEYS = ("name", "amenity", "highway", "cuisine", "brand", "takeaway", "delivery", "opening_hours", "operator")
for name, stops in ROUTES.items():
    route = build_route_preview(stops)["geometry"]
    print("ROUTE", name, len(route), flush=True)
    for mode in ("pizza", "kebab", "all"):
        start = time.time()
        try:
            found = len(pois.find_food_along_route(route, mode))
        except Exception as error:
            found = f"failed: {error}"
        print("OLD", name, mode, found, f"{time.time()-start:.1f}s", flush=True)
        time.sleep(8)
    thin = route[:: max(1, len(route) // 120)] + [route[-1]]
    line = ",".join(f"{a:.4f},{b:.4f}" for a, b in thin)
    query = f'''[out:json][timeout:60];(nwr(around:3000,{line})[amenity~"^(fast_food|restaurant|cafe|bar|pub|ice_cream|food_court)$"];nwr(around:1500,{line})[highway~"^(services|rest_area)$"];);out center tags;'''
    for url in pois.OVERPASS_URLS * 2:
        start = time.time()
        try:
            request = Request(url, data=urlencode({"data": query}).encode(), headers={"User-Agent": user_agent()})
            items = json.loads(urlopen(request, timeout=80).read())["elements"]
        except Exception as error:
            print("NEW failed", url, error, flush=True); time.sleep(15); continue
        print("NEW", name, len(items), f"{time.time()-start:.1f}s", flush=True)
        for item in items:
            tags = item.get("tags", {})
            at = item.get("center", item)
            print("POI", name, json.dumps([round(at["lat"], 4), round(at["lon"], 4), round(pois._distance_to_polyline_km(at["lat"], at["lon"], thin), 2), {k: tags[k] for k in KEYS if k in tags}], ensure_ascii=False))
        break
    time.sleep(10)
