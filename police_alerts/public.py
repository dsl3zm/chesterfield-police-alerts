"""Build a filtered, static copy of the police alerts website for GitHub Pages."""
import hashlib
import hmac
import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as XML
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urlparse

from . import geocode as geo
from .collector import fetch_calls, validate
from .storage import ET, categorize, clean, iso, street_names, utcnow, Store

log = logging.getLogger("police_alerts")
DEFAULT_URL = "https://dsl3zm.github.io/chesterfield-police-alerts/"
RETENTION_DAYS = 30
INTERVAL = 900
STATIC = Path(__file__).resolve().parent / "static"

# Only reviewed call types are published. New or unrecognized types stay private.
PUBLIC_TYPES = {
    "MVA", "MVA-NO INJ", "MVA-INJ", "MVA-INJURY", "MVA NO INJ", "MVA INJ",
    "MVA WITH INJURIES", "MVA-WITH INJURIES", "MVA-HIT & RUN", "MVA HIT & RUN",
    "HIT & RUN", "HIT AND RUN", "DISABLED VEHICLE", "PARKING VIOLATION",
    "PARKING COMPLAINT", "TRAFFIC", "TRAFFIC COMPLAINT", "TRAFFIC HAZARD",
    "TRAFFIC STOP", "TRAFFIC CONTROL", "RECKLESS DRIVING", "RECKLESS DRIVER",
    "DUI", "DRIVING UNDER THE IN", "DRIVING UNDER THE INFLUENCE",
    "PD-HAZCON", "ABANDONED VEHICLE", "ROAD HAZARD", "FUNERAL ESCORT",
    "MOTOR VEHICLE ACCIDENT", "ACCIDENT",
    "LARCENY", "LARCENY FROM MOTOR VEHICLE", "LARCENY FROM AUTO",
    "MOTOR VEHICLE THEFT", "STOLEN VEHICLE", "THEFT", "BURGLARY",
    "BREAKING & ENTERING", "BREAKING AND ENTERING", "VANDALISM", "FRAUD",
    "TRESPASSING", "TRESPASS", "FOUND PROPERTY", "LOST PROPERTY", "SHOPLIFTING",
    "DISTURBANCE", "DISORDERLY/DISTURBANCE", "DISORDERLY CONDUCT",
    "NOISE COMPLAINT", "NOISE", "SUSPICIOUS SITUATION", "SUSPICIOUS PERSON",
    "SUSPICIOUS VEHICLE", "SUSPICIOUS ACTIVITY", "LOITERING", "FIREWORKS",
    "ALARM", "BURGLAR ALARM", "ALARM-BURGLARY", "COMMERCIAL ALARM",
    "RESIDENTIAL ALARM", "CAR ALARM", "AUDIBLE ALARM",
    "BARKING DOG", "ANIMAL COMPLAINT", "ANIMAL", "POLICE SERVICE",
    "ASSIST", "ASSIST OTHER AGENCY", "PD RESPONSE FOR CRA",
    "ASSAULT", "SIMPLE ASSAULT", "AGGRAVATED ASSAULT", "FIGHT",
    "WEAPONS OFFENSE", "WEAPONS VIOLATION", "ROBBERY", "SHOTS FIRED",
}
SENSITIVE = re.compile(
    r"DOMEST|WELFARE|MISSING|RUNAWAY|JUV|\bJUV|CHILD|MINOR|SUICID|MENTAL|"
    r"OVERDOSE|\bSEX|RAPE|ABUSE|KIDNAP|ABDUCT|HOMICIDE|DEATH|DEAD|DECEASED|"
    r"INDECENT|STALK|HARASS|PROTECTIVE|SELF.?HARM|CRISIS|MEDICAL|DRUG|911",
    re.I,
)
PUBLIC_STATUSES = {
    "": "", "dispatched": "Dispatched", "on scene": "On Scene",
    "en route": "En Route", "enroute": "En Route", "pending": "Pending",
    "received": "Received", "arrived": "Arrived", "active": "Active",
    "closed": "Closed", "cleared": "Cleared", "assigned": "Assigned",
}
STREET = re.compile(r"[A-Z0-9][A-Z0-9 .'\-]*")


