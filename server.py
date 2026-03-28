import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

MBTA_API_KEY = os.getenv("MBTA_API_KEY")
ROUTE_ID = "Red"
SETTINGS_FILE = Path(__file__).parent / "settings.json"

# ── map segment definitions ───────────────────────────────────────────────────
#
# TO HOME map  —  direction 1, 7 stations, Ken at centre
#   trains move RIGHT → LEFT  (Downtown arrives from right, heads toward Porter/Alewife on left)
#   Por · Har · Cen · Ken · MGH · Prk · Dow
#   pos  0.0   1/6   2/6   3/6   4/6   5/6  1.0
#
HOME_MAP_STOPS = [
    "place-portr",  # Porter          ← left end (toward Alewife)
    "place-harsq",  # Harvard
    "place-cntsq",  # Central
    "place-knncl",  # Kendall/MIT     ← centre
    "place-chmnl",  # Charles/MGH
    "place-pktrm",  # Park Street
    "place-dwnxg",  # Downtown Crossing  ← right end (trains come from here)
]

# TO WORK map  —  dual direction, 7 visual positions, Ale at centre (pos 0.5)
#   Left  (dir 1, approaching Ale):  Har · Por · Dav · Ale   (pos 0/6 … 3/6)
#   Right (dir 0, departing  Ale):   Ale · Dav · Por · Har   (pos 3/6 … 6/6)
WORK_MAP_LEFT  = ["place-harsq", "place-portr", "place-davis", "place-alfcl"]
WORK_MAP_RIGHT = ["place-alfcl", "place-davis", "place-portr", "place-harsq"]

# All labels used across both maps
STOP_LABELS = {
    "place-dwnxg": "Dow",
    "place-pktrm": "Prk",
    "place-chmnl": "MGH",
    "place-knncl": "Ken",
    "place-cntsq": "Cen",
    "place-harsq": "Har",
    "place-portr": "Por",
    "place-davis": "Dav",
    "place-alfcl": "Ale",
}

# Stations list returned per map — duplicates are intentional for the work map
HOME_MAP_STATIONS = [
    {"label": STOP_LABELS[s], "position": i / (len(HOME_MAP_STOPS) - 1)}
    for i, s in enumerate(HOME_MAP_STOPS)
]
WORK_MAP_STATIONS = [
    {"label": "Har", "position": 0/6},
    {"label": "Por", "position": 1/6},
    {"label": "Dav", "position": 2/6},
    {"label": "Ale", "position": 3/6},
    {"label": "Dav", "position": 4/6},
    {"label": "Por", "position": 5/6},
    {"label": "Har", "position": 6/6},
]

# Legacy segment kept for fetch_trains position logic (unchanged)
RED_LINE_SEGMENT = [
    "place-alfcl", "place-davis", "place-portr",
    "place-harsq", "place-cntsq", "place-knncl",
]

# Fallback ride time when MBTA doesn't return an arrival prediction
FALLBACK_RIDE_SECONDS = 780  # ~13 min Alewife ↔ Kendall

DEFAULT_SETTINGS = {
    "walk_home_to_alewife": 560,  # home → Alewife station  (was 540, +20s per user)
    "walk_work_to_kendall": 330,  # work → Kendall station  (5:30)
    "walk_kendall_to_work": 300,  # Kendall → office         (5:00)
    "walk_alewife_to_home": 540,  # Alewife → home           (9:00)
}


# ── settings persistence ─────────────────────────────────────────────────────

def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text())}
        except Exception:
            pass
    return DEFAULT_SETTINGS.copy()


def save_settings(s: dict) -> None:
    SETTINGS_FILE.write_text(json.dumps(s, indent=2))


_settings: dict = load_settings()

# ── in-memory caches ──────────────────────────────────────────────────────────

_train_cache:   dict[str, list[dict]] = {"home": [], "work": []}
_vehicle_cache: dict[str, list[dict]] = {"home": [], "work": []}

# child stop-id → parent place-id  (populated at startup, updated on each fetch)
_stop_parent: dict[str, str] = {}


def _resolve(stop_id: str) -> str:
    """Return the parent place-id for a child stop, or stop_id itself if unknown."""
    return _stop_parent.get(stop_id, stop_id)


# ── map position helpers ──────────────────────────────────────────────────────

def _interp(idx: int, n_intervals: int, status: str, moving_forward: bool) -> float:
    """Return interpolated fractional position along a segment of n_intervals gaps."""
    frac = 0.82 if status == "INCOMING_AT" else 0.50
    base = idx / n_intervals
    if status == "STOPPED_AT" or idx == 0:
        return base
    prev = (idx - 1) / n_intervals if moving_forward else (idx + 1) / n_intervals
    return prev + (base - prev) * frac


