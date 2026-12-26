import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")


def db_path():
    value = os.getenv("POLICE_ALERTS_DB", "data/police_alerts.sqlite3")
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_received(value):
    text = " ".join(str(value or "").split())
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=ET).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ET)
        return dt.astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Unrecognized received time: {text!r}") from exc


def clean(value):
    return " ".join(str(value if value is not None else "").split())


SUFFIXES = {
    "STREET": "ST", "ROAD": "RD", "AVENUE": "AVE", "DRIVE": "DR",
    "BOULEVARD": "BLVD", "LANE": "LN", "COURT": "CT", "PLACE": "PL",
    "PARKWAY": "PKWY", "TURNPIKE": "TPKE", "TERRACE": "TER",
    "CIRCLE": "CIR", "HIGHWAY": "HWY", "PLAZA": "PLZ", "TRAIL": "TRL",
}


def normalize_location(value):
    return clean(value).upper()


def split_location(value):
    """Return (masked block, street) or (None, normalized location)."""
    loc = normalize_location(value)
    m = re.match(r"^(\d+X*)\s+(.+)$", loc)
    if m:
        return m.group(1), m.group(2)
    return None, loc


def street_names(value):
    loc = normalize_location(value)
    if not loc:
        return []
    if "/" in loc:
        parts = [clean(p) for p in loc.split("/")]
        return [re.sub(r"^\d+X*\s+", "", p) for p in parts if p]
    _, street = split_location(loc)
    return [street]


def canonical_street(value):
    words = re.sub(r"[.,]", " ", normalize_location(value)).split()
    return " ".join(SUFFIXES.get(w, w) for w in words)


CATEGORY_RULES = [
    ("Welfare and sensitive", r"DOMESTIC|WELFARE|MISSING|RUNAWAY|JUVENIL|SUICID|MENTAL|OVERDOSE|SEXUAL|RAPE|ABUSE|CHILD"),
    ("Traffic", r"\bMVA\b|ACCIDENT|HIT\s*&\s*RUN|DISABLED VEHICLE|PARKING|TRAFFIC|DUI|DRIVING UNDER THE INFLUENCE|RECKLESS|ROAD|PD-HAZCON|FUNERAL|ABANDONED VEHICLE"),
    ("Assault and weapons", r"ASSAULT|SHOOTING|SHOTS|WEAPON|ROBBERY|FIGHT|STABBING|HOMICIDE|THREAT|CARJACK"),
    ("Theft and property", r"LARCENY|THEFT|BURGL|BREAKING|VANDAL|FRAUD|TRESPASS|FOUND PROPERTY|LOST PROPERTY|STOLEN|SHOPLIFT|ARSON"),
    ("Disturbances", r"DISTURB|NOISE|DISORDER|SUSPICIOUS|SOLICIT|HARASS|LOITER|ALCOHOL"),
    ("Alarms", r"ALARM"),
    ("Service and other", r"ANIMAL|ASSIST|POLICE SERVICE|SERVICE"),
]


def categorize(call_type):
    t = clean(call_type).upper()
    for category, pattern in CATEGORY_RULES:
        if re.search(pattern, t):
            return category
    return "Service and other"


SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 unique_key TEXT NOT NULL UNIQUE,
 county_id TEXT NOT NULL,
 call_type TEXT NOT NULL,
 normalized_type TEXT NOT NULL,
 category TEXT NOT NULL,
 location TEXT NOT NULL,
 streets TEXT NOT NULL,
 received_at TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT '',
 priority TEXT NOT NULL DEFAULT '',
 beat TEXT NOT NULL DEFAULT '',
 first_seen TEXT NOT NULL,
 last_seen TEXT NOT NULL,
 presence TEXT NOT NULL CHECK (presence IN ('active','inactive','imported')),
 missed_polls INTEGER NOT NULL DEFAULT 0,
 source TEXT NOT NULL DEFAULT 'county',
 baseline INTEGER NOT NULL DEFAULT 0,
 time_precision TEXT NOT NULL DEFAULT 'second'
);
CREATE INDEX IF NOT EXISTS calls_received ON calls(received_at);
CREATE INDEX IF NOT EXISTS calls_presence ON calls(presence);
CREATE TABLE IF NOT EXISTS call_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 call_id INTEGER NOT NULL REFERENCES calls(id),
 observed_at TEXT NOT NULL,
 status TEXT NOT NULL,
 priority TEXT NOT NULL,
 call_type TEXT NOT NULL,
 presence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS geocodes (
 location TEXT PRIMARY KEY,
 latitude REAL,
 longitude REAL,
 precision TEXT NOT NULL,
 detail TEXT NOT NULL DEFAULT '',
 attempts INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collection_runs (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 started_at TEXT NOT NULL,
 finished_at TEXT NOT NULL,
 success INTEGER NOT NULL,
 call_count INTEGER NOT NULL DEFAULT 0,
 new_count INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 1,
 error TEXT NOT NULL DEFAULT '',
 gap_seconds INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS metadata (
 key TEXT PRIMARY KEY,
 value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path=None):
        self.path = Path(path) if path else db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            with c:
                yield c
        finally:
            c.close()

    @staticmethod
    def normalize(call):
        if not isinstance(call, dict):
            raise ValueError("Call is not an object")
        county_id = clean(call.get("id"))
        call_type = clean(call.get("type"))
        if not county_id or not call_type:
            raise ValueError("Call is missing an ID or call type")
        received = parse_received(call.get("received"))
        location = clean(call.get("location"))
        return {
            "unique_key": f"{county_id}_{iso(received)}",
            "_approximate_time": not bool(re.search(r"\d{1,2}:\d{2}:\d{2}", str(call.get("received") or ""))),
            "county_id": county_id,
            "call_type": call_type,
            "normalized_type": call_type.upper(),
            "category": categorize(call_type),
            "location": location,
            "streets": json.dumps(street_names(location)),
            "received_at": iso(received),
            "status": clean(call.get("status")),
            "priority": clean(call.get("priority")),
            "beat": clean(call.get("beat")),
        }

    @staticmethod
    def _find_existing(c, n):
        row = c.execute("SELECT * FROM calls WHERE unique_key=?", (n["unique_key"],)).fetchone()
        if row is not None:
            return row
        # Table fallback and legacy imports only provide minute precision.
        received = datetime.fromisoformat(n["received_at"])
        start = received.replace(second=0, microsecond=0)
        end = start + timedelta(minutes=1)
        candidates = c.execute(
            "SELECT * FROM calls WHERE county_id=? AND received_at>=? AND received_at<?",
            (n["county_id"], iso(start), iso(end)),
        ).fetchall()
        if len(candidates) == 1:
            candidate = candidates[0]
            if n["_approximate_time"]:
                return candidate
            if candidate["time_precision"] == "minute":
                c.execute(
                    "UPDATE calls SET unique_key=?, received_at=?, time_precision='second' WHERE id=?",
                    (n["unique_key"], n["received_at"], candidate["id"]),
                )
                return c.execute("SELECT * FROM calls WHERE id=?", (candidate["id"],)).fetchone()
        return None

    @staticmethod
    def _history(c, call_id, now):
        c.execute(
            """INSERT INTO call_history(call_id, observed_at, status, priority, call_type, presence)
               SELECT id, ?, status, priority, call_type, presence FROM calls WHERE id=?""",
            (now, call_id),
        )

    def save_poll(self, calls, started=None, now=None, attempts=1, interval=300):
        # Validate the entire snapshot before changing any stored data.
        normalized = {}
        for call in calls:
            n = self.normalize(call)
            normalized[n["unique_key"]] = n
        now_dt = now or utcnow()
        stamp = iso(now_dt)
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            baseline = c.execute("SELECT 1 FROM metadata WHERE key='baseline_completed'").fetchone() is None
            previous = c.execute("SELECT finished_at FROM collection_runs WHERE success=1 ORDER BY id DESC LIMIT 1").fetchone()
            gap = 0
            if previous:
                elapsed = int((now_dt - datetime.fromisoformat(previous[0])).total_seconds())
                if elapsed > max(interval * 2, interval + 120):
                    gap = elapsed
            new_count = 0
            seen_ids = set()
            for n in normalized.values():
                row = self._find_existing(c, n)
                if row is None:
                    cur = c.execute(
                        """INSERT INTO calls(unique_key,county_id,call_type,normalized_type,category,location,
                           streets,received_at,status,priority,beat,first_seen,last_seen,presence,source,baseline,time_precision)
                           VALUES (:unique_key,:county_id,:call_type,:normalized_type,:category,:location,
                            :streets,:received_at,:status,:priority,:beat,:now,:now,'active','county',:baseline,:precision)""",
                        {**n, "now": stamp, "baseline": int(baseline), "precision": "minute" if n["_approximate_time"] else "second"},
                    )
                    cid = cur.lastrowid
                    new_count += 1
                    self._history(c, cid, stamp)
                else:
                    cid = row["id"]
                    c.execute(
                        """UPDATE calls SET call_type=:call_type, normalized_type=:normalized_type,
                           category=:category, location=:location, streets=:streets, status=:status,
                           priority=:priority, beat=:beat, last_seen=:now, presence='active', missed_polls=0
                           WHERE id=:id""",
                        {**n, "now": stamp, "id": cid},
                    )
                    if (row["status"], row["priority"], row["call_type"], row["presence"]) != (
                        n["status"], n["priority"], n["call_type"], "active"
                    ):
                        self._history(c, cid, stamp)
                seen_ids.add(cid)
            for row in c.execute("SELECT id, missed_polls FROM calls WHERE presence='active'").fetchall():
                if row["id"] in seen_ids:
                    continue
                missed = row["missed_polls"] + 1
                presence = "inactive" if missed >= 2 else "active"
                c.execute("UPDATE calls SET missed_polls=?, presence=? WHERE id=?", (missed, presence, row["id"]))
                if presence == "inactive":
                    self._history(c, row["id"], stamp)
            c.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES ('baseline_completed',?)", (stamp,))
            c.execute(
                """INSERT INTO collection_runs(started_at,finished_at,success,call_count,new_count,attempts,gap_seconds)
                   VALUES (?,?,1,?,?,?,?)""",
                (iso(started or now_dt), stamp, len(normalized), new_count, attempts, gap),
            )
        return new_count

    def save_failure(self, started, error, attempts):
        with self.connect() as c:
            c.execute(
                "INSERT INTO collection_runs(started_at,finished_at,success,attempts,error) VALUES (?,?,0,?,?)",
                (iso(started), iso(utcnow()), attempts, str(error)[:1000]),
            )

    def import_legacy(self, rows):
        added = 0
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            for row in rows:
                legacy_id, call_type, location, received, posted_at = row
                county_id = str(legacy_id).split("_", 1)[0]
                n = self.normalize({"id": county_id, "type": call_type, "location": location, "received": received})
                if isinstance(posted_at, datetime):
                    if posted_at.tzinfo is None:
                        posted_at = posted_at.replace(tzinfo=timezone.utc)
                    seen = iso(posted_at)
                else:
                    seen = n["received_at"]
                cur = c.execute(
                    """INSERT OR IGNORE INTO calls(unique_key,county_id,call_type,normalized_type,category,location,
                       streets,received_at,first_seen,last_seen,presence,source,baseline,time_precision)
                       VALUES (:unique_key,:county_id,:call_type,:normalized_type,:category,:location,
                       :streets,:received_at,:seen,:seen,'imported','legacy',1,'minute')""",
                    {**n, "seen": seen},
                )
                if cur.rowcount:
                    added += 1
                    self._history(c, cur.lastrowid, seen)
            c.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES ('legacy_import_completed',?)", (iso(utcnow()),))
        return added

    def get_meta(self, key):
        with self.connect() as c:
            row = c.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def all_calls(self):
        with self.connect() as c:
            rows = c.execute(
                """SELECT c.*, g.latitude, g.longitude, COALESCE(g.precision,'pending') AS precision,
                          COALESCE(g.detail,'') AS geocode_detail
                   FROM calls c LEFT JOIN geocodes g ON g.location=UPPER(c.location)
                   ORDER BY c.received_at DESC, c.id DESC"""
            ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            d["streets"] = json.loads(d["streets"])
            result.append(d)
        return result

    def detail(self, call_id):
        with self.connect() as c:
            row = c.execute(
                """SELECT c.*, g.latitude, g.longitude, COALESCE(g.precision,'pending') AS precision,
                          COALESCE(g.detail,'') AS geocode_detail
                   FROM calls c LEFT JOIN geocodes g ON g.location=UPPER(c.location) WHERE c.id=?""",
                (call_id,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["streets"] = json.loads(d["streets"])
            d["history"] = [dict(r) for r in c.execute(
                "SELECT observed_at,status,priority,call_type,presence FROM call_history WHERE call_id=? ORDER BY id",
                (call_id,),
            )]
            return d

    def status(self, interval=300):
        with self.connect() as c:
            last = c.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 1").fetchone()
            success = c.execute("SELECT * FROM collection_runs WHERE success=1 ORDER BY id DESC LIMIT 1").fetchone()
            runs = [dict(r) for r in c.execute("SELECT * FROM collection_runs ORDER BY id DESC LIMIT 20")]
            total = c.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        stale = True
        if success:
            age = (utcnow() - datetime.fromisoformat(success["finished_at"])).total_seconds()
            stale = age > max(interval * 2 + 120, 720)
        return {
            "last_run": dict(last) if last else None,
            "last_success": success["finished_at"] if success else None,
            "stale": stale,
            "total": total,
            "interval": interval,
            "runs": runs,
        }