def is_public_type(value):
    t = clean(value).upper()
    return t in PUBLIC_TYPES and not SENSITIVE.search(t)


def mask_number(number):
    if len(number) <= 2:
        return "X" * len(number)
    return number[:-2] + "XX"


def public_location(value):
    """Keep masked blocks and intersections; remove exact house numbers."""
    loc = clean(value).upper()
    if not loc:
        return ""

    def street(part):
        part = clean(part)
        m = re.match(r"^(\d+)(X*)\s+(.+)$", part)
        if m:
            number, xs, rest = m.groups()
            if xs:
                masked = number + xs
                # Require at least the last two characters to be masked.
                if len(xs) < 2:
                    masked = mask_number(number + "0" * len(xs))
            else:
                masked = mask_number(number)
            part = masked + " " + rest
        if not STREET.fullmatch(part):
            return None
        # Remove any additional numeric house-like details, while retaining route numbers.
        words = part.split()
        for i, word in enumerate(words):
            if i == 0 and re.fullmatch(r"\d*X+", word):
                continue
            if re.search(r"\d", word):
                previous = words[i - 1] if i else ""
                if previous in ("ROUTE", "RT", "US", "I", "SR", "VA") and word.isdigit():
                    continue
                if re.fullmatch(r"(?:I|US|SR|VA)-\d+", word):
                    continue
                if re.fullmatch(r"\d+(?:ST|ND|RD|TH)", word):
                    continue
                return None
        if any(w in ("APT", "APARTMENT", "UNIT", "SUITE", "STE", "ROOM", "BLDG") for w in words):
            return None
        return part

    parts = loc.split("/")
    if len(parts) > 2:
        return ""
    cleaned = [street(p) for p in parts]
    if any(p is None for p in cleaned):
        return ""
    return " / ".join(cleaned)


def public_id(county_id, received):
    minute = datetime.fromisoformat(received).astimezone(timezone.utc).replace(second=0, microsecond=0)
    digest = hashlib.sha256(f"public-call:{county_id}:{iso(minute)}".encode()).hexdigest()
    return str(int(digest[:12], 16) or 1)


def minute_time(value):
    return iso(datetime.fromisoformat(value).replace(second=0, microsecond=0))


def safe_token(value):
    text = clean(value)
    return text if re.fullmatch(r"[A-Za-z0-9\-]{0,12}", text) else ""


def sanitize_call(c):
    """Return an allowlisted public representation, or None."""
    if not is_public_type(c.get("call_type")):
        return None
    for h in c.get("history", []):
        if not is_public_type(h.get("call_type")):
            return None
    received = minute_time(c["received_at"])
    county_id = safe_token(c.get("county_id"))
    if not county_id:
        return None
    location = public_location(c.get("location"))
    lat, lon = c.get("latitude"), c.get("longitude")
    precision = c.get("precision") or "unknown"
    if not location or not geo.valid_point(lat, lon):
        lat = lon = None
        if precision not in ("pending", "error"):
            precision = "unknown"
    else:
        lat, lon = round(float(lat), 3), round(float(lon), 3)
    if precision not in ("block", "intersection", "street", "unknown", "pending", "error"):
        precision = "unknown" if lat is None else "street"

    def status(v):
        return PUBLIC_STATUSES.get(clean(v).lower(), "")

    presence = c.get("presence")
    if presence not in ("active", "inactive", "imported"):
        presence = "inactive"
    history = []
    for h in c.get("history", []):
        history.append({
            "observed_at": minute_time(h["observed_at"]),
            "status": status(h.get("status")),
            "priority": safe_token(h.get("priority")),
            "call_type": clean(h["call_type"]).upper(),
            "presence": h.get("presence") if h.get("presence") in ("active", "inactive", "imported") else "inactive",
        })
    call_type = clean(c["call_type"]).upper()
    return {
        "id": public_id(county_id, received),
        "county_id": county_id,
        "call_type": call_type,
        "normalized_type": call_type,
        "category": categorize(call_type),
        "location": location,
        "streets": street_names(location),
        "received_at": received,
        "status": status(c.get("status")),
        "priority": safe_token(c.get("priority")),
        "beat": safe_token(c.get("beat")),
        "first_seen": minute_time(c.get("first_seen") or received),
        "last_seen": minute_time(c.get("last_seen") or received),
        "presence": presence,
        "latitude": lat,
        "longitude": lon,
        "precision": precision,
        "geocode_detail": "",
        "source": "county",
        "history": history,
    }