def _home_map_pos(stop_id: str, status: str) -> Optional[float]:
    """
    Position 0.0 (Porter, left) … 1.0 (Downtown, right) for direction-1 trains.
    Trains move RIGHT → LEFT (Downtown → Porter/Alewife), so IN_TRANSIT_TO idx
    means the train came from idx+1 (higher = further right).
    """
    stop_id = _resolve(stop_id)
    if stop_id not in HOME_MAP_STOPS:
        return None
    n    = len(HOME_MAP_STOPS) - 1   # 6
    idx  = HOME_MAP_STOPS.index(stop_id)
    base = idx / n

    if status == "STOPPED_AT":
        return base

    frac = 0.82 if status == "INCOMING_AT" else 0.50
    if idx >= n:          # at Downtown (rightmost) — nowhere further right
        return base
    prev = (idx + 1) / n  # came from the station to the right
    return prev + (base - prev) * frac


def _work_map_pos(stop_id: str, status: str, direction: int) -> Optional[float]:
    """
    Position 0.0 (Har left) … 0.5 (Ale centre) … 1.0 (Har right).
    direction 1 → left half via WORK_MAP_LEFT
    direction 0 → right half via WORK_MAP_RIGHT
    """
    stop_id = _resolve(stop_id)
    if direction == 1:
        stops = WORK_MAP_LEFT   # [Har, Por, Dav, Ale]  — trains move right toward Ale
        if stop_id not in stops:
            return None
        idx  = stops.index(stop_id)
        base = idx / 6
        frac = 0.82 if status == "INCOMING_AT" else 0.50
        if status == "STOPPED_AT" or idx == 0:
            return base
        prev = (idx - 1) / 6
        return prev + (base - prev) * frac
    else:
        stops = WORK_MAP_RIGHT  # [Ale, Dav, Por, Har]  — trains move right away from Ale
        if stop_id not in stops:
            return None
        idx  = stops.index(stop_id)
        base = (3 + idx) / 6
        frac = 0.82 if status == "INCOMING_AT" else 0.50
        if status == "STOPPED_AT" or idx == 0:
            return base
        prev = (3 + idx - 1) / 6
        return prev + (base - prev) * frac


# ── MBTA fetchers ─────────────────────────────────────────────────────────────

async def fetch_trains(name: str) -> None:
    """Fetch departures from origin and arrivals at destination, joined by trip.

    The MBTA predictions API returns child platform stop IDs (e.g. 'Alewife-02',
    '70061') rather than parent place IDs.  We use include=stop to resolve each
    child stop back to its parent place-id so we can reliably classify origin vs
    destination predictions.
    """
    if name == "work":
        origin, dest, direction = "place-alfcl", "place-knncl", 0
    else:
        origin, dest, direction = "place-knncl", "place-alfcl", 1

    params = {
        "filter[stop]":         f"{origin},{dest}",
        "filter[route]":        ROUTE_ID,
        "filter[direction_id]": direction,
        "include":              "stop",
        "sort":                 "departure_time",
        "api_key":              MBTA_API_KEY,
    }
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get("https://api-v3.mbta.com/predictions", params=params)
        r.raise_for_status()
        body = r.json()

    # Build child-stop → parent-station map from the included stop objects
    # and merge into the global map so fetch_vehicles can use it too.
    parent: dict[str, str] = {}
    for s in body.get("included", []):
        if s.get("type") == "stop":
            p = (s.get("relationships", {})
                  .get("parent_station", {})
                  .get("data") or {}).get("id")
            parent[s["id"]] = p or s["id"]   # fall back to self if no parent
    _stop_parent.update(parent)

    now = datetime.now(timezone.utc)
    origin_deps: dict[str, str] = {}
    dest_arrs:   dict[str, str] = {}

    for item in body.get("data", []):
        attrs    = item["attributes"]
        stop_id  = item["relationships"]["stop"]["data"]["id"]
        trip_id  = item["relationships"]["trip"]["data"]["id"]
        place_id = parent.get(stop_id, stop_id)   # resolve to parent place

        if place_id == origin:
            dep = attrs.get("departure_time")
            if dep and datetime.fromisoformat(dep) > now:
                origin_deps[trip_id] = dep
        elif place_id == dest:
            arr = attrs.get("arrival_time") or attrs.get("departure_time")
            if arr:
                dest_arrs[trip_id] = arr

    trains = [
        {"trip_id": tid, "departure_time": dep, "arrival_time": dest_arrs.get(tid)}
        for tid, dep in origin_deps.items()
    ]
    trains.sort(key=lambda t: t["departure_time"])
    _train_cache[name] = trains
    print(f"[trains:{name}] {len(trains)} departures cached")


def _expand_stop_parents(included: list) -> None:
    """Merge child→parent stop mappings from an API 'included' block."""
    for s in included:
        if s.get("type") == "stop":
            p = (s.get("relationships", {})
                  .get("parent_station", {})
                  .get("data") or {}).get("id")
            if p:
                _stop_parent[s["id"]] = p


async def _fetch_direction_vehicles(direction: int) -> list[dict]:
    """Return raw vehicle list for one direction with parent stops resolved."""
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            "https://api-v3.mbta.com/vehicles",
            params={"filter[route]": ROUTE_ID,
                    "filter[direction_id]": direction,
                    "include": "stop",
                    "api_key": MBTA_API_KEY},
        )
        r.raise_for_status()
    body = r.json()
    _expand_stop_parents(body.get("included", []))
    return body.get("data", [])


