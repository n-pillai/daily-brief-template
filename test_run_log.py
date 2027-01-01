#!/usr/bin/env python3
"""Unit tests for what the run log may contain: counts, status codes and error
types, never recipients, the calendar address, locations or the timezone.

Run with: python test_run_log.py

Every value below is made up. Nothing here touches the network; the heavy
dependencies are stubbed the same way test_regressions.py does it.
"""

import contextlib
import datetime
import importlib.util
import io
import logging
import os
import sys
import tempfile
import traceback
import types
import zoneinfo
from pathlib import Path

from test_regressions import load_generate_brief

PASSED = 0
FAILED = []

CALENDAR = "https://calendar.example.com/ical/sam%40example.com/private-abc123/basic.ics"
RECIPIENTS = ["sam@example.com", "alex@example.com"]
CITY = "Lisbon, Portugal"
ZONE = "Europe/Lisbon"
# Any of these in the output is a failure. Parts count, not only whole values.
PRIVATE = ["sam", "alex@", "private-abc123", "basic.ics", "calendar.example", "lisbon",
           "portugal", "europe/", "38.72", "team offsite"]


def check(name, condition, detail=""):
    global PASSED
    if condition:
        PASSED += 1
        print(f"  ok   {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL {name}{(' — ' + detail) if detail else ''}")


class Response:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text, self.content = status, body, text, b""

    def json(self):
        if self._body is None:
            raise ValueError("no JSON: " + self.text)
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            e = HTTPError(f"{self.status_code} Error for url: {CALENDAR}")
            e.response = self
            raise e


class HTTPError(Exception):
    pass


class ConnectTimeout(Exception):
    pass


def unreachable(url, *a, **k):
    raise ConnectTimeout(f"Max retries exceeded with url: {url.split('.com', 1)[-1]} "
                         f"{k.get('params', '')} {k.get('json', '')}")


class Event(dict):
    name = "VEVENT"


def calendar_with(day, location="", tz=None):
    """A stand-in for icalendar.Calendar holding one four-day event around `day`."""
    def at(offset):
        d = day + datetime.timedelta(days=offset)
        value = datetime.datetime(d.year, d.month, d.day, 9, tzinfo=tz) if tz else d
        return types.SimpleNamespace(dt=value)
    event = Event(DTSTART=at(-1), DTEND=at(3), SUMMARY="Team offsite", LOCATION=location)
    return types.SimpleNamespace(from_ical=lambda raw: types.SimpleNamespace(walk=lambda: [event]))


class Zone(datetime.tzinfo):
    """Accepts any key: Windows has no system timezone database."""
    def __init__(self, key):
        self.key = key

    def utcoffset(self, dt):
        return datetime.timedelta(0)

    def dst(self, dt):
        return datetime.timedelta(0)


