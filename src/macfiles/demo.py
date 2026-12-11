"""Synthetic reading copies, built without opening any native source."""
from __future__ import annotations

import base64
import copy
import io
import os
import plistlib
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PIL import Image

from . import calendar_source as calendar, calendar_store, generations, mail, messages, reading_root
from .common import ToolError, private_dir, write_private
from .config import DEFAULT
from .readers import _helper_reminder
from .secrets import Scanner
from .store import Store

NOTICE = "Synthetic demo data made by macfiles demo. Nothing here comes from this Mac."
MARKER = b"macfiles-demo-v1\n"
QUESTIONS = (
    "What is on my calendar a week from today?",
    "What did I promise Sam this week, and is each promise on my reminders?",
    "Did I reply to Dana's email about the lease?",
    "Which reminders are overdue?",
    "What do I need to pack for Lisbon, according to my notes?",
    "When did I last message Priya, and about what?",
)


def _planted_token():
    # Deliberately invalid synthetic credential, assembled only in memory.
    return "".join(("gh", "p_", "aB3dE6gH9jK2mN5p", "Q8sT1vW4yZ7cF0iL3oR6"))


def demo_ground_truth(today: date):
    """Answers are fixture facts, never inferred from the generated reading tree."""
    week = today - timedelta(days=today.weekday())
    return {
        "today": today.isoformat(), "time_zone": "America/Chicago", "persona": "Alex Rivera",
        "checks": [
            {"question": QUESTIONS[0], "answer": {"date": (today + timedelta(days=7)).isoformat(),
             "events": [{"title": "Lisbon itinerary review with Jordan", "start": "14:00", "end": "15:00", "calendar": "Personal"}]}},
            {"question": QUESTIONS[1], "answer": {"week_start": week.isoformat(), "promises": [
                {"promise": "Send Sam the trail map", "on_reminders": True, "due": (today + timedelta(days=1)).isoformat()},
                {"promise": "Send Sam the cafe shortlist", "on_reminders": False}]}},
            {"question": QUESTIONS[2], "answer": {"sender": "Dana <dana@example.org>", "subject": "Lease renewal",
             "replied": True, "reply_date": (today - timedelta(days=1)).isoformat(), "reply_subject": "Re: Lease renewal"}},
            {"question": QUESTIONS[3], "answer": {"reminders": [
                {"title": "Return library books", "due": (today - timedelta(days=3)).isoformat()},
                {"title": "Pay water bill", "due": (today - timedelta(days=1)).isoformat()}]}},
            {"question": QUESTIONS[4], "answer": {"note": "Lisbon packing list", "items": [
                "Passport", "Walking shoes", "Rain jacket", "Plug adapter (Type C)", "Phone charger", "Medication"]}},
            {"question": QUESTIONS[5], "answer": {"date": (today - timedelta(days=2)).isoformat(),
             "time": "18:30", "time_zone": "America/Chicago", "topic": "Choosing tomato seedlings for the community garden"}},
        ],
    }


def _target(target_dir):
    target = Path(target_dir).expanduser().resolve()
    protected = [Path(os.environ.get("MACFILES_DATA_DIR", Path.home() / "Library/Application Support/macfiles")),
                 Path(os.environ.get("MACFILES_CONFIG_DIR", Path.home() / ".config/macfiles"))]
    for path in protected:
        path = path.expanduser().resolve()
        if target == path or target in path.parents or path in target.parents:
            raise ToolError("Demo target overlaps the real data or config directory")
    if any((parent / ".git").exists() or (parent / ".git").is_symlink() for parent in (target, *target.parents)):
        raise ToolError("Demo data must live outside Git repositories")
    if target.exists():
        if not target.is_dir():
            raise ToolError("Demo target must be a directory")
        marker = target / ".macfiles-demo"
        if (target / ".macfiles-data").exists() or (target / ".macfiles-data").is_symlink():
            raise ToolError("A data directory cannot be reused as a demo")
        if any(target.iterdir()) and (marker.is_symlink() or not marker.is_file() or marker.read_bytes() != MARKER):
            raise ToolError("Demo target must be empty or hold its own .macfiles-demo marker")
        # Refuse symlinks even in an owned tree; never follow one while replacing content.
        if any(p.is_symlink() for p in target.rglob("*")):
            raise ToolError("Unexpected symlink in demo target")
    return target


