"""Read-only optional metadata for fields EventKit does not expose.

Schema relationships cross-checked against RemCTL and the local CoreData model.
No store selection heuristic: join each requested EventKit UUID across all stores.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from .common import ToolError

STORE = Path.home() / "Library/Group Containers/group.com.apple.reminders/Container_v1/Stores"


def readable(store=STORE):
    """Whether this process may list the native store; it answers to the launching app."""
    try:
        return any(p.name.startswith("Data-") and p.suffix == ".sqlite" for p in store.iterdir())
    except OSError:
        return False


def columns(db, name):
    return {r[1] for r in db.execute(f"PRAGMA table_info({name})")}


def resolve_image(store, sha):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{128}", sha):
        return None
    root = store.parent / "Files"
    if not root.exists():
        return None
    for account in root.iterdir():
        directory = account / "Attachments"
        if not account.name.startswith("Account-") or not directory.is_dir():
            continue
        for candidate in directory.glob(sha + ".*"):
            if candidate.is_symlink() or not candidate.is_file() or not candidate.resolve().is_relative_to(root.resolve()):
                continue
            h = hashlib.sha512()
            with candidate.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
            if h.hexdigest().lower() == sha.lower():
                return candidate
    return None


def sections(db, list_pk, reminder_id):
    required = {"ZMEMBERSHIPSOFREMINDERSINSECTIONSASDATA"}
    if not required <= columns(db, "ZREMCDBASELIST"):
        return None
    row = db.execute("SELECT ZMEMBERSHIPSOFREMINDERSINSECTIONSASDATA FROM ZREMCDBASELIST WHERE Z_PK=?", (list_pk,)).fetchone()
    if not row or not row[0]:
        return []
    membership = json.loads(row[0])
    ids = {m["groupID"] for m in membership.get("memberships", [])
           if str(m.get("memberID", "")).lower() == reminder_id and not m.get("isObsolete")}
    return [{"id": row[0], "name": row[1]} for row in db.execute(
        "SELECT ZCKIDENTIFIER,ZDISPLAYNAME FROM ZREMCDBASESECTION WHERE ZLIST=? AND COALESCE(ZMARKEDFORDELETION,0)=0", (list_pk,)) if row[0] in ids]


def alarms(db, reminder_pk):
    needed = {"ZREMINDER", "ZTRIGGER", "ZTIMEINTERVAL", "ZDATECOMPONENTSDATA", "ZTITLE", "ZLATITUDE", "ZLONGITUDE", "ZRADIUS", "ZADDRESS", "ZPROXIMITY"}
    if not needed <= columns(db, "ZREMCDOBJECT"):
        return None
    entity = db.execute("SELECT Z_ENT FROM Z_PRIMARYKEY WHERE Z_NAME='REMCDAlarm'").fetchone()
    if not entity:
        return None
    rows = db.execute("SELECT t.ZTIMEINTERVAL,t.ZDATECOMPONENTSDATA,t.ZTITLE,t.ZLATITUDE,t.ZLONGITUDE,t.ZRADIUS,t.ZADDRESS,t.ZPROXIMITY FROM ZREMCDOBJECT a LEFT JOIN ZREMCDOBJECT t ON t.Z_PK=a.ZTRIGGER WHERE a.ZREMINDER=? AND a.Z_ENT=? AND COALESCE(a.ZMARKEDFORDELETION,0)=0 AND (t.Z_PK IS NULL OR COALESCE(t.ZMARKEDFORDELETION,0)=0)", (reminder_pk, entity[0]))
    keys = ["time_interval", "date_components", "location_title", "latitude", "longitude", "radius", "address", "proximity"]
    result = []
    for row in rows:
        item = dict(zip(keys, row))
        if item["date_components"]:
            item["date_components"] = json.loads(item["date_components"])
        result.append(item)
    return result


def enrich(records, store=STORE):
    requested = {r["source_id"].lower(): r for r in records}
    matched = set()
    if not records:
        return
    try:
        # iterdir preserves permission errors; glob alone can hide them as an empty match.
        paths = [p for p in store.iterdir() if p.name.startswith("Data-") and p.suffix == ".sqlite"]
        if not paths:
            raise ToolError("Reminders rich store is missing")
        for path in paths:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            db.row_factory = sqlite3.Row
            try:
                required = {"Z_PK", "ZCKIDENTIFIER", "ZMARKEDFORDELETION", "ZPARENTREMINDER", "ZFLAGGED", "ZICSURL", "ZLIST"}
                if not required <= columns(db, "ZREMCDREMINDER"):
                    raise ToolError("Unsupported Reminders schema")
                db.execute("BEGIN")
                # Restrict content in SQL, including current list membership, in one snapshot.
                # Filtering a broad content query afterward would already read excluded URLs.
                selected_rows = []
                for rid, record in requested.items():
                    lid = record.get("properties", {}).get("listID")
                    if not isinstance(lid, str) or not lid:
                        raise ToolError("Missing Reminders list identity")
                    selected_rows.extend(db.execute(
                        "SELECT r.Z_PK,r.ZCKIDENTIFIER,r.ZPARENTREMINDER,r.ZFLAGGED,r.ZICSURL,r.ZLIST "
                        "FROM ZREMCDREMINDER r JOIN ZREMCDBASELIST l ON l.Z_PK=r.ZLIST "
                        "WHERE lower(r.ZCKIDENTIFIER)=? AND lower(l.ZCKIDENTIFIER)=? "
                        "AND COALESCE(r.ZMARKEDFORDELETION,0)=0 AND COALESCE(l.ZMARKEDFORDELETION,0)=0",
                        (rid, lid.lower())).fetchall())
                for row in selected_rows:
                    rid = row["ZCKIDENTIFIER"].lower()
                    if rid in matched:
                        raise ToolError("Reminder identity appears in multiple stores")
                    matched.add(rid)
                    record = requested[rid]
                    pk = row["Z_PK"]
                    parent = db.execute("SELECT ZCKIDENTIFIER FROM ZREMCDREMINDER WHERE Z_PK=?", (row["ZPARENTREMINDER"],)).fetchone()
                    record["rich"] = {"flagged": bool(row["ZFLAGGED"]), "url": row["ZICSURL"],
                                      "parent_id": parent[0] if parent else None}
                    c = columns(db, "ZREMCDOBJECT")
                    needed = {"ZREMINDER2", "ZFILENAME", "ZUTI", "ZSHA512SUM", "ZMARKEDFORDELETION", "ZCKIDENTIFIER", "ZURL"}
                    if not needed <= c:
                        raise ToolError("Unsupported attachment schema")
                    record["rich"]["links"] = [x[0] for x in db.execute("SELECT ZURL FROM ZREMCDOBJECT WHERE ZREMINDER2=? AND ZURL IS NOT NULL AND COALESCE(ZMARKEDFORDELETION,0)=0", (pk,))]
                    if {"ZHASHTAGLABEL", "ZREMINDER3"} <= c and "ZNAME" in columns(db, "ZREMCDHASHTAGLABEL"):
                        record["rich"]["tags"] = [x[0] for x in db.execute("SELECT h.ZNAME FROM ZREMCDOBJECT o JOIN ZREMCDHASHTAGLABEL h ON h.Z_PK=o.ZHASHTAGLABEL WHERE o.ZREMINDER3=? AND COALESCE(o.ZMARKEDFORDELETION,0)=0", (pk,))]
                    else:
                        record["coverage"]["native_tags"] = "unsupported-schema"
                    for attachment in db.execute("SELECT ZCKIDENTIFIER,ZFILENAME,ZUTI,ZSHA512SUM FROM ZREMCDOBJECT WHERE ZREMINDER2=? AND ZFILENAME IS NOT NULL AND COALESCE(ZMARKEDFORDELETION,0)=0", (pk,)):
                        file = resolve_image(store, attachment["ZSHA512SUM"])
                        record["attachments"].append({"id": attachment["ZCKIDENTIFIER"], "name": attachment["ZFILENAME"],
                            "uti": attachment["ZUTI"], "sha512": attachment["ZSHA512SUM"],
                            "status": "local-reference" if file else "unavailable-locally",
                            "screening": "not-performed", "_local_path": str(file) if file else None})
                    record["coverage"]["rich"] = "read-only-coredata"
                    for field, read in [("sections", lambda: sections(db, row["ZLIST"], rid)),
                                        ("alarms", lambda: alarms(db, pk))]:
                        try:
                            value = read()
                        except (sqlite3.Error, ValueError, TypeError, KeyError):
                            value = None
                        if value is None:
                            record["coverage"][field] = "unsupported-schema"
                        else:
                            record["rich"][field] = value
            finally:
                db.close()
        for rid, record in requested.items():
            if rid not in matched:
                record["coverage"]["rich"] = "unmatched-source-id"
    except (OSError, sqlite3.Error, ToolError):
        # Keep working EventKit data, but never present failed rich fields as absent.
        for record in records:
            record.pop("rich", None)
            record["attachments"] = []
            record["coverage"]["rich"] = "unavailable-permission-or-schema"