def empty_state():
    return {"version": 1, "last_success": None, "calls": [], "withheld": {}}


def load_state(path):
    path = Path(path)
    if not path.exists():
        return empty_state()
    state = json.loads(path.read_text())
    if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(state.get("calls"), list):
        raise ValueError("Invalid public site state")
    return state


def withheld_key(key, county_id, received):
    minute = minute_time(received)
    return hmac.new(key.encode(), f"{county_id}:{minute}".encode(), hashlib.sha256).hexdigest()


def prune(state, now):
    cutoff = now - timedelta(days=RETENTION_DAYS)
    calls = []
    for c in state.get("calls", []):
        if datetime.fromisoformat(c["received_at"]) < cutoff:
            continue
        clean_call = sanitize_call(c)
        if clean_call is not None:
            clean_call["missed_polls"] = int(c.get("missed_polls", 0))
            calls.append(clean_call)
    calls.sort(key=lambda c: (c["received_at"], c["id"]), reverse=True)
    withheld = {}
    for token, day in (state.get("withheld") or {}).items():
        if re.fullmatch(r"[0-9a-f]{64}", token) and day >= cutoff.astimezone(ET).date().isoformat():
            withheld[token] = day
    return {"version": 1, "last_success": state.get("last_success"), "calls": calls, "withheld": withheld}


def update_state(previous, raw_calls, privacy_key, now=None, geocoder=geo.geocode, geocode_limit=40):
    if not privacy_key:
        raise ValueError("A privacy key is required to count withheld calls without storing their details")
    now = now or utcnow()
    stamp = iso(now)
    state = prune(previous, now)
    existing = {c["id"]: c for c in state["calls"]}
    seen = set()
    cache = {}
    for c in state["calls"]:
        if c["location"]:
            cache[c["location"]] = {k: c[k] for k in ("latitude", "longitude", "precision")}
    lookups = 0

    for raw in validate(raw_calls):
        n = Store.normalize(raw)
        cid = public_id(safe_token(n["county_id"]), n["received_at"])
        old = existing.get(cid)
        token = withheld_key(privacy_key, n["county_id"], n["received_at"])
        if not is_public_type(n["call_type"]) or token in state["withheld"]:
            existing.pop(cid, None)
            state["withheld"][token] = datetime.fromisoformat(n["received_at"]).astimezone(ET).date().isoformat()
            continue

        location = public_location(n["location"])
        coords = {"latitude": None, "longitude": None, "precision": "unknown"}
        if location:
            if location in cache and cache[location]["precision"] not in ("pending", "error"):
                coords = dict(cache[location])
            elif lookups < geocode_limit:
                lookups += 1
                try:
                    r = geocoder(location)
                    coords = {k: r[k] for k in ("latitude", "longitude", "precision")}
                except Exception:
                    log.warning("A public location lookup failed")
                    coords = {"latitude": None, "longitude": None, "precision": "error"}
                cache[location] = dict(coords)
            else:
                coords["precision"] = "pending"

        candidate = {
            **n, **coords,
            "first_seen": old["first_seen"] if old else stamp,
            "last_seen": stamp,
            "presence": "active",
            "history": list(old["history"]) if old else [],
        }
        current = sanitize_call(candidate)
        if current is None:
            existing.pop(cid, None)
            state["withheld"][token] = datetime.fromisoformat(n["received_at"]).astimezone(ET).date().isoformat()
            continue
        entry = {k: current[k] for k in ("status", "priority", "call_type", "presence")}
        last = current["history"][-1] if current["history"] else None
        if last is None or any(last[k] != entry[k] for k in entry):
            current["history"].append({"observed_at": minute_time(stamp), **entry})
        current["missed_polls"] = 0
        existing[cid] = current
        seen.add(cid)

    for cid, c in existing.items():
        if cid not in seen and c["presence"] == "active":
            c["missed_polls"] = int(c.get("missed_polls", 0)) + 1
            if c["missed_polls"] >= 2:
                c["presence"] = "inactive"
                c["history"].append({
                    "observed_at": minute_time(stamp), "status": c["status"],
                    "priority": c["priority"], "call_type": c["call_type"], "presence": "inactive",
                })
    state["calls"] = list(existing.values())
    state["last_success"] = stamp
    return prune(state, now)


