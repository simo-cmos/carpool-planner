"""Hosted mode: many visitors share one server, each with a separate trip.

Off by default, so a local install behaves exactly as before. Set
DMPROJECT_HOSTED=1 to turn it on (see docs/HOSTING.md for every setting).

Each visitor gets a random secret in a cookie. The trip id is a hash of that
secret and names the visitor's own SQLite file. Invite tokens start with the
trip id, so a guest link opens the right trip, while the id alone never gives
organizer access.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Iterator
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request, urlopen

from app import database

logger = logging.getLogger(__name__)

TRIP_COOKIE_NAME = "dmproject_trip"
LAST_CHANGE_SETTING = "hosted_last_change"
MAX_BODY_BYTES = 1_000_000
MAX_PEOPLE_PER_TRIP = 40
UNUSED_TRIP_SECONDS = 3600
SWEEP_SECONDS = 60

_TRIP_ID = re.compile(r"[0-9a-f]{20}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
_SHARED_PATHS = {
    "/welcome", "/privacy", "/language", "/healthz", "/robots.txt", "/sw.js", "/manifest.webmanifest",
    "/api/search-address", "/api/reverse-geocode",
}
_BLOCKED_PATHS = ("/login", "/logout", "/settings/security", "/settings/public-share-url", "/docs", "/redoc", "/openapi.json")
_HEAVY_PATHS = {"/selection", "/optimization", "/share/current", "/food-stop"}


class TripStoreError(RuntimeError):
    """The external trip store could not answer, so the trip's state is unknown."""


class TooManyTrips(RuntimeError):
    """The server is holding as many trips as it is allowed to."""


def is_hosted() -> bool:
    """Return True when this process serves many visitors."""
    return os.environ.get("DMPROJECT_HOSTED", "").strip().lower() in {"1", "true", "yes"}


def trip_ttl_hours() -> float:
    """Hours a trip is kept after its last change."""
    return max(float(os.environ.get("DMPROJECT_TRIP_TTL_HOURS", "24")), 0.01)


def trip_ttl_label() -> str:
    """The time limit as display text, such as 24 or 1.5."""
    return f"{trip_ttl_hours():g}"


def public_base_url(request) -> str:
    """The address guests should use for this server."""
    configured = os.environ.get("DMPROJECT_PUBLIC_URL", "").strip().rstrip("/")
    return configured or str(request.base_url).rstrip("/")


def _ttl_seconds() -> float:
    return trip_ttl_hours() * 3600


def _max_trips() -> int:
    return int(os.environ.get("DMPROJECT_MAX_TRIPS", "1000"))


# --- Trip files ---------------------------------------------------------------

_locks = [threading.RLock() for _ in range(64)]
_create_lock = threading.Lock()
_unsaved: set[str] = set()


def _lock_for(trip_id: str) -> threading.RLock:
    return _locks[int(trip_id[:8], 16) % len(_locks)]


def _trips_dir() -> Path:
    return database.DATA_DIR / "trips"


def _trip_path(trip_id: str) -> Path:
    return _trips_dir() / f"{trip_id}.db"


def trip_id_from_secret(secret: str) -> str:
    """Name a trip after its owner's secret without revealing the secret."""
    return hashlib.sha256(secret.encode("ascii")).hexdigest()[:20]


def trip_id_from_invite_token(token: str) -> str | None:
    """Read the trip id out of a hosted invite token."""
    trip_id, separator, _rest = token.partition("-")
    return trip_id if separator and _TRIP_ID.fullmatch(trip_id) else None


def new_invite_token(random_part: str) -> str:
    """Prefix an invite token with the current trip id in hosted mode."""
    path = database.trip_database.get()
    return f"{path.stem}-{random_part}" if is_hosted() and path is not None else random_part


@contextmanager
def _using_trip(trip_id: str) -> Iterator[None]:
    token = database.trip_database.set(_trip_path(trip_id))
    try:
        yield
    finally:
        database.trip_database.reset(token)


def _delete_local(trip_id: str) -> None:
    path = _trip_path(trip_id)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    database.forget_database(path)
    _unsaved.discard(trip_id)


def _is_expired(trip_id: str) -> bool:
    """A changed trip lives for the time limit, an untouched one for an hour."""
    with _using_trip(trip_id):
        changed_at = database.get_setting(LAST_CHANGE_SETTING, None)
    if changed_at is None:
        return time.time() > _trip_path(trip_id).stat().st_mtime + min(UNUSED_TRIP_SECONDS, _ttl_seconds())
    return time.time() > float(changed_at) + _ttl_seconds()


def open_trip(trip_id: str, *, create: bool) -> bool:
    """Make the trip's database available locally. False when there is no such trip."""
    path = _trip_path(trip_id)
    with _lock_for(trip_id):
        if path.exists():
            if not _is_expired(trip_id):
                return True
            _delete_local(trip_id)
        content = _store_get(trip_id)
        if content is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_suffix(".part")
            partial.write_bytes(content)
            partial.replace(path)
            if not _is_expired(trip_id):
                return True
            _delete_local(trip_id)
        if not create:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with _create_lock:
            if sum(1 for _ in path.parent.glob("*.db")) >= _max_trips():
                raise TooManyTrips
            with _using_trip(trip_id):
                database.ensure_schema_ready()
        _open_example(trip_id)
        return True