def _notes_and_reminders(today, truth, stamp):
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "teal").save(image, format="PNG")
    records = []
    for i in range(40):
        folders = ["Personal", "Travel"] if i == 0 else ["Personal", ("Home", "Garden", "Projects")[i % 3]]
        title = "Lisbon packing list" if i == 0 else f"Alex's project notebook {i:02d}"
        body = ("<ul>" + "".join(f"<li>{v}</li>" for v in truth["checks"][4]["answer"]["items"]) + "</ul>"
                + '<img src="data:image/png;base64,' + base64.b64encode(image.getvalue()).decode() + '">' if i == 0
                else f"<p>Alex Rivera's synthetic project {i}: discuss progress with Jordan (jordan@example.com).</p>")
        if i == 1:
            body += "<p>Redaction proof begins " + _planted_token() + " redaction proof ends.</p>"
        records.append({"source": "notes", "source_id": f"demo-note-{i}", "title": title,
                        "created": stamp, "modified": stamp, "html": body, "attachments": [],
                        "folder": {"id": folders[-1], "account": "iCloud", "account_id": "icloud",
                                   "path": folders, "ancestors": folders[:-1]}})
    overdue = truth["checks"][3]["answer"]["reminders"]
    for i in range(30):
        title = overdue[i]["title"] if i < 2 else "Send Sam the trail map" if i == 2 else f"Alex's task {i:02d}"
        due = date.fromisoformat(overdue[i]["due"]) if i < 2 else today + timedelta(days=1 + i % 10)
        listing = {"title": ("Personal", "Home", "Travel", "Work")[i % 4], "source": {"id": "icloud", "title": "iCloud"}}
        item = {"id": f"demo-reminder-{i}", "containerId": listing["title"], "title": title,
                "completed": i >= 3 and i % 5 == 0, "priority": 0,
                "dueDateComponents": {"year": due.year, "month": due.month, "day": due.day},
                "creationDate": stamp, "lastModifiedDate": stamp}
        if item["completed"]:
            item["completionDate"] = stamp
        if i == 2:
            item["notes"] = "Promised Sam in Messages. Follow-up is on the calendar."
            item["dueDateComponents"] = {"year": (today + timedelta(days=1)).year,
                                         "month": (today + timedelta(days=1)).month, "day": (today + timedelta(days=1)).day}
        records.append(_helper_reminder(item, listing))
    return records


def _calendar(root, scanner, today, zone, stamp):
    window = calendar.Window(today - timedelta(days=14), today + timedelta(days=15), zone)
    inventory = {k: {"id": k, "title": k, "source": {"title": "iCloud"}} for k in ("Personal", "Work")}
    events = []
    specs = [(7, "Lisbon itinerary review with Jordan", "Personal"), (1, "Sam trail map follow-up", "Personal"),
             (2, "Garden day", "Personal"), (9, "Lisbon weekend", "Personal"),
             (-1, "Cancelled team lunch", "Work"), (-2, "Declined workshop", "Work")]
    specs += [(offset, "Weekly planning", "Work") for offset in (-7, 0, 14)]
    for i, (offset, title, container) in enumerate(specs):
        day = today + timedelta(days=offset)
        all_day = i in (2, 3)
        start = datetime.combine(day, time(0 if all_day else 14), zone)
        end = start + (timedelta(days=2 if i == 3 else 1) if all_day else timedelta(hours=1))
        row = {"id": f"event-{i}", "containerId": container, "title": title, "start": start.isoformat(),
               "end": end.isoformat(), "allDay": all_day, "detached": False, "status": "cancelled" if i == 4 else "confirmed",
               "availability": "busy", "timeZone": zone.key}
        if all_day:
            row.update(firstDay=day.isoformat(), lastDay=(end.date() - timedelta(days=1)).isoformat())
        if i == 5:
            row["attendees"] = [{"name": "Alex Rivera", "isCurrentUser": True, "status": "declined"}]
        if i >= 6:
            row.update(id="weekly-planning", occurrenceDate=start.isoformat(), recurrenceRules=[{"frequency": "weekly", "interval": 1}])
        events.append(row)
    normalized = calendar.normalize_events(events, inventory)
    groups = calendar.group_days(window, normalized)
    with calendar_store.Store(root):
        generation = generations.new_generation(root)
        staged = private_dir(root / "state/staging" / (generation.name + "-reading"))
        for day, document, _, _, _ in calendar_store._render_changed(scanner, window,
                {day: (rows, copy.deepcopy(inventory)) for day, rows in groups.items()}, True):
            path = staged / calendar.day_path(day)
            private_dir(path.parent)
            write_private(path, document.encode())
        export = {"window": {"from": window.first.isoformat(), "to": (window.stop - timedelta(days=1)).isoformat(), "time_zone": zone.key},
                  "calendars": {"selected": 2, "total": 2, "excluded_by_settings": 0}, "coverage_changes": [],
                  "refreshed": stamp, "occurrences": len(normalized), "day_entries": sum(map(len, groups.values()))}
        write_private(staged / "README.md", (NOTICE + "\n\n" + scanner.sanitize(calendar_store._readme(export))).encode())
        generations.publish(root, "calendar", staged, generation)
    return len(normalized)


