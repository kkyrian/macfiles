from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .common import ToolError, command_json, encoded, write_private
from .config import hierarchy, select


def _notes_process(args, output, timeout, cancel):
    if cancel is None:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=output, timeout=timeout)
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=output) as child:
        deadline = time.monotonic() + timeout
        try:
            while not cancel.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    stdout, _ = child.communicate(timeout=min(.25, remaining))
                    return subprocess.CompletedProcess(args, child.returncode, stdout)
                except subprocess.TimeoutExpired:
                    pass
            raise ToolError("Notes read cancelled")
        except BaseException:
            child.kill()
            raise


def _notes_with_progress(args, timeout, *, cancel=None, shard=None):
    # Drain the native stderr concurrently, forwarding only the count protocol.
    # Arbitrary osascript diagnostic text may include personal source content.
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as lines, os.fdopen(write_fd, "wb") as output:
        def forward():
            for line in lines:
                match = re.fullmatch(rb"Reading notes: ([0-9]+) of ([0-9]+)\n", line)
                if match:
                    counts = " of ".join(part.decode("ascii") for part in match.groups())
                    label = "Reading notes" if shard is None else f"Reading notes (reader {shard[0]} of {shard[1]})"
                    print(f"{label}: {counts}", file=sys.stderr, flush=True)

        progress = threading.Thread(target=forward)
        progress.start()
        try:
            result = _notes_process(args, output, timeout, cancel)
        except OSError:
            raise ToolError("Required executable missing: osascript") from None
        except subprocess.TimeoutExpired:
            raise ToolError("Reader timed out: osascript") from None
        finally:
            output.close()
            progress.join()
    if result.returncode:
        raise ToolError(f"osascript failed (exit {result.returncode}); check permissions and status")
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise ToolError("Reader returned malformed JSON") from None


class Notes:
    def __init__(self, progress=True):
        self.progress = progress

    def invoke(self, request, timeout=600, *, cancel=None, shard=None):
        from .permissions import require_notes
        require_notes()
        progress = self.progress and request["op"] in ("read", "read-selected")
        with tempfile.TemporaryDirectory(prefix="macfiles-notes-") as directory:
            path = Path(directory) / "request.json"
            write_private(path, encoded(dict(request, progress=True) if progress else request))
            args = ["/usr/bin/osascript", "-l", "JavaScript",
                    str(Path(__file__).with_name("notes.js")), str(path)]
            if progress or cancel is not None:
                return _notes_with_progress(args, timeout, cancel=cancel, shard=shard)
            return command_json(args, timeout=timeout)

    def invoke_delta(self, request):
        if request["op"] != "read":
            return self.invoke(request)
        request = dict(request, op="read-selected")
        if len(request["ids"]) < 50:
            return self.invoke(request)
        return self._read_shards(request)

    def _read_shards(self, request):
        # Every child runs the same guarded selective operation with the same
        # complete snapshot. Small reads stay in one process.
        count = 4
        ids = request["ids"]
        cancel = threading.Event()
        by_id = {}
        with ThreadPoolExecutor(max_workers=count) as workers:
            try:
                jobs = {}
                for index in range(count):
                    selected = ids[index::count]
                    job = workers.submit(self.invoke, dict(request, ids=selected),
                                         cancel=cancel, shard=(index + 1, count))
                    jobs[job] = selected
                for job in as_completed(jobs):
                    rows = job.result()["records"]
                    found = {row["source_id"]: row for row in rows}
                    if len(rows) != len(found) or found.keys() != set(jobs[job]):
                        raise ToolError("Selective native reader returned unexpected identities")
                    by_id.update(found)
            finally:
                cancel.set()
        return {"records": [by_id[sid] for sid in ids], "read_calls": count}

    def read_incremental(self, section, previous):
        from . import notes_delta
        import sqlite3
        try:
            return notes_delta.read(self, section, previous)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            # Unknown native store layouts or unavailable local evidence never authorize reuse.
            rows, detail = self.read(section)
            return rows, dict(detail, incremental_fallback=True), {}, {}

    def inventory(self):
        raw = self.invoke({"op": "inventory"}, timeout=180)
        return hierarchy(raw)

    def read(self, section):
        folders = self.inventory()
        selected = select(section, folders, notes=True)
        records, skipped = [], 0
        if selected:
            # The native reader checks containment per note and accepts the full selection.
            result = self.invoke({"op": "read", "folders": sorted(selected), "expected": folders})
            skipped += result["skipped_locked"]
            for record in result["records"]:
                if record["folder_id"] not in selected:
                    raise ToolError("Note escaped the selected folders")
                record["folder"] = {k: v for k, v in folders[record["folder_id"]].items() if k != "note_count"}
                records.append(record)
        # Reject a concurrent folder move that could change the exclusion boundary.
        if self.inventory() != folders:
            raise ToolError("Notes folder hierarchy changed during refresh; retry")
        return records, {"selected_folders": len(selected), "skipped_locked": skipped,
                         "content_read_calls": int(bool(selected))}

    def open(self, source_id):
        return self.invoke({"op": "open", "id": source_id})


@dataclass(frozen=True)
class HelperReminderRead:
    records: list
    details: dict
    lists: dict
    items: dict


