"""Calendar settings, occurrence normalization, and day projection."""
from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .common import ToolError, digest, encoded


MAX_DAYS = 1_456
SETTINGS_VERSION = 1
DAY = timedelta(days=1)
UTC = timezone.utc
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")


def default_settings():
    return {"version": SETTINGS_VERSION, "past_days": 1090, "future_days": 365, "exclude": [], "enabled": True}


def validate_settings(value):
    if type(value) is dict:
        value = {"enabled": True, **value}
    if isinstance(value, dict) and type(value.get("enabled")) is not bool:
        raise ToolError("Calendar enabled must be boolean")
    if (type(value) is not dict or value.keys() != default_settings().keys()
            or type(value["version"]) is not int or value["version"] != SETTINGS_VERSION
            or type(value["past_days"]) is not int or value["past_days"] < 0
            or type(value["future_days"]) is not int or value["future_days"] < 0
            or type(value["exclude"]) is not list):
        raise ToolError("Invalid Calendar settings; run configure calendar")
    for field, cap in (("past_days", 7300), ("future_days", 1095)):
        if value[field] > cap:
            raise ToolError(f"Calendar {field} may be at most {cap:,} days")
    seen = set()
    for rule in value["exclude"]:
        if (type(rule) is not dict or rule.keys() != {"kind", "id", "label"}
                or rule["kind"] not in ("calendar", "account", "pending")
                or not _nonblank(rule["id"]) or not _nonblank(rule["label"])):
            raise ToolError("Invalid Calendar exclusion; run configure calendar")
        key = (rule["kind"], rule["id"])
        if key in seen:
            raise ToolError("Duplicate Calendar exclusion; run configure calendar")
        seen.add(key)
    return value


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def calendar_label(calendar):
    account = calendar.get("source", {}).get("title")
    title = calendar["title"] if _nonblank(calendar["title"]) else "Untitled calendar"
    return f"{account} / {title}" if _nonblank(account) else title


def _inventory(calendars):
    by_id = {calendar["id"]: calendar for calendar in calendars}
    if len(by_id) != len(calendars):
        raise ToolError("Duplicate Calendar IDs; retry the inventory")
    accounts = {row["source"]["id"]: row["source"] for row in calendars if "source" in row}
    return by_id, accounts


def resolve_rules(rules, calendars):
    """Resolve exact IDs and names from the current helper inventory."""
    by_id, accounts = _inventory(calendars)
    labels = {("calendar", id_): calendar_label(row) for id_, row in by_id.items()}
    labels.update({("account", id_): row["title"] if _nonblank(row["title"]) else "Untitled account"
                   for id_, row in accounts.items()})
    by_name = {}
    for key, row in [(("calendar", id_), row) for id_, row in by_id.items()] + [
            (("account", id_), row) for id_, row in accounts.items()]:
        by_name.setdefault(row["title"].casefold(), set()).add(key)
        if key[0] == "calendar" and _nonblank(row.get("source", {}).get("title")):
            by_name.setdefault(labels[key].casefold(), set()).add(key)

    resolved = {}
    for rule in rules:
        if not _nonblank(rule):
            raise ToolError("Calendar exclusion must be a nonempty ID or name")
        exact = [key for key in (("calendar", rule), ("account", rule)) if key in labels]
        matches = exact or by_name.get(rule.casefold(), ())
        if not matches:
            raise ToolError("A Calendar exclusion matched nothing; check the inventory")
        if len(matches) != 1:
            raise ToolError("A Calendar exclusion matched more than one calendar or account; use its ID")
        kind, id_ = next(iter(matches))
        resolved[kind, id_] = {"kind": kind, "id": id_, "label": labels[kind, id_]}
    return list(resolved.values())


def select_calendars(settings, calendars, *, scanner=None):
    """Return kept inventory rows. A vanished exclusion makes selection fail closed."""
    validate_settings(settings)
    if any(r['kind'] == 'pending' for r in settings['exclude']):
        raise ToolError('A pending Calendar exclusion must be resolved before reading events')
    by_id, accounts = _inventory(calendars)
    excluded_calendars = {rule["id"] for rule in settings["exclude"] if rule["kind"] == "calendar"}
    excluded_accounts = {rule["id"] for rule in settings["exclude"] if rule["kind"] == "account"}
    for rule in settings['exclude']:
        if rule['id'] not in (by_id if rule['kind'] == 'calendar' else accounts):
            from .secrets import Scanner
            label = (Scanner() if scanner is None else scanner).sanitize(rule['label'])
            quoted = json.dumps(label, ensure_ascii=False)
            raise ToolError(f'An excluded calendar is gone: {label}; run macfiles configure calendar --include {quoted} to bring it back.')
    return [row for row in calendars
            if row["id"] not in excluded_calendars and row.get("source", {}).get("id") not in excluded_accounts]