def _mail(root, scanner, today, zone, stamp):
    with mail.MailStore(root) as store:
        directories = set()
        for i in range(120):
            day = today - timedelta(days=2 if i == 0 else 1 if i == 1 else 3 + i)
            message = EmailMessage()
            message["From"] = "Alex Rivera <alex@example.com>" if i == 1 else "Dana <dana@example.org>" if i == 0 else "Jordan <jordan@example.com>"
            message["To"] = "Dana <dana@example.org>" if i == 1 else "Alex Rivera <alex@example.com>"
            message["Subject"] = "Lease renewal" if i == 0 else "Re: Lease renewal" if i == 1 else f"Project update {i:03d}"
            message["Date"] = format_datetime(datetime.combine(day, time(10), zone))
            message["Message-ID"] = f"<demo-mail-{i}@example.org>"
            if i == 1:
                message["In-Reply-To"] = "<demo-mail-0@example.org>"
                message["References"] = "<demo-mail-0@example.org>"
            message.set_content("Yes Dana, I accept the lease renewal. Thanks, Alex." if i == 1 else "Please confirm the lease renewal." if i == 0 else f"Synthetic project update {i} for Alex Rivera.")
            if i == 2:
                message.add_attachment(b"Synthetic attachment metadata example", maintype="application", subtype="pdf", filename="project-summary.pdf")
            raw = message.as_bytes()
            emlx = str(len(raw)).encode() + b"\n" + raw + plistlib.dumps({"flags": 1 | (4 if i == 0 else 0) | (256 if i == 3 else 0)})
            view = mail.parse(emlx, None)
            view.update(account="Personal" if i < 60 else "Work", local_date=day.isoformat(),
                        mailboxes=[["Sent"] if i == 1 else ["Inbox"]])
            view = scanner.sanitize(view)
            key = f"demo-mail-{i}"
            relative = scanner.sanitize(mail.relative_path(view, key))
            store.write(relative, scanner.sanitize(mail.render(view, key)).encode(), directories)
        store.write("README.md", (NOTICE + "\n\n" + scanner.sanitize(mail.readme({"refreshed": stamp, "messages": 120,
                    "accounts": {"Personal": 60, "Work": 60}}))).encode(), directories)


