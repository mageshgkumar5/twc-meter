#!/usr/bin/env python3
"""
twc_meter.py - energy meter and session logger for a Tesla Wall Connector
(Gen 3 or Universal Wall Connector on your home Wi-Fi).

What it does
  * Polls the Wall Connector's local HTTP API.
  * Records every plug-in session to SQLite and sessions.csv: start/end, kWh,
    energy split by time-of-use period, estimated cost, max power.
  * Names the car on each session: a Tesla on your account through the official
    Fleet API (optional), any other car by its steady charging current (see
    CARS). A car neither recognizes gets OTHER_EV_LABEL.
  * Serves a dashboard on your home network.

Commands
  python3 twc_meter.py probe               check the charger is reachable, show what it reports
  python3 twc_meter.py run                 poll forever and log sessions
  python3 twc_meter.py report [YYYY-MM]    per-car kWh and cost for a month (default: this month)
  python3 twc_meter.py serve               dashboard at http://localhost:4080/
  python3 twc_meter.py auth                set up Tesla Fleet API credentials (optional)
  python3 twc_meter.py export              rewrite sessions.csv from the database
  python3 twc_meter.py relabel [--apply]   re-identify the car on past sessions (dry run by default)
  python3 twc_meter.py split [--apply]     split old sessions where one car replaced another
                                           between two polls (dry run by default)

  Settings come from settings.json in the data folder (see settings.example.json)
  or TWC_* environment variables. Add --host <ip> before the command to override
  the charger address, e.g.  python3 twc_meter.py --host 192.168.1.50 probe

Python 3.9+ standard library only - nothing to pip install.
"""

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# =============================================================================
# Settings. Per-install values live in settings.json in DATA_DIR (kept out of
# git); a TWC_<KEY> environment variable overrides the file.
# =============================================================================

DATA_DIR = os.path.expanduser(os.environ.get("TWC_DATA_DIR", "~/twc-meter"))


def _load_settings():
    try:
        with open(os.path.join(DATA_DIR, "settings.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


_SETTINGS = _load_settings()


def setting(key, default):
    return os.environ.get("TWC_" + key.upper(), _SETTINGS.get(key, default))


# Wall Connector IP or hostname. Reserve its IP in your router so it never changes.
TWC_HOST = setting("host", "192.168.1.50")
# Don't go much below 30 s: the charger's API can stop answering under heavy polling.
POLL_SECONDS = float(setting("poll_seconds", 30))
LOCAL_TZ = ZoneInfo(setting("timezone", "America/Los_Angeles"))
# Label for sessions no Tesla on your account was charging during (another EV).
OTHER_EV_LABEL = setting("other_ev_label", "EV")
# Cars recognized by their steady charging current, e.g.
#   [{"name": "Chevy Bolt", "steady_a": 40.0}, {"name": "Model Y", "steady_a": 39.55}]
# Each car's onboard charger settles at its own current (a few tenths of an amp
# apart) whenever the charger offers more than the car takes. Measure yours with
# 'python3 twc_meter.py relabel'. A Tesla on your account confirmed by the Fleet
# API always wins over this.
CARS = _SETTINGS.get("cars", [])
STEADY_TOLERANCE_A = float(setting("steady_tolerance_a", 0.25))
# Domain registered with your Tesla developer app (only needed for 'auth').
TESLA_APP_DOMAIN = setting("tesla_app_domain", "")

# Time-of-use periods, local time, every day. Example: PG&E EV2-A.
# (period, start_hour, end_hour) - end_hour is exclusive. Edit for your plan.
TOU_PERIODS = [
    ("off_peak", 0, 15),        # midnight - 3 pm
    ("partial_peak", 15, 16),   # 3 pm - 4 pm
    ("peak", 16, 21),           # 4 pm - 9 pm
    ("partial_peak", 21, 24),   # 9 pm - midnight
]
SUMMER_MONTHS = {6, 7, 8, 9}    # June 1 - Sept 30; every other month is winter

# $/kWh by season and period. Example values: PG&E bundled EV2-A, June 2026.
# Replace them with the all-in per-kWh rates on your own bill. Fixed daily
# charges are left out of charging cost.
RATES = {
    "summer": {"peak": 0.538, "partial_peak": 0.428, "off_peak": 0.226},
    "winter": {"peak": 0.411, "partial_peak": 0.394, "off_peak": 0.226},
}

# --- Tesla Fleet API car identification (optional) ---------------------------
# Run 'python3 twc_meter.py auth' once to set up OAuth. Credentials are saved
# in tesla_config.json in DATA_DIR. Set TWC_TESLA_API=0 to disable entirely.
TESLA_API_ENABLED = os.environ.get("TWC_TESLA_API", "1") != "0"
TESLA_AUTH_HOST = "https://auth.tesla.com"
TESLA_FLEET_BASE = "https://fleet-api.prd.na.vn.cloud.tesla.com"
TESLA_REDIRECT_URI = "http://localhost:8585/callback"
TESLA_SCOPES = "openid offline_access vehicle_device_data"

# =============================================================================

UTC = timezone.utc
PERIODS = ("off_peak", "partial_peak", "peak")
IDLE_SAMPLE_EVERY = 300                 # seconds between stored samples when nothing is plugged in
POWER_WINDOW = 6 * POLL_SECONDS         # seconds of history used to compute charging power


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

def log(msg):
    stamp = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp}  {msg}", flush=True)


def utcnow():
    return datetime.now(UTC).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def local_str(s):
    return parse_iso(s).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if s else ""


def num(x):
    """float(x), or None for missing / non-numeric / NaN values."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


# ----------------------------------------------------------------------------
# Wall Connector API
# ----------------------------------------------------------------------------

def fetch(endpoint, host=None, timeout=5):
    """GET http://<host>/api/1/<endpoint> and return the parsed JSON."""
    url = f"http://{host or TWC_HOST}/api/1/{endpoint}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", "replace")
    # Some firmware returns bare `nan` values, which aren't valid JSON.
    text = re.sub(r":\s*-?nan\b", ":NaN", text, flags=re.IGNORECASE)
    return json.loads(text)


