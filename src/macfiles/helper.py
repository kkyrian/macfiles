"""Protocol 1 bridge to the read-only EventKit executable."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

from .common import ToolError, command_argv, digest, resolve_executable


NAME = "macfiles-eventkit"
PROTOCOL = 1
ENTITIES = {"reminders": "Reminders", "calendar": "Calendar"}
AUTHORIZATION = {"notDetermined", "restricted", "denied", "fullAccess", "writeOnly", "unknown"}

MISMATCH = "The installed helper does not match this macfiles; reinstall the helper"
INVALID = "The EventKit helper returned an invalid response; reinstall the helper"
MALFORMED = "The EventKit helper returned malformed JSON; retry"
TIMEOUT = "The EventKit helper timed out; retry"


class _Retryable(ToolError):
    pass


class _InvalidResponse(ToolError):
    def __init__(self):
        super().__init__(INVALID)


def _mac_time_zone() -> str:
    try:
        _, anchor, name = os.readlink("/etc/localtime").rpartition("/zoneinfo/")
        if anchor and name:
            return name
    except OSError:
        pass
    # A localtime file without a zone name still carries the Mac's time zone rules.
    return ":/etc/localtime"


def _environment(time_zone: str | None) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "TMPDIR": os.environ.get("TMPDIR") or tempfile.gettempdir(),
        "TZ": _mac_time_zone() if time_zone is None else time_zone,
    }


def identity() -> str:
    """Hash the executable that would be found on the caller's PATH."""
    path = resolve_executable(os.environ.get("MACFILES_HELPER", NAME))
    try:
        return digest(Path(path).read_bytes())
    except OSError:
        raise ToolError("Could not read the EventKit helper; reinstall the helper") from None


def authorize(entity: str) -> dict:
    if entity not in ENTITIES:
        raise ToolError("Choose reminders or calendar for EventKit authorization")
    return run(["request", entity])


def run(args: list[str], timeout: float = 120, *, time_zone: str | None = None) -> dict:
    """Run one protocol command, retrying one transient response at most."""
    argv = command_argv([NAME, *args])
    env = _environment(time_zone)
    request = bool(args and args[0] == "request")
    if request:
        timeout = 120
    for attempt in range(1 if request else 2):
        try:
            return _call(argv, args, timeout, env)
        except _Retryable as error:
            if attempt or request:
                raise ToolError(str(error)) from None
            time.sleep(0.1)


def _call(argv, args, timeout, env) -> dict:
    try:
        result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise _Retryable(TIMEOUT) from None
    except PermissionError:
        from .permissions import CommandError
        raise CommandError('blocked_by_sandbox', 'The command sandbox blocked the EventKit helper.',
                           'Run the same command outside the sandbox.') from None
    except (OSError, ValueError):
        raise ToolError("Could not launch the EventKit helper; reinstall the helper") from None

    code = result.returncode
    if code == 125:
        from .permissions import CommandError
        raise CommandError('blocked_by_sandbox', 'The command sandbox blocked the EventKit helper.',
                           'Run the same command outside the sandbox.')
    if code not in (0, 2, 3, 4, 5, 6):
        raise _InvalidResponse()
    try:
        data = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _Retryable(MALFORMED) from None
    except (ValueError, RecursionError):
        raise _InvalidResponse() from None
    if type(data) is not dict:
        raise _InvalidResponse()
    protocol = data.pop("protocol", None)
    if type(protocol) is not int or protocol != PROTOCOL:
        raise ToolError(MISMATCH)
    if code:
        _fail(code, data, _entity(args))
    _validate_success(args, data)
    return {"protocol": protocol, **data}


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _InvalidResponse()
    return result


def _invalid_constant(_):
    raise _InvalidResponse()


def _entity(args):
    if args and args[0] == "reminders":
        return "reminders"
    if args and args[0] in ("calendars", "events"):
        return "calendar"
    if len(args) == 2 and args[0] == "request" and args[1] in ENTITIES:
        return args[1]
    return None