@dataclass(frozen=True)
class Window:
    first: date
    stop: date
    zone: ZoneInfo

    @property
    def days(self):
        return tuple(self.first + index * DAY for index in range((self.stop - self.first).days))

    @property
    def helper_bounds(self):
        return {"from": _utc_string(_midnight(self.first, self.zone)),
                "to": _utc_string(_midnight(self.stop, self.zone))}


def make_window(settings, today: date, time_zone: str) -> Window:
    """Use the caller's local date and named time zone for the whole run."""
    validate_settings(settings)
    if type(today) is not date:
        raise ToolError("Invalid Calendar window or time zone")
    try:
        zone = ZoneInfo(time_zone)
        return Window(today - timedelta(days=settings["past_days"]),
                      today + timedelta(days=settings["future_days"] + 1), zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError, OverflowError):
        raise ToolError("Invalid Calendar window or time zone") from None


def chunk_windows(window):
    """Split on local dates, so a DST day remains a whole local day."""
    first = window.first
    while first < window.stop:
        stop = first + min(MAX_DAYS, (window.stop - first).days) * DAY
        yield Window(first, stop, window.zone)
        first = stop


def _midnight(day, zone):
    return datetime.combine(day, time.min, zone).astimezone(UTC)


def _utc_string(instant):
    return instant.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Calendar instant needs an offset")
    return parsed.astimezone(UTC)


def day_path(day: date) -> PurePosixPath:
    if type(day) is not date:
        raise ToolError("Invalid Calendar day")
    iso = day.isoformat()
    return PurePosixPath(iso[:7], iso + ".md")


_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _snake_keys(value):
    if isinstance(value, dict):
        return {_CAMEL.sub("_", key).lower(): _snake_keys(field) for key, field in value.items()}
    if isinstance(value, list):
        return [_snake_keys(item) for item in value]
    return value


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _native_key(id_):
    # UUID comparison in the independent occurrence-cache probe is case-insensitive.
    return id_.lower() if _UUID.fullmatch(id_) else id_


def _short_key(parts):
    return digest(_compact(parts).encode("utf-8"))[:12]


def _all_day_span(row):
    # E1 Part 3 checks whether EventKit ends are exclusive. The helper's
    # AllDayDates projection owns the conversion to these inclusive labels.
    return date.fromisoformat(row["first_day"]), date.fromisoformat(row["last_day"])


def normalize_events(events, selected_ids):
    """Preserve source text in JSON-compatible records and collapse exact copies."""
    selected = set(selected_ids)
    unique = {}
    for event in events:
        if event["containerId"] not in selected:
            raise ToolError("An event is outside the selected calendars; retry refresh")
        row = _snake_keys(event)
        try:
            # E1 Part 3 verifies that projected instants place floating events at Calendar's local times.
            start, end = _instant(row["start"]), _instant(row["end"])
            if end < start:
                raise ValueError()
            row["start"], row["end"] = _utc_string(start), _utc_string(end)
            if row["all_day"]:
                first, last = _all_day_span(row)
                if last < first:
                    raise ValueError()
            # E1 Part 3 checks whether a moved instance retains its original occurrence date.
            original = row.get("occurrence_date")
            if original is not None:
                original = row["occurrence_date"] = _utc_string(_instant(original))
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ToolError("An event has invalid dates; retry Calendar refresh") from None

        calendar_id, item_id = row["container_id"], row.pop("id")
        # E1 Part 3 checks which native IDs survive detachment or a calendar move.
        series_key = (_native_key(calendar_id), _native_key(item_id))
        row["id"] = _short_key((*series_key, original or row["start"]))
        if original is not None and (row.get("recurrence_rules") or row["detached"]):
            row["series"] = _short_key(series_key)
        # EventKit returns attendees in unspecified set order; sort canonically so unchanged days stay unchanged.
        if isinstance(row.get("attendees"), list):
            row["attendees"] = sorted(row["attendees"], key=_compact)
        # Keep the native identity in memory to distinguish rows even if a short hash collides.
        row["item_id"] = item_id
        unique.setdefault(encoded(row), row)
    return list(unique.values())