def lifetime_wh():
    try:
        return num(fetch("lifetime").get("energy_wh"))
    except Exception:
        return None


# ----------------------------------------------------------------------------
# Tariff
# ----------------------------------------------------------------------------

def tou(dt):
    """(season, period) in effect at a moment in time."""
    local = dt.astimezone(LOCAL_TZ)
    season = "summer" if local.month in SUMMER_MONTHS else "winter"
    for period, start, end in TOU_PERIODS:
        if start <= local.hour < end:
            return season, period
    raise ValueError(f"TOU_PERIODS doesn't cover hour {local.hour}")


def split_energy(t0, t1, wh):
    """Spread `wh` delivered between t0 and t1 across TOU periods, assuming steady
    power. Returns {(season, period): wh}. Pacific time offsets are whole hours,
    so stepping on UTC hour boundaries hits every local TOU boundary."""
    if wh <= 0:
        return {}
    span = (t1 - t0).total_seconds()
    if span <= 0:
        return {tou(t1): wh}
    out = {}
    cur = t0
    while cur < t1:
        nxt = min(t1, cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        key = tou(cur)
        out[key] = out.get(key, 0.0) + wh * (nxt - cur).total_seconds() / span
        cur = nxt
    return out


def check_settings():
    hours = set()
    for period, start, end in TOU_PERIODS:
        if period not in PERIODS:
            sys.exit(f"TOU_PERIODS: unknown period {period!r} (use one of {PERIODS})")
        hours.update(range(start, end))
    if hours != set(range(24)):
        sys.exit("TOU_PERIODS must cover every hour 0-23 exactly")
    for season in ("summer", "winter"):
        for period in PERIODS:
            if num(RATES.get(season, {}).get(period)) is None:
                sys.exit(f"RATES is missing {season}/{period}")


# ----------------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts_utc            TEXT NOT NULL,
    vehicle_connected INTEGER,
    charging          INTEGER,
    evse_state        INTEGER,
    session_s         REAL,
    session_wh        REAL,
    current_a         REAL,
    grid_v            REAL,
    power_w           REAL,
    prox_v            REAL,      -- plug proximity voltage; an adapter changes it
    pilot_high_v      REAL,
    pilot_low_v       REAL
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts_utc);

