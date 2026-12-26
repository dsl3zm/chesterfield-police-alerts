#!/usr/bin/env python3
"""Prepare the public police alerts site. This command does not publish anything."""
import argparse
import os
import secrets
import shutil
import sqlite3
import sys
from pathlib import Path

from police_alerts.public import (
    DEFAULT_URL, build_site, empty_state, fetch_with_retries, load_state,
    prune, sanitize_call, update_state, withheld_key, write_json,
)
from police_alerts.storage import ET, ROOT, db_path, utcnow
from datetime import datetime

BUNDLE_FILES = [
    "public_site.py",
    "police_alerts/__init__.py",
    "police_alerts/storage.py",
    "police_alerts/collector.py",
    "police_alerts/geocode.py",
    "police_alerts/public.py",
    "public_site/requirements.txt",
    "public_site/README.md",
    "public_site/update-public-site.yml",
]


def preview_local(database):
    """Create a filtered preview without modifying or uploading the local database."""
    import json
    database = Path(database).resolve()
    conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    key = secrets.token_hex(32)
    state = empty_state()
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            """SELECT c.*, g.latitude, g.longitude, COALESCE(g.precision,'pending') AS precision
               FROM calls c LEFT JOIN geocodes g ON g.location=UPPER(c.location)"""
        ).fetchall()
        for row in rows:
            c = dict(row)
            c["history"] = [dict(h) for h in conn.execute(
                "SELECT observed_at,status,priority,call_type,presence FROM call_history WHERE call_id=? ORDER BY id",
                (c["id"],),
            )]
            cleaned = sanitize_call(c)
            if cleaned is None:
                day = datetime.fromisoformat(c["received_at"]).astimezone(ET).date().isoformat()
                state["withheld"][withheld_key(key, c["county_id"], c["received_at"])] = day
            else:
                state["calls"].append(cleaned)
        last = conn.execute("SELECT finished_at FROM collection_runs WHERE success=1 ORDER BY id DESC LIMIT 1").fetchone()
        state["last_success"] = last[0] if last else None
    finally:
        conn.close()
    return prune(state, utcnow())


def bundle(output):
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Bundle directory must be empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    for name in BUNDLE_FILES:
        source = ROOT / name
        if name == "public_site/update-public-site.yml":
            target = output / ".github/workflows/update-public-site.yml"
        elif name == "public_site/README.md":
            target = output / "README.md"
        elif name == "public_site/requirements.txt":
            target = output / "requirements.txt"
        else:
            target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    shutil.copytree(ROOT / "police_alerts/static", output / "police_alerts/static",
                    ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    (output / ".gitignore").write_text("__pycache__/\n*.py[cod]\n.venv/\n.env\n_site/\n_state/\n*.sqlite3*\n")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("update", help="Collect county calls into a separate filtered state and build the site")
    p.add_argument("--state", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--site-url", default=DEFAULT_URL)
    p.add_argument("--local-preview", action="store_true",
                   help="Allow generating a temporary privacy key for a local test")
    p = sub.add_parser("preview", help="Build a filtered local preview from the existing local database")
    p.add_argument("--db", default=None)
    p.add_argument("--output", required=True)
    p.add_argument("--site-url", default=DEFAULT_URL)
    p = sub.add_parser("bundle", help="Copy only the files needed for the separate public repository")
    p.add_argument("--output", required=True)
    sub.add_parser("check", help="Check whether county data can be collected, printing only counts")
    args = parser.parse_args()

    try:
        if args.command == "bundle":
            print(f"Created public repository bundle: {bundle(args.output)}")
        elif args.command == "check":
            calls = fetch_with_retries()
            from police_alerts.public import is_public_type
            print(f"Collected {len(calls)} calls; {sum(is_public_type(c['type']) for c in calls)} eligible for public display.")
        elif args.command == "preview":
            state = preview_local(args.db or db_path())
            count = build_site(state, args.output, args.site_url)
            print(f"Built local preview with {count} public calls; {len(state['withheld'])} withheld.")
        else:
            state_path = Path(args.state).resolve()
            if state_path == db_path().resolve():
                raise ValueError("Public state must be separate from the local database")
            key = os.getenv("PUBLIC_SITE_PRIVACY_KEY", "")
            if not key and args.local_preview:
                key = secrets.token_hex(32)
            if len(key) < 32:
                raise ValueError("Set PUBLIC_SITE_PRIVACY_KEY to a random value of at least 32 characters")
            previous = load_state(state_path)
            calls = fetch_with_retries()
            state = update_state(previous, calls, key)
            count = build_site(state, args.output, args.site_url)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = state_path.with_suffix(".tmp")
            write_json(temp, state)
            temp.replace(state_path)
            print(f"Built {count} public calls; {len(state['withheld'])} withheld.")
        return 0
    except Exception as exc:
        if os.getenv("GITHUB_ACTIONS") == "true":
            # Public workflow logs must not include raw county records.
            print(f"Error: public site update failed ({type(exc).__name__})", file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