def fetch_with_retries(fetch=fetch_calls, attempts=3):
    last = None
    for attempt in range(attempts):
        try:
            return validate(fetch())
        except Exception as exc:
            last = exc
            log.warning("County collection attempt %s/%s failed (%s)", attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1))
    raise RuntimeError("Could not collect county data; the previous public site remains unchanged") from last


def slug(value):
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def normalize_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("Site URL must be an absolute HTTP or HTTPS URL")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("Public site URL must use HTTPS")
    return url.rstrip("/") + "/"


def make_rss(calls, base, last_success, feed_path="feed.xml", title="Chesterfield Police Alerts"):
    XML.register_namespace("atom", "http://www.w3.org/2005/Atom")
    root = XML.Element("rss", version="2.0")
    channel = XML.SubElement(root, "channel")

    def add(parent, tag, text, **attrs):
        element = XML.SubElement(parent, tag, attrs)
        element.text = "" if text is None else str(text)
        return element

    add(channel, "title", title)
    add(channel, "link", base)
    add(channel, "description", "Unofficial feed of reported Chesterfield County police calls. "
        "Reported calls are not necessarily confirmed crimes. Call 911 for emergencies.")
    add(channel, "language", "en-us")
    XML.SubElement(channel, "{http://www.w3.org/2005/Atom}link",
                   {"href": base + feed_path, "rel": "self", "type": "application/rss+xml"})
    if last_success:
        add(channel, "lastBuildDate", format_datetime(datetime.fromisoformat(last_success)))
    for c in calls[:50]:
        item = XML.SubElement(channel, "item")
        location = c["location"] or "Location unavailable"
        add(item, "title", f"{c['call_type']} — {location}")
        add(item, "link", f"{base}calls/{c['id']}/")
        add(item, "guid", f"chesterfield-public-police-alerts-{c['id']}", isPermaLink="false")
        dt = datetime.fromisoformat(c["received_at"]).astimezone(ET)
        add(item, "pubDate", format_datetime(dt.astimezone(timezone.utc)))
        add(item, "category", c["category"])
        listing = {"active": "Active", "inactive": "No longer listed", "imported": "Imported record"}[c["presence"]]
        add(item, "description",
            f"Reported call: {c['call_type']}. Approximate location: {location}. "
            f"Received: {dt.strftime('%b %-d, %Y %-I:%M %p')} {dt.tzname()} (Eastern Time). "
            f"Status: {c['status'] or 'Unknown'}. Police beat: {c['beat'] or 'Unknown'}. {listing}.")
    return XML.tostring(root, encoding="utf-8", xml_declaration=True)


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")