CREATE TABLE IF NOT EXISTS sessions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    start_utc          TEXT NOT NULL,
    end_utc            TEXT,
    wh_off_peak        REAL NOT NULL DEFAULT 0,
    wh_partial_peak    REAL NOT NULL DEFAULT 0,
    wh_peak            REAL NOT NULL DEFAULT 0,
    cost_usd           REAL NOT NULL DEFAULT 0,
    max_kw             REAL NOT NULL DEFAULT 0,
    charger_session_wh REAL,     -- the charger's own session counter at unplug
    lifetime_wh_start  REAL,     -- the charger's lifetime counter, for cross-checking
    lifetime_wh_end    REAL,
    last_ts_utc        TEXT,     -- poller bookkeeping, so a restart resumes cleanly
    last_session_wh    REAL,
    vehicle            TEXT,
    notes              TEXT,
    api_vehicle        TEXT,     -- Tesla the Fleet API saw charging here at matching current
    api_excluded       TEXT      -- '|'-joined Teslas the Fleet API showed were not charging here
);
"""


def open_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    db = sqlite3.connect(os.path.join(DATA_DIR, "twc_meter.db"))
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    have = {r["name"] for r in db.execute("PRAGMA table_info(samples)")}
    for col in ("prox_v", "pilot_high_v", "pilot_low_v"):
        if col not in have:
            db.execute(f"ALTER TABLE samples ADD COLUMN {col} REAL")
    have = {r["name"] for r in db.execute("PRAGMA table_info(sessions)")}
    for col in ("api_vehicle", "api_excluded"):
        if col not in have:
            db.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT")
    return db


def session_wh(row):
    return row["wh_off_peak"] + row["wh_partial_peak"] + row["wh_peak"]


def add_energy(db, sid, t0, t1, wh):
    for (season, period), part in split_energy(t0, t1, wh).items():
        db.execute(
            f"UPDATE sessions SET wh_{period} = wh_{period} + ?, cost_usd = cost_usd + ? "
            "WHERE id = ?",
            (part, part / 1000 * RATES[season][period], sid),
        )


# ----------------------------------------------------------------------------
# Car identification
# ----------------------------------------------------------------------------

SWAP_DROP_S = 60    # session timer falling by more than this while connected = a different car


def is_swap(prev, cur):
    """True if the charger started a new session between two connected polls:
    one car unplugged and another plugged in between polls. A charger reboot
    also resets the timer, so a falling uptime rules that out."""
    if not (prev and prev.get("connected") and cur.get("connected")):
        return False
    if prev.get("ss") is None or cur.get("ss") is None:
        return False
    if prev.get("uptime") is not None and cur.get("uptime") is not None \
            and cur["uptime"] < prev["uptime"]:
        return False
    return cur["ss"] < prev["ss"] - SWAP_DROP_S


def steady_current(samples):
    """The current a car settles at while charging (median of the top 2 A band),
    or None if it charged for under about three minutes."""
    amps = [s["current_a"] for s in samples
            if s["charging"] and s["current_a"] is not None and s["current_a"] > 5]
    if len(amps) < 6:
        return None
    top = max(amps)
    band = sorted(a for a in amps if a >= top - 2)
    mid = len(band) // 2
    return band[mid] if len(band) % 2 else (band[mid - 1] + band[mid]) / 2


def identify(row, samples):
    """(label, how) for a finished session."""
    amps = steady_current(samples)
    if row["api_vehicle"]:
        # Trust the API, unless the current clearly belongs to a different known car.
        other = match_car(amps, {row["api_vehicle"]}) if amps is not None else None
        mine = [c for c in CARS if c.get("name") == row["api_vehicle"]]
        if other and mine and abs(amps - float(mine[0]["steady_a"])) > STEADY_TOLERANCE_A:
            return other, (f"steady current {amps:.2f} A; Fleet API named "
                           f"{row['api_vehicle']}, which charges at {mine[0]['steady_a']} A")
        return row["api_vehicle"], "Tesla Fleet API"
    if session_wh(row) < 50:
        return "(no charge)", None
    if amps is None:
        return OTHER_EV_LABEL, "charged too briefly to recognize"
    excluded = set((row["api_excluded"] or "").split("|")) - {""}
    name = match_car(amps, excluded)
    if name:
        return name, f"steady current {amps:.2f} A"
    return OTHER_EV_LABEL, f"unrecognized steady current {amps:.2f} A"


def match_car(amps, excluded=()):
    """Name of the CARS entry whose steady current is within tolerance, or None."""
    best = None
    for car in CARS:
        if car.get("name") in excluded or num(car.get("steady_a")) is None:
            continue
        d = abs(amps - float(car["steady_a"]))
        if best is None or d < best[0]:
            best = (d, car["name"])
    return best[1] if best and best[0] <= STEADY_TOLERANCE_A else None


def session_samples(db, row, end=None):
    return db.execute(
        "SELECT * FROM samples WHERE ts_utc >= ? AND ts_utc <= ? ORDER BY ts_utc",
        (row["start_utc"], end or row["end_utc"] or iso(utcnow()))).fetchall()


def label_session(db, sid):
    row = db.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
    label, how = identify(row, session_samples(db, row))
    note = f"car: {how}" if how else None
    db.execute("UPDATE sessions SET vehicle = ?, notes = CASE WHEN ? IS NULL THEN notes "
               "ELSE COALESCE(notes || '; ', '') || ? END WHERE id = ?", (label, note, note, sid))
    return label, how


# ----------------------------------------------------------------------------
# Poller
# ----------------------------------------------------------------------------

API_RETRY_S = 600       # while charging, ask the Fleet API again this often until it's sure
API_MAX_TRIES = 6


def run():
    db = open_db()
    log(f"Metering Wall Connector at {TWC_HOST} every {POLL_SECONDS:g}s; data in {DATA_DIR}")

    row = db.execute(
        "SELECT * FROM sessions WHERE end_utc IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    sid = row["id"] if row else None
    last_ts = parse_iso(row["last_ts_utc"]) if row and row["last_ts_utc"] else None
    last_wh = row["last_session_wh"] if row else None
    counted = session_wh(row) if row else 0.0
    api_done = bool(row and row["api_vehicle"])
    if sid:
        log(f"Resuming open session #{sid}")

    history = deque()           # (time, wh counted so far this session) for power readings
    was_connected = None        # unknown until the first successful poll
    prev = None                 # last poll's readings, for spotting a car swap
    last_idle_store = 0.0
    unreachable = False
    api_tries, api_next = 0, 0.0
    charge_since = None         # when the contactor last closed (monotonic), for the API check

    def ask_fleet_api(sid, charging, current):
        """Record which of your Teslas is / isn't the car on this charger.
        Returns True once the answer is settled."""
        if not TESLA_API_ENABLED:
            return True
        try:
            res = _tesla_check(charging, current)
        except Exception as e:
            log(f"Fleet API: {e}")
            return False
        if res is None:
            return True                     # not set up
        found, excluded, errors = res
        if found:
            db.execute("UPDATE sessions SET api_vehicle = ?, vehicle = ? WHERE id = ?",
                       (found, found, sid))
            log(f"Session #{sid} -> {found} (Fleet API)")
            return True
        if excluded:
            old = db.execute("SELECT api_excluded FROM sessions WHERE id = ?",
                             (sid,)).fetchone()[0]
            names = sorted(set((old or "").split("|")) - {""} | set(excluded))
            db.execute("UPDATE sessions SET api_excluded = ? WHERE id = ?",
                       ("|".join(names), sid))
        return charging and not errors

    def finish(sid, end, swh, gap_ok, why=None):
        note = None if gap_ok else "meter offline at unplug"
        if why:
            note = f"{note}; {why}" if note else why
        db.execute(
            "UPDATE sessions SET end_utc = ?, charger_session_wh = ?, lifetime_wh_end = ?, "
            "notes = CASE WHEN ? IS NULL THEN notes ELSE COALESCE(notes || '; ', '') || ? END "
            "WHERE id = ?",
            (iso(end), swh, None if why else lifetime_wh(), note, note, sid),
        )
        row = db.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        log(f"Session #{sid} ended{' (' + why + ')' if why else ''}: "
            f"{session_wh(row) / 1000:.2f} kWh, est. ${row['cost_usd']:.2f}")
        label, how = label_session(db, sid)
        db.commit()
        log(f"Session #{sid} -> {label}{' (' + how + ')' if how else ''}")
        export_csv(db)

    while True:
        tick = time.monotonic()
        try:
            v = fetch("vitals")
        except Exception as e:
            if not unreachable:
                log(f"Can't reach the Wall Connector ({e}); retrying quietly")
                unreachable = True
            time.sleep(POLL_SECONDS)
            continue
        if unreachable:
            log("Wall Connector reachable again")
            unreachable = False

        now = utcnow()
        connected = bool(v.get("vehicle_connected"))
        charging = bool(v.get("contactor_closed"))
        swh = num(v.get("session_energy_wh"))
        ss = num(v.get("session_s"))
        amps = num(v.get("vehicle_current_a"))
        cur = dict(connected=connected, ss=ss, uptime=num(v.get("uptime_s")))
        prev_ts = last_ts
        if not charging:
            charge_since = None
        elif charge_since is None:
            charge_since = time.monotonic()
        swapped = sid is not None and is_swap(prev, cur)

        if swapped:
            # One car left and another arrived between two polls.
            finish(sid, prev_ts or now, last_wh, True, "next car plugged in within one poll")
            sid, counted = None, 0.0
            history.clear()

        if connected and sid is None:
            # A session starts - or was already under way when the meter started.
            if swapped:
                # The counter may still hold the last car's energy until charging starts.
                start, pre, note = now - timedelta(seconds=ss or 0), 0.0, None
            elif was_connected is False:
                # We saw the plug-in. The counter may still show the previous
                # session until charging begins, so don't count what's there now.
                start, pre, note = now, 0.0, None
            else:
                start = now - timedelta(seconds=ss) if ss else now
                pre = swh or 0.0
                note = "meter started mid-session" if pre else None
            sid = db.execute(
                "INSERT INTO sessions (start_utc, lifetime_wh_start, notes) VALUES (?, ?, ?)",
                (iso(start), None if swapped else lifetime_wh(), note),
            ).lastrowid
            counted = 0.0
            history.clear()
            if pre:
                add_energy(db, sid, start, now, pre)
                counted = pre
            last_ts, last_wh = now, swh
            log(f"Session #{sid}: vehicle connected")
            # At plug-in the API can only rule cars out; matching waits for steady charging.
            ask_fleet_api(sid, False, None)
            api_tries, api_done, api_next = 0, False, 0.0

        elif sid is not None:
            if swh is not None and last_wh is not None and last_ts is not None:
                # Counter went down -> it was reset (charge start, reboot): count from zero.
                delta = swh - last_wh if swh >= last_wh else swh
                if delta > 0:
                    add_energy(db, sid, last_ts, now, delta)
                    counted += delta
            last_ts, last_wh = now, swh
            # While it charges, the car is awake: ask the Fleet API until it's sure.
            if charging and amps is not None and amps >= 10 and not api_done \
                    and api_tries < API_MAX_TRIES and time.monotonic() >= api_next \
                    and time.monotonic() - charge_since >= 120:
                api_tries += 1
                api_done = ask_fleet_api(sid, True, amps)
                api_next = time.monotonic() + API_RETRY_S

        power_w = None
        if sid is not None:
            # Charging power from the energy counter over the last minute or so.
            history.append((now, counted))
            while len(history) > 1 and (now - history[1][0]).total_seconds() >= POWER_WINDOW:
                history.popleft()
            t_a, e_a = history[0]
            span = (now - t_a).total_seconds()
            if span >= POWER_WINDOW:
                power_w = (counted - e_a) / span * 3600
                db.execute("UPDATE sessions SET max_kw = MAX(max_kw, ?) WHERE id = ?",
                           (power_w / 1000, sid))
            db.execute("UPDATE sessions SET last_ts_utc = ?, last_session_wh = ? WHERE id = ?",
                       (iso(now), last_wh, sid))

        if sid is not None or time.monotonic() - last_idle_store >= IDLE_SAMPLE_EVERY:
            db.execute(
                "INSERT INTO samples (ts_utc, vehicle_connected, charging, evse_state, "
                "session_s, session_wh, current_a, grid_v, power_w, prox_v, pilot_high_v, "
                "pilot_low_v) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (iso(now), int(connected), int(charging), v.get("evse_state"), ss, swh,
                 amps, num(v.get("grid_v")), power_w,
                 num(v.get("prox_v")), num(v.get("pilot_high_v")), num(v.get("pilot_low_v"))),
            )
            if sid is None:
                last_idle_store = time.monotonic()

        if sid is not None and not connected:
            # Unplugged. If the meter was offline at the time, use the last time we saw it.
            gap_ok = prev_ts is not None and (now - prev_ts).total_seconds() <= 3 * POLL_SECONDS
            end = now if gap_ok or prev_ts is None else prev_ts
            finish(sid, end, swh, gap_ok or prev_ts is None)
            sid, last_ts, last_wh, counted = None, None, None, 0.0
            history.clear()

        db.commit()
        was_connected = connected
        prev = cur
        time.sleep(max(0.5, POLL_SECONDS - (time.monotonic() - tick)))


# ----------------------------------------------------------------------------
# Maintenance: split sessions that hold two cars, and re-run identification
# ----------------------------------------------------------------------------

def _replay(samples, t_start):
    """Energy by (season, period) from stored polls, the way run() counts it."""
    total, parts, mx = 0.0, {}, 0.0
    last_ts, last_wh = t_start, samples[0]["session_wh"] if samples else None
    for s in samples[1:] if samples else []:
        t, wh = parse_iso(s["ts_utc"]), s["session_wh"]
        if wh is not None and last_wh is not None:
            delta = wh - last_wh if wh >= last_wh else wh
            if delta > 0:
                for k, part in split_energy(last_ts, t, delta).items():
                    parts[k] = parts.get(k, 0.0) + part
                total += delta
        last_ts, last_wh = t, wh
        mx = max(mx, (s["power_w"] or 0) / 1000)
    return total, parts, mx


def split_swaps(db, apply=False):
    """Find sessions where one car replaced another within one poll, and split them."""
    found = 0
    for row in db.execute("SELECT * FROM sessions ORDER BY id").fetchall():
        smp = session_samples(db, row)
        cuts = [i for i in range(1, len(smp))
                if is_swap(dict(connected=smp[i - 1]["vehicle_connected"], ss=smp[i - 1]["session_s"]),
                           dict(connected=smp[i]["vehicle_connected"], ss=smp[i]["session_s"]))]
        if not cuts:
            continue
        found += 1
        if row["notes"] and "meter started mid-session" in row["notes"]:
            print(f"#{row['id']}: skipped (started mid-session, energy can't be replayed)")
            continue
        legs, edges = [], [0] + cuts + [len(smp)]
        for a, b in zip(edges, edges[1:]):
            leg = smp[a:b]
            t0 = parse_iso(row["start_utc"]) if a == 0 else \
                parse_iso(leg[0]["ts_utc"]) - timedelta(seconds=leg[0]["session_s"] or 0)
            legs.append((t0, leg) + _replay(leg, parse_iso(leg[0]["ts_utc"]) if a else t0))
        stored, replayed = session_wh(row), sum(l[2] for l in legs)
        print(f"#{row['id']}: {len(legs)} cars; stored {stored / 1000:.2f} kWh, "
              f"replayed {replayed / 1000:.2f} kWh")
        for t0, leg, wh, _, _ in legs:
            print(f"    from {local_str(iso(t0))}: {wh / 1000:.2f} kWh, "
                  f"steady {steady_current(leg) or 0:.2f} A")
        if abs(stored - replayed) > max(100, 0.01 * stored):
            print("    not split: replayed energy doesn't match what was logged")
            continue
        if not apply:
            continue
        for n, (t0, leg, wh, parts, mx) in enumerate(legs):
            cols = {f"wh_{p}": 0.0 for p in PERIODS}
            cost = 0.0
            for (season, period), part in parts.items():
                cols[f"wh_{period}"] += part
                cost += part / 1000 * RATES[season][period]
            last = n == len(legs) - 1
            vals = dict(cols, cost_usd=cost, max_kw=mx,
                        end_utc=row["end_utc"] if last else leg[-1]["ts_utc"],
                        charger_session_wh=row["charger_session_wh"] if last else leg[-1]["session_wh"],
                        lifetime_wh_end=row["lifetime_wh_end"] if last else None,
                        last_ts_utc=row["last_ts_utc"] if last else leg[-1]["ts_utc"],
                        last_session_wh=row["last_session_wh"] if last else leg[-1]["session_wh"])
            if n == 0:
                sets = ", ".join(f"{k} = ?" for k in vals)
                db.execute(f"UPDATE sessions SET {sets}, notes = COALESCE(notes || '; ', '') || ? "
                           "WHERE id = ?", (*vals.values(), "next car plugged in within one poll",
                                            row["id"]))
            else:
                vals.update(start_utc=iso(t0), notes=f"split from #{row['id']}")
                cols_sql = ", ".join(vals)
                new = db.execute(f"INSERT INTO sessions ({cols_sql}) VALUES "
                                 f"({', '.join('?' * len(vals))})", tuple(vals.values())).lastrowid
                print(f"    -> new session #{new}")
        db.commit()
    if not found:
        print("No sessions with two cars found.")


def relabel(db, apply=False):
    """Re-run car identification on finished sessions."""
    for row in db.execute("SELECT * FROM sessions WHERE end_utc IS NOT NULL ORDER BY start_utc"):
        smp = session_samples(db, row)
        label, how = identify(row, smp)
        amps = steady_current(smp)
        if row["vehicle"] and (how is None or amps is None):
            label, how = row["vehicle"], None    # nothing new to judge by: keep the name
        mark = "  " if label == row["vehicle"] else "->"
        print(f"#{row['id']:<4}{local_str(row['start_utc'])}  "
              f"{'' if amps is None else format(amps, '.2f') + ' A':>8}  "
              f"{row['vehicle'] or '':<20}{mark} {label}{'  (' + how + ')' if how else ''}")
        if apply and label != row["vehicle"]:
            label_session(db, row["id"])
    if apply:
        db.commit()
        export_csv(db)
    else:
        print("\nDry run: add --apply to save these labels.")


# ----------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------

def export_csv(db):
    path = os.path.join(DATA_DIR, "sessions.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["session", "start", "end", "vehicle", "wall_kwh", "kwh_off_peak",
                    "kwh_partial_peak", "kwh_peak", "est_cost_usd", "max_kw",
                    "charger_session_kwh", "lifetime_counter_kwh", "notes"])
        for r in db.execute("SELECT * FROM sessions ORDER BY id"):
            life = ""
            if r["lifetime_wh_start"] is not None and r["lifetime_wh_end"] is not None:
                life = round((r["lifetime_wh_end"] - r["lifetime_wh_start"]) / 1000, 3)
            w.writerow([
                r["id"], local_str(r["start_utc"]), local_str(r["end_utc"]), r["vehicle"] or "",
                round(session_wh(r) / 1000, 3), round(r["wh_off_peak"] / 1000, 3),
                round(r["wh_partial_peak"] / 1000, 3), round(r["wh_peak"] / 1000, 3),
                round(r["cost_usd"], 2), round(r["max_kw"], 2),
                "" if r["charger_session_wh"] is None else round(r["charger_session_wh"] / 1000, 3),
                life, r["notes"] or "",
            ])
    return path


def report(db, month=None):
    if month:
        y, m = (int(x) for x in month.split("-"))
    else:
        today = datetime.now(LOCAL_TZ)
        y, m = today.year, today.month
    start = datetime(y, m, 1, tzinfo=LOCAL_TZ)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=LOCAL_TZ)
    rows = db.execute("SELECT * FROM sessions WHERE start_utc >= ? AND start_utc < ? "
                      "ORDER BY start_utc", (iso(start), iso(end))).fetchall()
    if not rows:
        print(f"No sessions logged in {y}-{m:02d}.")
        return

    groups = {}
    for r in rows:
        if r["vehicle"]:
            name = r["vehicle"]
        elif r["end_utc"] is None:
            name = "(charging now)"
        else:
            name = OTHER_EV_LABEL
        g = groups.setdefault(name, dict(n=0, wh=0.0, off=0.0, cost=0.0))
        g["n"] += 1
        g["wh"] += session_wh(r)
        g["off"] += r["wh_off_peak"]
        g["cost"] += r["cost_usd"]

    def pct(part, whole):
        return f"{part / whole:.0%}" if whole else "-"

    print(f"Wall Connector energy, {start:%B %Y}\n")
    print(f"{'Vehicle':<22}{'Sessions':>9}{'Wall kWh':>10}{'Off-peak':>10}{'Est. cost':>11}")
    print("-" * 62)
    tot = dict(n=0, wh=0.0, off=0.0, cost=0.0)
    for name, g in sorted(groups.items(), key=lambda kv: -kv[1]["wh"]):
        print(f"{name[:21]:<22}{g['n']:>9}{g['wh'] / 1000:>10.1f}{pct(g['off'], g['wh']):>10}"
              f"{'$' + format(g['cost'], ',.2f'):>11}")
        for k in tot:
            tot[k] += g[k]
    print("-" * 62)
    print(f"{'Total':<22}{tot['n']:>9}{tot['wh'] / 1000:>10.1f}{pct(tot['off'], tot['wh']):>10}"
          f"{'$' + format(tot['cost'], ',.2f'):>11}")

    slipped = [r for r in rows if r["wh_peak"] + r["wh_partial_peak"] >= 100]
    if slipped:
        print("\nSessions that drew energy outside off-peak:")
        for r in slipped:
            print(f"  #{r['id']:<5}{local_str(r['start_utc'])}  {r['vehicle'] or '?':<20}"
                  f"peak {r['wh_peak'] / 1000:.1f} kWh, partial-peak "
                  f"{r['wh_partial_peak'] / 1000:.1f} kWh")
    print(f"\nCSV: {export_csv(db)}")


# ----------------------------------------------------------------------------
# Tesla Fleet API  (car identification; set up with 'python3 twc_meter.py auth')
# ----------------------------------------------------------------------------

def _tesla_cfg_path():
    return os.path.join(DATA_DIR, "tesla_config.json")


def _tesla_load():
    p = _tesla_cfg_path()
    return json.load(open(p)) if os.path.exists(p) else None


def _tesla_save(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_tesla_cfg_path(), "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(_tesla_cfg_path(), 0o600)


def _tesla_post(url, data, token=None, timeout=30):
    body = urllib.parse.urlencode(data).encode()
    hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _tesla_refresh(cfg):
    resp = _tesla_post(
        f"{TESLA_AUTH_HOST}/oauth2/v3/token",
        {"grant_type": "refresh_token", "client_id": cfg["client_id"],
         "client_secret": cfg["client_secret"], "refresh_token": cfg["refresh_token"]},
    )
    cfg.update(access_token=resp["access_token"],
               refresh_token=resp.get("refresh_token", cfg["refresh_token"]),
               token_expiry=time.time() + resp.get("expires_in", 28800) - 300)
    _tesla_save(cfg)
    return cfg


def _tesla_get(path, cfg):
    if time.time() >= cfg.get("token_expiry", 0):
        cfg = _tesla_refresh(cfg)
    url = TESLA_FLEET_BASE + path
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {cfg['access_token']}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode()), cfg


def _tesla_check(twc_charging, twc_current):
    """Ask the Fleet API which of your Teslas is on this charger.

    Returns (found, excluded, errors) or None if the API isn't set up:
      found     name of the Tesla charging at the same current as the charger
                (only decided while the charger is delivering current)
      excluded  Teslas that are definitely not the car on this charger
      errors    how many cars didn't answer (asleep, offline)"""
    cfg = _tesla_load()
    if not cfg or not cfg.get("access_token"):
        return None
    data, cfg = _tesla_get("/api/1/vehicles", cfg)
    found, excluded, errors = None, [], 0
    for v in data.get("response", []):
        name = v.get("display_name") or v.get("vin")
        try:
            vd, cfg = _tesla_get(
                f"/api/1/vehicles/{v['id']}/vehicle_data?endpoints=charge_state", cfg)
        except Exception:
            errors += 1     # asleep or unreachable: says nothing either way
            continue
        cs = vd.get("response", {}).get("charge_state", {})
        state = cs.get("charging_state")
        if state in ("Disconnected", None, ""):
            excluded.append(name)
        elif twc_charging:
            car_a = num(cs.get("charger_actual_current"))
            if state == "Charging" and car_a is not None and twc_current is not None \
                    and abs(car_a - twc_current) <= 3 and not cs.get("fast_charger_present"):
                found = found or name
            else:
                excluded.append(name)   # plugged in somewhere, but not drawing this current
    return found, excluded, errors


