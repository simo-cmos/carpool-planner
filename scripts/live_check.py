"""Plan one trip against the real address, road, food and map services.

The unit tests replace those services, so this is the check that they still answer the
way the app expects. It also takes the README screenshots.

    pip install -r requirements.txt playwright && playwright install chromium
    python scripts/live_check.py --screenshots docs/screenshots

It sends about thirty requests to free public services: run it when something changed,
not in a loop. The people are fictional and the places are public landmarks.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
PORT = 8179
BASE = f"http://127.0.0.1:{PORT}"
# name, landmark, latitude, longitude, seats, fuel, food vote
GUESTS = [
    ("Giulia", "Piazza Grande, Modena", 44.6462, 10.9252, 5, "gasoline", "pizza"),
    ("Marco", "Stazione di Reggio Emilia", 44.7009, 10.6297, 4, "diesel", "pizza"),
    ("Sofia", "Piazza dei Martiri, Carpi", 44.7836, 10.8853, 4, "electric", "no_stop"),
    ("Luca", "Parco Ducale, Sassuolo", 44.5416, 10.7844, None, None, "pizza"),
    ("Elena", "Municipio, Casalecchio di Reno", 44.4757, 11.2769, None, None, "kebab"),
    ("Davide", "Piazza Garibaldi, Castelfranco Emilia", 44.5966, 11.0527, None, None, "pizza"),
    ("Chiara", "Piazza del Popolo, San Giovanni in Persiceto", 44.6398, 11.1850, None, None, "cafe"),
]
DESTINATION = {
    "name": "DumBO, Bologna",
    "address_text": "Via Camillo Casarini 19, Bologna",
    "latitude": "44.5055",
    "longitude": "11.3247",
    "target_arrival_time": "21:00",
}

failures: list[str] = []


def check(name: str, passed: bool, detail: object = "") -> None:
    print(f"{'ok  ' if passed else 'FAIL'} {name} {detail}", flush=True)
    if not passed:
        failures.append(name)


def wait_for_server(base: str = BASE) -> None:
    for _ in range(60):
        try:
            urlopen(f"{base}/", timeout=2)
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit("The app did not start.")


def check_services(page: Page) -> None:
    found = page.request.get(f"{BASE}/api/search-address", params={"query": "Piazza Maggiore, Bologna"}).json()["results"]
    near = [place for place in found if abs(place["latitude"] - 44.494) < 0.02 and abs(place["longitude"] - 11.343) < 0.02]
    check("address search", bool(near), found[0]["display_name"] if found else "nothing found")
    place = page.request.get(f"{BASE}/api/reverse-geocode", params={"latitude": 44.4938, "longitude": 11.3430}).json()
    check("address of a map point", "Bologna" in place.get("display_name", ""), place.get("display_name"))


def check_trip_abroad(browser) -> None:
    """Plan a trip around Lyon on a hosted server, where the browser itself asks the food servers."""
    base = f"http://127.0.0.1:{PORT + 1}"
    with tempfile.TemporaryDirectory() as data_dir:
        hosted = {"DMPROJECT_DATA_DIR": data_dir, "DMPROJECT_HOSTED": "1"}
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT + 1), "--log-level", "warning"],
            cwd=REPO_ROOT,
            env=os.environ | hosted,
        )
        try:
            wait_for_server(base)
            page = browser.new_context(viewport={"width": 1300, "height": 900}).new_page()
            page.on("console", lambda message: print(f"     browser: {message.text}") if message.type == "error" else None)
            page.goto(base)
            found = page.request.get(f"{base}/api/search-address", params={"query": "Place Bellecour, Lyon"}).json()["results"]
            check("abroad: address search", bool(found) and abs(found[0]["latitude"] - 45.757) < 0.02, found[:1])
            page.request.post(f"{base}/destination", form={"name": "Lyon", "latitude": "45.7676", "longitude": "4.8363"})
            for name, latitude, longitude, car in (
                ("Ann", "45.4397", "4.3872", {"has_car": "true", "total_seats": "5", "fuel_type": "gasoline"}),
                ("Ben", "45.5262", "4.6180", {}),
            ):
                person = {"name": name, "location_name": name, "latitude": latitude, "longitude": longitude}
                page.request.post(f"{base}/participants", form=person | car)
            page.request.post(f"{base}/optimization", timeout=120_000)
            best = page.request.get(f"{base}/api/map-data?optimize=true", timeout=120_000).json()["route_sets"][0]
            points = [len(route["geometry"]) for route in best["routes"]]
            check("abroad: routes follow real roads", min(points) > 50, f"{points} points")
            page.goto(f"{base}/plan?tab=results")
            page.wait_for_load_state("networkidle")
            page.select_option("#food-mode", "pizza")
            page.wait_for_timeout(1000)
            page.wait_for_function(
                "!document.getElementById('food-overlay-status').textContent.startsWith('Looking')", timeout=90_000
            )
            # Not a failure: the free servers may be busy, and the page then says so.
            print(f"     abroad: food on the map: {page.locator('#food-overlay-status').inner_text()}", flush=True)
            page.click('form[action="/food-stop"] button[type=submit]')
            page.wait_for_timeout(1000)
            page.wait_for_load_state("load", timeout=90_000)
            print(f"     abroad: food stop: {page.locator('#food-stop').inner_text()[:60]!r}", flush=True)
        finally:
            server.terminate()


def reply_as_guests(page: Page, invite: str) -> dict[str, str]:
    """Send every reply and return each guest's own page."""
    pages = {}
    for name, landmark, latitude, longitude, seats, fuel, vote in GUESTS:
        fields = {
            "name": name,
            "address_text": landmark,
            "latitude": str(latitude),
            "longitude": str(longitude),
            "has_car": "true" if seats else "false",
            "food_stop_vote": vote,
        }
        if seats:
            fields |= {"total_seats": str(seats), "fuel_type": fuel}
        response = page.request.post(BASE + invite, form=fields, max_redirects=0)
        pages[name] = BASE + response.headers["location"].replace("&saved=1", "")
    return pages


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--screenshots", type=Path, help="folder to write the README screenshots to")
    shots: Path | None = parser.parse_args().screenshots
    if shots:
        shots.mkdir(parents=True, exist_ok=True)

    def shoot(target, name: str, **options) -> None:
        if shots:
            target.screenshot(path=str(shots / name), **options)

    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--log-level", "warning"],
        cwd=REPO_ROOT,
        env=os.environ | {"DMPROJECT_DATA_DIR": tempfile.mkdtemp(prefix="carpool-live-")},
    )
    try:
        wait_for_server()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            desktop = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
            desktop.add_init_script("localStorage.setItem('dmproject.help', 'off')")  # room for the page itself
            page = desktop.new_page()
            script_errors: list[str] = []
            page.on("pageerror", lambda error: script_errors.append(str(error)))
            check_services(page)

            page.request.post(f"{BASE}/destination", form=DESTINATION)
            page.request.post(f"{BASE}/invites", form={"trip_name": "Friday at DumBO"})
            page.goto(f"{BASE}/share")
            invite = page.get_attribute('a[href^="/invite/"]', "href")
            guest_pages = reply_as_guests(page, invite)
            page.click('a:has-text("Review submissions")')
            page.click('button:has-text("Import all")')
            page.wait_for_load_state()

            started = time.monotonic()
            page.request.post(f"{BASE}/optimization", timeout=120_000)
            check("plan", True, f"made in {time.monotonic() - started:.1f} s")
            data = page.request.get(f"{BASE}/api/map-data?optimize=true", timeout=120_000).json()
            best = next(route_set for route_set in data["route_sets"] if route_set["selected"])
            points = [len(route["geometry"]) for route in best["routes"]]
            # Without the road service a route is only a straight line per stop.
            check("routes follow real roads", min(points) > 50, f"{points} points")

            for attempt in range(3):  # Overpass is often busy for a moment
                response = page.request.post(f"{BASE}/food-stop", form={"kind": "pizza", "minutes": "30"}, timeout=120_000)
                if response.ok:
                    break
                time.sleep(20 * (attempt + 1))
            page.goto(f"{BASE}/plan?tab=results")
            stop = page.locator("#food-stop p").first.inner_text() if response.ok else response.status
            check("food stop", response.ok, stop)
            routes = [route["geometry"] for route in best["routes"]]
            for mode, least in (("pizza", 100), ("service_area", 1), ("all", 300)):
                started = time.monotonic()
                for attempt in range(3):
                    answer = page.request.post(
                        f"{BASE}/api/route-food", data={"routes": routes, "mode": mode}, timeout=120_000
                    ).json()
                    if "error" not in answer:
                        break
                    print(f"     food servers busy, attempt {attempt + 1}", flush=True)
                    time.sleep(20)
                found = answer.get("found", 0)
                check(f"food on the map: {mode}", found >= least, f"{found} found in {time.monotonic() - started:.1f} s")

            page.wait_for_function("document.querySelectorAll('.leaflet-tile-loaded').length > 4", timeout=60_000)
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)
            tiles = page.evaluate("[...document.querySelectorAll('.leaflet-tile')].map((tile) => tile.naturalWidth)")
            check("map tiles", bool(tiles) and min(tiles) > 0, f"{len(tiles)} tiles")
            shoot(page, "hero-plan.png")

            page.request.post(f"{BASE}/share/guests")
            for path, name in (("/", "home.png"), ("/share", "share.png")):
                page.goto(BASE + path)
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(1500)
                shoot(page, name)
            report = desktop.new_page()
            report.set_viewport_size({"width": 1200, "height": 1150})
            report.goto(f"{BASE}/share/current")
            report.wait_for_load_state("networkidle")
            check("map in the share report", report.locator(".share-map image").count() > 0)
            shoot(report, "share-report.png")

            phone = browser.new_context(**playwright.devices["iPhone 13"])
            guest = phone.new_page()
            guest.goto(BASE + invite)
            guest.wait_for_load_state("networkidle")
            shoot(guest, "invite-mobile.png", clip={"x": 0, "y": 0, "width": 390, "height": 1000}, full_page=True)
            driver = next(route["driver_name"] for route in best["routes"] if route["passenger_names"])
            guest.goto(guest_pages[driver])
            guest.wait_for_load_state("networkidle")
            check("guest page", guest.locator(".sign-card").is_visible(), f"{driver} drives")
            shoot(guest, "guest-ride.png", clip={"x": 0, "y": 0, "width": 390, "height": 1000}, full_page=True)
            check("no script errors", not script_errors, script_errors or "")
            check_trip_abroad(browser)
            browser.close()
    finally:
        server.terminate()
    if failures:
        raise SystemExit(f"{len(failures)} failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