def output_of(fn, *args):
    """Everything fn sends to the log: stdout, stderr, and the traceback if it raises."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            fn(*args)
        except (Exception, SystemExit):
            traceback.print_exc()
    return out.getvalue()


def clean(name, text, *expected):
    low = text.lower()
    found = [p for p in PRIVATE if p in low]
    check(f"{name}: no settings in the output", not found, f"found {found}")
    for want in expected:
        check(f"{name}: still says {want!r}", want in text, text.strip()[-200:])


def main():
    gb = load_generate_brief()
    zoneinfo.ZoneInfo = Zone
    gb.CALENDAR_ICS_URL, gb.RECIPIENT_EMAILS, gb.RESEND_API_KEY = CALENDAR, RECIPIENTS, "test"
    gb.LOCATION_TIMEZONE_MAP = {"lisbon": ZONE}
    net = gb.requests

    print("calendar check:")
    net.get = unreachable
    clean("unreachable", output_of(gb.detect_travel_timezone), "ConnectTimeout")
    net.get = lambda *a, **k: Response(404)
    clean("refused", output_of(gb.detect_travel_timezone), "HTTPError, HTTP 404")

    net.get = lambda *a, **k: Response()
    gb.ICal = calendar_with(gb.TODAY, CITY)
    check("travel by location still sets the timezone", gb.detect_travel_timezone() == ZONE)
    clean("travel by location", output_of(gb.detect_travel_timezone), "Calendar read")
    away = output_of(gb.detect_travel_timezone)
    gb.ICal = calendar_with(gb.TODAY)
    check("same output at home and away", output_of(gb.detect_travel_timezone) == away)
    gb.ICal = calendar_with(gb.TODAY, tz=Zone(ZONE))
    check("travel by event timezone still works", gb.detect_travel_timezone() == ZONE)
    clean("travel by event timezone", output_of(gb.detect_travel_timezone), "Calendar read")

    for lib in ("urllib3.connection", "icalendar"):
        clean(f"{lib} warning", output_of(logging.getLogger(lib).warning, f"odd headers from {CALENDAR}"))

    print("\ndelivery guard in main():")
    with tempfile.TemporaryDirectory() as tmp:
        gb.OUTPUT_DIR, gb.DRY_RUN = Path(tmp), False
        os.environ.pop("FORCE_GENERATE", None)
        gb.detect_travel_timezone = lambda: ZONE

        def stop(*a, **k):
            raise InterruptedError("stop here")
        gb.cleanup_old_briefs = stop
        gb.EMAIL_MISSING = []
        for label, hour, want in (("too early", 77, "Too early"), ("on time", -77, "Delivering")):
            gb.target_utc_hour_for = lambda tz, h=hour: h
            text = output_of(gb.main)
            clean(label, text, want)
            check(f"{label}: target hour not shown", "77:00" not in text)

    print("\nweather:")
    gb.WEATHER_LOCATIONS = [{"label": "Home", "icon": "", "query": CITY}]
    net.get = unreachable
    clean("unreachable", output_of(gb.fetch_weather), "Home", "ConnectTimeout")
    net.get = lambda *a, **k: Response(body={"results": []})
    clean("unknown place", output_of(gb.fetch_weather), "Home", "LookupError")
    net.get = lambda url, *a, **k: (Response(body={"results": [
        {"latitude": 38.72, "longitude": -9.14, "timezone": ZONE}]})
        if "geocoding" in url else unreachable(url, *a, **k))
    clean("forecast unreachable", output_of(gb.fetch_weather), "Home", "ConnectTimeout")

    print("\nemail:")
    net.post = lambda *a, **k: Response(200)
    clean("sent", output_of(gb.send_email, "<p>x</p>"), "2 recipient(s)")
    message = f"You can only send to your own address ({RECIPIENTS[0]})"
    net.post = lambda *a, **k: Response(403, {"name": "validation_error", "message": message}, message)
    clean("refused", output_of(gb.send_email, "<p>x</p>"), "HTTP 403", "validation_error")
    net.post = lambda *a, **k: Response(422, {"name": message}, message)
    clean("odd error code", output_of(gb.send_email, "<p>x</p>"), "HTTP 422")
    net.post = lambda *a, **k: Response(502, None, message)
    clean("not JSON", output_of(gb.send_email, "<p>x</p>"), "HTTP 502")
    net.post = unreachable
    clean("unreachable", output_of(gb.send_email, "<p>x</p>"), "ConnectTimeout")

    print("\naudio:")
    net.post = lambda *a, **k: Response(400, {"err_code": "Bad_Request", "err_msg": CITY}, CITY)
    clean("refused", output_of(gb._tts_request, CITY), "HTTP 400", "Bad_Request")
    net.post = unreachable
    clean("unreachable", output_of(gb._tts_request, CITY), "ConnectTimeout")

    print("\nHOME_TIMEZONE that is not a timezone:")

    def bad_zone(key):
        if key == "Lisbon":
            raise zoneinfo.ZoneInfoNotFoundError(key)
        return Zone(key)
    zoneinfo.ZoneInfo = bad_zone
    os.environ["HOME_TIMEZONE"] = "Lisbon"
    clean("misspelled", output_of(load_generate_brief), "HOME_TIMEZONE is not a known timezone")
    os.environ["HOME_TIMEZONE"] = ""
    zoneinfo.ZoneInfo = Zone

    print("\ntest_schedule.py:")
    os.environ["CALENDAR_ICS_URL"] = CALENDAR
    spec = importlib.util.spec_from_file_location("ts_under_test", Path(__file__).parent / "test_schedule.py")
    day = datetime.date(2026, 5, 6)

    def schedule(*argv):
        # Runs the file as a script would, whatever its internals are called.
        source = Path(spec.origin).read_text(encoding="utf-8")
        old, sys.argv = sys.argv, ["test_schedule.py", "2026-05-06", *argv]
        try:
            exec(compile(source, "test_schedule.py", "exec"), {"__name__": "__main__"})
        finally:
            sys.argv = old

    sys.modules["icalendar"].Calendar = calendar_with(day, CITY.replace("Lisbon", "Dublin"))
    PRIVATE.extend(["dublin"])
    net.get = lambda *a, **k: Response()
    os.environ.pop("GITHUB_ACTIONS", None)
    clean("default", output_of(schedule), "on this date: 1")
    text = output_of(schedule, "--details")
    check("--details shows the event and timezone", "Team offsite" in text and "Europe/Dublin" in text)
    os.environ["GITHUB_ACTIONS"] = "true"
    clean("--details on Actions", output_of(schedule, "--details"), "on this date: 1")
    net.get = unreachable
    clean("unreachable", output_of(schedule), "ConnectTimeout")

    print(f"\n{PASSED} passed, {len(FAILED)} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
