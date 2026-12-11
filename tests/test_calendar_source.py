import copy
import hashlib
import json
import re
import unittest
from datetime import date, datetime

from markdown_it import MarkdownIt

from macfiles import calendar_source as calendar
from macfiles.common import ToolError


CHICAGO = "America/Chicago"
LABELS = {"home": "iCloud / Home", "work": "Example / Work"}
WEEKLY = {"frequency": "weekly", "interval": 1, "daysOfWeek": [{"day": "sunday", "week": 0}]}


def account(id_, title):
    return {"id": id_, "title": title, "type": "calDAV"}


def container(id_, title, source=None):
    row = {"id": id_, "title": title, "type": "calDAV"}
    if source:
        row["source"] = source
    return row


def event(start, end, **fields):
    return {"id": "fixture", "containerId": "home", "title": "Fixture", "start": start, "end": end,
            "allDay": False, "detached": False, "status": "confirmed", "availability": "free",
            "timeZone": CHICAGO, **fields}


def person(name, status, **fields):
    return {"name": name, "status": status, "type": "person", "role": "required",
            "isCurrentUser": False, **fields}


def window(today="2026-12-03", past=0, future=0, zone=CHICAGO):
    settings = dict(calendar.default_settings(), past_days=past, future_days=future)
    return calendar.make_window(settings, date.fromisoformat(today), zone)


def days_with_events(groups):
    return [day.isoformat() for day, rows in groups.items() if rows]


def metadata(doc):
    return {key: json.loads(value) for key, value in
            (line.split(": ", 1) for line in doc.split("---\n", 2)[1].splitlines())}


