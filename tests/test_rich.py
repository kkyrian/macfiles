import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from macfiles.reminders_rich import enrich, readable, resolve_image


class ReadableTests(unittest.TestCase):
    def test_reports_only_a_listable_directory_holding_a_native_store(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Path(directory)
            self.assertFalse(readable(store / "missing"))
            self.assertFalse(readable(store))
            (store / "Data-one.sqlite-wal").touch()
            (store / "Other.sqlite").touch()
            self.assertFalse(readable(store))
            (store / "Data-one.sqlite").touch()
            self.assertTrue(readable(store))
            store.chmod(0)
            try:
                self.assertFalse(readable(store))
            finally:
                store.chmod(0o700)




class RichTests(unittest.TestCase):
    def test_missing_store_is_explicit(self):
        with tempfile.TemporaryDirectory() as d:
            r = {"source_id": "x", "attachments": [], "coverage": {}}
            enrich([r], Path(d) / "missing")
            self.assertEqual(r["coverage"]["rich"], "unavailable-permission-or-schema")

    def test_rich_content_queries_exclude_unselected_and_moved_records(self):
        for actual_list, expected_reads in ((1, [1]), (2, [])):
            with self.subTest(actual_list=actual_list), tempfile.TemporaryDirectory() as d:
                path = Path(d) / "Data-fixture.sqlite"
                with closing(sqlite3.connect(path)) as db, db:
                    db.executescript("""
                        CREATE TABLE ZREMCDBASELIST (Z_PK INTEGER PRIMARY KEY, ZCKIDENTIFIER TEXT, ZMARKEDFORDELETION INTEGER);
                        INSERT INTO ZREMCDBASELIST VALUES (1,'allowed',0),(2,'excluded',0);
                        CREATE TABLE source_rows (Z_PK INTEGER PRIMARY KEY, ZCKIDENTIFIER TEXT, ZPARENTREMINDER INTEGER,
                            ZFLAGGED INTEGER, ZICSURL TEXT, ZLIST INTEGER, ZMARKEDFORDELETION INTEGER);
                        INSERT INTO source_rows VALUES (1,'wanted',NULL,0,'synthetic-url',1,0),(2,'other',NULL,0,'excluded-url',2,0);
                        CREATE VIEW ZREMCDREMINDER AS SELECT Z_PK,ZCKIDENTIFIER,ZPARENTREMINDER,ZFLAGGED,
                            observe(Z_PK,ZICSURL) AS ZICSURL,ZLIST,ZMARKEDFORDELETION FROM source_rows;
                        CREATE TABLE ZREMCDOBJECT (ZREMINDER2 INTEGER,ZFILENAME TEXT,ZUTI TEXT,ZSHA512SUM TEXT,
                            ZMARKEDFORDELETION INTEGER,ZCKIDENTIFIER TEXT,ZURL TEXT);
                    """)
                    db.execute("UPDATE source_rows SET ZLIST=? WHERE Z_PK=1", (actual_list,))
                reads = []
                connect = sqlite3.connect
                def traced(*args, **kwargs):
                    db = connect(*args, **kwargs)
                    def observe(pk, value):
                        reads.append(pk)
                        return value
                    db.create_function("observe", 2, observe)
                    return db
                record = {"source_id": "wanted", "properties": {"listID": "allowed"}, "attachments": [], "coverage": {}}
                with patch("macfiles.reminders_rich.sqlite3.connect", side_effect=traced):
                    enrich([record], Path(d))
                self.assertEqual(reads, expected_reads)
                self.assertEqual(record["coverage"]["rich"], "read-only-coredata" if expected_reads else "unmatched-source-id")

    def test_hash_verified_resolution(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            store = root / "Stores"
            store.mkdir()
            files = root / "Files/Account-one/Attachments"
            files.mkdir(parents=True)
            blob = b"synthetic image fixture"
            sha = hashlib.sha512(blob).hexdigest()
            file = files / (sha + ".png")
            file.write_bytes(blob)
            self.assertEqual(resolve_image(store, sha), file)
            file.write_bytes(b"wrong")
            self.assertIsNone(resolve_image(store, sha))
            self.assertIsNone(resolve_image(store, "../../escape"))

    def test_symlink_not_resolved(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            files = root / "Files/Account-one/Attachments"
            files.mkdir(parents=True)
            actual = root / "elsewhere.png"
            actual.write_bytes(b"fixture")
            sha = hashlib.sha512(b"fixture").hexdigest()
            (files / (sha + ".png")).symlink_to(actual)
            self.assertIsNone(resolve_image(root / "Stores", sha))

    def test_unknown_schema_not_empty_success(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "Data-fixture.sqlite"
            with closing(sqlite3.connect(p)) as db, db:
                db.execute("CREATE TABLE future_schema (id integer)")
            before = p.read_bytes()
            r = {"source_id": "x", "attachments": [], "coverage": {}}
            enrich([r], Path(d))
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(r["coverage"]["rich"], "unavailable-permission-or-schema")
