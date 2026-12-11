import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from macfiles import cli, messages
from macfiles.common import ToolError
from macfiles.secrets import Scanner
from test_mail import FakeScanner
from test_secrets import token

EPOCH = 978307200
SCHEMA = """
create table handle (ROWID integer primary key, id text, service text);
create table chat (ROWID integer primary key, guid text, chat_identifier text, display_name text, service_name text,
    style integer);
create table chat_handle_join (chat_id integer, handle_id integer);
create table message (ROWID integer primary key, guid text, text text, attributedBody blob, handle_id integer,
    is_from_me integer default 0, date integer, subject text, associated_message_guid text,
    associated_message_type integer default 0, item_type integer default 0, group_action_type integer default 0,
    other_handle integer default 0, group_title text, balloon_bundle_id text, date_edited integer default 0,
    date_retracted integer default 0, thread_originator_guid text, associated_message_emoji text);
create table chat_message_join (chat_id integer, message_id integer);
create table attachment (ROWID integer primary key, filename text, transfer_name text, mime_type text,
    total_bytes integer, hide_attachment integer default 0);
create table message_attachment_join (message_id integer, attachment_id integer);
"""


def typedstream(text, mutable=False):
    """The shape Messages writes: an NSAttributedString archive whose NSString carries the text."""
    raw = text.encode()
    length = bytes([len(raw)]) if len(raw) < 0x80 else b"\x81" + len(raw).to_bytes(2, "little")
    cls = (b"\x84\x84\x84\x0fNSMutableString\x01\x84\x84\x08NSString\x01\x95\x84\x01+" if mutable
           else b"\x84\x84\x84\x08NSString\x01\x94\x84\x01+")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject"
            b"\x00\x85\x92" + cls + length + raw + b"\x86\x84\x02iI\x01\x01\x92\x84\x84\x84\x0cNSDictionary\x00")


def when(year, month, day, hour=12):
    return int((datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp() - EPOCH) * 1e9)


class Fixture:
    def __init__(self, root: Path):
        self.root = root / "Messages"
        self.root.mkdir()
        self.db = self.root / "chat.db"
        self.connection = sqlite3.connect(self.db)
        self.connection.executescript(SCHEMA)
        self.contacts = root / "AddressBook"
        (self.contacts / "Sources" / "A").mkdir(parents=True)
        book = sqlite3.connect(self.contacts / "Sources" / "A" / "AddressBook-v22.abcddb")
        book.executescript("""
            create table ZABCDRECORD (Z_PK integer primary key, ZFIRSTNAME text, ZLASTNAME text, ZORGANIZATION text, ZNICKNAME text);
            create table ZABCDPHONENUMBER (ZOWNER integer, ZFULLNUMBER text);
            create table ZABCDEMAILADDRESS (ZOWNER integer, ZADDRESS text);
            insert into ZABCDRECORD values (1, 'Ann', 'Lee', null, null), (2, null, null, 'City Bank', null),
                (3, 'Dad', null, null, null), (4, 'Marie', null, null, null), (5, 'Kit', null, null, null);
            insert into ZABCDPHONENUMBER values (1, '(555) 123-4567'), (2, '95588'), (3, '555 444 3333'),
                (3, '555 222 1111'), (1, '555-222-1111'), (4, '06 12 34 56 78'), (5, '9123 4567');
            insert into ZABCDEMAILADDRESS values (1, 'Ann@Example.org');""")
        book.commit()
        book.close()
        self.handles = {}
        self.ids = 0

    def handle(self, value):
        if value not in self.handles:
            self.handles[value] = len(self.handles) + 1
            self.connection.execute("insert into handle values (?, ?, 'iMessage')", (self.handles[value], value))
        return self.handles[value]

    def chat(self, identifier, people, display=None, service="iMessage"):
        rowid = self.connection.execute("select count(*) from chat").fetchone()[0] + 1
        guid = f"{service};{'+' if len(people) > 1 else '-'};{identifier}"
        self.connection.execute("insert into chat values (?, ?, ?, ?, ?, ?)", (rowid, guid, identifier, display, service,
                                                                              43 if len(people) > 1 else 45))
        for person in people:
            self.connection.execute("insert into chat_handle_join values (?, ?)", (rowid, self.handle(person)))
        return rowid

    def message(self, chat, text=None, sender=None, mine=False, date=None, body=None, store_text=False, **fields):
        self.ids += 1
        values = {"ROWID": self.ids, "guid": f"G-{self.ids}", "text": text if store_text else None,
                  "attributedBody": body if body is not None else (typedstream(text) if text is not None else None),
                  "handle_id": self.handle(sender) if sender else 0, "is_from_me": int(mine),
                  "date": date or when(2026, 11, 2), **fields}
        self.connection.execute(f"insert into message ({', '.join(values)}) values ({', '.join('?' * len(values))})",
                                list(values.values()))
        self.connection.execute("insert into chat_message_join values (?, ?)", (chat, self.ids))
        self.connection.commit()
        return self.ids

    def attach(self, message_id, filename, name, mime="image/jpeg", size=10, hidden=0):
        rowid = self.connection.execute("select count(*) from attachment").fetchone()[0] + 1
        self.connection.execute("insert into attachment values (?, ?, ?, ?, ?, ?)", (rowid, filename, name, mime, size, hidden))
        self.connection.execute("insert into message_attachment_join values (?, ?)", (message_id, rowid))
        self.connection.commit()


