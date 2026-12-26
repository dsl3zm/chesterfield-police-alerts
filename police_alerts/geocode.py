import json
import logging
import math
import re
import statistics
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from .storage import SUFFIXES, canonical_street, clean, iso, normalize_location, split_location, utcnow

log = logging.getLogger("police_alerts")
GIS = "https://services3.arcgis.com/TsynfzBSE6sXfoLq/ArcGIS/rest/services/"
ADDRESSES = GIS + "AddressPoints/FeatureServer/0/query"
STREETS = GIS + "Transportation/FeatureServer/2/query"
HISTORY = GIS + "PSDWIncidents_ProdA/FeatureServer/0/query"


def query(url, **params):
    params.setdefault("f", "json")
    body = urllib.parse.urlencode(params).encode()
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"User-Agent": "ChesterfieldLocalPoliceAlerts/1.0",
                         "Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=20) as response:
                data = json.load(response)
            if "error" in data:
                raise ValueError(f"County GIS error: {data['error'].get('message', data['error'])}")
            return data
        except Exception as exc:
            last = exc
            if attempt < 2:
                time.sleep(attempt + 1)
    raise RuntimeError(str(last))


def fetch_all(url, where, fields, geometry=False, limit=5000):
    features = []
    offset = 0
    while True:
        params = dict(where=where, outFields=fields, returnGeometry=str(geometry).lower(),
                      orderByFields="OBJECTID", resultOffset=offset, resultRecordCount=1000)
        if geometry:
            params["outSR"] = 4326
        data = query(url, **params)
        if not isinstance(data.get("features"), list):
            raise RuntimeError("County GIS response has no feature list")
        batch = data["features"]
        features.extend(batch)
        if len(features) > limit:
            raise RuntimeError("County GIS query returned too many features")
        if not batch or not data.get("exceededTransferLimit"):
            return features
        offset += len(batch)


def sql(value):
    return "'" + value.replace("'", "''") + "'"


def variants(street):
    street = normalize_location(street)
    result = {street, canonical_street(street)}
    reverse = {v: k for k, v in SUFFIXES.items()}
    words = canonical_street(street).split()
    if words and words[-1] in reverse:
        result.add(" ".join(words[:-1] + [reverse[words[-1]]]))
    return result


def valid_point(lat, lon):
    try:
        return 37.0 <= float(lat) <= 37.8 and -78.2 <= float(lon) <= -77.0
    except (TypeError, ValueError):
        return False


def xy(point):
    lat, lon = point
    return lon * 111320 * math.cos(math.radians(37.4)), lat * 111320


def distance(a, b):
    ax, ay = xy(a)
    bx, by = xy(b)
    return math.hypot(ax - bx, ay - by)


def unknown(detail):
    return {"latitude": None, "longitude": None, "precision": "unknown", "detail": detail}


def result(points, precision, detail, max_spread):
    points = [p for p in points if valid_point(*p)]
    if not points:
        return unknown("No matching county coordinates")
    center = (statistics.median(p[0] for p in points), statistics.median(p[1] for p in points))
    if any(distance(center, p) > max_spread for p in points):
        return unknown("Matching county locations are too far apart to identify one location")
    return {"latitude": round(center[0], 5), "longitude": round(center[1], 5),
            "precision": precision, "detail": detail}


def street_features(names):
    all_names = sorted({v for name in names for v in variants(name)})
    where = "UPPER(FullName) IN (" + ",".join(sql(n) for n in all_names) + ")"
    return fetch_all(
        STREETS, where,
        "OBJECTID,FullName,LeftFromRange,LeftToRange,RightFromRange,RightToRange",
        geometry=True,
    )


def segments(features, name):
    out = []
    target = canonical_street(name)
    for f in features:
        if canonical_street(f["attributes"].get("FullName") or "") != target:
            continue
        for path in (f.get("geometry") or {}).get("paths", []):
            for a, b in zip(path, path[1:]):
                out.append(((a[1], a[0]), (b[1], b[0])))
    return out


def closest_on_segment(p, a, b):
    px, py = xy(p)
    ax, ay = xy(a)
    bx, by = xy(b)
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0 if length == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / length))
    return a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])


def segment_distance(a, b, c, d):
    ax, ay = xy(a)
    bx, by = xy(b)
    cx, cy = xy(c)
    dx, dy = xy(d)
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denom = rx * sy - ry * sx
    if abs(denom) > 1e-9:
        t = ((cx - ax) * sy - (cy - ay) * sx) / denom
        u = ((cx - ax) * ry - (cy - ay) * rx) / denom
        if 0 <= t <= 1 and 0 <= u <= 1:
            p = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            return 0, p
    candidates = []
    for p, x, y in ((a, c, d), (b, c, d), (c, a, b), (d, a, b)):
        q = closest_on_segment(p, x, y)
        candidates.append((distance(p, q), ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)))
    return min(candidates, key=lambda item: item[0])


