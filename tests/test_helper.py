import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles import helper
from macfiles.cli import main
from macfiles.common import ToolError, command_argv, resolve_executable


FAKE = """import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).parent
calls = root / "calls.jsonl"
number = len(calls.read_text().splitlines()) if calls.exists() else 0
with calls.open("a") as record:
    record.write(json.dumps({"args": sys.argv[1:], "env": dict(os.environ)}) + "\\n")
responses = json.loads((root / "responses.json").read_text())
response = responses[min(number, len(responses) - 1)]
print(response.get("stderr", ""), file=sys.stderr, flush=True)
time.sleep(response.get("sleep", 0))
sys.stdout.buffer.write(bytes.fromhex(response["stdout"]))
sys.exit(response["code"])
"""

REMINDERS = ["reminders", "items", "--list", "list-a"]
WINDOW = {"from": "2026-11-29T06:00:00Z", "to": "2026-11-30T06:00:00Z"}
EVENTS = ["events", "--from", WINDOW["from"], "--to", WINDOW["to"], "--calendar", "calendar-a"]
STATUS = {"reminders": "fullAccess", "calendar": "notDetermined"}
FETCH_FAILURE = {"error": "eventkit", "stage": "fetch"}
PRIVATE_TEXT = "synthetic-private-title"


def response(payload, code=0, **extra):
    return raw(json.dumps({"protocol": 1, **payload}), code, **extra)


def raw(data, code=0, **extra):
    if isinstance(data, str):
        data = data.encode()
    return {"stdout": data.hex(), "code": code, **extra}


def container(id="list-a"):
    return {"id": id, "title": "Fixture", "type": "calDAV",
            "source": {"id": "account-a", "title": "Fixture account", "type": "calDAV"}}


def reminder_payload():
    return {"lists": [container()], "items": [{
        "id": "r", "containerId": "list-a", "title": "Fixture **标题**", "completed": False, "priority": 0,
        "startDate": WINDOW["from"], "dueDateComponents": {"day": 30, "timeZone": "Asia/Shanghai"},
        "alarms": [{"absoluteDate": WINDOW["from"]}, {"relativeOffset": -30.5},
                   {"proximity": "enter", "location": {"latitude": 2, "longitude": -1.5, "radius": 5}}],
        "recurrenceRules": [{"frequency": "weekly", "interval": 2, "firstDayOfWeek": "monday",
                             "daysOfWeek": [{"day": "monday", "week": 0}], "end": {"count": 5}},
                            {"frequency": "yearly", "interval": 1, "end": {"date": WINDOW["to"]}}],
    }]}


def event_payload():
    return {"window": WINDOW, "calendars": [container("calendar-a")], "events": [{
        "id": "e", "containerId": "calendar-a", "title": "Fixture", "start": WINDOW["from"],
        "end": WINDOW["to"], "allDay": True, "detached": True, "status": "cancelled", "availability": "notSupported",
        "firstDay": "2026-11-29", "lastDay": "2026-11-29", "occurrenceDate": WINDOW["to"],
        "organizer": {"name": "Fixture organizer", "email": "fixture@example.test",
                      "status": "accepted", "role": "chair", "type": "person", "isCurrentUser": True},
        "attendees": [{"url": "urn:fixture:attendee", "status": "declined",
                       "role": "optional", "type": "resource", "isCurrentUser": False}],
    }]}


class HelperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.executable = self.root / helper.NAME
        # A disclaimed fixture must start without opening the checkout's pyvenv.cfg.
        self.executable.write_text(f"#!{sys._base_executable}\n{FAKE}")
        self.executable.chmod(0o700)
        self.log = self.root / "calls.jsonl"
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(self.root),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "TZ": "America/New_York",
            "DYLD_INSERT_LIBRARIES": PRIVATE_TEXT,
            "PYTHONPATH": PRIVATE_TEXT,
            "GITLEAKS_CONFIG": PRIVATE_TEXT,
        }))
        self.launch = self.enterContext(patch("macfiles.helper.command_argv", side_effect=self.fake_argv))
        # Patch the bridge's clock reference so subprocess can still wait normally.
        self.sleep = self.enterContext(patch("macfiles.helper.time")).sleep

    @staticmethod
    def fake_argv(args):
        return [resolve_executable(args[0]), *args[1:]]

    def plan(self, *responses):
        self.log.unlink(missing_ok=True)
        self.sleep.reset_mock()
        (self.root / "responses.json").write_text(json.dumps(responses))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def assert_failure(self, args, message, *, calls=1, **kwargs):
        with self.assertRaisesRegex(ToolError, "^" + re.escape(message) + "$") as context:
            helper.run(args, **kwargs)
        self.assertNotIn(PRIVATE_TEXT, str(context.exception))
        self.assertEqual(len(self.calls()), calls)
        if calls == 2:
            self.sleep.assert_called_once_with(0.1)
        else:
            self.sleep.assert_not_called()

    def test_launch_uses_only_four_variables_and_selected_zone(self):
        self.plan(response(STATUS))
        with patch("macfiles.helper.os.readlink", return_value="/var/db/timezone/zoneinfo/America/Chicago"), \
             patch("macfiles.helper.subprocess.run", wraps=subprocess.run) as launch:
            self.assertEqual(helper.run(["status"]), {"protocol": 1, **STATUS})
        expected = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "TMPDIR": str(self.root), "TZ": "America/Chicago"}
        self.assertEqual(launch.call_args.kwargs["env"], expected)
        self.assertEqual(self.calls()[0]["env"]["TZ"], "America/Chicago")

        self.plan(response(event_payload()))
        with patch("macfiles.helper.subprocess.run", wraps=subprocess.run) as launch:
            helper.run(EVENTS, time_zone="Asia/Shanghai")
        self.assertEqual(launch.call_args.kwargs["env"], {**expected, "TZ": "Asia/Shanghai"})
        self.assertEqual(self.calls()[0]["env"]["TZ"], "Asia/Shanghai")

    def test_wrapper_passes_only_four_variables_to_native_executable(self):
        self.executable.unlink()
        self.executable.symlink_to("/usr/bin/env")
        # The native env utility reports the process environment without a
        # second Python interpreter applying its own locale initialization.
        expected = helper._environment("Asia/Shanghai")
        result = subprocess.run(command_argv([helper.NAME]), env={**expected, "UNRELATED": PRIVATE_TEXT},
                                check=True, capture_output=True, text=True)
        self.assertEqual(dict(line.split("=", 1) for line in result.stdout.splitlines()), expected)

    def test_path_resolution_wrapper_and_identity(self):
        expected = [sys.executable, "-I", "-S", str(Path(helper.__file__).with_name("disclaim.py")),
                    str(self.executable), "status"]
        self.assertEqual(command_argv([helper.NAME, "status"]), expected)
        self.assertEqual(helper.identity(), hashlib.sha256(self.executable.read_bytes()).hexdigest())
        self.plan(response(STATUS))
        with patch("macfiles.helper.command_argv", wraps=command_argv) as wrapped:
            self.assertEqual(helper.run(["status"]), {"protocol": 1, **STATUS})
        wrapped.assert_called_once_with([helper.NAME, "status"])
        self.assertEqual(self.calls()[0]["args"], ["status"])

    def test_missing_or_unlaunchable_executable(self):
        self.executable.unlink()
        self.assert_failure(["status"], "Required executable missing: macfiles-eventkit", calls=0)
        with self.assertRaisesRegex(ToolError, "Required executable missing: macfiles-eventkit"):
            helper.identity()
        with patch("macfiles.helper.command_argv", return_value=["/no/such/fixture"]):
            self.assert_failure(["status"], "Could not launch the EventKit helper; reinstall the helper", calls=0)

    def test_command_schemas_accept_swift_shapes(self):
        for args, payload in (
            (["version"], {"helper": helper.NAME, "version": "1.0.0"}),
            (["status"], STATUS),
            (["request", "calendar"], {"status": "denied"}),
            (["reminders", "lists"], {"lists": [container()]}),
            (["calendars"], {"calendars": [{"id": "c", "title": "", "type": "unknown"}]}),
            (REMINDERS, reminder_payload()),
            (EVENTS, event_payload()),
            (["reminders", "items", "--all"], {"lists": [], "items": []}),
        ):
            with self.subTest(args=args):
                self.plan(response(payload))
                self.assertEqual(helper.run(args), {"protocol": 1, **payload})
                self.assertEqual(len(self.calls()), 1)

    def test_exit_diagnostics_and_retry_policy(self):
        cases = (
            (REMINDERS, 2, {"error": "usage"}, "The helper rejected its arguments; reinstall macfiles", 1),
            (REMINDERS, 3, {"error": "access", "entity": "reminders", "status": "notDetermined"},
             "Reminders access has not been asked for yet; run macfiles setup at the Mac and click Allow", 1),
            (REMINDERS, 3, {"error": "access", "entity": "reminders", "status": "denied"},
             "Turn on macfiles-eventkit in System Settings > Privacy & Security > Reminders", 1),
            (EVENTS, 3, {"error": "access", "entity": "calendar", "status": "restricted"},
             "Turn on macfiles-eventkit in System Settings > Privacy & Security > Calendars", 1),
            (EVENTS, 3, {"error": "access", "entity": "calendar", "status": "writeOnly"},
             "Calendar access is add-only; choose Full Access for macfiles-eventkit in System Settings > Privacy & Security > Calendars", 1),
            (REMINDERS, 4, FETCH_FAILURE, "Reminders did not answer; retry", 2),
            (EVENTS, 4, FETCH_FAILURE, "Calendar did not answer; retry", 2),
            (REMINDERS, 5, {"error": "unknownContainer"}, "Reminder lists changed during refresh; retry", 1),
            (EVENTS, 5, {"error": "strayItem"}, "Calendars changed during refresh; retry", 1),
            (EVENTS, 6, {"error": "window"}, "Calendar window is longer than EventKit allows", 1),
        )
        for args, code, payload, message, attempts in cases:
            with self.subTest(args=args, code=code, payload=payload):
                self.plan(response(payload, code, stderr=PRIVATE_TEXT))
                self.assert_failure(args, message, calls=attempts)

    def test_missing_or_wrong_protocol_is_not_retried(self):
        for payload in (STATUS, *({**STATUS, "protocol": value} for value in (True, "1", 1.0, 2, None))):
            with self.subTest(payload=payload):
                self.plan(raw(json.dumps(payload)), response(STATUS))
                self.assert_failure(["status"], helper.MISMATCH)

    def test_wrong_error_shape_and_unknown_exit_are_not_retried(self):
        for code, payload in (
            (2, {"error": "usage", "detail": PRIVATE_TEXT}),
            (3, {"error": "access", "entity": "calendar", "status": "denied"}),
            (3, {"error": "access", "entity": "reminders", "status": ["fullAccess"]}),
            (3, {"error": "access", "entity": "reminders", "status": "fullAccess"}),
            (4, {"error": "eventkit", "stage": "other"}),
            (5, {"error": "access"}),
            (6, {"error": "usage"}),
            (126, {"error": "usage"}),
        ):
            with self.subTest(code=code, payload=payload):
                self.plan(response(payload, code, stderr=PRIVATE_TEXT), response(reminder_payload()))
                self.assert_failure(REMINDERS, helper.INVALID)
        self.plan(raw("", 126, stderr=PRIVATE_TEXT), response(STATUS))
        self.assert_failure(["status"], helper.INVALID)

    def test_malformed_json_is_retried_once(self):
        for payload in (PRIVATE_TEXT, '{"protocol":1}\n{"protocol":1}', b"\xff"):
            with self.subTest(payload=payload):
                self.plan(raw(payload, stderr=PRIVATE_TEXT))
                self.assert_failure(["status"], helper.MALFORMED, calls=2)

    def test_retry_requires_a_fully_valid_second_result(self):
        for first in (raw(PRIVATE_TEXT), response(FETCH_FAILURE, 4)):
            self.plan(first, response(STATUS, stderr=PRIVATE_TEXT))
            self.assertEqual(helper.run(["status"]), {"protocol": 1, **STATUS})
            self.assertEqual(len(self.calls()), 2)
            self.sleep.assert_called_once_with(0.1)

        self.plan(response(FETCH_FAILURE, 4), raw(PRIVATE_TEXT))
        self.assert_failure(["status"], helper.MALFORMED, calls=2)
        self.plan(raw(PRIVATE_TEXT), response({"calendar": "denied"}))
        self.assert_failure(["status"], helper.INVALID, calls=2)

    def test_timeout_gets_one_retry(self):
        self.plan(response(STATUS, sleep=4, stderr=PRIVATE_TEXT))
        self.assert_failure(["status"], helper.TIMEOUT, timeout=0.5, calls=2)

    def test_schema_errors_fail_without_retry(self):
        alarm_mixes_kinds = reminder_payload()
        alarm_mixes_kinds["items"][0]["alarms"][0]["relativeOffset"] = 10
        invalid_priority = reminder_payload()
        invalid_priority["items"][0]["priority"] = True
        missing_days = event_payload()
        del missing_days["events"][0]["lastDay"]
        duplicate = {"lists": [container(), container()]}
        bad_source = {"lists": [{**container(), "source": {"title": PRIVATE_TEXT}}]}
        for args, attempt in (
            (["status"], raw("[]")),
            (["status"], raw('{"protocol":1,"protocol":1,"reminders":"fullAccess","calendar":"denied"}')),
            (["status"], response({"reminders": "fullAccess", "calendar": PRIVATE_TEXT})),
            (["reminders", "lists"], response(duplicate)),
            (["reminders", "lists"], response(bad_source)),
            (REMINDERS, response(alarm_mixes_kinds)),
            (REMINDERS, response(invalid_priority)),
            (EVENTS, response(missing_days)),
        ):
            with self.subTest(args=args, attempt=attempt):
                self.plan(attempt)
                self.assert_failure(args, helper.INVALID)

    def test_container_scope_rejects_strays_missing_ids_and_mixed_flags(self):
        stray = reminder_payload()
        stray["items"][0]["containerId"] = PRIVATE_TEXT
        extra = reminder_payload()
        extra["lists"].append(container("list-b"))
        stray_event = event_payload()
        stray_event["events"][0]["containerId"] = "calendar-b"
        for args, payload in (
            (REMINDERS, stray),
            (REMINDERS, extra),
            (REMINDERS + ["--list", "list-b"], reminder_payload()),
            (REMINDERS + ["--all"], reminder_payload()),
            (["reminders", "items"], reminder_payload()),
            (["reminders", "items", "--all"], stray),
            (EVENTS, stray_event),
        ):
            with self.subTest(args=args):
                self.plan(response(payload))
                self.assert_failure(args, helper.INVALID)



if __name__ == "__main__":
    unittest.main()