def group_days(window: Window, occurrences):
    """Put occurrences in every overlapping day, including empty window days."""
    days = window.days
    bounds = [_midnight(day, window.zone) for day in (*days, window.stop)]
    groups = {day: [] for day in days}
    # The serialized row breaks ties between variants of the same occurrence key.
    for row in sorted(occurrences, key=_event_order):
        if row["all_day"]:
            first, last = _all_day_span(row)
            first = max(first, window.first)
            last = min(last, window.stop - DAY)
            indexes = range((first - window.first).days, (last - window.first).days + 1)
        else:
            start, end = _instant(row["start"]), _instant(row["end"])
            first = bisect_right(bounds, start) - 1
            stop = first + 1 if start == end else bisect_left(bounds, end)
            indexes = range(max(0, first), min(len(days), stop))
        for index in indexes:
            if row["all_day"] or bounds[index] < bounds[index + 1]:
                groups[days[index]].append(row)
    return groups


def _event_order(row):
    tie = (row["id"], _compact(row))
    if row["all_day"]:
        return (0, _fold(row["title"]), *tie)
    return (1, row["start"], row["end"], _fold(row["title"]), *tie)


def _fold(value):
    return " ".join(value.splitlines()).strip()


def _clock(moment):
    """Add an offset only when this local clock reading can occur twice."""
    clock = moment.strftime("%H:%M")
    if moment.replace(fold=0).utcoffset() != moment.replace(fold=1).utcoffset():
        offset = moment.strftime("%z")
        return f"{clock}{offset[:3]}:{offset[3:5]}"
    return clock


def _dated_clock(moment):
    return f"{MONTHS[moment.month - 1][:3]} {moment.day} {_clock(moment)}"


def _timed_label(day, zone, start, end):
    start_local, end_local = start.astimezone(zone), end.astimezone(zone)
    if start == end:
        return _clock(start_local)
    day_start = _midnight(day, zone)
    day_end = _midnight(day + DAY, zone)
    if start < day_start:
        return f"continues, until {_clock(end_local)}" if end <= day_end else "continues"
    if end > day_end:
        return f"{_clock(start_local)} -> {_dated_clock(end_local)}"
    return f"{_clock(start_local)}-{_clock(end_local)}"


def _event_zone(row, zone, start, end):
    # E1 Part 3 checks whether a missing timeZone denotes a floating EventKit event
    # and whether its projected instants reproduce Calendar's local clock times.
    name = row.get("time_zone")
    if not name:
        return "floating"
    if name == zone.key:
        return None
    try:
        event_zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # Foundation can return fixed-offset identifiers such as GMT+0530.
        fixed = re.fullmatch(r"GMT([+-])([0-9]{2})([0-9]{2})", name)
        if not fixed:
            return name
        sign, hours, minutes = fixed.groups()
        if int(hours) >= 24 or int(minutes) >= 60:
            return name
        offset = timedelta(hours=int(hours), minutes=int(minutes))
        event_zone = timezone(-offset if sign == "-" else offset)
    local_start, local_end = start.astimezone(event_zone), end.astimezone(event_zone)
    until = _dated_clock(local_end) if local_end.date() != local_start.date() else _clock(local_end)
    span = _clock(local_start) if start == end else f"{_clock(local_start)}-{until}"
    return f"{name} ({span} there)"


def _participant(person):
    name = _fold(person.get("name", ""))
    contact = _fold(person.get("email") or person.get("url") or "")
    return f"{name} <{contact}>" if name and contact else name or contact


