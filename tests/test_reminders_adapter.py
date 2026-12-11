import copy
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import test_helper as harness
from test_store import CleanScanner

from macfiles import helper, knowledge, reminders_rich
from macfiles.common import ToolError
from macfiles.config import DEFAULT
from macfiles.readers import EventKitRemindersReader


SECTION = {"enabled": True, "include": "all", "exclude": []}
INVENTORY = [{"id": "a", "title": "Home", "type": "calDAV",
              "source": {"id": "account-a", "title": "Home account", "type": "calDAV"}},
             {"id": "b", "title": "Work", "type": "calDAV",
              "source": {"id": "account-b", "title": "Renamed account", "type": "calDAV"}},
             {"id": "empty", "title": "Empty", "type": "calDAV"}]
TIMED = "2026-12-03T15:30:00Z"
EARLIER = "2026-12-03T13:00:00Z"
LATER = "2026-12-03T16:00:00Z"
NATIVE_URL = "https://example.test/sqlite"
HELPER_URL = "https://example.test/eventkit"


def wire(id_="one", list_id="a", **fields):
    return {"id": id_, "containerId": list_id, "title": "Fixture **标题**", "notes": "First line\n[Link](url)",
            "creationDate": EARLIER, "lastModifiedDate": LATER,
            "completed": False, "priority": 0, **fields}


class RemindersAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.store = self.root / "Stores"
        self.fake = self.root / helper.NAME
        self.fake.write_text(f"#!{sys._base_executable}\n{harness.FAKE}")
        self.fake.chmod(0o700)
        self.enterContext(patch.object(helper, "command_argv", side_effect=lambda args: [str(self.fake), *args[1:]]))
        self.enterContext(patch.object(reminders_rich, "enrich", side_effect=partial(reminders_rich.enrich, store=self.store)))

    def plan(self, *responses):
        (self.root / "calls.jsonl").unlink(missing_ok=True)
        (self.root / "responses.json").write_text(json.dumps(responses))

    def capture(self, rows):
        self.plan(harness.response({"lists": INVENTORY, "items": rows}))
        return EventKitRemindersReader().capture(SECTION)

    def calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line)["args"] for line in path.read_text().splitlines()] if path.exists() else []


    def database(self):
        self.store.mkdir()
        path = self.store / "Data-fixture.sqlite"
        images = self.root / "Files/Account-fixture/Attachments"
        images.mkdir(parents=True)
        image = images / "temporary.png"
        Image.new("RGB", (1, 1), "red").save(image)
        sha = hashlib.sha512(image.read_bytes()).hexdigest()
        image.rename(images / (sha + ".png"))
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER, Z_NAME TEXT);
                INSERT INTO Z_PRIMARYKEY VALUES (15, 'REMCDAccount'), (16, 'REMCDAlarm');
                CREATE TABLE ZREMCDBASELIST (Z_PK INTEGER PRIMARY KEY, ZCKIDENTIFIER TEXT, ZACCOUNT INTEGER,
                    ZMARKEDFORDELETION INTEGER, ZMEMBERSHIPSOFREMINDERSINSECTIONSASDATA TEXT);
                INSERT INTO ZREMCDBASELIST VALUES (1,'a',1,0,NULL), (2,'b',2,0,NULL);
                CREATE TABLE ZREMCDREMINDER (Z_PK INTEGER PRIMARY KEY, ZCKIDENTIFIER TEXT, ZMARKEDFORDELETION INTEGER,
                    ZPARENTREMINDER INTEGER,ZFLAGGED INTEGER,ZICSURL TEXT,ZLIST INTEGER);
                INSERT INTO ZREMCDREMINDER VALUES
                    (11,'one',0,NULL,1,'https://example.test/sqlite',1),
                    (12,'moved',0,NULL,0,NULL,2),
                    (13,'child',0,12,0,NULL,1),
                    (14,'plain',0,NULL,0,NULL,1),
                    (15,'dated',0,NULL,0,NULL,1);
                CREATE TABLE ZREMCDOBJECT (Z_PK INTEGER PRIMARY KEY,Z_ENT INTEGER,ZCKIDENTIFIER TEXT,ZNAME TEXT,
                    ZMARKEDFORDELETION INTEGER DEFAULT 0,ZINACTIVE INTEGER DEFAULT 0,
                    ZREMINDER INTEGER,ZTRIGGER INTEGER,ZTIMEINTERVAL REAL,ZDATECOMPONENTSDATA TEXT,ZTITLE TEXT,
                    ZLATITUDE REAL,ZLONGITUDE REAL,ZRADIUS REAL,ZADDRESS TEXT,ZPROXIMITY INTEGER,
                    ZREMINDER2 INTEGER,ZFILENAME TEXT,ZUTI TEXT,ZSHA512SUM TEXT,ZURL TEXT);
                INSERT INTO ZREMCDOBJECT (Z_PK,Z_ENT,ZCKIDENTIFIER,ZNAME) VALUES
                    (1,15,'account-a','Home account'),(2,15,'account-b','Original account');
                INSERT INTO ZREMCDOBJECT (Z_PK,Z_ENT,ZREMINDER,ZTRIGGER) VALUES (16,16,11,17);
                INSERT INTO ZREMCDOBJECT (Z_PK,ZADDRESS,ZDATECOMPONENTSDATA,ZTITLE)
                    VALUES (17,'Synthetic address','{"hour":9}','Synthetic location');
            """)
            db.execute("INSERT INTO ZREMCDOBJECT (Z_PK,ZCKIDENTIFIER,ZREMINDER2,ZFILENAME,ZUTI,ZSHA512SUM) "
                       "VALUES (18,'generated-attachment',11,'Fixture.png','public.png',?)", (sha,))
        return path


    def test_projection_covers_timed_start_alarms_recurrence_and_unicode(self):
        supplied = wire("z", priority=9, completed=True, completionDate=LATER,
                        dueDate=TIMED, dueDateComponents={"day": 3, "hour": 9, "minute": 30},
                        startDate=EARLIER, startDateComponents={"second": 0},
                        timeZone="Europe/Paris",
                        alarms=[{"absoluteDate": LATER}, {"relativeOffset": -60}, {"absoluteDate": EARLIER},
                                {"proximity": "leave", "location": {"title": "Park", "latitude": 4, "longitude": 5, "radius": 6}}],
                        recurrenceRules=[
                            {"frequency": "weekly", "interval": 2, "firstDayOfWeek": "monday",
                             "daysOfWeek": [{"day": "monday", "week": -1}], "daysOfMonth": [-1], "monthsOfYear": [1],
                             "weeksOfYear": [2], "daysOfYear": [3], "setPositions": [2], "end": {"count": 4}},
                            {"frequency": "yearly", "interval": 1, "end": {"date": LATER}},
                        ])
        records = self.capture([supplied, wire("a")]).records
        self.assertEqual([row["source_id"] for row in records], ["a", "z"])
        self.assertEqual(self.calls(), [["reminders", "items", "--all"]])
        record = records[1]
        meta = knowledge.metadata(record)
        self.assertEqual((record["title"], record["text"]), (supplied["title"], supplied["notes"]))
        self.assertEqual((meta["created"], meta["modified"], meta["completed_at"]), (EARLIER, LATER, LATER))
        self.assertTrue(meta["completed"])
        self.assertEqual(meta["priority"], "low")
        self.assertEqual((meta["due"], meta["due_all_day"]), (TIMED, False))
        self.assertEqual((meta["start"], meta["start_all_day"]), (EARLIER, False))
        self.assertEqual(meta["time_zone"], "Europe/Paris")
        self.assertEqual(meta["alarm"], EARLIER)
        self.assertEqual(meta["recurrence"], {"frequency": "weekly", "interval": 2})
        self.assertEqual(meta["recurrence_rules"], [
            {"frequency": "weekly", "interval": 2, "first_day_of_week": "monday",
             "days_of_week": [{"day": "monday", "week": -1}], "days_of_month": [-1], "months_of_year": [1],
             "weeks_of_year": [2], "days_of_year": [3], "set_positions": [2], "end": {"count": 4}},
            {"frequency": "yearly", "interval": 1, "end": {"date": LATER}}])
        self.assertEqual(meta["eventkit_alarms"], [
            {"type": "date", "at": LATER}, {"type": "relative", "offset_seconds": -60},
            {"type": "date", "at": EARLIER},
            {"type": "location", "proximity": "leave", "title": "Park", "latitude": 4, "longitude": 5, "radius": 6}])
        self.assertNotIn("alarms", meta)

    def test_all_day_components_survive_chicago_and_shanghai(self):
        self.database()
        self.addCleanup(time.tzset)
        for zone, needs_correction in (("America/Chicago", False), ("Asia/Shanghai", True)):
            with self.subTest(zone=zone), patch.dict(os.environ, {"TZ": zone}):
                time.tzset()
                legacy_date = datetime(2026, 12, 3).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                components = {"year": 2026, "month": 12, "day": 3}
                row = wire("dated", dueDate=legacy_date, dueDateComponents=components,
                           startDate=legacy_date, startDateComponents=components)
                new = self.capture([row])
                self.assertEqual(knowledge.metadata(new.records[0])["due"], "2026-12-03")
                self.assertTrue(knowledge.metadata(new.records[0])["due_all_day"])
                self.assertEqual((knowledge.metadata(new.records[0])["start"],
                                  knowledge.metadata(new.records[0])["start_all_day"]), ("2026-12-03", True))
                self.assertEqual(new.records[0]["coverage"].get("due"),
                                 "eventkit-local-date" if needs_correction else None)
        time.tzset()

    def test_selection_zero_empty_and_restricted(self):
        reply = harness.response({"lists": INVENTORY})
        self.plan(reply)
        self.assertEqual(EventKitRemindersReader().capture(dict(SECTION, enabled=False)).records, [])
        self.assertEqual(self.calls(), [])
        self.assertEqual(EventKitRemindersReader().capture(dict(SECTION, exclude=[{"id": key, "label": key} for key in ("a", "b", "empty")])).records, [])
        self.assertEqual(self.calls(), [["reminders", "lists"]])

        self.plan(reply, harness.response({"lists": [INVENTORY[2], INVENTORY[0]], "items": [wire()]}))
        result = EventKitRemindersReader().capture(dict(SECTION, exclude=["b"]))
        self.assertEqual(result.details, {"selected_lists": 2})
        self.assertEqual(self.calls(), [["reminders", "lists"], ["reminders", "items", "--list", "a", "--list", "empty"]])
        self.plan(reply, harness.response({"lists": INVENTORY[2:], "items": []}))
        self.assertEqual(EventKitRemindersReader().capture(dict(SECTION, exclude=[{"id": key, "label": key} for key in ("a", "b")])).records, [])

    def test_stray_and_duplicate_ids_fail_before_sqlite(self):
        with patch.object(reminders_rich, "enrich") as enrich:
            for rows in ([wire(list_id="excluded")], [wire(), wire("ONE")]):
                with self.subTest(rows=rows), self.assertRaises(ToolError):
                    self.capture(rows)
            enrich.assert_not_called()

    def test_sqlite_keeps_alarms_and_attachments_and_eventkit_accounts(self):
        path = self.database()
        original = path.read_bytes()
        candidate = self.capture([wire("child", url=HELPER_URL), wire("plain"), wire("moved", "b"), wire(url=HELPER_URL)])
        new = {r["source_id"]: r for r in candidate.records}
        meta = knowledge.metadata(new["one"])
        self.assertEqual(meta["url"], NATIVE_URL)
        self.assertEqual(meta["alarms"][0]["address"], "Synthetic address")
        self.assertEqual(meta["alarms"][0]["date_components"], {"hour": 9})
        self.assertTrue(meta["flagged"])
        self.assertNotIn("url", knowledge.metadata(new["child"]))  # Matched SQLite NULL stays absent.
        self.assertEqual(new["one"]["coverage"]["account"], "eventkit-source")
        self.assertEqual((new["moved"]["account_id"], new["moved"]["account"]), ("account-b", "Renamed account"))
        paths = {row["source_id"]: knowledge.paths({"reminders-" + row["source_id"]: row})["reminders-" + row["source_id"]] for row in candidate.records}
        self.assertTrue(str(paths["moved"]).startswith("reminders/Renamed account/Work/"))
        self.assertEqual(len(new["one"]["attachments"]), 1)
        self.assertEqual(path.read_bytes(), original)

    def test_without_sqlite_keeps_url_and_eventkit_account_and_unavailable_notice(self):
        raw = wire(url=HELPER_URL)
        candidate = self.capture([raw])
        record = candidate.records[0]
        meta = knowledge.metadata(record)
        self.assertEqual(meta["url"], HELPER_URL)
        self.assertEqual(record["coverage"]["url"], "eventkit-fallback")
        self.assertEqual(record["coverage"]["rich"], "unavailable-permission-or-schema")
        self.assertEqual((record["account_id"], record["account"]), ("account-a", "Home account"))








if __name__ == "__main__":
    unittest.main()