def _fail(code, data, entity):
    if code == 2 and data == {"error": "usage"}:
        raise ToolError("The helper rejected its arguments; reinstall macfiles")
    if (code == 3 and entity and data.keys() == {"error", "entity", "status"}
            and data["error"] == "access" and data["entity"] == entity
            and _ACCESS_FAILURE(data["status"])):
        name = ENTITIES[entity]
        status = data["status"]
        if status == "notDetermined":
            raise ToolError(f"{name} access has not been asked for yet; "
                            "run macfiles setup at the Mac and click Allow")
        settings = f"System Settings > Privacy & Security > {'Calendars' if entity == 'calendar' else name}"
        if entity == "calendar" and status == "writeOnly":
            raise ToolError(f"Calendar access is add-only; choose Full Access for {NAME} in {settings}")
        raise ToolError(f"Turn on {NAME} in {settings}")
    if code == 4 and data == {"error": "eventkit", "stage": "fetch"}:
        raise _Retryable(f"{ENTITIES.get(entity, 'EventKit')} did not answer; retry")
    if code == 5 and data in ({"error": "unknownContainer"}, {"error": "strayItem"}):
        containers = "Calendars" if entity == "calendar" else "Reminder lists"
        raise ToolError(f"{containers} changed during refresh; retry")
    if code == 6 and data == {"error": "window"}:
        raise ToolError("Calendar window is longer than EventKit allows")
    raise _InvalidResponse()


def _record(required, optional=None):
    optional = optional or {}
    fields = {**required, **optional}

    def validate(value):
        return (type(value) is dict and required.keys() <= value.keys() <= fields.keys()
                and all(fields[key](item) for key, item in value.items()))

    return validate


def _array(element, *, nonempty=False):
    return lambda value: (type(value) is list and (not nonempty or bool(value))
                          and all(element(item) for item in value))


def _one_of(names):
    return lambda value: type(value) is str and value in names


def _text(value):
    if type(value) is not str:
        return False
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _id(value):
    return _text(value) and bool(value.strip())


def _integer(value):
    return type(value) is int


def _boolean(value):
    return type(value) is bool


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _date(value):
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _instant(value):
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value) is None:
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