def _entry_lines(day, zone, row, label):
    title = _fold(row["title"]) or "Untitled event"
    start, end = _instant(row["start"]), _instant(row["end"])
    if row["all_day"]:
        when = "all day"
        first, last = _all_day_span(row)
        if last > first:
            title += f" (day {(day - first).days + 1} of {(last - first).days + 1})"
    else:
        when = _timed_label(day, zone, start, end)
    lines = [f"[{when}] {title}", f"  calendar: {_fold(label)}", f"  id: {row['id']}"]
    if "series" in row:
        lines[-1] += f"   series: {row['series']}"

    rules = row.get("recurrence_rules")
    if rules:
        lines.append("  repeats: " + _compact(rules[0] if len(rules) == 1 else rules))
    if not row["all_day"]:
        event_zone = _event_zone(row, zone, start, end)
        if event_zone:
            lines.append("  event time zone: " + _fold(event_zone))
    original = row.get("occurrence_date")
    # E1 Part 3 checks that a detached row supplies the old start in occurrenceDate.
    if row["detached"] and original and original != row["start"]:
        lines.append("  changed from the series: originally " + _dated_clock(_instant(original).astimezone(zone)))

    attendees = row.get("attendees", [])
    mine = next((person for person in attendees if person["is_current_user"]), None)
    # E1 Part 3 measures which providers return cancellations and identify the current attendee.
    # Render explicit status/response and retain the row even when cancelled or declined.
    facts = []
    if row["status"] not in ("none", "confirmed"):
        facts.append("status: " + row["status"])
    if mine and mine["status"] != "unknown":
        facts.append("my response: " + mine["status"])
    if row["availability"] not in ("notSupported", "unknown"):
        facts.append("shows as: " + row["availability"])
    if facts:
        lines.append("  " + "   ".join(facts))
    locations = list(dict.fromkeys(filter(None, (_fold(row.get(key, ""))
                                                 for key in ("location", "structured_location")))))
    if locations:
        lines.append("  location: " + " / ".join(locations))
    url = _fold(row.get("url", ""))
    if url:
        lines.append("  url: " + url)
    organizer = _participant(row.get("organizer", {}))
    if organizer:
        lines.append("  organizer: " + organizer)
    names = []
    for person in attendees:
        name = _participant(person)
        if name:
            status = person["status"]
            names.append(name if status == "unknown" else f"{name} ({status})")
    if names:
        lines.append("  attendees: " + "; ".join(names))
    if row.get("notes", "").strip():
        lines += ["  notes:", *("    " + line for line in row["notes"].splitlines())]
    return lines


_MARKDOWN_META = str.maketrans({char: f"\\u{ord(char):04x}" for char in "<>&[]`!*_~"})


def _metadata_value(value):
    if isinstance(value, list):
        return "[" + ", ".join(_metadata_value(item) for item in value) + "]"
    # Escape source strings for Markdown readers that treat frontmatter as body text.
    return _compact(value).translate(_MARKDOWN_META)


def render_day(day: date, zone: ZoneInfo, entries, calendar_labels, *, withheld=False, redacted=False, has_selection=None) -> str:
    """Render a day from ordered entries and calendar labels supplied by the caller."""
    if has_selection is None:
        has_selection = bool(calendar_labels)
    weekday = WEEKDAYS[day.weekday()]
    metadata = {"source": "calendar", "date": day.isoformat(), "weekday": weekday, "time_zone": zone.key,
                "content": "withheld" if withheld else "events" if entries else
                           "empty" if has_selection else "no-calendars-selected",
                "entries": len(entries)}
    if not withheld:
        metadata["calendars"] = sorted({_fold(calendar_labels[row["container_id"]]) for row in entries})
    lines = ["---", *(f"{key}: {_metadata_value(value)}" for key, value in metadata.items()), "---", "",
             f"# {weekday}, {MONTHS[day.month - 1]} {day.day}, {day.year}", ""]
    if withheld:
        lines.append("[This day's events are withheld: the secret scanner could not clear them. Open Calendar.]")
    elif entries:
        transcript = [line for row in entries for line in _entry_lines(day, zone, row,
                                                                      calendar_labels[row["container_id"]])]
        longest = max((len(run) for line in transcript for run in re.findall(r"`+", line)), default=0)
        fence = "`" * max(3, longest + 1)
        lines += [fence + "text", *transcript, fence]
    elif has_selection:
        lines.append("No events in the selected calendars.")
    else:
        lines.append("No calendars are selected.")
    if redacted and not withheld:
        lines += ["", "## Export limitations", "- Possible secrets were replaced with [REDACTED]; the originals are in Calendar."]
    return "\n".join(lines) + "\n"