async def fetch_vehicles(name: str) -> None:
    if name == "work":
        await _fetch_work_vehicles()
    else:
        await _fetch_home_vehicles()


async def _fetch_home_vehicles() -> None:
    """Direction-1 trains mapped onto HOME_MAP_STOPS (Por…Dow, trains move right→left)."""
    raw      = await _fetch_direction_vehicles(1)
    vehicles = []
    for v in raw:
        stop_id = ((v["relationships"].get("stop") or {}).get("data") or {}).get("id", "")
        status  = v["attributes"].get("current_status", "IN_TRANSIT_TO")
        pos     = _home_map_pos(stop_id, status)
        if pos is None:
            continue
        vehicles.append({"position": round(pos, 4)})
    _vehicle_cache["home"] = vehicles
    print(f"[vehicles:home] {len(vehicles)} on segment")


async def _fetch_work_vehicles() -> None:
    """Both directions on the symmetric Har·Por·Dav·Ale·Dav·Por·Har layout."""
    raw0, raw1 = await asyncio.gather(
        _fetch_direction_vehicles(0),
        _fetch_direction_vehicles(1),
    )
    vehicles = []
    for direction, raw in ((0, raw0), (1, raw1)):
        for v in raw:
            stop_id = ((v["relationships"].get("stop") or {}).get("data") or {}).get("id", "")
            status  = v["attributes"].get("current_status", "IN_TRANSIT_TO")
            pos     = _work_map_pos(stop_id, status, direction)
            if pos is None:
                continue
            vehicles.append({"position": round(pos, 4)})
    _vehicle_cache["work"] = vehicles
    print(f"[vehicles:work] {len(vehicles)} on segment")


# ── background refresh ────────────────────────────────────────────────────────

async def _refresh_loop() -> None:
    tick = 0
    while True:
        await asyncio.sleep(5)           # vehicles refresh every 5 s
        tick += 1
        for name in ("home", "work"):
            try:
                await fetch_vehicles(name)
                if tick % 6 == 0:        # train predictions every 30 s
                    await fetch_trains(name)
            except Exception as exc:
                print(f"[refresh:{name}] {exc}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    for name in ("home", "work"):
        await fetch_trains(name)
        await fetch_vehicles(name)
    task = asyncio.create_task(_refresh_loop())
    yield
    task.cancel()


# ── app ───────────────────────────────────────────────────────────────────────

app = FastAPI(lifespan=lifespan)


def _build_countdown(name: str) -> dict:
    s   = _settings
    now = datetime.now(timezone.utc)

    if name == "work":
        walk_to   = s["walk_home_to_alewife"]
        walk_from = s["walk_kendall_to_work"]
        dep_label = "Alewife"
    else:
        walk_to   = s["walk_work_to_kendall"]
        walk_from = s["walk_alewife_to_home"]
        dep_label = "Kendall"

    trains = []
    for t in _train_cache[name]:
        dep_dt       = datetime.fromisoformat(t["departure_time"])
        sec_to_dep   = (dep_dt - now).total_seconds()
        sec_to_leave = sec_to_dep - walk_to

        # Est arrival: use live API prediction if available; else fallback
        if t.get("arrival_time"):
            arr_dt       = datetime.fromisoformat(t["arrival_time"])
            est_arr_iso  = (arr_dt + timedelta(seconds=walk_from)).isoformat()
            est_arr_live = True
        else:
            est_arr_iso  = (dep_dt + timedelta(seconds=FALLBACK_RIDE_SECONDS + walk_from)).isoformat()
            est_arr_live = False

        trains.append({
            "departure_time":    t["departure_time"],
            "est_arrival_time":  est_arr_iso,
            "est_arrival_live":  est_arr_live,
            "seconds_to_leave":  round(sec_to_leave),
        })

    target = next((t for t in trains if t["seconds_to_leave"] > 0), None)

    return {
        "target":     target,
        "upcoming":   trains[:6],
        "dep_label":  dep_label,
        "server_time": now.isoformat(),
    }


# ── API routes ────────────────────────────────────────────────────────────────

@app.get("/api/countdown")
async def api_home():
    return _build_countdown("home")


@app.get("/api/work")
async def api_work():
    return _build_countdown("work")


@app.get("/api/vehicles/{name}")
async def api_vehicles(name: str):
    if name not in ("home", "work"):
        return {"vehicles": [], "stations": []}
    stations = HOME_MAP_STATIONS if name == "home" else WORK_MAP_STATIONS
    return {"vehicles": _vehicle_cache[name], "stations": stations}


@app.get("/api/settings")
async def api_get_settings():
    return _settings


class SettingsUpdate(BaseModel):
    walk_home_to_alewife: Optional[int] = None
    walk_work_to_kendall: Optional[int] = None
    walk_kendall_to_work: Optional[int] = None
    walk_alewife_to_home: Optional[int] = None


@app.patch("/api/settings")
async def api_patch_settings(body: SettingsUpdate):
    global _settings
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    _settings.update(updates)
    save_settings(_settings)
    return _settings


# Static files — must be mounted last so API routes match first
app.mount("/", StaticFiles(directory="static", html=True), name="static")