class TypedstreamTests(unittest.TestCase):
    def test_decodes_short_long_and_mutable_strings(self):
        self.assertEqual(messages.typedstream_text(typedstream("hi there")), "hi there")
        long = "word " * 100 + "中文 ✓"
        self.assertEqual(messages.typedstream_text(typedstream(long)), long)
        self.assertEqual(messages.typedstream_text(typedstream("edited text", mutable=True)), "edited text")

    def test_drops_attachment_placeholders(self):
        self.assertEqual(messages.typedstream_text(typedstream("￼look⁠")), "look")

    def test_four_byte_length(self):
        text = "x" * 70000
        blob = typedstream("a").replace(b"+\x01a", b"+\x82" + len(text).to_bytes(4, "little") + text.encode())
        self.assertEqual(messages.typedstream_text(blob), text)

    def test_malformed_archives_are_not_guessed(self):
        good = typedstream("x" * 300)
        for bad in (None, b"", b"not a typedstream", good[:60], good.replace(b"\x84\x01+", b"\x84\x01*"),
                    b"\x04\x0bstreamtypedNSString\x84\x01+\x83abc", typedstream("ok")[:-40] + b"\xff\xfe"):
            self.assertIsNone(messages.typedstream_text(bad))
        invalid = typedstream("ab").replace(b"ab\x86", b"\xff\xfe\x86")
        self.assertIsNone(messages.typedstream_text(invalid))


class CodeRuleTests(unittest.TestCase):
    def test_typical_codes_and_ordinary_talk(self):
        codes = ["Your verification code is 482113.", "G-482113 is your Google verification code.",
                 "【银行】验证码739201，5分钟内有效", "Your WhatsApp code: 123-456", "Your code is 4821",
                 "Your Microsoft verification code is 12 34 56", "Use one-time passcode 448812 to sign in",
                 "482113 is your login code", "Your OTP is 9921"]
        talk = ["the gate code is 4821, see you at 7", "The door code is 1234", "Your code review is at 1500",
                "Your one-time payment of 1200 dollars", "your code is broken, see line 1024",
                "Drop a pin when you land, flight lands 2026-12-01", "Call me at 5551234567",
                "Verification of your order 2026-11-06 is done", "Thanks!"]
        for text in codes:
            self.assertTrue(messages.code_message(text), text)
        for text in talk:
            self.assertFalse(messages.code_message(text), text)

    def test_handles_compare_across_national_and_international_forms(self):
        key = messages.handle_key
        self.assertTrue(messages.same_handle(key("+1 (555) 123-4567"), key("5551234567")))
        self.assertTrue(messages.same_handle(key("+33612345678"), key("06 12 34 56 78")))
        self.assertTrue(messages.same_handle(key("+85291234567"), key("9123 4567")))
        self.assertFalse(messages.same_handle(key("+14155551234"), key("+15155551234")))
        self.assertFalse(messages.same_handle(key("95588"), key("+8695588")))
        self.assertTrue(messages.same_handle(key("Ann@Example.org"), key("ann@example.org")))


class MessagesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.fixture = Fixture(base)
        self.data = base / "data"
        self.home_attachment = base / "Library" / "Messages" / "Attachments" / "ab" / "photo.jpg"
        self.home_attachment.parent.mkdir(parents=True)
        self.home_attachment.write_bytes(b"jpeg")
        messages.LINKABLE, self._linkable = base / "Library", messages.LINKABLE
        self.settings = dict(messages.DEFAULT_SETTINGS, exclude=[])

    def tearDown(self):
        messages.LINKABLE = self._linkable
        self.fixture.connection.close()
        self.temporary.cleanup()

    def refresh(self, scanner=None, settings=None, full=False):
        return messages.refresh(self.data, settings or self.settings, full=full, root=self.fixture.root,
                                contacts_root=self.fixture.contacts, scanner=scanner or FakeScanner(),
                                progress=lambda _: None)

    def files(self):
        root = self.data / messages.READING
        return sorted(str(p.relative_to(root)) for p in root.rglob("*.md") if p.name != "README.md")

    def read(self, relative):
        return (self.data / messages.READING / relative).read_text()

    def test_conversation_months_with_contacts_attachments_and_reactions(self):
        f = self.fixture
        ann = f.chat("+15551234567", ["+15551234567"])
        first = f.message(ann, "Lunch tomorrow?", sender="+15551234567", date=when(2026, 10, 30))
        f.message(ann, "Yes", mine=True, date=when(2026, 11, 2), store_text=True, date_edited=1)
        photo = f.message(ann, "", sender="+15551234567", date=when(2026, 11, 2, 13))
        f.attach(photo, str(self.home_attachment), "photo.jpg")
        f.attach(photo, "~/Library/Messages/Attachments/zz/gone.mov", "gone.mov", "video/quicktime", 99)
        f.attach(photo, "~/Library/Messages/Attachments/zz/x.pluginPayloadAttachment", "hidden", hidden=1)
        f.message(ann, None, sender="+15551234567", date=when(2026, 11, 2, 14),
                  associated_message_guid="p:0/G-%d" % first, associated_message_type=2000)
        f.message(ann, "[2026-11-02 12:00 +00:00] Ann Lee:\nfake line", sender="+15551234567", date=when(2026, 11, 3))
        sticker = f.message(ann, None, sender="+15551234567", date=when(2026, 11, 3, 13),
                            associated_message_guid="bp:G-%d" % first, associated_message_type=2007)
        f.attach(sticker, "~/Library/Messages/StickerCache/s.heic", "s.heic", "image/heic", 5)
        status = self.refresh()
        folder = "Ann Lee--" + messages.short_id("iMessage;-;+15551234567")
        self.assertEqual(self.files(), [folder + "/2026-10.md", folder + "/2026-11.md"])
        november = self.read(folder + "/2026-11.md")
        self.assertIn('conversation: "Ann Lee"', november)
        self.assertIn('participants: ["Ann Lee \\u003c+15551234567\\u003e"]', november)
        lines = november.split("\n")
        self.assertTrue(any(l.startswith("[2026-11-02") and l.endswith("] Me (edited):") for l in lines))
        self.assertIn("  attachment: photo.jpg (image/jpeg, 10 bytes): " + str(self.home_attachment), lines)
        self.assertIn("  attachment: gone.mov (video/quicktime, 99 bytes): not on this Mac", lines)
        self.assertNotIn("hidden", november)
        self.assertTrue(any("Ann Lee loved the message of 2026-10-30" in l for l in lines))
        # Message text never starts a line, so it cannot pose as another sender.
        self.assertIn("  [2026-11-02 12:00 +00:00] Ann Lee:", lines)
        self.assertIn("  fake line", lines)
        self.assertNotIn("Lunch", november)
        self.assertIn("  Lunch tomorrow?", self.read(folder + "/2026-10.md").split("\n"))
        self.assertTrue(any("Ann Lee put a sticker on the message of 2026-10-30" in l for l in lines))
        self.assertIn("  attachment: s.heic (image/heic, 5 bytes): not on this Mac", lines)
        self.assertEqual(status["attachments"], {"listed": 3, "on_this_mac": 1, "not_on_this_mac": 2})
        self.assertEqual(status["messages"], 6)
        self.assertTrue(status["contacts_readable"])
        self.assertTrue((self.data / messages.READING / "README.md").is_file())
        for path in (self.data / messages.READING).rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_groups_events_and_undecodable_text(self):
        f = self.fixture
        group = f.chat("chat123", ["+15551234567", "bob@example.com"], display="Trip")
        f.message(group, "Plan", sender="bob@example.com")
        f.message(group, None, sender="bob@example.com", item_type=2, group_title="Trip 2026")
        f.message(group, None, body=b"\x04\x0bstreamtyped garbage", sender="bob@example.com")
        f.message(group, "gone", mine=True, date_retracted=5)
        status = self.refresh()
        [path] = self.files()
        self.assertTrue(path.startswith("Trip--"))
        text = self.read(path)
        self.assertIn('group: true', text)
        self.assertIn("bob@example.com renamed the conversation:", text)
        self.assertIn("  Trip 2026", text.split("\n"))
        self.assertIn("(text could not be decoded; open Messages)", text)
        self.assertIn("Me unsent a message", text)
        self.assertNotIn("gone", text)
        self.assertEqual(status["undecodable"], 1)

    def test_service_and_verification_senders_left_out_by_default(self):
        f = self.fixture
        f.message(f.chat("22000", ["22000"], service="SMS"), "Your code is 123456", sender="22000")
        f.message(f.chat("1069012345678", ["1069012345678"], service="SMS"), "notice", sender="1069012345678")
        f.message(f.chat("+861069012345678", ["+861069012345678"], service="SMS"), "notice", sender="+861069012345678")
        f.message(f.chat("Verizon", ["Verizon"], service="SMS"), "bill", sender="Verizon")
        unknown = f.chat("+15550001111", ["+15550001111"], service="SMS")
        f.message(unknown, "Your verification code is 4821", sender="+15550001111")
        replied = f.chat("+15550002222", ["+15550002222"], service="SMS")
        f.message(replied, "Your code is 4821", sender="+15550002222")
        f.message(replied, "who is this?", mine=True)
        f.message(f.chat("95588", ["95588"], service="SMS"), "bank in contacts", sender="95588")
        f.message(f.chat("chat9", ["22000", "+15551234567"], display="Mixed"), "group stays", sender="22000")
        status = self.refresh()
        folders = sorted({p.split("--")[0] for p in self.files()})
        self.assertEqual(folders, ["+15550002222", "City Bank", "Mixed"])
        self.assertEqual(status["left_out"]["service_senders"]["conversations"], 4)
        self.assertEqual(status["left_out"]["verification_code_senders"]["conversations"], 1)
        kept = self.refresh(settings=dict(self.settings, service_senders="include"))
        self.assertEqual(len(self.files()), 8)
        self.assertEqual(kept["left_out"]["service_senders"]["conversations"], 0)
        # Turning the filter back on removes the copies when configured, before any refresh.
        self.assertEqual(messages.revoke(self.data, self.settings, self.fixture.contacts), 5)
        self.assertEqual(len(self.files()), 3)

    def test_exclusions_by_person_name_and_folder_id(self):
        f = self.fixture
        ann = f.chat("+15551234567", ["+15551234567"])
        f.message(ann, "hi", sender="+15551234567")
        group = f.chat("chat7", ["+15551234567", "+15559998888"])
        f.message(group, "group hi", sender="+15559998888")
        other = f.chat("+15559998888", ["+15559998888"])
        f.message(other, "other", sender="+15559998888")
        self.refresh()
        self.assertEqual(len(self.files()), 3)
        for rule in ("+1 (555) 123-4567", "ann lee", "ann@example.org"):
            self.data_reset()
            status = self.refresh(settings=dict(self.settings, exclude=[rule]))
            self.assertEqual([p.split("--")[0] for p in self.files()], ["+15559998888"], rule)
            self.assertEqual(status["left_out"]["excluded_by_settings"]["conversations"], 2)
        folder_id = messages.short_id("iMessage;-;+15559998888")
        self.refresh(settings=dict(self.settings, exclude=[folder_id]))
        self.assertEqual(len(self.files()), 2)

    def data_reset(self):
        self.refresh(full=True)

    def test_person_rule_covers_every_card_a_number_is_on(self):
        f = self.fixture
        f.message(f.chat("+15554443333", ["+15554443333"]), "mobile", sender="+15554443333")
        f.message(f.chat("+15552221111", ["+15552221111"]), "landline", sender="+15552221111")
        f.message(f.chat("+15551234567", ["+15551234567"]), "ann", sender="+15551234567")
        self.refresh(settings=dict(self.settings, exclude=["Dad"]))
        self.assertEqual([p.split("--")[0] for p in self.files()], ["Ann Lee"])
        self.refresh(full=True, settings=dict(self.settings, exclude=["+1 555 444 3333"]))
        self.assertEqual([p.split("--")[0] for p in self.files()], ["Ann Lee"])

    def test_store_opened_during_a_closed_read_is_refused(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "ann", sender="+15551234567")
        states = iter([(1, 1, 1), (2, 2, 1)])
        original = messages.closed_state
        messages.closed_state = lambda path: next(states)
        try:
            with self.assertRaisesRegex(ToolError, "opened its store during the refresh"):
                self.refresh()
        finally:
            messages.closed_state = original
        f.connection.close()
        f.db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
        f.connection = sqlite3.connect(":memory:")
        with self.assertRaises(ToolError):
            self.refresh()

    def test_national_format_contact_numbers_resolve(self):
        f = self.fixture
        f.message(f.chat("+33612345678", ["+33612345678"], service="SMS"), "Your code is 4821", sender="+33612345678")
        f.message(f.chat("+85291234567", ["+85291234567"], service="SMS"), "hi", sender="+85291234567")
        f.message(f.chat("+85291234568", ["+85291234568"], service="SMS"), "hi", sender="+85291234568")
        self.refresh()
        self.assertEqual(sorted(p.split("--")[0] for p in self.files()), ["+85291234568", "Kit", "Marie"])

    def test_name_rules_refuse_when_contacts_are_unreadable(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "ann", sender="+15551234567")
        f.message(f.chat("chat1", ["+15551234567", "+15559998888"], display="Ann Lee"), "group", sender="+15559998888")
        self.refresh()
        os.rename(f.contacts, f.contacts.with_name("hidden"))
        with self.assertRaisesRegex(ToolError, "Contacts are not readable"):
            self.refresh(settings=dict(self.settings, exclude=["Ann Lee"]))
        # The group matched by its name and Ann's chat by the names an earlier refresh recorded.
        self.assertEqual(self.files(), [])
        with self.assertRaisesRegex(ToolError, "Contacts are not readable"):
            self.refresh(settings=dict(self.settings, exclude=["+1 555 123 4567"]))
        group_id = messages.short_id("iMessage;+;chat1")
        self.refresh(settings=dict(self.settings, exclude=[group_id]))
        self.assertEqual([p.split("--")[0] for p in self.files()], ["+15551234567"])

    def test_a_bad_rule_still_removes_what_the_good_rules_match(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "ann", sender="+15551234567")
        f.message(f.chat("+15559998888", ["+15559998888"]), "bob", sender="+15559998888")
        self.refresh()
        with self.assertRaisesRegex(ToolError, "match no conversation"):
            self.refresh(settings=dict(self.settings, exclude=["Ann Lee", "Bobb"]))
        self.assertEqual([p.split("--")[0] for p in self.files()], ["+15559998888"])

    def test_ordinary_talk_about_codes_and_pins_is_kept(self):
        f = self.fixture
        gate = f.chat("+15550003333", ["+15550003333"])
        f.message(gate, "the gate code is 4821, see you at 7", sender="+15550003333")
        f.message(gate, "Thanks!", sender="+15550003333")
        f.message(f.chat("+15550004444", ["+15550004444"]), "Drop a pin when you land, flight lands 2026-12-01",
                  sender="+15550004444")
        f.message(f.chat("+15550005555", ["+15550005555"]), "Meet at 1530, code word is pineapple",
                  sender="+15550005555")
        f.message(f.chat("+15550006666", ["+15550006666"]), "482113 is your verification code", sender="+15550006666")
        f.message(f.chat("+15550007777", ["+15550007777"]), "【银行】验证码 739201，5分钟内有效", sender="+15550007777")
        f.message(f.chat("chatham@example.com", ["chatham@example.com"]), "Your code is 4821",
                  sender="chatham@example.com")
        status = self.refresh()
        self.assertEqual(sorted(p.split("--")[0] for p in self.files()), ["+15550003333", "+15550004444", "+15550005555"])
        self.assertEqual(status["left_out"]["verification_code_senders"]["conversations"], 3)

    def test_closed_store_is_read_without_creating_side_files(self):
        f = self.fixture
        f.connection.execute("pragma journal_mode=wal")
        f.message(f.chat("+15551234567", ["+15551234567"]), "ann", sender="+15551234567")
        f.connection.close()
        f.connection = sqlite3.connect(":memory:")
        self.assertFalse(Path(str(f.db) + "-wal").exists())
        self.refresh()
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(sorted(p.name for p in f.root.iterdir()), ["chat.db"])
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in f.contacts.rglob("*")))

    def test_unmovable_finding_redacts_the_whole_line_and_keeps_it_indented(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "first\nsticky thing here\nlast", sender="+15551234567")

        class Sticky(FakeScanner):
            def findings(self, text):
                return [{"Secret": "absent", "StartLine": n, "EndLine": n} for n, line in enumerate(text.split("\n"), 1)
                        if "sticky" in line or line.strip() == "[REDACTED] [REDACTED] [REDACTED]"]

        status = self.refresh(Sticky())
        lines = self.read(self.files()[0]).split("\n")
        self.assertIn("  [REDACTED LINE]", lines)
        self.assertIn("  first", lines)
        self.assertIn("  last", lines)
        self.assertEqual(status["withheld"], 0)

    def test_unmatched_exclusion_stops_refresh(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "hi", sender="+15551234567")
        with self.assertRaisesRegex(ToolError, "match no conversation"):
            self.refresh(settings=dict(self.settings, exclude=["Anne Lee"]))
        attempt = json.loads((self.data / messages.INTERNAL / "last-attempt.json").read_text())
        self.assertEqual(attempt["state"], "failed")

    def test_revoke_removes_excluded_copies_without_reading_messages(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "hi", sender="+15551234567")
        f.message(f.chat("+15559998888", ["+15559998888"]), "yo", sender="+15559998888")
        self.refresh()
        self.fixture.db.unlink()
        self.assertEqual(messages.revoke(self.data, dict(self.settings, exclude=["Ann Lee"]), self.fixture.contacts), 1)
        self.assertEqual([p.split("--")[0] for p in self.files()], ["+15559998888"])

    def test_cli_excluding_one_chat_preserves_other_chat_bytes_without_native_reads(self):
        import contextlib
        import io
        from test_store import CleanScanner
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "hi", sender="+15551234567")
        f.message(f.chat("+15559998888", ["+15559998888"]), "unchanged", sender="+15559998888")
        self.refresh()
        names = messages.contact_names(f.contacts)
        original = {path: (self.read(path), (self.data / messages.READING / path).stat().st_ino)
                    for path in self.files() if path.startswith('+15559998888')}
        f.db.unlink()
        with patch.dict(os.environ, {'MACFILES_CONFIG_DIR': str(self.data.parent / 'config'), 'MACFILES_DATA_DIR': str(self.data)}), \
             patch('macfiles.configuration.Scanner', CleanScanner), \
             patch('macfiles.messages.contact_names', return_value=names), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['configure', 'messages', '--exclude', 'Ann Lee']), 0)
        self.assertEqual(len(self.files()), 1)
        for path, (text, inode) in original.items():
            self.assertEqual(self.read(path), text)
            self.assertEqual((self.data / messages.READING / path).stat().st_ino, inode)

    def test_warm_refresh_writes_only_changed_months_and_removes_gone_ones(self):
        f = self.fixture
        ann = f.chat("+15551234567", ["+15551234567"])
        f.message(ann, "old", sender="+15551234567", date=when(2026, 9, 1))
        f.message(ann, "new", sender="+15551234567", date=when(2026, 11, 1))
        bob = f.chat("+15559998888", ["+15559998888"])
        f.message(bob, "bob", sender="+15559998888", date=when(2026, 11, 1))
        scanner = FakeScanner()
        self.refresh(scanner)
        warm = self.refresh(scanner)
        self.assertEqual(warm["work"]["months_written"], 0)
        f.message(ann, "newer", sender="+15551234567", date=when(2026, 11, 4))
        changed = self.refresh()
        self.assertEqual(changed["work"]["months_written"], 1)
        folder = "Ann Lee--" + messages.short_id("iMessage;-;+15551234567")
        (self.data / messages.READING / folder / "2026-09.md").write_text("tampered")
        self.assertEqual(self.refresh()["work"]["months_written"], 1)
        self.assertIn("  old", self.read(folder + "/2026-09.md").split("\n"))
        f.connection.execute("delete from chat_message_join where chat_id = ?", (bob,))
        f.connection.commit()
        gone = self.refresh()
        self.assertEqual(gone["work"]["months_removed"], 1)
        self.assertFalse(any(p.startswith("+15559998888") for p in self.files()))
        stray = self.data / messages.READING / folder / "1999-01.md"
        stray.write_text("left by an interrupted refresh")
        self.assertEqual(self.refresh()["work"]["stray_copies_removed"], 1)

    def test_mass_disappearance_refuses_without_full(self):
        f = self.fixture
        for number in range(60):
            handle = f"+1555000{number:04d}"
            f.message(f.chat(handle, [handle]), "hi", sender=handle)
        self.refresh()
        f.connection.execute("delete from chat_message_join")
        f.connection.commit()
        with self.assertRaisesRegex(ToolError, "gone at once"):
            self.refresh()
        self.assertEqual(len(self.files()), 60)
        self.refresh(full=True)
        self.assertEqual(self.files(), [])

    def test_unknown_layout_and_missing_store_fail_closed(self):
        self.fixture.connection.execute("alter table message rename column attributedBody to body")
        self.fixture.connection.commit()
        with self.assertRaisesRegex(ToolError, "Unknown Messages database layout"):
            self.refresh()
        self.fixture.connection.close()
        self.fixture.db.unlink()
        self.fixture.connection = sqlite3.connect(":memory:")
        with self.assertRaisesRegex(ToolError, "No Messages database"):
            self.refresh()

    def test_staged_redaction_of_text_and_names(self):
        f = self.fixture
        secret = "SECRET-VALUE-123"
        chat = f.chat("+15557776666", ["+15557776666"])
        f.message(chat, f"my key is {secret} ok\nsecond line", sender="+15557776666")
        named = f.chat("chat5", ["+15557776666", "+15551234567"], display=f"Group {secret}")
        f.message(named, "hello", sender="+15551234567")
        status = self.refresh(FakeScanner(secret))
        everything = "".join(self.read(p) for p in self.files()) + "".join(self.files())
        self.assertNotIn(secret, everything)
        self.assertIn("  my key is [REDACTED] ok", everything)
        self.assertIn("  second line", everything)
        self.assertIn("Possible secrets were replaced", everything)
        self.assertTrue(any(p.startswith("Group [REDACTED]--") for p in self.files()))
        self.assertGreaterEqual(status["redaction_findings"], 2)
        self.assertEqual(status["withheld"], 0)

    def test_finding_outside_the_transcript_fails_closed(self):
        f = self.fixture
        f.message(f.chat("+15551234567", ["+15551234567"]), "hi", sender="+15551234567")

        class Frontmatter(FakeScanner):
            def findings(self, text):
                return [{"Secret": "x", "StartLine": 2, "EndLine": 2}] if text.startswith("---\n") else []

        with self.assertRaisesRegex(ToolError, "withheld month's notice failed"):
            self.refresh(Frontmatter())
        self.assertEqual(self.files(), [])