def build_site(state, output, site_url=DEFAULT_URL):
    site_url = normalize_url(site_url)
    base = urlparse(site_url).path or "/"
    output = Path(output).resolve()
    marker = ".public-police-site"
    if output.exists():
        if not output.is_dir():
            raise ValueError(f"Output is not a directory: {output}")
        if any(output.iterdir()) and not (output / marker).exists():
            raise ValueError(f"Refusing to overwrite a directory not created by this builder: {output}")

    # Reapply filtering at the publication boundary.
    calls = []
    for c in state.get("calls", []):
        cleaned = sanitize_call(c)
        if cleaned is not None:
            calls.append(cleaned)
    calls.sort(key=lambda c: (c["received_at"], c["id"]), reverse=True)
    feeds = {c["category"]: f"feeds/{slug(c['category'])}.xml" for c in calls}
    data = {
        "calls": calls,
        "last_success": state.get("last_success"),
        "interval": INTERVAL,
        "retention_days": RETENTION_DAYS,
        "withheld_count": len(state.get("withheld") or {}),
        "feeds": feeds,
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".public-build-", dir=output.parent))
    try:
        (temp / marker).write_text("Generated public police alerts site\n")
        (temp / ".nojekyll").write_text("")
        shutil.copytree(STATIC, temp / "static", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        template = (STATIC / "index.html").read_text()
        template = template.replace("<head>", '<head>\n  <meta http-equiv="Content-Security-Policy" content="'
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://tile.openstreetmap.org; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'\">\n"
            f'  <meta name="public-base" content="{html.escape(base, quote=True)}">', 1)
        template = template.replace('"/static/', '"' + base + "static/")
        template = template.replace('href="/feed.xml"', f'href="{base}feed.xml"')
        for route in ("/", "/map", "/statistics"):
            target = base if route == "/" else base + route[1:] + "/"
            template = template.replace(f'href="{route}" data-nav="{route}"',
                                        f'href="{target}" data-nav="{route}"')
        template = re.sub(r'\s*<a href="/(?:history|collection)"[^>]*>.*?</a>', "", template)
        template = template.replace("Private local website", "Unofficial public website")
        template = template.replace(
            "Add this address to an RSS reader on this computer. The feed contains the latest 50 matching calls and is available only locally.",
            "Add this address to any RSS reader. The feed contains the latest 50 public calls. "
            "Select a single category to get that category's feed.")
        template = template.replace(
            "</footer>",
            f"  <p>This public site shows calls from the last {RETENTION_DAYS} days. "
            "Sensitive and unrecognized call types are omitted from detailed listings. "
            "Updates are scheduled every 15 minutes and may be delayed.</p>\n  </footer>")
        template = template.replace(
            f'<script src="{base}static/app.js" defer></script>',
            f'<script src="{base}static/public.js" defer></script>\n'
            f'  <script src="{base}static/app.js" defer></script>')

        # GitHub Pages caches files for several minutes. Versioned URLs keep a new
        # page from running with an older script or stylesheet.
        def versioned(match):
            digest = hashlib.sha256((STATIC / match.group(1)).read_bytes()).hexdigest()[:10]
            return f'"{base}static/{match.group(1)}?v={digest}"'
        template = re.sub(rf'"{re.escape(base)}static/([\w.-]+)"', versioned, template)
        map_template = template.replace(
            "</head>",
            f'  <link rel="preload" as="style" href="{base}static/vendor/leaflet.css">\n'
            f'  <link rel="preload" as="script" href="{base}static/vendor/leaflet.js">\n</head>', 1)

        def page(relative):
            dest = temp / relative / "index.html" if relative else temp / "index.html"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(map_template if relative == "map" else template)

        for route in ("", "map", "statistics"):
            page(route)
        for c in calls:
            page(f"calls/{c['id']}")
        (temp / "404.html").write_text(
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Page not found | Chesterfield Police Alerts</title>'
            f'<h1>Page not found</h1><p>This call may have expired or is not publicly listed.</p>'
            f'<p><a href="{html.escape(base, quote=True)}">View recent calls</a></p></html>')
        write_json(temp / "data" / "calls.json", data)
        (temp / "feed.xml").write_bytes(make_rss(calls, site_url, state.get("last_success")))
        for category, path in feeds.items():
            dest = temp / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(make_rss([c for c in calls if c["category"] == category],
                                      site_url, state.get("last_success"), path,
                                      f"Chesterfield Police Alerts — {category}"))
        if output.exists():
            shutil.rmtree(output)
        temp.rename(output)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    return len(calls)