def intersection(first, second):
    features = street_features([first, second])
    a, b = segments(features, first), segments(features, second)
    if not a or not b:
        return unknown("One or both streets were not found in county street data")
    matches = []
    for s1 in a:
        for s2 in b:
            if (max(s1[0][0], s1[1][0]) + .0005 < min(s2[0][0], s2[1][0]) or
                max(s2[0][0], s2[1][0]) + .0005 < min(s1[0][0], s1[1][0]) or
                max(s1[0][1], s1[1][1]) + .0006 < min(s2[0][1], s2[1][1]) or
                max(s2[0][1], s2[1][1]) + .0006 < min(s1[0][1], s1[1][1])):
                continue
            d, p = segment_distance(*s1, *s2)
            if d <= 35:
                matches.append((d, p))
    if not matches:
        return unknown("County street data did not show an intersection")
    # Group nearby matches, such as the two sides of a divided road.
    clusters = []
    for d, p in sorted(matches, key=lambda m: m[0]):
        for cluster in clusters:
            if distance(cluster[0], p) <= 150:
                cluster.append(p)
                break
        else:
            clusters.append([p])
    if len(clusters) > 1:
        return unknown("These streets intersect in more than one place")
    return result([clusters[0][0]], "intersection", "Estimated from county street centerlines", 150)


def address_points(street, block=None):
    names = variants(street)
    prefix = ""
    if block:
        prefix = block.rstrip("X") if block.endswith("X") else block
    clauses = []
    for name in sorted(names):
        if block:
            pattern = prefix + ("%" if block.endswith("X") else "") + " " + name
        else:
            pattern = "% " + name
        clauses.append("UPPER(Address) LIKE " + sql(pattern))
    features = fetch_all(ADDRESSES, "(" + " OR ".join(clauses) + ")",
                         "OBJECTID,Address,Latitude,Longitude")
    points = []
    for f in features:
        a = f["attributes"]
        address = normalize_location(a.get("Address"))
        m = re.match(r"^(\d+)[A-Z]?\s+(.+)$", address)
        if not m or canonical_street(m.group(2)) != canonical_street(street):
            continue
        number = m.group(1)
        if block:
            if block.endswith("X"):
                if len(number) != len(block) or not number.startswith(prefix):
                    continue
            elif number != block:
                continue
        if valid_point(a.get("Latitude"), a.get("Longitude")):
            points.append((float(a["Latitude"]), float(a["Longitude"])))
    return points


def geocode(location):
    loc = normalize_location(location)
    if not loc:
        return unknown("The county did not provide a location")
    if "/" in loc:
        parts = [clean(p) for p in loc.split("/") if clean(p)]
        if len(parts) == 2:
            return intersection(*parts)
        return unknown("Unrecognized intersection format")

    block, street = split_location(loc)
    if block:
        points = address_points(street, block)
        if points:
            return result(points, "block", "Estimated from county address points in this block", 800)

    features = street_features([street])
    if block:
        masked = len(block) - len(block.rstrip("X"))
        low = int(block.replace("X", "0"))
        high = low + (10 ** masked - 1)
        points = []
        for f in features:
            a = f["attributes"]
            matched = False
            for side in ("Left", "Right"):
                start, end = a.get(side + "FromRange"), a.get(side + "ToRange")
                if start and end and min(start, end) <= high and max(start, end) >= low:
                    matched = True
            if matched:
                for path in (f.get("geometry") or {}).get("paths", []):
                    points.extend((p[1], p[0]) for p in path)
        if points:
            return result(points, "block", "Estimated from county street address ranges", 800)

    points = [p for seg in segments(features, street) for p in seg]
    if points:
        return result(points, "street", "Approximate location along the street", 1500)
    return unknown("No matching location found in county address or street data")


def geocode_pending(store, stop=None, limit=100):
    now = utcnow()
    with store.connect() as c:
        rows = c.execute(
            """SELECT DISTINCT UPPER(c.location) AS location, g.attempts, g.updated_at, g.precision
               FROM calls c LEFT JOIN geocodes g ON g.location=UPPER(c.location)
               WHERE g.location IS NULL OR g.precision IN ('unknown','error')"""
        ).fetchall()
    processed = 0
    for row in rows:
        if stop is not None and stop.is_set():
            break
        if processed >= limit:
            break
        if row["updated_at"]:
            age = now - datetime.fromisoformat(row["updated_at"])
            wait = timedelta(minutes=30) if row["precision"] == "error" else timedelta(days=7)
            if age < wait:
                continue
        try:
            r = geocode(row["location"])
        except Exception as exc:
            log.warning("Geocoding failed for %s: %s", row["location"], exc)
            r = {"latitude": None, "longitude": None, "precision": "error",
                 "detail": "County location lookup failed; it will be retried later"}
        with store.connect() as c:
            c.execute(
                """INSERT INTO geocodes(location,latitude,longitude,precision,detail,attempts,updated_at)
                   VALUES (?,?,?,?,?,1,?)
                   ON CONFLICT(location) DO UPDATE SET latitude=excluded.latitude,
                   longitude=excluded.longitude,precision=excluded.precision,detail=excluded.detail,
                   attempts=geocodes.attempts+1,updated_at=excluded.updated_at""",
                (row["location"], r["latitude"], r["longitude"], r["precision"], r["detail"], iso(utcnow())),
            )
        processed += 1
    return processed