class SettingsTests(unittest.TestCase):
    def setUp(self):
        cloud = account("cloud", "iCloud")
        office = account("office", "Example")
        self.inventory = [container("home", "Home", cloud), container("work", "Work", office),
                          container("holidays", "US Holidays", cloud), container("local", "On My Mac")]

    def test_default_settings_and_limits(self):
        settings = calendar.default_settings()
        self.assertEqual(settings, {"version": 1, "past_days": 1090, "future_days": 365, "exclude": [], "enabled": True})
        result = calendar.make_window(settings, date(2026, 11, 29), CHICAGO)
        self.assertEqual(len(result.days), 1456)
        self.assertEqual(result.first.isoformat(), "2023-12-05")
        self.assertEqual(result.stop.isoformat(), "2027-11-30")
        self.assertEqual(result.helper_bounds, {"from": "2023-12-05T06:00:00Z", "to": "2027-11-30T06:00:00Z"})
        self.assertEqual(len(window(past=500, future=955).days), 1_456)
        self.assertEqual(len(window(past=7300, future=1095).days), 8396)
        for past, future, cap in ((7301, 0, "7,300"), (0, 1096, "1,095")):
            with self.assertRaisesRegex(ToolError, cap):
                window(past=past, future=future)

    def test_chunk_windows_are_consecutive_local_midnights_with_dst_at_seam(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        seam = date(2027, 3, 14)
        span = calendar.Window(seam - timedelta(days=calendar.MAX_DAYS),
                               seam + timedelta(days=calendar.MAX_DAYS + 1), ZoneInfo(CHICAGO))
        parts = list(calendar.chunk_windows(span))
        self.assertEqual([len(part.days) for part in parts], [1456, 1456, 1])
        self.assertEqual(parts[0].stop, parts[1].first)
        self.assertEqual(parts[1].stop, parts[2].first)
        self.assertEqual(parts[0].helper_bounds["to"], "2027-03-14T06:00:00Z")
        self.assertEqual(parts[1].helper_bounds["from"], "2027-03-14T06:00:00Z")
        self.assertEqual(parts[-1].stop, span.stop)

    def test_chunk_last_span_near_maximum_date_does_not_overflow(self):
        from zoneinfo import ZoneInfo
        span = calendar.Window(date(9999, 12, 30), date(9999, 12, 31), ZoneInfo("UTC"))
        self.assertEqual(list(calendar.chunk_windows(span)), [span])

    def test_settings_validate_exact_shape(self):
        settings = calendar.default_settings()
        invalid = [None, [], {}, dict(settings, version=True), dict(settings, version=2), dict(settings, extra=0),
                   dict(settings, past_days=False), dict(settings, past_days=-1), dict(settings, future_days=1.0)]
        invalid.extend(dict(settings, exclude=value) for value in (
            None, ["home"], [{"kind": "folder", "id": "home", "label": "Home"}],
            [{"kind": "calendar", "id": "  ", "label": "Home"}],
            [{"kind": "calendar", "id": "home", "label": ""}],
            [{"kind": "calendar", "id": "home", "label": "Home"}] * 2,
        ))
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                calendar.validate_settings(bad)
        with self.assertRaisesRegex(ToolError, "Invalid Calendar window or time zone"):
            window(zone="../Chicago")
        with self.assertRaisesRegex(ToolError, "Invalid Calendar window or time zone"):
            calendar.make_window(settings, datetime(2026, 11, 29), CHICAGO)

    def test_resolve_id_qualified_title_bare_title_and_account(self):
        expected = [
            {"kind": "calendar", "id": "home", "label": "iCloud / Home"},
            {"kind": "calendar", "id": "work", "label": "Example / Work"},
            {"kind": "calendar", "id": "local", "label": "On My Mac"},
            {"kind": "account", "id": "cloud", "label": "iCloud"},
        ]
        resolved = calendar.resolve_rules(["home", "Example / Work", "On My Mac", "iCloud"], self.inventory)
        self.assertEqual(resolved, expected)
        aliased = calendar.resolve_rules(["home", "Home", "iCloud / Home"], self.inventory)
        self.assertEqual(aliased, expected[:1])
        self.assertEqual(calendar.resolve_rules(["office"], self.inventory),
                         [{"kind": "account", "id": "office", "label": "Example"}])

    def test_resolve_rejects_unknown_and_ambiguous_names(self):
        ambiguous = [*self.inventory, container("other", "Work", account("other", "Example"))]
        for rule in ("Work", "Example", "Example / Work", "other"):
            with self.subTest(rule=rule), self.assertRaisesRegex(ToolError, "matched more than one"):
                calendar.resolve_rules([rule], ambiguous)
        with self.assertRaisesRegex(ToolError, "matched nothing") as error:
            calendar.resolve_rules(["SYNTHETIC_PRIVATE_LABEL"], self.inventory)
        self.assertNotIn("SYNTHETIC_PRIVATE_LABEL", str(error.exception))
        with self.assertRaisesRegex(ToolError, "nonempty"):
            calendar.resolve_rules([""], self.inventory)

    def test_exclusions_survive_renames_and_account_changes(self):
        settings = dict(calendar.default_settings(), exclude=calendar.resolve_rules(["home", "Example"], self.inventory))
        current = copy.deepcopy(self.inventory)
        current[0]["title"] = "Renamed"
        current[1]["source"]["title"] = "Renamed account"
        current[2]["source"] = current[1]["source"]
        self.assertEqual([row["id"] for row in calendar.select_calendars(settings, current)], ["local"])
        self.assertEqual(len(calendar.select_calendars(calendar.default_settings(), self.inventory)), 4)
        selected_none = dict(settings, exclude=calendar.resolve_rules(["cloud", "office", "local"], self.inventory))
        self.assertEqual(calendar.select_calendars(selected_none, self.inventory), [])

        for missing in (current[1:], [current[0], current[3]]):
            with self.subTest(missing=missing), self.assertRaisesRegex(ToolError, "An excluded calendar is gone"):
                calendar.select_calendars(settings, missing)


class DayTests(unittest.TestCase):
    def project(self, run, *events, labels=LABELS):
        rows = calendar.normalize_events(events, labels)
        return calendar.group_days(run, rows)

    def render(self, groups, local_date, zone, labels=LABELS):
        day = date.fromisoformat(local_date)
        return calendar.render_day(day, zone, groups[day], labels)

    def test_fall_back_series_shows_both_offsets_in_instant_order(self):
        run = window("2026-11-01", past=7, future=7)
        early = event("2026-11-01T06:30:00Z", "2026-11-01T07:00:00Z", title="First", recurrenceRules=[WEEKLY],
                      occurrenceDate="2026-11-01T06:30:00Z")
        late = event("2026-11-01T07:30:00Z", "2026-11-01T08:00:00Z", title="Second", recurrenceRules=[WEEKLY],
                     occurrenceDate="2026-11-01T07:30:00Z")
        previous = event("2026-10-25T06:30:00Z", "2026-10-25T07:00:00Z", recurrenceRules=[WEEKLY],
                         occurrenceDate="2026-10-25T06:30:00Z")
        following = event("2026-11-08T07:30:00Z", "2026-11-08T08:00:00Z", recurrenceRules=[WEEKLY],
                          occurrenceDate="2026-11-08T07:30:00Z")
        groups = self.project(run, late, previous, following, early)
        document = self.render(groups, "2026-11-01", run.zone)
        self.assertLess(document.index("[01:30-05:00-01:00-06:00] First"),
                        document.index("[01:30-06:00-02:00] Second"))
        self.assertIn("[01:30-02:00] Fixture", self.render(groups, "2026-11-08", run.zone))
        self.assertEqual(len({row["series"] for rows in groups.values() for row in rows}), 1)
        self.assertEqual(window("2026-11-01").helper_bounds,
                         {"from": "2026-11-01T05:00:00Z", "to": "2026-11-02T06:00:00Z"})

    def test_spring_forward_uses_real_instants(self):
        run = window("2027-03-14")
        self.assertEqual(run.helper_bounds, {"from": "2027-03-14T06:00:00Z", "to": "2027-03-15T05:00:00Z"})
        groups = self.project(run, event("2027-03-14T07:45:00Z", "2027-03-14T08:15:00Z"))
        self.assertIn("[01:45-03:15]", self.render(groups, "2027-03-14", run.zone))

    def test_midnight_end_and_zero_length_are_half_open(self):
        run = window("2026-12-03", future=1)
        ends_at_midnight = event("2026-12-04T04:00:00Z", "2026-12-04T06:00:00Z", title="Midnight end")
        starts_at_midnight = event("2026-12-04T06:00:00Z", "2026-12-04T06:00:00Z", title="Zero length")
        outside = event("2026-12-05T06:00:00Z", "2026-12-05T06:00:00Z", title="Window end")
        groups = self.project(run, ends_at_midnight, starts_at_midnight, outside)
        self.assertEqual([[row["title"] for row in rows] for rows in groups.values()],
                         [["Midnight end"], ["Zero length"]])
        self.assertIn("[22:00-00:00] Midnight end", self.render(groups, "2026-12-03", run.zone))
        self.assertIn("[00:00] Zero length", self.render(groups, "2026-12-04", run.zone))

    def test_all_day_span_uses_inclusive_date_labels(self):
        run = window("2026-12-03", past=1, future=3)
        conference = event("2026-12-03T06:00:00Z", "2026-12-06T06:00:00Z", allDay=True, title="Conference",
                           firstDay="2026-12-03", lastDay="2026-12-05")
        groups = self.project(run, conference)
        self.assertEqual(days_with_events(groups), ["2026-12-03", "2026-12-04", "2026-12-05"])
        document = self.render(groups, "2026-12-04", run.zone)
        self.assertIn("[all day] Conference (day 2 of 3)", document)
        self.assertNotIn("event time zone", document)

        clipped = window("2026-12-04")
        self.assertIn("(day 2 of 3)", self.render(self.project(clipped, conference), "2026-12-04", run.zone))

    def test_spanning_and_before_window(self):
        run = window("2026-12-03", future=2)
        two_days = event("2026-12-04T04:00:00Z", "2026-12-04T07:00:00Z", title="Overnight")
        from_before = event("2026-12-02T04:00:00Z", "2026-12-04T08:00:00Z", title="Already started")
        ends_at_start = event("2026-12-02T04:00:00Z", "2026-12-03T06:00:00Z", title="Before")
        groups = self.project(run, two_days, from_before, ends_at_start)
        self.assertEqual(days_with_events(groups), ["2026-12-03", "2026-12-04"])
        first = self.render(groups, "2026-12-03", run.zone)
        second = self.render(groups, "2026-12-04", run.zone)
        self.assertIn("[22:00 -> Dec 4 01:00] Overnight", first)
        self.assertIn("[continues, until 01:00] Overnight", second)
        self.assertIn("[continues] Already started", first)
        self.assertIn("[continues, until 02:00] Already started", second)
        self.assertNotIn("] Before", first)

    def test_floating_and_other_zone(self):
        run = window()
        floating = event("2026-12-03T15:00:00Z", "2026-12-03T15:30:00Z", title="Floating")
        del floating["timeZone"]
        set_zone = dict(floating, id="other", title="London time", timeZone="Europe/London")
        fixed_zone = dict(floating, id="fixed", title="Fixed time", timeZone="GMT+0530")
        document = self.render(self.project(run, floating, set_zone, fixed_zone), "2026-12-03", run.zone)
        self.assertIn("[09:00-09:30] Floating", document)
        self.assertIn("  event time zone: floating", document)
        self.assertIn("[09:00-09:30] London time", document)
        self.assertIn("  event time zone: Europe/London (15:00-15:30 there)", document)
        self.assertIn("  event time zone: GMT+0530 (20:30-21:00 there)", document)

    def test_order_and_fixed_markdown_layout(self):
        run = window()
        all_day = event("2026-12-03T06:00:00Z", "2026-12-04T06:00:00Z", firstDay="2026-12-03",
                        lastDay="2026-12-03", allDay=True, title="Zoo")
        earlier = event("2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z", title="Earlier", containerId="work")
        later = event("2026-12-03T13:00:00Z", "2026-12-03T14:00:00Z")
        groups = self.project(run, later, all_day, earlier, dict(all_day, title="Apple", id="apple"))
        day = run.first
        doc = self.render(groups, day.isoformat(), run.zone)
        self.assertEqual(calendar.day_path(day).as_posix(), "2026-12/2026-12-03.md")
        self.assertEqual([row["title"] for row in groups[day]], ["Apple", "Zoo", "Earlier", "Fixture"])
        self.assertEqual(metadata(doc), {"source": "calendar", "date": "2026-12-03", "weekday": "Thursday",
                                        "time_zone": CHICAGO, "content": "events", "entries": 4,
                                        "calendars": ["Example / Work", "iCloud / Home"]})
        self.assertIn("\n# Thursday, December 3, 2026\n\n```text\n[all day] Apple\n", doc)
        self.assertTrue(doc.endswith("\n```\n"))

    def test_empty_no_selection_and_withheld_rendering(self):
        run = window()
        day = run.first
        empty = calendar.render_day(day, run.zone, [], LABELS)
        unselected = calendar.render_day(day, run.zone, [], {})
        row = calendar.normalize_events([event("2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z",
                                               title="PRIVATE TITLE")], LABELS)[0]
        withheld = calendar.render_day(day, run.zone, [row], {"home": "PRIVATE CALENDAR"}, withheld=True)
        self.assertEqual(metadata(empty)["content"], "empty")
        self.assertEqual(metadata(empty)["calendars"], [])
        self.assertIn("No events in the selected calendars.", empty)
        self.assertEqual(metadata(unselected)["content"], "no-calendars-selected")
        self.assertIn("No calendars are selected.", unselected)
        self.assertEqual(metadata(withheld), {key: value for key, value in
                         dict(metadata(empty), content="withheld", entries=1).items() if key != "calendars"})
        self.assertIn("This day's events are withheld", withheld)
        self.assertNotIn("PRIVATE", withheld)
        self.assertNotIn("```", withheld)

    def test_lines_fences_and_metadata_keep_untrusted_text_inert(self):
        run = window()
        row = event("2026-12-03T12:00:00Z", "2026-12-03T13:00:00Z",
                    title="A\r\n[00:00] forged", location="Room\u2028## forged", structuredLocation="Building",
                    url="https://example.test/\nforged",
                    organizer=person("Sam\rName", "accepted", email="sam@example.test"),
                    notes="line one\n``````\n<img src=x onerror=alert(1)>\n[00:00] forged")
        rows = calendar.normalize_events([row], LABELS)
        self.assertEqual(rows[0]["title"], row["title"])
        self.assertEqual(rows[0]["notes"], row["notes"])
        label = 'Title ![x](https://example.test/x) <script> & "quote"'
        doc = calendar.render_day(run.first, run.zone, rows, {"home": label}, redacted=True)
        self.assertEqual(metadata(doc)["calendars"], [label])
        self.assertIn("\n```````text\n", doc)
        self.assertIn("[06:00-07:00] A [00:00] forged", doc)
        self.assertIn("  location: Room ## forged / Building", doc)
        self.assertIn("  url: https://example.test/ forged", doc)
        self.assertIn("  organizer: Sam Name <sam@example.test>", doc)
        self.assertIn("    <img src=x onerror=alert(1)>\n    [00:00] forged", doc)
        self.assertIn("## Export limitations", doc)
        self.assertEqual(len(re.findall(r"^\[[0-9]", doc, flags=re.MULTILINE)), 1)
        html = MarkdownIt("commonmark", {"html": True}).render(doc)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertEqual(html.count('<code class="language-text">'), 1)


class OccurrenceTests(unittest.TestCase):
    def test_moved_detached_and_missing_occurrence_date(self):
        start = "2026-12-03T15:00:00Z"
        end = "2026-12-03T16:00:00Z"
        original = "2026-12-02T15:00:00Z"
        raw = event(start, end, detached=True, occurrenceDate=original)
        moved, fallback = calendar.normalize_events([raw, event(start, end, recurrenceRules=[WEEKLY])], LABELS)
        expected = hashlib.sha256(json.dumps(["home", "fixture", original], separators=(",", ":")).encode()).hexdigest()[:12]
        self.assertEqual(moved["id"], expected)
        self.assertIn("series", moved)
        self.assertNotEqual(fallback["id"], moved["id"])
        self.assertNotIn("series", fallback)
        self.assertEqual(calendar.normalize_events([event(start, end)], LABELS)[0]["id"], fallback["id"])
        run = window()
        doc = calendar.render_day(run.first, run.zone, [moved, fallback], LABELS)
        self.assertIn("changed from the series: originally Dec 2 09:00", doc)
        self.assertIn('repeats: {"days_of_week":[{"day":"sunday","week":0}],"frequency":"weekly","interval":1}', doc)

    def test_cancelled_and_declined_events_are_explicit(self):
        start, end = "2026-12-03T15:00:00Z", "2026-12-03T16:00:00Z"
        cancelled = event(start, end, status="cancelled", title="Cancelled")
        declined = event(start, end, id="other", title="Declined",
                         attendees=[person("Someone", "accepted", email="fixture@example.test"),
                                    person("Me", "declined", isCurrentUser=True)])
        unmarked = event(start, end, id="unmarked", title="Unmarked", attendees=[person("Another", "declined")])
        run = window()
        groups = calendar.group_days(run, calendar.normalize_events([cancelled, declined, unmarked], LABELS))
        doc = calendar.render_day(run.first, run.zone, groups[run.first], LABELS)
        self.assertEqual(metadata(doc)["entries"], 3)
        self.assertIn("  status: cancelled", doc)
        self.assertEqual(doc.count("my response: declined"), 1)
        self.assertIn("  attendees: Someone <fixture@example.test> (accepted); Me (declined)", doc)
        self.assertIn("  attendees: Another (declined)", doc)

    def test_duplicates_variants_and_same_invitation_in_two_calendars(self):
        start = "2026-12-03T15:00:00Z"
        original = event(start, "2026-12-03T16:00:00Z", occurrenceDate=start, recurrenceRules=[WEEKLY])
        variant = dict(original, notes="Different notes")
        other_calendar = dict(original, containerId="work")
        items = [original, copy.deepcopy(original), variant, other_calendar]
        rows = calendar.normalize_events(items, LABELS)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["id"], rows[1]["id"])
        self.assertEqual(rows[0]["series"], rows[1]["series"])
        self.assertNotEqual(rows[0]["id"], rows[2]["id"])
        self.assertNotEqual(rows[0]["series"], rows[2]["series"])
        run = window()
        self.assertEqual(calendar.group_days(run, rows),
                         calendar.group_days(run, calendar.normalize_events(reversed(items), LABELS)))

    def test_key_uses_case_insensitive_uuid_components_only(self):
        start, end = "2026-12-03T15:00:00Z", "2026-12-03T16:00:00Z"
        uuid = "ABC00000-0000-0000-0000-000000000001"
        uppercase = event(start, end, id=uuid, containerId=uuid)
        lowercase = dict(uppercase, id=uuid.lower(), containerId=uuid.lower())
        rows = calendar.normalize_events([uppercase, lowercase], [uuid, uuid.lower()])
        self.assertEqual(rows[0]["id"], rows[1]["id"])
        self.assertEqual(len(rows), 2)
        opaque = calendar.normalize_events([event(start, end, id="Local"), event(start, end, id="local")], LABELS)
        self.assertNotEqual(opaque[0]["id"], opaque[1]["id"])

    def test_missing_dates_and_stray_calendar_fail_closed(self):
        row = event("2026-12-03T15:00:00Z", "2026-12-03T16:00:00Z")
        absent = dict(row)
        del absent["start"]
        for invalid in (absent, dict(row, end="2026-12-03T14:00:00Z"), dict(row, allDay=True)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ToolError, "event has invalid dates"):
                calendar.normalize_events([invalid], LABELS)
        with self.assertRaisesRegex(ToolError, "outside the selected calendars"):
            calendar.normalize_events([dict(row, containerId="excluded")], LABELS)

    def test_attendee_order_is_canonicalized(self):
        a = person("Dana", "accepted", email="dana@example.test")
        b = person("Sam", "tentative", email="sam@example.test")
        first = event("2026-12-03T15:00:00Z", "2026-12-03T16:00:00Z", attendees=[a, b])
        second = event("2026-12-03T15:00:00Z", "2026-12-03T16:00:00Z", attendees=[b, a])
        self.assertEqual(calendar.normalize_events([first], LABELS),
                         calendar.normalize_events([second], LABELS))
        self.assertEqual(len(calendar.normalize_events([first, second], LABELS)), 1)


if __name__ == "__main__":
    unittest.main()