_STATUS = _one_of(AUTHORIZATION)
_ACCESS_FAILURE = _one_of(AUTHORIZATION - {"fullAccess"})
_WEEKDAY = _one_of({"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "unknown"})
_VERSION = _record({"helper": _one_of({NAME}), "version": _id})
_STATUS_RESULT = _record({"reminders": _STATUS, "calendar": _STATUS})
_REQUEST = _record({"status": _STATUS})
_WINDOW = _record({"from": _instant, "to": _instant})

_SOURCE = _record({
    "id": _id,
    "title": _text,
    "type": _one_of({"local", "exchange", "calDAV", "mobileMe", "subscribed", "birthdays", "unknown"}),
})
_CONTAINER = _record({
    "id": _id,
    "title": _text,
    "type": _one_of({"local", "calDAV", "exchange", "subscription", "birthday", "unknown"}),
}, {"source": _SOURCE})
_DATE_PARTS = _record({}, {
    **dict.fromkeys(("year", "month", "day", "hour", "minute", "second"), _integer),
    "timeZone": _text,
})
_ABSOLUTE_ALARM = _record({"absoluteDate": _instant})
_RELATIVE_ALARM = _record({"relativeOffset": _number})
_LOCATION_ALARM = _record({
    "proximity": _one_of({"none", "enter", "leave", "unknown"}),
    "location": _record({"radius": _number}, {"title": _text, "latitude": _number, "longitude": _number}),
})


def _alarm(value):
    return _ABSOLUTE_ALARM(value) or _RELATIVE_ALARM(value) or _LOCATION_ALARM(value)


_RULE_DATE = _record({"date": _instant})
_RULE_COUNT = _record({"count": _integer})
_RECURRENCE = _record({
    "frequency": _one_of({"daily", "weekly", "monthly", "yearly", "unknown"}),
    "interval": _integer,
}, {
    "firstDayOfWeek": _WEEKDAY,
    "daysOfWeek": _array(_record({"day": _WEEKDAY, "week": _integer}), nonempty=True),
    **dict.fromkeys(("daysOfMonth", "monthsOfYear", "weeksOfYear", "daysOfYear", "setPositions"),
                    _array(_integer, nonempty=True)),
    "end": lambda value: _RULE_DATE(value) or _RULE_COUNT(value),
})
_PARTICIPANT_FIELDS = _record({
    "status": _one_of({"unknown", "pending", "accepted", "declined", "tentative", "delegated", "completed", "inProcess"}),
    "role": _one_of({"unknown", "required", "optional", "chair", "nonParticipant"}),
    "type": _one_of({"unknown", "person", "room", "resource", "group"}),
    "isCurrentUser": _boolean,
}, dict.fromkeys(("name", "email", "url"), _text))


def _participant(value):
    return _PARTICIPANT_FIELDS(value) and not {"email", "url"} <= value.keys()


_ITEM = {"id": _id, "containerId": _id, "title": _text}
_ITEM_OPTIONAL = {
    **dict.fromkeys(("notes", "url", "timeZone"), _text),
    **dict.fromkeys(("creationDate", "lastModifiedDate"), _instant),
    "recurrenceRules": _array(_RECURRENCE),
}
_REMINDER = _record({
    **_ITEM, "completed": _boolean, "priority": lambda value: _integer(value) and 0 <= value <= 9,
}, {
    **_ITEM_OPTIONAL,
    **dict.fromkeys(("dueDate", "startDate", "completionDate"), _instant),
    **dict.fromkeys(("dueDateComponents", "startDateComponents"), _DATE_PARTS),
    "alarms": _array(_alarm),
})
_EVENT_FIELDS = _record({
    **_ITEM, "allDay": _boolean, "detached": _boolean,
    "status": _one_of({"none", "confirmed", "tentative", "cancelled", "unknown"}),
    "availability": _one_of({"busy", "free", "tentative", "unavailable", "notSupported", "unknown"}),
}, {
    **_ITEM_OPTIONAL,
    **dict.fromkeys(("location", "structuredLocation"), _text),
    **dict.fromkeys(("start", "end", "occurrenceDate"), _instant),
    **dict.fromkeys(("firstDay", "lastDay"), _date),
    "organizer": _participant, "attendees": _array(_participant),
})


def _event(value):
    if not _EVENT_FIELDS(value):
        return False
    days = {"firstDay", "lastDay"} & value.keys()
    if value["allDay"] and {"start", "end"} <= value.keys():
        return days == {"firstDay", "lastDay"} and value["firstDay"] <= value["lastDay"]
    return not days


_LISTS = _record({"lists": _array(_CONTAINER)})
_CALENDARS = _record({"calendars": _array(_CONTAINER)})
_ITEMS = _record({"lists": _array(_CONTAINER), "items": _array(_REMINDER)})
_EVENTS = _record({"window": _WINDOW, "calendars": _array(_CONTAINER), "events": _array(_event)})


def _validate_success(args, data):
    if args == ["version"] and _VERSION(data):
        return
    if args == ["status"] and _STATUS_RESULT(data):
        return
    if len(args) == 2 and args[0] == "request" and args[1] in ENTITIES and _REQUEST(data):
        return
    if args == ["reminders", "lists"] and _LISTS(data):
        _container_ids(data["lists"])
        return
    if args == ["calendars"] and _CALENDARS(data):
        _container_ids(data["calendars"])
        return
    if args[:2] == ["reminders", "items"] and _ITEMS(data):
        _check_scope(data["lists"], data["items"], args[2:], "--list")
        return
    if args[:1] == ["events"] and _EVENTS(data):
        _check_scope(data["calendars"], data["events"], args[1:], "--calendar", window=True)
        return
    raise _InvalidResponse()


def _container_ids(containers):
    ids = {container["id"] for container in containers}
    if len(ids) != len(containers):
        raise _InvalidResponse()
    return ids


def _check_scope(containers, items, args, id_flag, *, window=False):
    returned = _container_ids(containers)
    requested = set()
    all_containers = False
    bounds = set()
    options = iter(args)
    for flag in options:
        if flag == "--all" and not all_containers:
            all_containers = True
        elif flag == id_flag:
            value = next(options, None)
            if not _id(value) or value.startswith("-") or value in requested:
                raise _InvalidResponse()
            requested.add(value)
        elif window and flag in ("--from", "--to") and flag not in bounds:
            value = next(options, "")
            if not value or value.startswith("--"):
                raise _InvalidResponse()
            bounds.add(flag)
        else:
            raise _InvalidResponse()
    if window and bounds != {"--from", "--to"}:
        raise _InvalidResponse()
    if all_containers:
        if requested:
            raise _InvalidResponse()
    elif not requested or returned != requested:
        raise _InvalidResponse()
    if any(item["containerId"] not in returned for item in items):
        raise _InvalidResponse()