_CAMEL_KEY = re.compile(r"(?<!^)(?=[A-Z])")
_REMINDER_CLOCK = {"hour", "minute", "second"}
_REMINDER_PRIORITY = ("none", "high", "high", "high", "high", "medium", "low", "low", "low", "low")
_REMINDER_FREQUENCIES = {"daily", "weekly", "monthly", "yearly"}
REMINDER_EXTRA_FIELDS = ("eventkit_alarms", "start", "start_all_day", "time_zone", "recurrence_rules")


def _reminder_day(components):
    try:
        return date(components["year"], components["month"], components["day"]).isoformat()
    except (KeyError, ValueError, TypeError, OverflowError):
        raise ToolError("An all-day reminder has incomplete or invalid date components") from None


def _reminder_date(item, name):
    components = item.get(name + "DateComponents")
    if components is not None and not _REMINDER_CLOCK & components.keys():
        return _reminder_day(components), True
    return item.get(name + "Date"), False


def _snake_reminder_keys(value):
    if isinstance(value, dict):
        return {_CAMEL_KEY.sub("_", key).lower(): _snake_reminder_keys(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_snake_reminder_keys(item) for item in value]
    return value


def _eventkit_alarm(alarm):
    if "absoluteDate" in alarm:
        return {"type": "date", "at": alarm["absoluteDate"]}
    if "relativeOffset" in alarm:
        return {"type": "relative", "offset_seconds": alarm["relativeOffset"]}
    return {"type": "location", "proximity": alarm["proximity"], **alarm["location"]}


def reminder_extras(item):
    """Structured EventKit fields that have no legacy rendered counterpart."""
    properties = {}
    start, all_day = _reminder_date(item, "start")
    if start is not None:
        properties.update(start=start, start_all_day=all_day)
    if "timeZone" in item:
        properties["time_zone"] = item["timeZone"]
    if item.get("alarms"):
        properties["eventkit_alarms"] = [_eventkit_alarm(alarm) for alarm in item["alarms"]]
    if item.get("recurrenceRules"):
        properties["recurrence_rules"] = _snake_reminder_keys(item["recurrenceRules"])
    return properties


def _helper_reminder(item, reminder_list):
    properties = {"listID": item["containerId"], "listName": reminder_list["title"],
                  "isCompleted": item["completed"], "priority": _REMINDER_PRIORITY[item["priority"]]}
    coverage = {"base": "eventkit-helper", "image_screening": "deferred"}
    source = reminder_list.get("source", {})
    account = source["title"] if source.get("title", "").strip() else None
    coverage["account"] = "eventkit-source" if account else "unavailable-native-metadata"
    due, all_day = _reminder_date(item, "due")
    if due is not None:
        properties.update(dueDate=due, dueDateIsAllDay=all_day)
    if all_day and due != (item.get("dueDate") or "")[:10]:
        coverage["due"] = "eventkit-local-date"
    if "completionDate" in item:
        properties["completionDate"] = item["completionDate"]
    absolute = [alarm["absoluteDate"] for alarm in item.get("alarms", []) if "absoluteDate" in alarm]
    if absolute:
        properties["alarmDate"] = min(absolute)
    rules = item.get("recurrenceRules", [])
    if rules and rules[0]["frequency"] in _REMINDER_FREQUENCIES:
        properties["recurrenceRule"] = {key: rules[0][key] for key in ("frequency", "interval")}
    properties.update(reminder_extras(item))
    return {"source": "reminders", "source_id": item["id"], "account": account,
            "account_id": source.get("id") if account else None,
            "title": item["title"], "text": item.get("notes", ""),
            "created": item.get("creationDate"), "modified": item.get("lastModifiedDate"),
            "properties": properties, "attachments": [], "coverage": coverage}


class EventKitRemindersReader:
    """Read selected Reminders and their account identity through EventKit."""

    def inventory(self):
        from . import helper

        return {row["id"]: row for row in helper.run(["reminders", "lists"])["lists"]}

    def read(self, section):
        result = self.capture(section)
        return result.records, result.details

    def capture(self, section):
        """Keep wire evidence from the same read for the parity gate."""
        from . import helper
        from .reminders_rich import enrich

        if not section["enabled"]:
            return HelperReminderRead([], {"selected_lists": 0}, {}, {})
        all_lists = section["include"] == "all" and not section.get("exclude")
        selected = None if all_lists else select(section, self.inventory())
        if selected == set():
            return HelperReminderRead([], {"selected_lists": 0}, {}, {})

        flags = ["--all"] if all_lists else [part for id_ in sorted(selected) for part in ("--list", id_)]
        reply = helper.run(["reminders", "items", *flags])
        lists = {row["id"]: row for row in reply["lists"]}
        rows = reply["items"]
        if (len(lists) != len(reply["lists"]) or (selected is not None and lists.keys() != selected)
                or any(row["containerId"] not in lists for row in rows)
                or len({row["id"].casefold() for row in rows}) != len(rows)):
            raise ToolError("Reminder identity/list mismatch")

        items = {row["id"]: row for row in rows}
        records = [_helper_reminder(items[id_], lists[items[id_]["containerId"]]) for id_ in sorted(items)]
        enrich(records)
        for record in records:
            url = items[record["source_id"]].get("url")
            if url and record["coverage"].get("rich") != "read-only-coredata":
                record.setdefault("rich", {})["url"] = url
                record["coverage"]["url"] = "eventkit-fallback"

        detail = ({"selection": "all", "lists_with_records": len({row["containerId"] for row in rows})}
                  if all_lists else {"selected_lists": len(selected)})
        return HelperReminderRead(records, detail, lists, items)


Reminders = EventKitRemindersReader
