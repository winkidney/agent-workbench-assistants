#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["icalendar>=6", "recurring-ical-events>=3"]
# ///
"""Tests for cal.py, without the network: uv run tools/test_cal.py

Under plain python3 without the iCalendar packages, their tests are skipped.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time as systime
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("cal", Path(__file__).with_name("cal.py"))
cal = importlib.util.module_from_spec(spec)
# Dataclasses look their module up while it loads.
sys.modules["cal"] = cal
spec.loader.exec_module(cal)

try:
    import icalendar  # noqa: F401
    import recurring_ical_events  # noqa: F401

    HAVE_ICAL = True
except ImportError:
    HAVE_ICAL = False

NOW = cal.local(datetime(2026, 11, 19, 9, 50))

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:standup
DTSTART:20261116T100000
DTEND:20261116T101500
RRULE:FREQ=DAILY;COUNT=10
SUMMARY:Standup
LOCATION:Room 1
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261120
DTEND;VALUE=DATE:20261121
SUMMARY:Holiday
END:VEVENT
BEGIN:VEVENT
UID:trip
DTSTART;VALUE=DATE:20261118
DTEND;VALUE=DATE:20261121
SUMMARY:Trip
END:VEVENT
BEGIN:VEVENT
UID:late
DTSTART:20261119T230000
DTEND:20261120T010000
SUMMARY:Night shift
END:VEVENT
BEGIN:VEVENT
UID:gone
STATUS:CANCELLED
DTSTART:20261119T120000
DTEND:20261119T130000
SUMMARY:Cancelled lunch
END:VEVENT
END:VCALENDAR
"""


def run(*argv) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cal.main(list(argv))
    return code, out.getvalue()


class TimeTest(unittest.TestCase):
    def test_when(self):
        self.assertEqual(cal.parse_when("14:00", NOW).hour, 14)
        self.assertEqual(cal.parse_when("tomorrow 9:30", NOW).day, 20)
        self.assertEqual(cal.parse_when("2026-12-01 08:05", NOW).month, 12)
        self.assertEqual(cal.parse_when("2026-12-01T08:05", NOW).minute, 5)
        self.assertIsNotNone(cal.parse_when("14:00", NOW).tzinfo)
        for bad in ("soon", "25:00", "2026-13-01 10:00"):
            with self.assertRaises(SystemExit):
                cal.parse_when(bad, NOW)

    def test_duration(self):
        self.assertEqual(cal.parse_duration("1h30m"), timedelta(minutes=90))
        self.assertEqual(cal.parse_duration("2d"), timedelta(days=2))
        for bad in ("", "1x", "h", "1h 2x"):
            with self.assertRaises(SystemExit):
                cal.parse_duration(bad)

    def test_day_range(self):
        start, end = cal.day_range("tomorrow", 2, NOW)
        self.assertEqual((start.day, end.day, start.hour), (20, 22, 0))
        with self.assertRaises(SystemExit):
            cal.day_range("someday", 1, NOW)

    def test_add_times(self):
        args = lambda **k: SimpleNamespace(**{"all_day": False, "end": None, "length": None, **k})  # noqa: E731
        start, end = cal.event_times(args(start="tomorrow 9:30"), NOW)
        self.assertEqual(end - start, timedelta(hours=1))
        start, end = cal.event_times(args(start="tomorrow", all_day=True, length="2d"), NOW)
        self.assertEqual((start, end), (date(2026, 11, 20), date(2026, 11, 22)))
        start, end = cal.event_times(args(start="2026-11-20", end="2026-11-20", all_day=True), NOW)
        self.assertEqual(end, date(2026, 11, 21))
        for bad in (args(start="10:00", end="09:00"), args(start="today", all_day=True, length="3h")):
            with self.assertRaises(SystemExit):
                cal.event_times(bad, NOW)


