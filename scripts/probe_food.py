"""Temporary: which query shapes do the food servers answer?"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import pois
from math import cos, floor, radians
def legs(*pts):
    out = []
    for (a, b), (c, d) in zip(pts, pts[1:]):
        out += [[a + (c - a) * i / 200, b + (d - b) * i / 200] for i in range(200)]
    return out
short = legs((44.6462, 10.9252), (44.5966, 11.0527), (44.5055, 11.3247))
long = legs((45.4642, 9.19), (45.05, 9.70), (44.80, 10.33), (44.65, 10.92), (44.50, 11.34), (44.06, 12.57))
def boxes(route, size, km=3.0):
    cells = set()
    for a, b in route:
        dy, dx = km / 111.3, km / 111.3 / cos(radians(a))
        for y in range(floor((a - dy) / size), floor((a + dy) / size) + 1):
            for x in range(floor((b - dx) / size), floor((b + dx) / size) + 1):
                cells.add((y, x))
    out = []
    for y, x in sorted(cells):
        if out and out[-1][0] == y and out[-1][2] == x: out[-1][2] = x + 1
        else: out.append([y, x, x + 1])
    return [f"({y*size:.2f},{a*size:.2f},{(y+1)*size:.2f},{b*size:.2f})" for y, a, b in out]
W = "|".join(pois._KIND_WORDS.values())
def every(bs): return "[out:json][timeout:25];(" + "".join(f'nwr["amenity"~"^(fast_food|restaurant|cafe)$"]{b};nwr["highway"="services"]{b};' for b in bs) + ");out center tags;"
def named(bs): return "[out:json][timeout:25];(" + "".join(f'nwr["amenity"="cafe"]{b};nwr["amenity"~"^(fast_food|restaurant)$"]["name"~"{W}",i]{b};nwr["amenity"~"^(fast_food|restaurant)$"]["cuisine"~"{W}",i]{b};nwr["highway"="services"]{b};' for b in bs) + ");out center tags;"
def sets(bs): return "[out:json][timeout:25];(" + "".join(f'nwr["amenity"~"^(fast_food|restaurant|cafe)$"]{b};' for b in bs) + ")->.a;(nwr.a[\"amenity\"=\"cafe\"];" + f'nwr.a["name"~"{W}",i];nwr.a["cuisine"~"{W}",i];' + "".join(f'nwr["highway"="services"]{b};' for b in bs) + ");out center tags;"
q = {}
for label, route in (("short", short), ("long", long)):
    for size in (0.05, 0.1):
        bs = boxes(route, size)
        for kind, make in (("every", every), ("named", named), ("sets", sets)):
            q[f"{label}-{size}-{len(bs)}boxes-{kind}"] = make(bs)
T0 = time.monotonic()
def ask(server):
    out = []
    for name, query in q.items():
        if time.monotonic() - T0 > 170: break
        t = time.monotonic()
        try:
            with urlopen(Request(server, data=urlencode({"data": query}).encode(), headers={"User-Agent": pois.user_agent()}), timeout=35) as r:
                body = r.read()
            d = json.loads(body); res = f"{len(d['elements'])} places {len(body)//1000} kB remark={d.get('remark')}"
        except Exception as e:
            res = repr(e) + str(getattr(e, "headers", "") or "")[:300].replace("\n", " ")
        out.append(f"PROBE {server.split('/')[2]} {name}: {res} {time.monotonic()-t:.1f}s")
        time.sleep(1)
    return out
for lines in ThreadPoolExecutor(4).map(ask, ["https://ovp.dresel.systems/api/interpreter"]):
    print("\n".join(lines), flush=True)
