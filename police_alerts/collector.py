import logging
import sqlite3
import time
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .storage import Store, clean, utcnow

log = logging.getLogger("police_alerts")
COUNTY_URL = "https://www.chesterfield.gov/3999/Active-Police-Calls"
API_HOST = "api.chesterfield.gov"
API_PATH = "/api/Police/V1.1/Calls/CallsForService"


class CollectionError(Exception):
    pass


def validate(calls):
    if not isinstance(calls, list):
        raise CollectionError("County response is not a list of calls")
    for call in calls:
        Store.normalize(call)
    return calls


def parse_json(data):
    if not isinstance(data, list):
        raise CollectionError("County JSON response is not a list")
    calls = []
    for item in data:
        if not isinstance(item, dict):
            raise CollectionError("County JSON contains an invalid call")
        required = ("id", "callReceived", "location", "type", "currentStatus", "area", "priority")
        missing = [k for k in required if k not in item]
        if missing:
            raise CollectionError("County JSON is missing fields: " + ", ".join(missing))
        calls.append({
            "id": item["id"],
            "received": item["callReceived"],
            "location": item["location"],
            "type": item["type"],
            "status": item["currentStatus"],
            "beat": item["area"],
            "priority": item["priority"],
        })
    return validate(calls)


HEADER_ALIASES = {
    "id": "id",
    "call id": "id",
    "location": "location",
    "received": "received",
    "call received": "received",
    "date/time": "received",
    "call type": "type",
    "type": "type",
    "status": "status",
    "current status": "status",
    "priority": "priority",
    "police beat": "beat",
    "beat": "beat",
}


def parse_table(html):
    soup = BeautifulSoup(html, "html.parser")
    text = clean(soup.get_text(" ", strip=True))
    if "An error occurred loading the data." in text:
        raise CollectionError("County page reported an error loading police calls")
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        for header_index, row in enumerate(rows):
            cells = row.find_all(["th", "td"], recursive=False)
            headers = [HEADER_ALIASES.get(clean(c.get_text(" ", strip=True)).lower()) for c in cells]
            if {"id", "location", "received", "type"}.issubset(set(headers)):
                calls = []
                for data_row in rows[header_index + 1:]:
                    values = data_row.find_all(["td", "th"], recursive=False)
                    if not values:
                        continue
                    if len(values) != len(headers):
                        raise CollectionError("County police table contains an incomplete row")
                    call = {key: clean(values[i].get_text(" ", strip=True)) for i, key in enumerate(headers) if key}
                    calls.append(call)
                if not calls and "There are currently no active police calls." not in text:
                    raise CollectionError("County police table is empty without an explicit empty-state message")
                return validate(calls)
    if "There are currently no active police calls." in text:
        return []
    raise CollectionError("Could not find the county police calls table")


def fetch_calls():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            responses = []

            def capture(response):
                parsed = urlparse(response.url)
                if parsed.hostname == API_HOST and parsed.path.rstrip("/").lower() == API_PATH.lower():
                    responses.append(response)

            page.on("response", capture)
            navigation_error = None
            try:
                page.goto(COUNTY_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                navigation_error = exc
            deadline = time.monotonic() + 20
            while not responses and time.monotonic() < deadline:
                if navigation_error:
                    break
                page.wait_for_timeout(250)
            json_error = None
            if responses:
                try:
                    response = responses[-1]
                    if not response.ok:
                        raise CollectionError(f"County data request returned HTTP {response.status}")
                    return parse_json(response.json())
                except Exception as exc:
                    json_error = exc
                    log.warning("Could not use county JSON; trying the rendered table (%s)", type(exc).__name__)
            try:
                page.wait_for_function(
                    """() => document.querySelector('table tbody tr') ||
                       document.body.innerText.includes('There are currently no active police calls.') ||
                       document.body.innerText.includes('An error occurred loading the data.')""",
                    timeout=10000,
                )
            except Exception:
                pass
            try:
                return parse_table(page.content())
            except Exception as exc:
                raise CollectionError(str(json_error or navigation_error or exc)) from exc
        finally:
            browser.close()


def collect_once(store, fetch=fetch_calls, interval=300, attempts=3, stop=None):
    started = utcnow()
    calls = None
    last_error = None
    used = 0
    for attempt in range(1, attempts + 1):
        used = attempt
        try:
            calls = validate(fetch())
            break
        except Exception as exc:
            last_error = exc
            log.warning("Collection attempt %s/%s failed: %s", attempt, attempts, exc)
            if attempt < attempts:
                delay = min(2 ** attempt, 10)
                if stop is not None:
                    if stop.wait(delay):
                        break
                else:
                    time.sleep(delay)
    if calls is None:
        store.save_failure(started, last_error or "Collection stopped", used)
        return False
    try:
        added = store.save_poll(calls, started=started, attempts=used, interval=interval)
    except sqlite3.Error as exc:
        log.exception("Could not save collected calls")
        try:
            store.save_failure(started, f"Database error: {exc}", used)
        except sqlite3.Error:
            log.exception("Could not record database error")
        return False
    log.info("Collected %s active calls; %s new", len(calls), added)
    return True