def _open_example(trip_id: str) -> None:
    """Give a new visitor the planned example trip instead of empty pages."""
    from app.services.example import draw_example_in_background, load_example_trip  # it imports this module

    with _using_trip(trip_id):
        try:
            load_example_trip()
        except Exception as error:  # an empty trip still works
            logger.warning("Example trip could not be loaded: %s", type(error).__name__)
            return
        draw_example_in_background()


def record_change(trip_id: str) -> None:
    """Restart the trip's time limit and copy it to the store."""
    with _lock_for(trip_id):
        if not _trip_path(trip_id).exists():
            return
        with _using_trip(trip_id):
            database.set_setting(LAST_CHANGE_SETTING, time.time())
        _unsaved.add(trip_id)
        _save_to_store(trip_id)


def _save_to_store(trip_id: str) -> None:
    if not _store_url():
        _unsaved.discard(trip_id)
        return
    with _using_trip(trip_id):
        changed_at = float(database.get_setting(LAST_CHANGE_SETTING, time.time()))
        connection = database.get_connection()
        try:
            content = gzip.compress(connection.serialize())
        finally:
            connection.close()
    try:
        _store_call("PUT", trip_id, content, expires_at=changed_at + _ttl_seconds())
        _unsaved.discard(trip_id)
    except TripStoreError as error:
        logger.warning("Trip copy failed, will retry: %s", error)


def sweep() -> None:
    """Delete trips past their limit and retry copies that failed."""
    for path in list(_trips_dir().glob("*.db")):
        trip_id = path.stem
        with _lock_for(trip_id):
            if path.exists() and _is_expired(trip_id):
                _delete_local(trip_id)
    for trip_id in list(_unsaved):
        with _lock_for(trip_id):
            if _trip_path(trip_id).exists():
                _save_to_store(trip_id)


def start_sweeper() -> None:
    """Run the sweep in the background for as long as the process lives."""

    def loop() -> None:
        while True:
            time.sleep(SWEEP_SECONDS)
            try:
                sweep()
            except Exception as error:  # keep sweeping: this thread enforces deletion
                logger.warning("Trip sweep failed: %s", type(error).__name__)

    threading.Thread(target=loop, daemon=True).start()


# --- External store -----------------------------------------------------------


def _store_url() -> str:
    return os.environ.get("DMPROJECT_STORE_URL", "").strip().rstrip("/")