def cmd_auth():
    """Interactive OAuth setup: opens your browser, catches the callback, saves tokens."""
    import base64
    import hashlib
    import http.server
    import secrets as _sec
    import webbrowser

    cfg = _tesla_load() or {}
    if cfg.get("client_id"):
        print(f"Existing client_id: {cfg['client_id']}")
        ans = input("Use it? [Y/n] ").strip().lower()
        if ans in ("n", "no"):
            cfg = {}

    if not cfg.get("client_id"):
        cfg["client_id"] = input("Client ID: ").strip()
    if not cfg.get("client_secret"):
        cfg["client_secret"] = input("Client Secret: ").strip()

    # Step 1: partner registration (one-time, required before user tokens work)
    print("Registering app with Tesla Fleet API...")
    try:
        pr = _tesla_post(
            f"{TESLA_AUTH_HOST}/oauth2/v3/token",
            {"grant_type": "client_credentials", "client_id": cfg["client_id"],
             "client_secret": cfg["client_secret"], "scope": "openid",
             "audience": TESLA_FLEET_BASE},
        )
        pt = pr["access_token"]
        if not TESLA_APP_DOMAIN:
            raise RuntimeError("set tesla_app_domain in settings.json")
        body = json.dumps({"domain": TESLA_APP_DOMAIN}).encode()
        req = urllib.request.Request(
            f"{TESLA_FLEET_BASE}/api/1/partner_accounts",
            data=body,
            headers={"Authorization": f"Bearer {pt}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            reg = json.loads(r.read().decode())
        print(f"Partner registered: {reg.get('response', {}).get('cn', 'ok')}")
    except Exception as e:
        print(f"Partner registration warning: {e} (continuing anyway)")

    verifier = _sec.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = _sec.token_urlsafe(16)

    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": cfg["client_id"],
        "redirect_uri": TESLA_REDIRECT_URI,
        "scope": TESLA_SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    auth_url = f"{TESLA_AUTH_HOST}/oauth2/v3/authorize?{params}"

    result = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result["code"] = q.get("code", [None])[0]
            result["state"] = q.get("state", [None])[0]
            body = b"<h1>Authorized. You can close this tab.</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 8585), _Handler)
    print(f"\nOpening Tesla login in your browser...")
    print(f"If it doesn't open automatically, visit:\n  {auth_url}\n")
    webbrowser.open(auth_url)
    print("Waiting for callback (60 s)...")
    srv.timeout = 60
    while not result.get("code"):
        srv.handle_request()
    srv.server_close()

    if result.get("state") != state:
        print("Error: state mismatch — possible CSRF")
        return 1
    if not result.get("code"):
        print("Error: no authorization code received")
        return 1

    resp = _tesla_post(
        f"{TESLA_AUTH_HOST}/oauth2/v3/token",
        {"grant_type": "authorization_code", "client_id": cfg["client_id"],
         "client_secret": cfg["client_secret"], "code": result["code"],
         "redirect_uri": TESLA_REDIRECT_URI, "code_verifier": verifier},
    )
    cfg.update(access_token=resp["access_token"],
               refresh_token=resp.get("refresh_token", ""),
               token_expiry=time.time() + resp.get("expires_in", 28800) - 300)
    _tesla_save(cfg)
    print(f"\nTokens saved to {_tesla_cfg_path()}")

    # Verify: list vehicles
    data, _ = _tesla_get("/api/1/vehicles", cfg)
    vehicles = data.get("response", [])
    if vehicles:
        print("Vehicles on this account:")
        for v in vehicles:
            print(f"  {v.get('display_name', '?')} ({v.get('vin', '?')})")
    else:
        print("No vehicles found on this account.")
    return 0


def dashboard_sessions(db):
    """Finished sessions as plain dicts for the dashboard, newest first."""
    out = []
    for r in db.execute("SELECT * FROM sessions WHERE end_utc IS NOT NULL ORDER BY start_utc DESC"):
        s = parse_iso(r["start_utc"]).astimezone(LOCAL_TZ)
        e = parse_iso(r["end_utc"]).astimezone(LOCAL_TZ)
        out.append({
            "id": r["id"],
            "start_local": s.strftime("%Y-%m-%d %H:%M"),
            "end_local": e.strftime("%H:%M" if e.date() == s.date() else "%b %d %H:%M"),
            "month": s.strftime("%Y-%m"),
            "wh_off_peak": round(r["wh_off_peak"]),
            "wh_partial_peak": round(r["wh_partial_peak"]),
            "wh_peak": round(r["wh_peak"]),
            "total_wh": round(session_wh(r)),
            "cost_usd": round(r["cost_usd"], 2),
            "max_kw": round(r["max_kw"], 2),
            "vehicle": r["vehicle"] or OTHER_EV_LABEL,
            "duration_min": round((e - s).total_seconds() / 60),
        })
    return out


def cmd_serve(port=4080, bind="0.0.0.0"):
    """Serve the dashboard (dashboard.html next to this script) at http://<bind>:<port>/"""
    import http.server

    template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")

    def build_page():
        with open(template_path) as f:
            template = f.read()
        db = open_db()
        try:
            data = json.dumps(dashboard_sessions(db))
        finally:
            db.close()
        return template.replace("__SESSIONS_JSON__", data.replace("</", "<\\/"))

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/", "/index.html"):
                self.send_response(404)
                self.end_headers()
                return
            try:
                body = build_page().encode()
                status = 200
            except Exception as e:
                log(f"dashboard error: {e}")
                body, status = b"Dashboard error; see the log.", 500
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    server = http.server.ThreadingHTTPServer((bind, port), _Handler)
    log(f"Dashboard at http://{'localhost' if bind in ('0.0.0.0', '127.0.0.1') else bind}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Dashboard stopped")
    return 0


def probe(host=None):
    h = host or TWC_HOST
    print(f"Wall Connector at {h}")
    try:
        ver = fetch("version", h)
        vit = fetch("vitals", h)
        life = fetch("lifetime", h)
    except Exception as e:
        print(f"  Not reachable: {e}\n"
              "  Check that the IP/hostname is right, this computer is on the same home\n"
              "  network, and the unit is a Gen 3 or Universal Wall Connector on Wi-Fi.")
        return 1
    try:
        wifi = fetch("wifi_status", h)
    except Exception:
        wifi = {}
    print(f"  Firmware          {ver.get('firmware_version')}")
    print(f"  Part / serial     {ver.get('part_number')} / {ver.get('serial_number')}")
    if wifi:
        print(f"  Wi-Fi signal      {wifi.get('wifi_signal_strength')}%  "
              f"(RSSI {wifi.get('wifi_rssi')} dBm)")
    print(f"  Car plugged in    {'yes' if vit.get('vehicle_connected') else 'no'}")
    print(f"  Charging          {'yes' if vit.get('contactor_closed') else 'no'}")
    print(f"  Current / voltage {vit.get('vehicle_current_a')} A / {vit.get('grid_v')} V")
    print(f"  Session energy    {(num(vit.get('session_energy_wh')) or 0) / 1000:.2f} kWh")
    print(f"  Lifetime energy   {(num(life.get('energy_wh')) or 0) / 1000:,.1f} kWh "
          f"over {life.get('charge_starts')} charge starts")
    print("\nRaw /api/1/vitals:")
    print(json.dumps(vit, indent=2))
    return 0


def main():
    global TWC_HOST
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", help="Wall Connector IP or hostname (overrides TWC_HOST)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="check the charger is reachable and show its readings")
    sub.add_parser("run", help="poll forever and log sessions")
    rp = sub.add_parser("report", help="per-car summary for a month")
    rp.add_argument("month", nargs="?", help="YYYY-MM (default: this month)")
    sub.add_parser("export", help="rewrite sessions.csv")
    sub.add_parser("auth", help="set up Tesla Fleet API credentials (OAuth)")
    for name, hlp in (("relabel", "re-identify the car on finished sessions"),
                      ("split", "split sessions where one car replaced another between polls")):
        sp_ = sub.add_parser(name, help=hlp)
        sp_.add_argument("--apply", action="store_true", help="save changes (default: dry run)")
    sp = sub.add_parser("serve", help="serve the dashboard at http://localhost:4080/")
    sp.add_argument("--port", type=int, default=4080)
    sp.add_argument("--bind", default="0.0.0.0",
                    help="address to listen on (127.0.0.1 = this computer only)")
    args = p.parse_args()
    if args.host:
        TWC_HOST = args.host
    check_settings()

    if args.cmd == "probe":
        return probe()
    if args.cmd == "run":
        try:
            run()
        except KeyboardInterrupt:
            log("Stopped")
        return 0
    db = open_db()
    if args.cmd == "report":
        report(db, args.month)
    elif args.cmd == "export":
        print(export_csv(db))
    elif args.cmd == "relabel":
        relabel(db, args.apply)
    elif args.cmd == "split":
        split_swaps(db, args.apply)
    elif args.cmd == "auth":
        return cmd_auth()
    elif args.cmd == "serve":
        return cmd_serve(args.port, args.bind)
    return 0


if __name__ == "__main__":
    sys.exit(main())