def _messages(root, scanner, today, zone, stamp):
    monday = today - timedelta(days=today.weekday())
    titles = ["Sam", "Priya", "Dana", "Jordan", "Weekend plans", "Sam SMS", "Dana SMS", "Jordan SMS"]
    with messages.Store(root) as store:
        directories = set()
        for i, title in enumerate(titles):
            group = i == 4
            conversation = {"title": title, "short": f"demo{i:04d}", "guid": f"demo-chat-{i}", "service": "iMessage",
                            "group": group, "participants": ["Sam <sam@example.com>", "Jordan <jordan@example.org>"] if group else [title.split()[0] + " <" + title.split()[0].lower() + "@example.com>", "+15550100123"]}
            texts = (["Sam, I promise to send you the trail map.", "Sam, I also promise to send you the cafe shortlist."] if i == 0 else
                     ["Choosing tomato seedlings for the community garden"] if i == 1 else [f"Synthetic catch-up with {title}."])
            rows = []
            for j, text in enumerate(texts):
                day = monday if i == 0 else today - timedelta(days=2 if i == 1 else 4 + i)
                moment = datetime.combine(day, time(18, 30 + j), zone).astimezone(timezone.utc)
                rows.append({"moment": moment, "shown": moment.astimezone(zone).isoformat(), "sender": "Alex Rivera",
                             "text": text, "unsent": False, "associated_type": 0, "item_type": 0, "attachments": [],
                             "reply_to": None, "edited": False, "subject": None, "undecodable": False, "app": False})
            # Sanitize strings before rendering; datetime objects are renderer inputs only.
            conversation = scanner.sanitize(conversation)
            for row in rows:
                row["text"] = scanner.sanitize(row["text"])
            month = rows[0]["moment"].astimezone(zone).strftime("%Y-%m")
            relative = scanner.sanitize(messages.relative_path(conversation, month))
            store.write(relative, scanner.sanitize(messages.render(conversation, month, rows, {})).encode(), directories)
        empty = {"conversations": 0}
        status = {"refreshed": stamp, "messages": 9, "conversations": 8, "months": 8,
                  "store": {"messages": 9, "oldest": (today - timedelta(days=11)).isoformat(), "newest": today.isoformat()},
                  "left_out": {key: empty for key in ("service_senders", "verification_code_senders", "excluded_by_settings")}}
        store.write("README.md", (NOTICE + "\n\n" + scanner.sanitize(messages.readme(status))).encode(), directories)


def build_demo(target_dir, *, today=None, time_zone="America/Chicago"):
    """Build a five-source synthetic copies tree; require the real scanner."""
    target = _target(target_dir)
    try:
        zone = ZoneInfo(time_zone)
        today = datetime.now(zone).date() if today is None else date.fromisoformat(today) if isinstance(today, str) else today
        if type(today) is not date:
            raise ValueError()
        truth = demo_ground_truth(today)
        stamp = datetime.combine(today, time(20), zone).isoformat()
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        raise ToolError("Demo needs a valid YYYY-MM-DD date and time zone") from None
    scanner = Scanner()
    # All unscreened inputs and publisher state are disposable and outside the demo tree.
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".macfiles-demo-", dir=target.parent) as temporary:
        root = Path(temporary) / "data"
        config = copy.deepcopy(DEFAULT)
        config.update(attachments="copy-local-images")
        for source in ("notes", "reminders"):
            config[source].update(enabled=True, include="all")
        with Store(root) as store:
            store.publish(_notes_and_reminders(today, truth, stamp), config, scanner,
                          {source: {"checked_at": stamp} for source in ("notes", "reminders")})
        for source in ("notes", "reminders"):
            path = root / "copies" / source / "README.md"
            write_private(path, (NOTICE + "\n\n" + scanner.sanitize(path.read_text())).encode())
        events = _calendar(root, scanner, today, zone, stamp)
        _mail(root, scanner, today, zone, stamp)
        _messages(root, scanner, today, zone, stamp)
        write_private(root / "copies/README.md", (NOTICE + "\n\n" + scanner.sanitize(reading_root.render(
            {source: True for source in ("notes", "reminders", "calendar", "mail", "messages")}))).encode())
        # Verify every published text and path again, then use the same atomic directory swap.
        paths = [p for p in (root / "copies").rglob("*") if p.is_file() and p.suffix != ".png"]
        texts = [p.read_text() for p in paths] + [str(p.relative_to(root / "copies")) for p in paths]
        if any(scanner.findings_many(texts, batch_bytes=1_000_000)):
            raise ToolError("Demo final verification failed; nothing published")
        # Recheck ownership after the potentially long build before touching the destination.
        _target(target)
        write_private(root / "copies/.macfiles-demo", MARKER)
        generations.swap(root / "copies", target)
    return {"demo": str(target), "readme": str(target / "README.md"), "today": today.isoformat(),
            "counts": {"notes": 40, "reminders": 30, "calendar": events, "mail": 120, "messages": 9, "conversations": 8}}


def run_demo(target_dir, *, today=None, time_zone="America/Chicago") -> dict:
    """Public CLI integration entry point."""
    return build_demo(target_dir, today=today, time_zone=time_zone)