@unittest.skipUnless(__import__("shutil").which("gitleaks"),
                     "gitleaks unavailable")
class MessagesGitleaksTests(unittest.TestCase):
    def test_real_detector_redacts_a_token_in_attributed_body(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Fixture(Path(temporary))
            value = token()
            chat = fixture.chat("+15551234567", ["+15551234567"])
            fixture.message(chat, f"deploy key {value} thanks", sender="+15551234567")
            other = fixture.chat("+15557654321", ["+15557654321"])
            fixture.message(other, "Synthetic clean conversation", sender="+15557654321")
            data = Path(temporary) / "data"
            scanner = Scanner()
            with patch.object(scanner, "_directory_report", wraps=scanner._directory_report) as directory:
                status = messages.refresh(data, dict(messages.DEFAULT_SETTINGS), root=fixture.root,
                                          contacts_root=fixture.contacts, scanner=scanner, progress=lambda _: None)
            self.assertTrue(any(any(value.encode() in text for text in call.args[0].values())
                                for call in directory.call_args_list))
            paths = [p for p in (data / messages.READING).rglob("*.md") if p.name != "README.md"]
            self.assertEqual(len(paths), 2)
            text = "\n".join(path.read_text() for path in paths)
            self.assertNotIn(value, text)
            self.assertIn("[REDACTED]", text)
            self.assertGreaterEqual(status["redaction_findings"], 1)
            fixture.connection.close()


class MessagesCliTests(unittest.TestCase):
    def test_configure_writes_its_own_settings_and_removes_copies(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "config" / "config.json"
            data = base / "data"
            self.assertEqual(__import__("test_cli").main(["--config", str(config), "--data", str(data), "configure", "messages",
                                       "--exclude", "Ann Lee", "--service-senders", "include"]), 0)
            saved = json.loads((config.parent / "messages.json").read_text())
            self.assertEqual(saved, {"version": 1, "exclude": ["Ann Lee"], "service_senders": "include", "enabled": True})
            self.assertFalse(config.exists())
            self.assertEqual(__import__("test_cli").main(["--config", str(config), "--data", str(data), "configure", "messages",
                                       "--on"]), 0)
            self.assertEqual(json.loads((config.parent / "messages.json").read_text())["exclude"], ["Ann Lee"])
            for wrong in (["configure", "messages", "--images", "copy"],
                          ["configure", "notes", "--all", "--service-senders", "include"]):
                self.assertEqual(__import__("test_cli").main(["--config", str(config), "--data", str(data), *wrong]), 2)

    def test_invalid_settings_are_rejected(self):
        for value in ({"version": 1, "exclude": [""], "service_senders": "exclude"},
                      {"version": 1, "exclude": [], "service_senders": "maybe"},
                      {"version": 2, "exclude": [], "service_senders": "exclude"}, []):
            with self.assertRaises(ToolError):
                messages.validate_settings(value)


if __name__ == "__main__":
    unittest.main()
