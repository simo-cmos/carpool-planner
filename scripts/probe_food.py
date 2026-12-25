"""Temporary: which query shapes do the food servers answer?"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import pois
route = [[44.6462 - i * .0117, 10.9252 + i * .0333] for i in range(13)]
line = ",".join(f"{a:.4f},{b:.4f}" for a, b in route)
box = "(44.45,10.88,44.70,11.40)"
q = {
    "tiny": '[out:json][timeout:25];node(44.49,11.33,44.50,11.35)["amenity"="cafe"];out 5;',
    "current": pois._build_query([route], 3.0),
    "around-amenity": f'[out:json][timeout:25];(nwr(around:3000,{line})["amenity"~"^(fast_food|restaurant|cafe)$"];nwr(around:3000,{line})["highway"="services"];);out center tags;',
    "box-amenity": f'[out:json][timeout:25];(nwr["amenity"~"^(fast_food|restaurant|cafe)$"]{box};nwr["highway"="services"]{box};);out center tags;',
    "box-equal": f'[out:json][timeout:25];(nwr["amenity"="fast_food"]{box};nwr["amenity"="restaurant"]{box};nwr["amenity"="cafe"]{box};nwr["highway"="services"]{box};);out center tags;',
}
def ask(server):
    out = []
    for name, query in q.items():
        t = time.monotonic()
        try:
            with urlopen(Request(server, data=urlencode({"data": query}).encode(), headers={"User-Agent": pois.user_agent()}), timeout=35) as r:
                body = r.read()
            d = json.loads(body); res = f"{len(d['elements'])} places {len(body)//1000} kB remark={d.get('remark')}"
        except Exception as e:
            res = repr(e) + str(getattr(e, "headers", "") or "")[:300].replace("\n", " ")
        out.append(f"PROBE {server.split('/')[2]} {name}: {res} {time.monotonic()-t:.1f}s")
        time.sleep(2)
    return out
for lines in ThreadPoolExecutor(4).map(ask, ["https://ovp.dresel.systems/api/interpreter", "https://overpass.private.coffee/api/interpreter"]):
    print("\n".join(lines), flush=True)
