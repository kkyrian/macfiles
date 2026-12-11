import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch

import test_helper as harness
from test_calendar_source import account, container, event, metadata, person

from macfiles import calendar_source as source, calendar_store as calendar, helper
from macfiles.cli import main
from macfiles.common import ToolError, encoded, write_private
from macfiles.secrets import Scanner


TODAY = date(2026, 12, 3)
ZONE = "America/Chicago"
TOKEN = re.compile(r"SECRET_[A-Z]+")
DEFAULT = dict(source.default_settings(), past_days=0, future_days=2)
INVENTORY = [container("home", "Home", account("cloud", "Example")), container("work", "Work", account("office", "Office"))]


class Detector(Scanner):
    """Use the production staged-batch and ledger flow with synthetic findings."""
    def __init__(self, executable):
        super().__init__(str(executable))
        self.received = []
        self.batches = []
        self.fail_batch = None
        self.after_batch = lambda: None
        self.extra = lambda line: None

    def can_batch(self):
        return True

    def detect(self, text):
        rows = []
        for number, line in enumerate(text.split("\n"), 1):
            match = TOKEN.search(line)
            secret = match.group() if match else self.extra(line)
            if secret:
                col = max(0, line.find(secret)) + 1
                rows.append({"Secret": secret, "StartLine": number, "EndLine": number,
                             "StartColumn": col, "EndColumn": col + len(secret)})
        return rows

    def _verify_batch(self, pending, stop=None):
        texts = [data.decode() for data in pending.values()]
        self.batches.append(texts)
        self.received.extend(texts)
        if self.fail_batch == len(self.batches):
            raise ToolError("Batch secret scanner failed; nothing published")
        clean = {key for key, text in zip(pending, texts) if not self.detect(text)}
        self.after_batch()
        return len(clean) != len(pending), clean

    def findings(self, text):
        if self._pending is not None:
            return super().findings(text)
        if not text:
            return []
        key = hashlib.sha256(text.encode()).digest()
        self.ledger.observe(key)
        if key in self._clean_inputs:
            return []
        self.received.append(text)
        rows = self.detect(text)
        if not rows:
            self._clean_inputs.add(key)
        return rows


def fixture(day=3, *, id="e", calendar_id="home", **fields):
    return event(f"2026-12-{day:02}T15:00:00Z", f"2026-12-{day:02}T16:00:00Z",
                 id=id, containerId=calendar_id, **fields)


class CalendarStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.data = self.root / "data"
        self.settings = self.root / "config" / "calendar.json"
        self.reading = self.data / "copies/calendar"
        self.settings.parent.mkdir()
        self.settings.write_bytes(encoded(DEFAULT))
        self.fake = self.root / helper.NAME
        self.fake.write_text(f"#!{sys._base_executable}\n{harness.FAKE}")
        self.fake.chmod(0o700)
        self.detector = self.root / "gitleaks"
        self.detector.write_bytes(b"#!/bin/sh\nprintf '8.30.1\\n'\n# detector-v1\n")
        self.detector.chmod(0o700)
        self.enterContext(patch.object(calendar, "Scanner", side_effect=lambda: Detector(self.detector)))
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}))
        self.enterContext(patch.object(helper, "command_argv", side_effect=lambda args: [str(self.fake), *args[1:]]))

    def plan(self, *answers):
        (self.root / "calls.jsonl").unlink(missing_ok=True)
        (self.root / "responses.json").write_text(json.dumps(answers))

    def answers(self, rows, inventory=INVENTORY, *, today=TODAY, settings=None):
        settings = calendar.load_settings(self.settings) if settings is None else settings
        selected = source.select_calendars(settings, inventory)
        bounds = source.make_window(settings, today, ZONE).helper_bounds
        result = [harness.response({"calendars": inventory})]
        if selected:
            result.append(harness.response({"window": bounds, "calendars": selected, "events": rows}))
        return result

    def calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def refresh(self, rows=(), inventory=INVENTORY, *, today=TODAY, scanner=None, full=False):
        scanner = Detector(self.detector) if scanner is None else scanner
        self.plan(*self.answers(list(rows), inventory, today=today))
        outcome = calendar.refresh(self.data, self.settings, today=today, time_zone=ZONE, scanner=scanner, full=full)
        return outcome["export"], scanner

    def day(self, day):
        return self.reading / f"2026-12/2026-12-{day:02}.md"

    def generation(self):
        return self.data / "state/generations" / (self.reading / ".generation").read_text().strip()

    def ledger(self):
        return json.loads((self.generation() / "scans.json").read_text())["references"]

    def test_cold_warm_receipts_and_stable_hard_links(self):
        rows = [fixture(3, notes="A repeated fixture note"), fixture(4, notes="A repeated fixture note")]
        first, scanner = self.refresh(rows)
        self.assertEqual(first["work"]["days_rendered"], 3)
        self.assertEqual(first["days"], {"events": 2, "empty": 1, "no-calendars-selected": 0, "withheld": 0})
        self.assertEqual(scanner.received.count("A repeated fixture note"), 1)
        self.assertEqual(metadata(self.day(5).read_text())["content"], "empty")
        calls = self.calls()
        self.assertEqual(calls[0]["args"], ["calendars"])
        self.assertEqual(calls[1]["args"], ["events", "--from", "2026-12-03T06:00:00Z", "--to",
                                           "2026-12-06T06:00:00Z", "--calendar", "home", "--calendar", "work"])
        self.assertEqual(calls[1]["env"]["TZ"], ZONE)
        generation, inode = self.generation(), self.day(3).stat().st_ino
        old_ledger = self.ledger()
        self.assertIn("calendar-2026-12-03/source", old_ledger)
        second, scanner = self.refresh(rows)
        self.assertEqual(second["work"]["days_rendered"], 0)
        self.assertEqual(second["work"]["days_carried"], 3)
        self.assertTrue(all(text == (self.reading / "README.md").read_text() for text in scanner.received))
        self.assertEqual(self.day(3).stat().st_ino, inode)
        self.assertFalse(generation.exists())
        self.assertEqual(self.ledger()["calendar-2026-12-03/source"], old_ledger["calendar-2026-12-03/source"])
        self.assertEqual(list((self.data / "state/staging/calendar").iterdir()), [])

    def test_window_roll_keeps_old_days_and_ledger_references(self):
        self.refresh([fixture(3), fixture(4), fixture(5)])
        ledger = self.ledger()
        next_day = date(2026, 12, 4)
        export, scanner = self.refresh([fixture(4), fixture(5), fixture(6)], today=next_day)
        self.assertEqual(export["work"]["days_dropped"], 0)
        self.assertTrue(self.day(3).exists())
        self.assertEqual(export["work"]["days_carried"], 3)
        self.assertEqual(export["work"]["days_kept"], 1)
        self.assertIn("calendar-2026-12-03/markdown", self.ledger())
        self.assertEqual(self.ledger()["calendar-2026-12-04/markdown"], ledger["calendar-2026-12-04/markdown"])
        self.assertNotIn("Fixture", scanner.received)  # Known clean title on the new day.

    def test_damaged_and_symlink_days_rebuild(self):
        rows = [fixture()]
        self.refresh(rows)
        expected = self.day(3).read_bytes()
        self.day(3).write_text("tampered")
        unrelated = self.root / "unrelated"
        unrelated.write_text("never read or edited")
        self.day(4).unlink()
        self.day(4).symlink_to(unrelated)
        export, _ = self.refresh(rows)
        self.assertEqual(export["work"]["days_rendered"], 2)
        self.assertEqual(self.day(3).read_bytes(), expected)
        self.assertFalse(self.day(4).is_symlink())
        self.assertEqual(unrelated.read_text(), "never read or edited")

    def test_configure_resolves_rules_and_renames_do_not_unexclude(self):
        self.refresh([fixture()])
        self.plan(harness.response({"calendars": INVENTORY}))
        calendar.configure(self.data, self.settings, rules=["Example / Home"], future_days=1)
        self.assertEqual(calendar.load_settings(self.settings)["exclude"],
                         [{"kind": "calendar", "id": "home", "label": "Example / Home"}])
        self.assertFalse(self.day(3).exists())
        renamed = [dict(INVENTORY[0], title="Renamed"), INVENTORY[1]]
        result, _ = self.refresh([], renamed)
        self.assertEqual(result["calendars"]["excluded_by_settings"], 1)
        self.assertEqual(self.calls()[1]["args"][-2:], ["--calendar", "work"])

        self.plan(harness.response({"calendars": renamed}))
        with self.assertRaisesRegex(ToolError, "matched nothing"):
            calendar.configure(self.data, self.settings, rules=["Unmatched"])
        self.assertTrue(self.day(3).is_file())
        self.plan(harness.response({"calendars": [*renamed, container("dup", "Work")]}))
        with self.assertRaisesRegex(ToolError, "more than one"):
            calendar.configure(self.data, self.settings, rules=["Work"])
        self.assertTrue(self.day(3).is_file())

    def test_no_selection_skips_events_and_displays_no_selection_every_day(self):
        rules = source.resolve_rules(["cloud", "office"], INVENTORY)
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=rules)))
        export, _ = self.refresh()
        self.assertEqual([call["args"] for call in self.calls()], [["calendars"]])
        self.assertEqual(export["days"]["no-calendars-selected"], 3)
        self.assertEqual(metadata(self.day(5).read_text())["content"], "no-calendars-selected")

    def test_invalid_policy_revokes_before_native_calls(self):
        self.refresh([fixture()])
        self.settings.write_bytes(b'{"version":1,"version":2}')
        with patch.object(helper, "run") as called:
            with self.assertRaises(ToolError):
                calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        called.assert_not_called()
        self.assertFalse(self.day(3).exists())
        self.assertFalse(self.reading.exists())
        self.assertEqual(len(list((self.data / "state/calendar/held").iterdir())), 1)

    def test_excluded_account_move_revokes_before_events(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["office"], INVENTORY))))
        self.refresh([fixture()])
        current = [dict(INVENTORY[0], source=INVENTORY[1]["source"]), INVENTORY[1],
                   container("kept", "Still allowed", account("cloud", "Example"))]
        self.plan(*self.answers([], current))
        original = helper.run

        def observe(args, **kwargs):
            if args[0] == "events":
                self.assertFalse(self.day(3).exists())
            return original(args, **kwargs)

        with patch.object(helper, "run", side_effect=observe):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertEqual(self.calls()[1]["args"][-2:], ["--calendar", "kept"])

    def test_vanished_exclusion_and_event_exit_five_keep_safe_prior(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["work"], INVENTORY))))
        self.refresh([fixture()])
        generation = self.generation()
        self.plan(harness.response({"calendars": INVENTORY[:1]}))
        with self.assertRaisesRegex(ToolError, "An excluded calendar is gone"):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertEqual(self.generation(), generation)
        self.assertEqual(len(self.calls()), 1)

        self.plan(harness.response({"calendars": INVENTORY}), harness.response({"error": "unknownContainer"}, 5))
        with self.assertRaisesRegex(ToolError, "Calendars changed"):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertEqual(self.generation(), generation)

    def test_window_change_during_scanning_aborts_without_revoking(self):
        self.refresh([fixture()])
        scanner = Detector(self.detector)
        scanner.after_batch = lambda: self.settings.write_bytes(encoded(dict(DEFAULT, future_days=1)))
        with self.assertRaisesRegex(ToolError, "settings changed during refresh"):
            self.refresh([fixture(title="Changed fixture")], scanner=scanner)
        self.assertTrue(self.day(3).exists())
        self.assertNotIn("Changed fixture", self.day(3).read_text())
        self.assertEqual(list((self.data / "state/staging/calendar").iterdir()), [])
        self.assertEqual(calendar.status(self.data, self.settings)["last_attempt"]["state"], "failed")

    def test_configure_serializes_with_refresh(self):
        self.plan(*self.answers([fixture()]), harness.response({"calendars": INVENTORY}))
        entered, resume, configure_started = threading.Event(), threading.Event(), threading.Event()
        original = helper.run
        observed = []

        def block(args, **kwargs):
            observed.append(args[0])
            if args[0] == "events":
                entered.set()
                self.assertTrue(resume.wait(5))
            return original(args, **kwargs)

        def configure():
            configure_started.set()
            return calendar.configure(self.data, self.settings, rules=["home"])

        with patch.object(helper, "run", side_effect=block), ThreadPoolExecutor(max_workers=2) as pool:
            refreshing = pool.submit(calendar.refresh, self.data, self.settings, today=TODAY,
                                     time_zone=ZONE, scanner=Detector(self.detector))
            self.assertTrue(entered.wait(5))
            configuring = pool.submit(configure)
            try:
                self.assertTrue(configure_started.wait(5))
                self.assertFalse(configuring.done())
                self.assertEqual(observed, ["calendars", "events"])
            finally:
                resume.set()
            refreshing.result(timeout=5)
            configuring.result(timeout=5)
        self.assertEqual(observed, ["calendars", "events", "calendars"])
        self.assertFalse(self.day(3).exists())

    def test_synced_window_is_authoritative_even_after_large_deletions(self):
        self.refresh([fixture(id=f"old{i}") for i in range(70)])
        success, _ = self.refresh([])
        self.assertEqual(success["occurrences"], 0)
        self.assertEqual(metadata(self.day(3).read_text())["content"], "empty")
        self.assertEqual(success["work"]["kept_after_short_reread"], 0)

    def test_lost_calendars_are_reported_with_previous_labels(self):
        rows = [fixture(), fixture(4, id="lost", calendar_id="work")]
        self.refresh(rows)
        export, _ = self.refresh([fixture()], INVENTORY[:1])
        self.assertEqual(export["coverage_changes"], ["Office / Work"])
        self.assertIn("Coverage changes: Office / Work", (self.reading / "README.md").read_text())
        self.refresh(rows)
        export, _ = self.refresh([fixture()], INVENTORY)
        self.assertEqual(export["coverage_changes"], ["Office / Work"])

    def test_failure_in_second_batch_keeps_old_generation(self):
        self.refresh([fixture()])
        generation = self.generation()
        scanner = Detector(self.detector)
        scanner.fail_batch = 2
        with self.assertRaisesRegex(ToolError, "Batch secret scanner failed"):
            self.refresh([fixture(title="New fixture text")], scanner=scanner)
        self.assertEqual(len(scanner.batches), 2)
        self.assertEqual(self.generation(), generation)
        self.assertIn("Fixture", self.day(3).read_text())
        self.assertEqual(calendar.status(self.data, self.settings)["last_attempt"]["state"], "failed")
        self.assertEqual(list((self.data / "state/staging/calendar").iterdir()), [])

    def test_mid_run_identity_changes_abort_and_preserve_prior(self):
        self.refresh([fixture()])
        generation = self.generation()
        scanner = Detector(self.detector)
        scanner.after_batch = lambda: self.detector.write_bytes(self.detector.read_bytes() + b"# upgrade\n")
        with self.assertRaisesRegex(ToolError, "scanner changed"):
            self.refresh([fixture(title="New fixture")], scanner=scanner)
        self.assertEqual(self.generation(), generation)

        scanner = Detector(self.detector)
        old = dict(calendar.LOADED_CODE)
        changed = dict(old, **{"calendar_source.py": "changed"})
        with patch.object(calendar, "_code_identity", side_effect=[old, changed]):
            with self.assertRaisesRegex(ToolError, "exporter or scanner changed"):
                self.refresh([fixture(title="Another fixture")], scanner=scanner)
        self.assertEqual(self.generation(), generation)

    def test_code_upgrade_reuses_detector_inputs_but_scanner_change_and_full_do_not(self):
        rows = [fixture(notes="A clean unchanged note")]
        self.refresh(rows)
        upgrade = dict(calendar.LOADED_CODE, **{"calendar_source.py": "upgrade"})
        with patch.multiple(calendar, _code_identity=lambda: upgrade, LOADED_CODE=upgrade):
            result, scanner = self.refresh(rows)
            self.assertEqual(result["work"]["days_rendered"], 3)
            self.assertTrue(all(text == (self.reading / "README.md").read_text() for text in scanner.received))
            self.detector.write_bytes(self.detector.read_bytes() + b"# detector-v2\n")
            result, scanner = self.refresh(rows)
            self.assertEqual(result["work"]["days_rendered"], 3)
            self.assertIn("A clean unchanged note", scanner.received)
            result, scanner = self.refresh(rows, full=True)
            self.assertEqual(result["work"]["days_rendered"], 3)
            self.assertIn("A clean unchanged note", scanner.received)

    def test_raw_and_rendered_redaction_and_withheld_stub(self):
        scanner = Detector(self.detector)
        scanner.extra = lambda line: ("First Second" if "First Second" in line else
                                      "Protected" if line.startswith("calendars:") and "Protected" in line else None)
        inventory = [INVENTORY[0], dict(INVENTORY[1], title="Protected")]
        row = fixture(title="Calendar SECRET_TITLE", location="Room SECRET_LOCATION",
                      notes="notes SECRET_NOTE\r\nsecond line", url="https://example.test/SECRET_URL",
                      attendees=[person("Person", "accepted", email="SECRET_EMAIL@example.test")])
        joined = fixture(4, title="First\nSecond")
        withheld = fixture(5, calendar_id="work", title="SYNTHETIC_WITHHELD")
        result, _ = self.refresh([row, joined, withheld], inventory, scanner=scanner)
        self.assertIn("notes SECRET_NOTE\r\nsecond line", scanner.received)
        self.assertIn("notes SECRET_NOTE\nsecond line", scanner.received)
        self.assertIn("SECRET_EMAIL@example.test", scanner.received)
        self.assertIn("https://example.test/SECRET_URL", scanner.received)
        self.assertNotRegex(self.day(3).read_text(), TOKEN)
        self.assertIn("[REDACTED]", self.day(3).read_text())
        self.assertNotIn("First Second", self.day(4).read_text())
        self.assertIn("## Export limitations", self.day(4).read_text())
        stub = self.day(5).read_text()
        self.assertNotIn("SYNTHETIC_WITHHELD", stub)
        self.assertNotIn("calendars", metadata(stub))
        self.assertEqual(metadata(stub)["content"], "withheld")
        self.assertEqual(result["withheld"], 1)
        self.assertIn(stub, scanner.received)
        self.assertEqual([path.name for path in self.reading.iterdir() if path.is_file() and path.name != ".generation"], ["README.md"])
        self.assertNotRegex((self.generation() / "manifest.json").read_text(), TOKEN)

    def test_readme_glob_does_not_search_its_own_examples(self):
        self.refresh([fixture(title="Dentist")])
        readme = (self.reading / "README.md").read_text()
        glob = re.search(r"--glob '([^']+)'", readme)[1]
        self.assertIn("'$0 < t'", readme)
        command = [shutil.which("rg"), "-l", "--glob", glob, "-i", "dentist", "."]
        result = subprocess.run(command, cwd=self.reading, check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines(), ["./2026-12/2026-12-03.md"])

    def manifest(self):
        return json.loads((self.generation() / "manifest.json").read_text())

    def pending(self):
        return json.loads((self.data / "state/calendar/repair.json").read_text())["days"]

    def test_kept_receipt_hash_links_last_synced_and_original_zone(self):
        self.refresh([fixture()])
        receipt = self.manifest()["days"]["2026-12-03"]
        inode = self.day(3).stat().st_ino
        self.assertEqual(receipt["last_synced"], TODAY.isoformat())
        self.assertEqual(receipt["calendars"], {"home": {"account": "cloud", "count": 1}})
        export, _ = self.refresh([], today=date(2026, 12, 4))
        self.assertEqual(self.manifest()["days"]["2026-12-03"], receipt)
        self.assertEqual(self.day(3).stat().st_ino, inode)
        self.assertEqual(export["kept"], {"from": "2026-12-03", "to": "2026-12-03", "days": 1})
        self.assertIn("Kept: Dec 3, 2026 to Dec 3, 2026.", (self.reading / "README.md").read_text())
        self.assertEqual(metadata(self.day(3).read_text())["time_zone"], ZONE)
        status_file = json.loads((self.data / "state/calendar/status.json").read_text())
        for key in ("synced", "kept", "repairing"):
            self.assertEqual(status_file[key], export[key])

    def test_full_and_detector_change_rescan_kept_surviving_bytes(self):
        self.refresh([fixture(notes="Surviving text")])
        self.refresh([], today=date(2026, 12, 4))
        surviving = self.day(3).read_text()
        for full in (True, False):
            if not full:
                self.detector.write_bytes(self.detector.read_bytes() + b"# new-detector\n")
            _, scanner = self.refresh([], today=date(2026, 12, 4), full=full)
            self.assertIn(surviving, scanner.received)
            receipt = self.manifest()["days"]["2026-12-03"]
            self.assertEqual(receipt["scan"]["from"], "surviving_copy")
            self.assertEqual(receipt["last_synced"], TODAY.isoformat())
            self.assertEqual(self.day(3).read_text(), surviving)

    def test_damaged_kept_bytes_and_new_scan_findings_become_safe_stubs(self):
        for damage in (True, False):
            with self.subTest(damage=damage):
                self.refresh([fixture(notes="Old clean text")])
                if damage:
                    self.day(3).write_text("SECRET_TAMPERED")
                scanner = Detector(self.detector)
                if not damage:
                    scanner.extra = lambda line: "Old clean text" if "Old clean text" in line else None
                export, _ = self.refresh([], today=date(2026, 12, 4), scanner=scanner, full=not damage)
                self.assertIn("This day's copy could not be verified. Open Calendar.", self.day(3).read_text())
                self.assertNotIn("Old clean text", self.day(3).read_text())
                self.assertNotIn("SECRET_TAMPERED", self.day(3).read_text())
                self.assertEqual(metadata(self.day(3).read_text())["content"], "withheld")
                self.assertEqual(export["unverified_kept_days"], ["2026-12-03"])

    def test_narrow_past_preserves_days_and_narrow_future_removes_only_cutoff(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, past_days=1)))
        self.refresh([fixture(2), fixture(3), fixture(5)])
        policy = self.manifest()["policy"]
        before = self.day(2).stat().st_ino
        result = calendar.configure(self.data, self.settings, past_days=0, future_days=1, today=TODAY, time_zone=ZONE)
        self.assertEqual(result["removed_after"], "2026-12-04")
        self.assertEqual(result["message"], "Days after Dec 4, 2026 are removed from the copy.")
        self.assertTrue(self.day(2).exists())
        self.assertTrue(self.day(3).exists())
        self.assertFalse(self.day(5).exists())
        export, _ = self.refresh([fixture()])
        self.assertEqual(self.manifest()["policy"], policy)
        self.assertEqual(self.day(2).stat().st_ino, before)
        self.assertEqual(export["kept"]["days"], 1)

    def test_return_from_kept_short_reread_keeps_history_but_half_is_accepted(self):
        rows = [fixture(id=f"historic{i}") for i in range(50)]
        self.refresh(rows)
        self.refresh([], today=date(2026, 12, 4))
        original = self.day(3).read_bytes()
        calendar.configure(self.data, self.settings, past_days=1)
        export, _ = self.refresh(rows[:24], today=date(2026, 12, 4))
        self.assertEqual(self.day(3).read_bytes(), original)
        self.assertEqual(export["work"]["kept_after_short_reread"], 1)
        self.assertIn("those days stay as last synced.", export["kept_after_short_reread"])
        self.assertEqual(self.manifest()["days"]["2026-12-03"]["last_synced"], TODAY.isoformat())
        export, _ = self.refresh(rows[:25], today=date(2026, 12, 4))
        self.assertEqual(export["work"]["kept_after_short_reread"], 0)
        self.assertEqual(metadata(self.day(3).read_text())["entries"], 25)
        self.assertEqual(self.manifest()["days"]["2026-12-03"]["last_synced"], "2026-12-04")

    def test_additive_exclude_include_saved_label_and_kept_repair(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.refresh([fixture(4, calendar_id="work")], today=date(2026, 12, 4))
        self.plan(harness.response({"calendars": INVENTORY}))
        outcome = calendar.configure(self.data, self.settings, exclude=["example / home"])
        self.assertEqual(outcome["repairing"], {"days": 1})
        self.assertFalse(self.day(3).exists())
        self.assertTrue(self.day(4).exists())
        self.assertEqual(self.pending()["2026-12-03"]["calendars"], {"home": {"account": "cloud", "count": 1}})
        self.assertEqual(calendar.status(self.data, self.settings)["export"]["repairing"], {"days": 1})
        self.assertIn("Being repaired: 1 days.", (self.reading / "README.md").read_text())
        settings = calendar.load_settings(self.settings)
        selected = source.select_calendars(settings, INVENTORY)
        repairs = self.pending()
        spans = list(calendar._read_windows(source.make_window(settings, date(2026, 12, 4), ZONE), repairs))
        self.plan(harness.response({"calendars": INVENTORY}), *[
            harness.response({"window": span.helper_bounds, "calendars": selected, "events": [fixture(4, calendar_id="work")]})
            for span in spans])
        export = calendar.refresh(self.data, self.settings, today=date(2026, 12, 4), time_zone=ZONE,
                                  scanner=Detector(self.detector))["export"]
        self.assertEqual(self.pending(), {})
        self.assertEqual(export["kept"]["days"], 1)
        self.assertEqual(metadata(self.day(3).read_text())["content"], "empty")
        self.assertEqual(self.manifest()["days"]["2026-12-03"]["last_synced"], "2026-12-04")
        # Including matches stored labels even when Calendar is unavailable.
        with patch.object(calendar, "_calendars", side_effect=AssertionError("must not query")):
            calendar.configure(self.data, self.settings, include=["EXAMPLE / HOME"])
        self.assertEqual(calendar.load_settings(self.settings)["exclude"], [])

    def test_repair_survives_scan_failure_and_interruption_after_publish(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.plan(harness.response({"calendars": INVENTORY}))
        calendar.configure(self.data, self.settings, exclude=["home"])
        pending = self.pending()
        scanner = Detector(self.detector)
        scanner.fail_batch = 1
        with self.assertRaises(ToolError):
            self.refresh([fixture(4, calendar_id="work", title="Changed")], scanner=scanner)
        self.assertEqual(self.pending(), pending)
        self.assertFalse(self.day(3).exists())
        self.assertTrue(self.day(4).exists())
        original_save = calendar._save_repairs
        def interrupt_clear(store, days):
            if not days:
                raise KeyboardInterrupt()
            original_save(store, days)
        with patch.object(calendar, "_save_repairs", side_effect=interrupt_clear):
            with self.assertRaises(KeyboardInterrupt):
                self.refresh([fixture(4, calendar_id="work")])
        self.assertEqual(self.pending(), pending)
        self.assertTrue(self.day(3).exists())
        self.assertEqual(calendar.status(self.data, self.settings)["repairing"], {"days": 0})
        self.refresh([fixture(4, calendar_id="work")])
        self.assertEqual(self.pending(), {})
        self.assertTrue(self.day(3).exists())

    def test_repair_intent_is_durable_before_hide_and_settings_commit(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.plan(harness.response({"calendars": INVENTORY}))
        original = calendar._save_repairs
        def stop_after_intent(store, days):
            original(store, days)
            raise KeyboardInterrupt()
        with patch.object(calendar, "_save_repairs", side_effect=stop_after_intent):
            with self.assertRaises(KeyboardInterrupt):
                calendar.configure(self.data, self.settings, exclude=["home"])
        self.assertTrue(self.pending())
        self.assertEqual(calendar.load_settings(self.settings)["exclude"], [])
        self.assertTrue(self.day(3).exists())
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.assertEqual(self.pending(), {})

    def test_hand_edited_exclusion_hides_affected_before_events_and_failure(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["home"], INVENTORY))))
        def fail_inventory():
            self.assertFalse(self.day(3).exists())
            self.assertTrue(self.day(4).exists())
            raise ToolError("Calendar unavailable")
        with patch.object(calendar, "_calendars", side_effect=fail_inventory):
            with self.assertRaises(ToolError):
                calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertIn("2026-12-03", self.pending())

    def test_exclusion_mid_scan_hides_only_affected_live_days(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        scanner = Detector(self.detector)
        scanner.after_batch = lambda: self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["home"], INVENTORY))))
        with self.assertRaisesRegex(ToolError, "settings changed"):
            self.refresh([fixture(title="Changed"), fixture(4, calendar_id="work")], scanner=scanner)
        self.assertFalse(self.day(3).exists())
        self.assertTrue(self.day(4).exists())
        self.assertIn("2026-12-03", self.pending())

    def test_unknown_historical_account_is_withheld_for_account_exclusion(self):
        self.refresh([fixture()])
        manifest = self.manifest()
        manifest["days"]["2026-12-03"]["calendars"]["home"]["account"] = None
        (self.generation() / "manifest.json").write_bytes(encoded(manifest))
        self.plan(harness.response({"calendars": INVENTORY}))
        calendar.configure(self.data, self.settings, exclude=["office"])
        self.assertFalse(self.day(3).exists())
        self.assertIn("2026-12-03", self.pending())

    def test_chunk_seams_spanning_event_duplicates_and_conflicts(self):
        from zoneinfo import ZoneInfo
        # Two seams; the first starts exactly on the spring-forward day.
        seam = date(2027, 3, 14)
        first = seam - source.MAX_DAYS * source.DAY
        span = source.Window(first, seam + (source.MAX_DAYS + 1) * source.DAY, ZoneInfo(ZONE))
        chunks = list(source.chunk_windows(span))
        crossing = event("2027-03-14T05:00:00Z", "2027-03-15T06:00:00Z", id="cross")
        replies = [{"window": chunk.helper_bounds, "calendars": INVENTORY, "events": [crossing, crossing] if i < 2 else []}
                   for i, chunk in enumerate(chunks)]
        with patch.object(helper, "run", side_effect=replies) as called:
            rows = calendar._fetch_chunks(chunks, INVENTORY)
        self.assertEqual(len(rows), 1)
        self.assertEqual(called.call_count, 3)
        self.assertEqual(chunks[0].helper_bounds["to"], "2027-03-14T06:00:00Z")
        self.assertEqual(chunks[1].helper_bounds["from"], chunks[0].helper_bounds["to"])
        groups = source.group_days(source.Window(seam - source.DAY, seam + 2 * source.DAY, span.zone), rows)
        self.assertEqual([len(rows) for rows in groups.values()], [1, 1, 1])
        replies[1]["events"] = [dict(crossing, title="Changed between chunks")]
        with patch.object(helper, "run", side_effect=replies):
            with self.assertRaises(ToolError) as error:
                calendar._fetch_chunks(chunks, INVENTORY)
        self.assertEqual(error.exception.error, "source_changed")
        self.assertTrue(error.exception.retryable)

    def test_chunk_validation_rejects_wrong_bounds_and_accounts(self):
        span = source.make_window(DEFAULT, TODAY, ZONE)
        for reply in ({"window": {"from": "wrong", "to": "wrong"}, "calendars": INVENTORY, "events": []},
                      {"window": span.helper_bounds, "calendars": [dict(INVENTORY[0], source=INVENTORY[1]["source"]), INVENTORY[1]], "events": []}):
            with patch.object(helper, "run", return_value=reply), self.assertRaises(ToolError):
                calendar._fetch_chunks([span], INVENTORY)

    def test_guard_ignores_intentionally_excluded_occurrences(self):
        self.refresh([fixture(id=f"old{i}") for i in range(60)])
        self.refresh([], today=date(2026, 12, 4))
        self.plan(harness.response({"calendars": INVENTORY}))
        calendar.configure(self.data, self.settings, past_days=1, exclude=["home"])
        export, _ = self.refresh([], today=date(2026, 12, 4))
        self.assertEqual(export["work"]["kept_after_short_reread"], 0)
        self.assertEqual(metadata(self.day(3).read_text())["content"], "empty")

    def test_wide_refresh_uses_multiple_chunks_and_frozen_calendar_list(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, past_days=1456, future_days=0)))
        span = source.make_window(calendar.load_settings(self.settings), TODAY, ZONE)
        chunks = list(source.chunk_windows(span))
        crossing = event("2026-12-03T05:00:00Z", "2026-12-03T07:00:00Z", id="seam")
        self.plan(harness.response({"calendars": INVENTORY}), *[
            harness.response({"window": chunk.helper_bounds, "calendars": INVENTORY, "events": [crossing]})
            for chunk in chunks])
        result = calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(result["export"]["occurrences"], 1)
        self.assertEqual(metadata(self.day(2).read_text())["entries"], 1)
        self.assertEqual(metadata(self.day(3).read_text())["entries"], 1)
        for call, chunk in zip(self.calls()[1:], chunks):
            self.assertEqual(call["args"][2:5:2], [chunk.helper_bounds["from"], chunk.helper_bounds["to"]])
            self.assertEqual(call["args"][-4:], ["--calendar", "home", "--calendar", "work"])

    def test_account_move_during_event_fetch_hides_before_inconsistent_read_failure(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["office"], INVENTORY))))
        self.refresh([fixture()])
        moved = [dict(INVENTORY[0], source=INVENTORY[1]["source"])]
        span = source.make_window(calendar.load_settings(self.settings), TODAY, ZONE)
        self.plan(harness.response({"calendars": INVENTORY}),
                  harness.response({"window": span.helper_bounds, "calendars": moved, "events": []}))
        with self.assertRaises(ToolError):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertFalse(self.day(3).exists())
        self.assertIn("2026-12-03", self.pending())

    def test_kept_bytes_keep_original_zone_when_run_zone_changes(self):
        self.refresh([fixture()])
        settings = calendar.load_settings(self.settings)
        tomorrow = date(2026, 12, 4)
        span = source.make_window(settings, tomorrow, "UTC")
        self.plan(harness.response({"calendars": INVENTORY}),
                  harness.response({"window": span.helper_bounds, "calendars": INVENTORY, "events": []}))
        calendar.refresh(self.data, self.settings, today=tomorrow, time_zone="UTC", scanner=Detector(self.detector))
        self.assertEqual(metadata(self.day(3).read_text())["time_zone"], ZONE)
        self.assertEqual(metadata(self.day(4).read_text())["time_zone"], "UTC")

    def test_missing_current_account_membership_keeps_repair_date_unknown(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["office"], INVENTORY))))
        self.refresh([fixture()])
        self.plan(harness.response({"calendars": INVENTORY[1:]}))
        with self.assertRaisesRegex(ToolError, "account membership could not be established"):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertFalse(self.day(3).exists())
        self.assertEqual(calendar.status(self.data, self.settings)["repairing"], {"days": 1})
        persisted = json.loads((self.data / "state/calendar/status.json").read_text())
        self.assertEqual(persisted["repairing"], {"days": 1})

    def test_include_does_not_modify_kept_days_or_force_a_history_reread(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["work"], INVENTORY))))
        self.refresh([fixture()])
        self.refresh([], today=date(2026, 12, 4))
        kept_bytes = self.day(3).read_bytes()
        calendar.configure(self.data, self.settings, include=["Office / Work"])
        self.refresh([], today=date(2026, 12, 4))
        self.assertEqual(self.day(3).read_bytes(), kept_bytes)
        self.assertEqual(self.calls()[1]["args"][2], "2026-12-04T06:00:00Z")

    def test_unknown_current_account_hides_previously_known_day(self):
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["office"], INVENTORY))))
        self.refresh([fixture()])
        unknown = [container("home", "Home"), INVENTORY[1]]
        self.plan(harness.response({"calendars": unknown}))
        with self.assertRaisesRegex(ToolError, "account membership could not be established"):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertFalse(self.day(3).exists())
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("2026-12-03", self.pending())

    def test_pending_intent_is_hidden_before_inventory_even_with_old_policy(self):
        self.refresh([fixture()])
        with calendar.Store(self.data) as store:
            calendar._save_repairs(store, {"2026-12-03": {"calendars": {"home": {"account": "cloud", "count": 1}}}})
        def unavailable():
            self.assertFalse(self.day(3).exists())
            raise ToolError("Calendar unavailable")
        with patch.object(calendar, "_calendars", side_effect=unavailable), self.assertRaises(ToolError):
            calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE, scanner=Detector(self.detector))
        self.assertTrue(self.pending())

    def test_configure_can_recover_invalid_saved_settings(self):
        self.refresh([fixture()])
        self.settings.write_text("{")
        calendar.configure(self.data, self.settings, rules=[], past_days=1, future_days=0)
        settings = calendar.load_settings(self.settings)
        self.assertEqual(settings["past_days"], 1)
        self.assertEqual(settings["future_days"], 0)

    def test_hand_edited_exclusion_hides_even_when_scanner_cannot_start(self):
        self.refresh([fixture(), fixture(4, calendar_id="work")])
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(["home"], INVENTORY))))
        with patch.object(calendar, "Scanner", side_effect=ToolError("Scanner unavailable")), patch.object(helper, "run") as native:
            with self.assertRaisesRegex(ToolError, "Scanner unavailable"):
                calendar.refresh(self.data, self.settings, today=TODAY, time_zone=ZONE)
        native.assert_not_called()
        self.assertFalse(self.day(3).exists())
        self.assertTrue(self.day(4).exists())
        self.assertEqual(calendar.status(self.data, self.settings)["repairing"], {"days": 1})

    def test_warm_synced_receipt_updates_account_even_when_label_is_unchanged(self):
        self.refresh([fixture()])
        inode = self.day(3).stat().st_ino
        moved = [dict(INVENTORY[0], source=account("another", "Example")), INVENTORY[1]]
        export, _ = self.refresh([fixture()], moved)
        self.assertEqual(self.day(3).stat().st_ino, inode)
        self.assertEqual(export["work"]["days_rendered"], 0)
        self.assertEqual(self.manifest()["days"]["2026-12-03"]["calendars"]["home"]["account"], "another")

    def test_configured_calendar_cannot_store_pending_without_permission(self):
        from test_store import CleanScanner
        from macfiles.permissions import CommandError
        self.refresh([fixture(), fixture(4)])
        self.refresh([fixture(4)], today=date(2026, 12, 4))
        generation = self.generation()
        original = self.settings.read_bytes()
        for failure in (PermissionError(), CommandError('needs_permission', 'Calendar needs access.')):
            with patch.dict(os.environ, {'MACFILES_DATA_DIR': str(self.data), 'MACFILES_CONFIG_DIR': str(self.settings.parent)}), \
                 patch('macfiles.configuration.Scanner', CleanScanner), \
                 patch('macfiles.configuration.inventory', side_effect=failure), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['configure', 'calendar', '--exclude', 'Example / Home', '--json']), 4)
            self.assertEqual(self.settings.read_bytes(), original)
            self.assertTrue(self.day(3).exists())
            self.assertTrue(generation.is_dir())

    def test_cli_adds_exclusion_while_an_older_rule_is_stale_and_can_include_its_leaf(self):
        from test_store import CleanScanner
        self.settings.write_bytes(encoded(dict(DEFAULT, exclude=source.resolve_rules(['work'], INVENTORY))))
        rows = [dict(id='home', kind='calendar', label='Example / Home', count=None)]
        self.plan(harness.response({'calendars': INVENTORY[:1]}))
        with patch.dict(os.environ, {'MACFILES_DATA_DIR': str(self.data), 'MACFILES_CONFIG_DIR': str(self.settings.parent)}), \
             patch('macfiles.configuration.inventory', return_value=rows), patch('macfiles.configuration.Scanner', CleanScanner), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(['configure', 'calendar', '--exclude', 'Home']), 0)
            self.assertEqual({r['id'] for r in calendar.load_settings(self.settings)['exclude']}, {'home', 'work'})
            self.assertEqual(main(['configure', 'calendar', '--include', 'Work']), 0)
            self.assertEqual({r['id'] for r in calendar.load_settings(self.settings)['exclude']}, {'home'})

    def test_kept_day_uses_verified_private_copy_when_public_is_missing_or_replaced(self):
        self.refresh([fixture(notes='Private fallback')])
        original = self.day(3).read_bytes()
        for replacement in (None, b'Untrusted replacement'):
            self.day(3).unlink()
            if replacement is not None:
                write_private(self.day(3), replacement)
            export, _ = self.refresh([], today=date(2026, 12, 4))
            self.assertEqual(self.day(3).read_bytes(), original)
            self.assertEqual(export['unverified_kept_days'], [])

    def test_hidden_calendar_history_survives_every_hide_path_and_is_rescanned(self):
        from macfiles import commands
        from macfiles.cli import parser
        for hide in ('invalid', 'off', 'guard-off', 'guard-error', 'command-invalid', 'configure-off'):
            with self.subTest(hide=hide):
                self.settings.write_bytes(encoded(DEFAULT))
                self.refresh([fixture(notes='Keep this history')])
                self.refresh([], today=date(2026, 12, 4))
                original = self.day(3).read_bytes()
                old_token = self.generation().name
                if hide == 'invalid':
                    self.settings.write_text('{')
                    with self.assertRaises(ToolError):
                        calendar.refresh(self.data, self.settings, scanner=Detector(self.detector))
                elif hide == 'off':
                    self.settings.write_bytes(encoded(dict(DEFAULT, enabled=False)))
                    calendar.refresh(self.data, self.settings)
                elif hide in ('guard-off', 'guard-error'):
                    guard = lambda: False
                    if hide == 'guard-error':
                        def guard():
                            raise ToolError('invalid switch')
                        with self.assertRaises(ToolError):
                            calendar.refresh(self.data, self.settings, enabled_guard=guard)
                    else:
                        calendar.refresh(self.data, self.settings, enabled_guard=guard)
                elif hide == 'command-invalid':
                    args = parser().parse_args(['refresh'])
                    args.data, args.config = self.data, self.settings.with_name('config.json')
                    commands.hide_invalid(args, 'calendar')
                else:
                    from test_store import CleanScanner
                    with patch.dict(os.environ, {'MACFILES_DATA_DIR': str(self.data), 'MACFILES_CONFIG_DIR': str(self.settings.parent)}), patch('macfiles.configuration.Scanner', CleanScanner), contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(['configure', 'calendar', '--off', '--json']), 0)
                self.assertFalse(self.reading.exists())
                held = self.data / 'state/calendar/held' / old_token
                self.assertEqual((held / 'calendar/2026-12/2026-12-03.md').read_bytes(), original)
                self.settings.write_bytes(encoded(DEFAULT))
                export, scanner = self.refresh([], today=date(2026, 12, 4))
                self.assertEqual(self.day(3).read_bytes(), original)
                self.assertIn(original.decode(), scanner.received)
                self.assertEqual(export['kept']['days'], 1)
                self.assertFalse(list((self.data / 'state/calendar/held').iterdir()))

    def test_held_history_applies_new_exclusions_before_recovery_and_keeps_it_on_failure(self):
        self.refresh([fixture(notes='Excluded old text')])
        with calendar.Store(self.data) as store:
            store.hold()
        settings = dict(DEFAULT, exclude=source.resolve_rules(['home'], INVENTORY))
        self.settings.write_bytes(encoded(settings))
        self.plan(harness.response({'calendars': INVENTORY}), harness.response({'error': 'eventkit_failure'}, 6))
        with self.assertRaises(ToolError):
            calendar.refresh(self.data, self.settings, today=date(2026, 12, 4), time_zone=ZONE, scanner=Detector(self.detector))
        self.assertFalse(self.reading.exists())
        self.assertTrue(list((self.data / 'state/calendar/held').iterdir()))
        self.assertIn('2026-12-03', self.pending())
        self._refresh_repairs([])
        self.assertNotIn('Excluded old text', self.day(3).read_text())
        self.assertEqual(self.pending(), {})

    def _refresh_repairs(self, rows):
        settings = calendar.load_settings(self.settings)
        window = source.make_window(settings, date(2026, 12, 4), ZONE)
        selected = source.select_calendars(settings, INVENTORY)
        spans = list(calendar._read_windows(window, self.pending()))
        self.plan(harness.response({'calendars': INVENTORY}), *[
            harness.response({'window': span.helper_bounds, 'calendars': selected, 'events': rows}) for span in spans])
        return calendar.refresh(self.data, self.settings, today=date(2026, 12, 4), time_zone=ZONE, scanner=Detector(self.detector))['export']

    def test_short_repair_of_kept_day_retains_pending_counts_until_half_returns(self):
        rows = [fixture(id=f'historic{i}', calendar_id='work') for i in range(50)]
        self.refresh([fixture(notes='Excluded'), *rows])
        self.refresh([], today=date(2026, 12, 4))
        self.plan(harness.response({'calendars': INVENTORY}))
        calendar.configure(self.data, self.settings, exclude=['home'])
        counts = self.pending()['2026-12-03']
        for short in (rows[:24], []):
            export = self._refresh_repairs(short)
            self.assertFalse(self.day(3).exists())
            self.assertEqual(export['repairing']['days'], 1)
            self.assertEqual(self.pending()['2026-12-03'], counts)
            self.assertEqual(calendar.status(self.data, self.settings)['repairing']['days'], 1)
        export = self._refresh_repairs(rows[:25])
        self.assertEqual(metadata(self.day(3).read_text())['entries'], 25)
        self.assertNotIn('Excluded', self.day(3).read_text())
        self.assertEqual(self.pending(), {})
        self.assertEqual(export['repairing']['days'], 0)

    def test_repair_guard_counts_only_still_selected_calendars(self):
        self.refresh([fixture(id=f'excluded{i}') for i in range(50)] + [fixture(calendar_id='work')])
        self.refresh([], today=date(2026, 12, 4))
        self.plan(harness.response({'calendars': INVENTORY}))
        calendar.configure(self.data, self.settings, exclude=['home'])
        export = self._refresh_repairs([])
        self.assertTrue(self.day(3).exists())
        self.assertEqual(export['repairing']['days'], 0)




if __name__ == "__main__":
    unittest.main()