def _store_call(method: str, trip_id: str, body: bytes | None = None, expires_at: float | None = None) -> bytes | None:
    headers = {
        "Authorization": f"Bearer {os.environ.get('DMPROJECT_STORE_KEY', '')}",
        "User-Agent": user_agent(),
    }
    if expires_at is not None:
        headers["X-Expires-At"] = str(int(expires_at * 1000))
    request = Request(f"{_store_url()}/trips/{trip_id}", data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.read()
    except HTTPError as error:
        if error.code == 404:
            return None
        raise TripStoreError(f"store answered {error.code}") from error
    except OSError as error:
        raise TripStoreError("store unreachable") from error


def _store_get(trip_id: str) -> bytes | None:
    if not _store_url():
        return None
    content = _store_call("GET", trip_id)
    return gzip.decompress(content) if content else None


# --- Shared map services --------------------------------------------------------


def user_agent() -> str:
    """Identify this app to the map services it calls."""
    if not is_hosted():
        return "DMProjectLocalApp/0.1 (personal local planner)"
    address = os.environ.get("DMPROJECT_PUBLIC_URL", "").strip() or "https://github.com/simo-cmos/carpool-planner"
    return f"CarpoolPlanner/0.1 (+{address})"


_next_call: dict[str, float] = {}
_next_call_lock = threading.Lock()


def wait_for_turn(service: str, *, interval: float = 1.0, max_wait: float = 15.0) -> None:
    """Keep all visitors together under a service's limit of one call per second."""
    # Nominatim asks this of every app, and a pasted list looks up many addresses in a row.
    if not is_hosted() and service != "nominatim":
        return
    with _next_call_lock:
        now = time.monotonic()
        turn = max(now, _next_call.get(service, 0.0))
        if turn - now > max_wait:
            raise TimeoutError(f"{service} is busy")
        _next_call[service] = turn + interval
    time.sleep(turn - now)


class MemoryCache:
    """A small in-memory cache for address lookups, never written to disk."""

    def __init__(self, limit: int = 500) -> None:
        self._limit = limit
        self._items: OrderedDict[str, object] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> object | None:
        """Return a cached value and mark it as recently used."""
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
            return self._items.get(key)

    def put(self, key: str, value: object) -> None:
        """Store a value, dropping the least recently used one when full."""
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._limit:
                self._items.popitem(last=False)


# --- Request handling -----------------------------------------------------------


class _BodyTooLarge(Exception):
    pass


class _RateLimiter:
    """Allow a number of requests per minute for each client address."""

    def __init__(self, per_minute: int) -> None:
        self._per_minute = per_minute
        self._recent: dict[str, deque[float]] = {}

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        if len(self._recent) > 5000:
            self._recent = {key: times for key, times in self._recent.items() if times[-1] > now - 60}
        times = self._recent.setdefault(client, deque())
        while times and times[0] < now - 60:
            times.popleft()
        if len(times) >= self._per_minute:
            return False
        times.append(now)
        return True


class HostedTripMiddleware:
    """Route every request to its visitor's own trip. Does nothing in a local install."""

    def __init__(self, app) -> None:
        self.app = app
        self._requests = _RateLimiter(240)
        self._changes = _RateLimiter(60)
        self._heavy = asyncio.Semaphore(2)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not is_hosted():
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path.startswith("/static/"):
            await self.app(scope, receive, send)
            return
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        is_change = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        if any(path == blocked or path.startswith(f"{blocked}/") for blocked in _BLOCKED_PATHS):
            await _plain(send, 404, "Not found.")
            return
        client = _client_address(scope, headers)
        if not self._requests.allow(client) or (is_change and not self._changes.allow(client)):
            await _plain(send, 429, "Too many requests. Try again in a minute.")
            return
        if int(headers.get("content-length") or 0) > MAX_BODY_BYTES:
            await _plain(send, 413, "That file is too large.")
            return

        secret = None
        trip_id = None
        try:
            if path.startswith("/invite/"):
                trip_id = trip_id_from_invite_token(path.split("/")[2])
                if trip_id and not await asyncio.to_thread(open_trip, trip_id, create=False):
                    trip_id = None
            elif path not in _SHARED_PATHS:
                secret = _cookie_secret(headers) or secrets.token_urlsafe(32)
                trip_id = trip_id_from_secret(secret)
                await asyncio.to_thread(open_trip, trip_id, create=True)
        except TripStoreError as error:
            # Never fall back to an empty trip here: saving it would replace the real one.
            logger.warning("Trip could not be loaded: %s", error)
            await _plain(send, 503, "Your trip could not be loaded right now. Try again in a minute.")
            return
        except TooManyTrips:
            await _plain(send, 503, "The planner is full right now. Try again later.")
            return

        started = False

        async def send_with_trip(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                if is_change and trip_id and message["status"] < 400:
                    await asyncio.to_thread(record_change, trip_id)
                started = True
                message = message | {"headers": [*message.get("headers", []), *_response_headers(scope, secret)]}
            await send(message)

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise _BodyTooLarge
            return message

        token = database.trip_database.set(_trip_path(trip_id) if trip_id else None)
        try:
            if _is_heavy(path, scope):
                async with self._heavy:
                    await self.app(scope, limited_receive, send_with_trip)
            else:
                await self.app(scope, limited_receive, send_with_trip)
        except _BodyTooLarge:
            if not started:
                await _plain(send, 413, "That file is too large.")
        finally:
            database.trip_database.reset(token)


def _is_heavy(path: str, scope) -> bool:
    if path in _HEAVY_PATHS:
        return True
    return path == "/api/map-data" and "optimize" in parse_qs(scope.get("query_string", b"").decode("latin-1"))


def _client_address(scope, headers: dict[str, str]) -> str:
    forwarded = headers.get("cf-connecting-ip") or headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (scope["client"][0] if scope.get("client") else "unknown")


def _cookie_secret(headers: dict[str, str]) -> str | None:
    try:
        morsel = SimpleCookie(headers.get("cookie", "")).get(TRIP_COOKIE_NAME)
    except Exception:
        return None
    return morsel.value if morsel and _SECRET.fullmatch(morsel.value) else None


def _response_headers(scope, secret: str | None) -> list[tuple[bytes, bytes]]:
    headers = [
        ("cache-control", "no-store"),
        ("x-content-type-options", "nosniff"),
        ("referrer-policy", "strict-origin-when-cross-origin"),
        ("content-security-policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"),
    ]
    if scope["path"] not in {"/", "/welcome", "/privacy"}:
        headers.append(("x-robots-tag", "noindex"))
    if secret:
        secure = "; Secure" if scope.get("scheme") == "https" or os.environ.get("DMPROJECT_PUBLIC_URL", "").startswith("https:") else ""
        max_age = int(max(_ttl_seconds(), UNUSED_TRIP_SECONDS))
        headers.append(("set-cookie", f"{TRIP_COOKIE_NAME}={secret}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"))
    return [(key.encode("ascii"), value.encode("ascii")) for key, value in headers]


async def _plain(send, status: int, text: str) -> None:
    body = text.encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode("ascii"))],
    })
    await send({"type": "http.response.body", "body": body})