@unittest.skipIf(os.name == "nt", "time.tzset")
class ZoneTest(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Shanghai"
        systime.tzset()

    def tearDown(self):
        if self.old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old
        systime.tzset()

    def test_utc_to_local(self):
        e = cal.google_event({"id": "x", "summary": "Call", "start": {"dateTime": "2026-11-19T02:00:00Z"}, "end": {"dateTime": "2026-11-19T02:30:00Z"}})
        self.assertEqual((e.start.hour, e.start.utcoffset()), (10, timedelta(hours=8)))
        d = cal.google_event({"id": "y", "start": {"date": "2026-11-20"}, "end": {"date": "2026-11-21"}})
        self.assertEqual((d.start.hour, d.start.utcoffset()), (0, timedelta(hours=8)))


class OutputTest(unittest.TestCase):
    def events(self):
        e = cal.Event
        return [
            e("a", "Standup", NOW + timedelta(minutes=10), NOW + timedelta(minutes=25), location="Room 1"),
            e("b", "Lunch", NOW + timedelta(hours=3), NOW + timedelta(hours=4)),
            e("c", "Holiday", cal.midnight(date(2026, 11, 19)), cal.midnight(date(2026, 11, 20)), all_day=True),
        ]

    def test_agenda(self):
        text = cal.format_agenda(self.events(), *cal.day_range("today", 1, NOW))
        self.assertTrue(text.startswith("Thu 2026-11-19\n  all day"))
        self.assertIn("10:00–10:15  Standup · Room 1", text)
        call = cal.Event("m", "Sync", NOW, NOW + timedelta(minutes=30), link="https://meet.google.com/abc")
        self.assertIn("Sync · https://meet.google.com/abc", cal.format_agenda([call], *cal.day_range("today", 1, NOW)))
        same = cal.Event("z", "Call", NOW, NOW, location="https://zoom.us/j/1", link="https://zoom.us/j/1")
        self.assertEqual(cal.extras(same, " · "), " · https://zoom.us/j/1")
        self.assertEqual(cal.format_agenda([], *cal.day_range("today", 1, NOW)), "")

    def test_agenda_across_days(self):
        e = cal.Event
        events = [
            e("t", "Trip", cal.midnight(date(2026, 11, 18)), cal.midnight(date(2026, 11, 21)), all_day=True),
            e("n", "Night shift", cal.local(datetime(2026, 11, 18, 23)), cal.local(datetime(2026, 11, 19, 1))),
            e("m", "Deadline", cal.local(datetime(2026, 11, 20, 17)), cal.local(datetime(2026, 11, 20, 17))),
        ]
        text = cal.format_agenda(events, *cal.day_range("2026-11-19", 2, NOW))
        self.assertEqual(
            text.splitlines(),
            [
                "Thu 2026-11-19",
                "  all day      Trip (day 2 of 3)",
                "  …–01:00      Night shift",
                "Fri 2026-11-20",
                "  all day      Trip (day 3 of 3)",
                "  17:00        Deadline",
            ],
        )
        day = cal.format_agenda(events[1:2], *cal.day_range("2026-11-18", 1, NOW))
        self.assertIn("23:00–…", day)

    def test_upcoming_once(self):
        announced = {}
        lines = cal.upcoming(self.events(), NOW, timedelta(minutes=15), announced)
        self.assertEqual(lines, ["In 10 min · 10:00–10:15 · Standup @ Room 1"])
        self.assertEqual(cal.upcoming(self.events(), NOW, timedelta(minutes=15), announced), [])
        call = cal.Event("m", "Sync", NOW + timedelta(minutes=5), NOW + timedelta(minutes=35), link="https://meet.google.com/abc")
        self.assertEqual(cal.upcoming([call], NOW, timedelta(minutes=15), {}), ["In 5 min · 09:55–10:25 · Sync · https://meet.google.com/abc"])
        # Old announcements are forgotten.
        later = NOW + timedelta(days=3)
        cal.upcoming([], later, timedelta(minutes=15), announced)
        self.assertEqual(announced, {})

    def test_backend_must_be_chosen(self):
        with self.assertRaises(SystemExit):
            cal.backend({})
        with self.assertRaises(SystemExit) as e:
            cal.backend({"backend": "connector"})
        self.assertIn("connector", str(e.exception))

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            cal.write_secret("t.json", "{}", Path(d))
            self.assertEqual(oct(os.stat(Path(d) / "t.json").st_mode & 0o777), "0o600")
            self.assertEqual(cal.read_secret("t.json", Path(d)), "{}")
            os.chmod(Path(d) / "t.json", 0o644)
            with self.assertRaises(SystemExit):
                cal.read_secret("t.json", Path(d))


class GoogleTest(unittest.TestCase):
    def test_items(self):
        e = cal.google_event({"id": "x", "summary": "Call", "start": {"dateTime": "2026-11-19T10:00:00Z"}, "end": {"dateTime": "2026-11-19T10:30:00Z"}})
        self.assertEqual((e.end - e.start), timedelta(minutes=30))
        d = cal.google_event({"id": "y", "start": {"date": "2026-11-20"}, "end": {"date": "2026-11-21"}})
        self.assertTrue(d.all_day)
        self.assertEqual(d.title, "(no title)")
        self.assertEqual(d.link, "")
        m = cal.google_event({"id": "m", "start": {"date": "2026-11-20"}, "hangoutLink": "https://meet.google.com/abc"})
        self.assertEqual(m.link, "https://meet.google.com/abc")
        z = {"id": "z", "start": {"date": "2026-11-20"}, "conferenceData": {"entryPoints": [{"entryPointType": "phone", "uri": "tel:+1"}, {"entryPointType": "video", "uri": "https://zoom.us/j/1"}]}}
        self.assertEqual(cal.google_event(z).link, "https://zoom.us/j/1")

    def test_body(self):
        b = cal.google_body("Review", NOW, NOW + timedelta(hours=1), "Room 2", "notes")
        self.assertEqual(b["start"], {"dateTime": NOW.isoformat()})
        self.assertEqual((b["location"], b["description"]), ("Room 2", "notes"))
        b = cal.google_body("Off", date(2026, 11, 20), date(2026, 11, 21))
        self.assertEqual((b["start"], b["end"]), ({"date": "2026-11-20"}, {"date": "2026-11-21"}))
        self.assertNotIn("location", b)

    def test_pages_and_cancelled(self):
        g = cal.Google({"backend": "google", "google_calendar": "team@example.com"})
        pages = [
            {"items": [{"id": "1", "summary": "A", "start": {"date": "2026-11-19"}, "end": {"date": "2026-11-20"}}], "nextPageToken": "p2"},
            {"items": [{"id": "2", "status": "cancelled", "start": {"date": "2026-11-19"}}, {"id": "3", "summary": "C", "start": {"dateTime": "2026-11-19T10:00:00+00:00"}, "end": {"dateTime": "2026-11-19T11:00:00+00:00"}}]},
        ]
        queries = []

        def call(method, path, query=None, body=None):
            queries.append(dict(query))
            return pages[len(queries) - 1]

        g.call = call
        events = g.events(*cal.day_range("today", 1, NOW))
        self.assertEqual([e.id for e in events], ["1", "3"])
        self.assertEqual(queries[1]["pageToken"], "p2")
        self.assertEqual(queries[0]["singleEvents"], "true")

    def test_refresh_token_next_to_client(self):
        with tempfile.TemporaryDirectory() as d:
            cal.write_secret("g.json", json.dumps({"installed": {"client_id": "id", "client_secret": "s"}, "refresh_token": "r"}), Path(d))
            old = cal.SECRETS
            cal.SECRETS = Path(d)
            sent = []

            def fake(req):
                sent.append(dict(cal.urllib.parse.parse_qsl(req.data.decode())))
                return {"access_token": "a"}

            old_http, cal.http_json = cal.http_json, fake
            try:
                g = cal.Google({"google_secret": "g.json"})
                self.assertEqual(g.token(), "a")
                self.assertEqual(sent[0]["refresh_token"], "r")
                cal.write_secret("w.json", json.dumps({"web": {"client_id": "id"}}), Path(d))
                with self.assertRaises(SystemExit):
                    cal.Google({"google_secret": "w.json"}).token()
            finally:
                cal.SECRETS, cal.http_json = old, old_http

    def test_auth_answer_checks_state(self):
        self.assertEqual(cal.auth_answer("code=c&state=s", "s"), {"code": "c"})
        self.assertEqual(cal.auth_answer("error=access_denied&state=s", "s"), {"error": "access_denied"})
        self.assertIsNone(cal.auth_answer("code=c&state=other", "s"))
        self.assertIsNone(cal.auth_answer("", "s"))


class FakeObject:
    def __init__(self, comp):
        self.icalendar_component = comp


class FakeCalendar:
    def __init__(self, name, comps=("VEVENT",), objects=()):
        self.name, self.comps, self.objects, self.saved, self.searches = name, list(comps), list(objects), [], []

    def get_supported_components(self):
        return self.comps

    def search(self, **kw):
        self.searches.append(kw)
        return self.objects

    def save_event(self, ical):
        self.saved.append(ical)


class FakeClient:
    def __init__(self, calendars):
        self._calendars = calendars

    def principal(self):
        return SimpleNamespace(calendars=lambda: self._calendars)


class CalDavTest(unittest.TestCase):
    CFG = {"backend": "caldav", "caldav_url": "https://dav.example/", "caldav_user": "me"}

    def test_picks_an_event_calendar(self):
        tasks, home = FakeCalendar("Reminders", ["VTODO"]), FakeCalendar("Home")
        c = cal.CalDav(self.CFG, FakeClient([tasks, home]))
        self.assertIs(c.cal, home)
        self.assertIn("others: Reminders", c.describe())
        self.assertIs(cal.CalDav({**self.CFG, "calendar": "Reminders"}, FakeClient([tasks, home])).cal, tasks)
        with self.assertRaises(SystemExit) as e:
            cal.CalDav({**self.CFG, "calendar": "Work"}, FakeClient([tasks, home]))
        self.assertIn("Home", str(e.exception))
        with self.assertRaises(SystemExit):
            cal.CalDav({"caldav_url": "x"}, FakeClient([home]))
        # Built from parts so the repository's credentials check does not
        # take this test's fake password for a real one.
        fake = "https://me" + ":app-pass" + "@dav.example/"
        for url in (fake, "https://me@dav.example/"):
            with self.assertRaises(SystemExit) as e:
                cal.CalDav({**self.CFG, "caldav_url": url}, FakeClient([home]))
            self.assertNotIn("app-pass", str(e.exception))

    @unittest.skipUnless(HAVE_ICAL, "icalendar is not installed")
    def test_search_and_save(self):
        from icalendar import Calendar

        comps = list(Calendar.from_ical(ICS).walk("VEVENT"))
        home = FakeCalendar("Home", objects=[FakeObject(c) for c in comps])
        c = cal.CalDav(self.CFG, FakeClient([home]))
        start, end = cal.day_range("today", 1, NOW)
        titles = sorted(e.title for e in c.events(start, end))
        self.assertNotIn("Cancelled lunch", titles)
        self.assertEqual(home.searches, [{"start": start, "end": end, "event": True, "expand": True}])
        uid = c.add("Review", NOW, NOW + timedelta(hours=1), "Room 2")
        ev = next(iter(Calendar.from_ical(home.saved[0]).walk("VEVENT")))
        self.assertEqual(str(ev["UID"]), uid)
        self.assertEqual(ev["DTSTART"].dt, NOW.astimezone(timezone.utc))
        self.assertEqual(ev["DTSTART"].to_ical().decode()[-1], "Z")


class IcsSecretTest(unittest.TestCase):
    def test_address_only_from_a_secret(self):
        for cfg in ({"ics_url": "https://cal.example/private-abc/basic.ics"}, {"ics_file": "webcal://cal.example/private-abc/basic.ics"}):
            with self.assertRaises(SystemExit) as e:
                cal.Ics(cfg)
            self.assertNotIn("private-abc", str(e.exception))
        with tempfile.TemporaryDirectory() as d:
            old, cal.SECRETS = cal.SECRETS, Path(d)
            opened = []

            def urlopen(req, timeout):
                opened.append(req.full_url)
                raise cal.urllib.error.URLError("unreachable https://cal.example/private-abc")

            old_open, cal.urllib.request.urlopen = cal.urllib.request.urlopen, urlopen
            try:
                ics = cal.Ics({"ics_secret": "u"})
                with self.assertRaises(SystemExit):
                    ics.read()  # no secret file yet
                cal.write_secret("u", "not an address", Path(d))
                with self.assertRaises(SystemExit):
                    ics.read()
                cal.write_secret("u", "webcal://cal.example/private-abc/basic.ics\n", Path(d))
                with self.assertRaises(SystemExit) as e:
                    ics.read()
                self.assertEqual(opened, ["https://cal.example/private-abc/basic.ics"])
                self.assertNotIn("private-abc", str(e.exception))
            finally:
                cal.SECRETS, cal.urllib.request.urlopen = old, old_open


@unittest.skipUnless(HAVE_ICAL, "icalendar and recurring-ical-events are not installed")
class IcsTest(unittest.TestCase):
    def test_file_with_repeats_and_all_day(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.ics"
            p.write_text(ICS)
            ics = cal.Ics({"ics_file": "c.ics"}, Path(d))
            events = ics.events(*cal.day_range("2026-11-19", 2, NOW))
            titles = sorted((e.start.day, e.title) for e in events)
            self.assertEqual(titles, [(18, "Trip"), (19, "Night shift"), (19, "Standup"), (20, "Holiday"), (20, "Standup")])
            self.assertTrue(next(e for e in events if e.title == "Holiday").all_day)
            with self.assertRaises(SystemExit):
                ics.add("x", NOW, NOW)

    def test_build_ics(self):
        from icalendar import Calendar

        text, uid = cal.build_ics("Review", NOW, NOW + timedelta(hours=1), "Room 2", "bring notes")
        ev = next(iter(Calendar.from_ical(text).walk("VEVENT")))
        e = cal.from_component(ev)
        self.assertEqual((e.title, e.location, e.id, e.start), ("Review", "Room 2", uid, NOW))
        self.assertEqual(e.end - e.start, timedelta(hours=1))
        self.assertEqual(e.link, "")
        ev.add("X-GOOGLE-CONFERENCE", "https://meet.google.com/abc")
        self.assertEqual(cal.from_component(ev).link, "https://meet.google.com/abc")
        text, _ = cal.build_ics("Off", date(2026, 11, 20), date(2026, 11, 22))
        e = cal.from_component(next(iter(Calendar.from_ical(text).walk("VEVENT"))))
        self.assertTrue(e.all_day)
        self.assertEqual(e.end - e.start, timedelta(days=2))

    def test_cli(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "c.ics").write_text(ICS)
            cfg = Path(d, "config.toml")
            cfg.write_text('backend = "ics"\nics_file = "c.ics"\n')
            code, out = run("--config", str(cfg), "agenda", "--day", "2026-11-19")
            self.assertEqual(code, 0)
            self.assertEqual(
                out.splitlines(),
                ["Thu 2026-11-19", "  all day      Trip (day 2 of 3)", "  10:00–10:15  Standup · Room 1", "  23:00–…      Night shift"],
            )
            code, out = run("--config", str(cfg), "agenda", "--day", "2026-12-25", "--quiet-empty")
            self.assertEqual((code, out), (0, ""))
            code, out = run("--config", str(cfg), "check")
            self.assertIn("Connected (ics, read only)", out)
            # What it prints depends on the clock; a second run says nothing again.
            self.assertEqual(run("--config", str(cfg), "upcoming")[0], 0)
            self.assertTrue(Path(d, "raw", "calendar", "announced.json").exists())
            self.assertEqual(run("--config", str(cfg), "upcoming"), (0, ""))
            with self.assertRaises(SystemExit):
                run("--config", str(cfg), "add", "--title", "x", "--start", "10:00")


if __name__ == "__main__":
    unittest.main()
