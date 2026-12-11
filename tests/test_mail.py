import base64
import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles import mail
from macfiles.common import ToolError
from macfiles.secrets import Scanner
from macfiles.store import Store
from test_secrets import token

ACCOUNT = "11111111-2222-3333-4444-555555555555"
OTHER = "66666666-7777-8888-9999-000000000000"


class FakeScanner:
    """Flags one marker string per line, as the detector reports it; enough for batching and redaction."""
    executable = None

    def __init__(self, marker="SECRET-VALUE-123"):
        self.marker = marker
        self.calls = 0

    def findings(self, text):
        self.calls += 1
        return [{"Secret": self.marker, "StartLine": number, "EndLine": number}
                for number, line in enumerate(text.split("\n"), 1) if self.marker in line]


def emlx(message: bytes, flags=1, partial=False):
    properties = {"date-received": 1700000000} if flags is None else {"flags": flags, "date-received": 1700000000}
    trailer = plistlib.dumps(properties)
    return str(len(message)).encode() + b"\n" + message + trailer


def simple(subject="Hello", body="Plain body", msgid="m1@example.org", extra=""):
    return (f"From: Ann <ann@example.org>\r\nTo: Alex <k@example.edu>\r\nSubject: {subject}\r\n"
            f"Date: Tue, 27 Oct 2026 10:00:00 -0500\r\nMessage-ID: <{msgid}>\r\n{extra}"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n").encode()


def multipart(msgid="m2@example.org", attachment_body=b"PDFDATA", partial=False):
    boundary = "BOUND"
    att = "" if partial else "UERGREFUQQ==\r\n"
    apple = "X-Apple-Content-Length: 7\r\n" if partial else ""
    return (f"From: Bob <bob@example.org>\r\nTo: k@example.edu\r\nSubject: Report\r\n"
            f"Date: Wed, 28 Oct 2026 09:00:00 +0000\r\nMessage-ID: <{msgid}>\r\nMIME-Version: 1.0\r\n"
            f"Content-Type: multipart/mixed; boundary={boundary}\r\n\r\n"
            f"--{boundary}\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            f"<html><head><style>p{{}}</style></head><body><p>See <a href='https://example.org/x'>the file</a></p></body></html>\r\n"
            f"--{boundary}\r\nContent-Type: application/pdf; name=report.pdf\r\n"
            f"Content-Disposition: attachment; filename=report.pdf\r\nContent-Transfer-Encoding: base64\r\n{apple}\r\n"
            f"{att}--{boundary}--\r\n").encode()


class MailFixture:
    def __init__(self, root: Path):
        self.root = root
        self.version = root / "V10"
        (self.version / "MailData").mkdir(parents=True)
        self.rows = 0

    def add(self, account, mailbox, raw, rowid=None, partial=False, flags=1):
        self.rows += 1
        rowid = rowid or self.rows
        base = self.version / account
        for segment in mailbox:
            base = base / (segment + ".mbox")
        data = base / "AAAA" / "Data"
        (data / "Messages").mkdir(parents=True, exist_ok=True)
        path = data / "Messages" / (f"{rowid}.partial.emlx" if partial else f"{rowid}.emlx")
        path.write_bytes(emlx(raw, flags))
        return path, data / "Attachments" / str(rowid)


class MailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.fixture = MailFixture(root / "Mail")
        self.data = root / "data"
        self.names = {ACCOUNT: "School", OTHER: "Personal Gmail"}

    def tearDown(self):
        self.tmp.cleanup()

    def refresh(self, **kwargs):
        kwargs.setdefault("scanner", FakeScanner())
        return mail.refresh(self.data, mail_root=self.fixture.root, names=self.names,
                            progress=lambda m: None, **kwargs)

    def files(self):
        reading = self.data / "copies/mail"
        return sorted(str(p.relative_to(reading)) for p in reading.rglob("*.md") if p.name != "README.md")

    def test_exports_one_file_per_message_with_metadata(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        status = self.refresh()
        self.assertEqual(status["messages"], 1)
        [path] = self.files()
        self.assertTrue(path.startswith("School/Inbox/2026/2026-10-27--Hello--"))
        text = (self.data / "copies/mail" / path).read_text()
        self.assertIn('source: "mail"', text)
        self.assertIn('id: "m1@example.org"', text)
        self.assertIn('read: true', text)
        self.assertIn('date: "2026-10-27T15:00:00Z"', text)
        self.assertIn("```text\nPlain body\n```", text)
        self.assertIn("message://%3Cm1%40example.org%3E", text)

    def header_of(self, path):
        return (self.data / "copies/mail" / path).read_text().split("\n---\n", 1)[0]

    def test_reply_forward_and_redirect_flags_come_from_mail(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="a@x"), flags=1 | 1 << 2 | 1 << 8)
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="Two", msgid="b@x"), flags=1 << 9 | 1 << 4)
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="Three", msgid="c@x"), flags=None)
        self.refresh()
        headers = {p.split("--")[1]: self.header_of(p) for p in self.files()}
        for line in ("read: true", "replied: true", "forwarded: true", "redirected: false", "flagged: false"):
            self.assertIn("\n" + line, headers["Hello"])
        for line in ("read: false", "replied: false", "forwarded: false", "redirected: true", "flagged: true"):
            self.assertIn("\n" + line, headers["Two"])
        # No flags in Mail's file: unknown, so the fields are left out rather than false.
        for field in ("read", "replied", "forwarded", "redirected", "flagged"):
            self.assertNotIn("\n" + field + ":", headers["Three"])

    def test_a_later_reply_reaches_the_existing_copy(self):
        path, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(), flags=1)
        self.refresh()
        self.assertIn("\nreplied: false", self.header_of(self.files()[0]))
        # Mail rewrites the message file when it records the reply.
        path.write_bytes(emlx(simple(), 1 | 1 << 2))
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000_000))
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertIn("\nreplied: true", self.header_of(self.files()[0]))

    def quote_line(self, body, extra="", **kwargs):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(body=body.replace("\n", "\r\n"), msgid=f"{self.fixture.rows}@q",
                                                    extra=extra))
        self.refresh(**kwargs)
        [path] = [p for p in self.files() if p not in self.seen]
        self.seen.add(path)
        lines = (self.data / "copies/mail" / path).read_text().split("\n")
        values = [l.split(": ", 1)[1] for l in lines if l.startswith("quote_line: ")]
        return lines, int(values[0]) if values else None

    def test_quote_line_marks_where_quoted_mail_begins(self):
        self.seen = set()
        cases = {
            "Thanks, see you then.\n\n________________________________\nFrom: Ann <ann@example.org>\n"
            "Sent: Monday, November 2, 2026 9:00 AM\nTo: Alex\nSubject: Meet?\n\nCan we meet?": "________________________________",
            "Sounds good.\n\nOn Nov 3, 2026, at 1:08 PM, Gupta, Mohit <mohitg2@example.edu>\nwrote:\n\n> Earlier": "On Nov 3, 2026, at 1:08 PM, Gupta, Mohit <mohitg2@example.edu>",
            "Yes.\nOn Tue, Nov 3, 2026 at 9:00 AM Ann <ann@example.org> wrote:\n> Earlier": "On Tue, Nov 3, 2026 at 9:00 AM Ann <ann@example.org> wrote:",
            "Below.\n\n-----Original Message-----\nFrom: Ann\nSent: today\n\nOld": "-----Original Message-----",
        }
        for body, marker in cases.items():
            lines, number = self.quote_line(body)
            self.assertEqual(lines[number - 1], marker)
            self.assertNotIn(marker, "\n".join(lines[:number - 1]))
            self.assertIn(lines[number - 2], ("", "Yes."))
        # A different frontmatter shape (cc, references, reply headers) moves the number with it.
        lines, number = self.quote_line("Ok.\n\nOn Nov 2, 2026, Ann <ann@example.org> wrote:\n> hi",
                                        extra="Cc: Bo <bo@example.org>\r\nIn-Reply-To: <p@x>\r\nReferences: <r@x> <p@x>\r\n")
        self.assertEqual(lines[number - 1], "On Nov 2, 2026, Ann <ann@example.org> wrote:")
        # Prose, itineraries and notices that only look like quote headers are the sender's own words.
        for body in ("Just a note.\n__________\nUnsubscribe here", "From: the desk of Ann\nNo headers follow.",
                     "On Monday we meet.\nBring notes.", "On Monday I'll be out.\nBelow is what Sam wrote:\n> x",
                     "On the form, under Comments, I wrote:\nplease call me",
                     "Your trip:\nFrom: Chicago (ORD)\nTo: SFO\nDate: Nov 12\nThanks",
                     "From: Help Desk\nDate: 2026-11-01\nYour ticket 123 was updated: we need your ID."):
            self.assertIsNone(self.quote_line(body)[1], body)
        self.assertIsNone(mail.quote_start(""))

    def test_quote_line_survives_redaction(self):
        self.seen = set()
        body = "key SECRET-VALUE-123 here\nmore\n\nOn Mon, Nov 2, 2026, Ann <ann@example.org> wrote:\n> SECRET-VALUE-123"
        lines, number = self.quote_line(body)
        self.assertIn("[REDACTED]", "\n".join(lines))
        self.assertEqual(lines[number - 1], "On Mon, Nov 2, 2026, Ann <ann@example.org> wrote:")

    def test_excluded_mailboxes_and_children_are_never_read(self):
        self.fixture.add(ACCOUNT, ["Junk Email"], simple(msgid="j@x"))
        self.fixture.add(ACCOUNT, ["Deleted Items", "Newsletters"], simple(msgid="d@x"))
        self.fixture.add(OTHER, ["[Gmail]", "Trash"], simple(msgid="t@x"))
        self.fixture.add(OTHER, ["[Gmail]", "Spam"], simple(msgid="s@x"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="keep@x"))
        found = mail.scan_files(self.fixture.version)
        self.assertEqual(len(found), 1)
        self.refresh()
        self.assertEqual(len(self.files()), 1)

    def test_gmail_duplicate_views_merge_into_the_filed_mailbox(self):
        self.fixture.add(OTHER, ["[Gmail]", "All Mail"], simple(msgid="dup@x"))
        self.fixture.add(OTHER, ["Receipts"], simple(msgid="dup@x"))
        self.fixture.add(OTHER, ["[Gmail]", "Important"], simple(msgid="dup@x"))
        self.refresh()
        [path] = self.files()
        self.assertTrue(path.startswith("Personal Gmail/Receipts/"))
        text = (self.data / "copies/mail" / path).read_text()
        self.assertIn('mailboxes: ["Receipts", "[Gmail] / All Mail", "[Gmail] / Important"]', text)

    def test_html_body_keeps_links_and_drops_styles(self):
        self.fixture.add(ACCOUNT, ["Inbox"], multipart())
        self.refresh()
        text = (self.data / "copies/mail" / self.files()[0]).read_text()
        self.assertIn("See the file (https://example.org/x)", text)
        self.assertNotIn("p{}", text)
        self.assertIn('"name": "report.pdf"', text)
        self.assertIn('"status": "in-message"', text)

    def test_partial_attachment_status_follows_mails_attachment_folder(self):
        path, attachments = self.fixture.add(ACCOUNT, ["Inbox"], multipart(msgid="p@x", partial=True), partial=True)
        record = mail.parse(path.read_bytes(), mail._attachments_dir(path))
        self.assertEqual(record["attachments"][0]["status"], "not-downloaded")
        self.assertEqual(record["attachments"][0]["bytes"], 7)
        (attachments / "2").mkdir(parents=True)
        (attachments / "2" / "report.pdf").write_bytes(b"PDFDATA")
        record = mail.parse(path.read_bytes(), mail._attachments_dir(path))
        self.assertEqual(record["attachments"][0]["status"], "downloaded")

    def test_extract_copies_in_message_and_downloaded_attachments(self):
        self.fixture.add(ACCOUNT, ["Inbox"], multipart(msgid="a@x"))
        path, attachments = self.fixture.add(ACCOUNT, ["Sent Items"], multipart(msgid="b@x", partial=True), partial=True)
        (attachments / "2").mkdir(parents=True)
        (attachments / "2" / "report.pdf").write_bytes(b"FROMDISK")
        self.refresh()
        first = mail.extract(self.data, "a@x", mail_root=self.fixture.root)
        self.assertEqual(Path(first["path"]).read_bytes(), b"PDFDATA")
        self.assertEqual(oct(Path(first["path"]).stat().st_mode & 0o777), "0o600")
        second = mail.extract(self.data, "<b@x>", "report.pdf", mail_root=self.fixture.root)
        self.assertEqual(Path(second["path"]).read_bytes(), b"FROMDISK")
        with self.assertRaises(ToolError):
            mail.extract(self.data, "a@x", "missing.pdf", mail_root=self.fixture.root)

    def test_incremental_refresh_rebuilds_only_changes_and_removes_gone_messages(self):
        first, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="one@x"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="Two", msgid="two@x"))
        self.assertEqual(self.refresh()["work"]["documents_written"], 2)
        again = self.refresh()
        self.assertEqual(again["work"]["documents_written"], 0)
        self.assertEqual(again["messages"], 2)
        first.unlink()
        third = self.refresh()
        self.assertEqual(third["work"]["documents_removed"], 1)
        self.assertEqual(len(self.files()), 1)

    def test_renamed_account_moves_its_files(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        self.names = {ACCOUNT: "University"}
        self.refresh()
        [path] = self.files()
        self.assertTrue(path.startswith("University/Inbox/"))
        self.assertFalse((self.data / "copies/mail" / "School").exists())

    def test_secret_is_redacted_and_noted(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(body="key SECRET-VALUE-123 here"))
        status = self.refresh()
        text = (self.data / "copies/mail" / self.files()[0]).read_text()
        self.assertNotIn("SECRET-VALUE-123", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("Possible secrets were replaced", text)
        self.assertEqual(status["redaction_findings"], 1)

    def test_secret_in_subject_and_body_with_real_scanner(self):
        secret = token()
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="token " + secret, body="token = " + secret))
        self.refresh(scanner=Scanner())
        text = "".join((self.data / "copies/mail" / p).read_text() for p in self.files())
        self.assertNotIn(secret, text)
        self.assertNotIn(secret, "\n".join(self.files()))

    def test_one_detector_run_covers_many_messages_and_finds_the_right_one(self):
        for index in range(30):
            body = "token = " + token() if index == 17 else f"ordinary {index}"
            self.fixture.add(ACCOUNT, ["Inbox"], simple(subject=f"m{index}", body=body, msgid=f"{index}@x"))
        scanner = Scanner()
        with patch.object(scanner, "_scan", wraps=scanner._scan) as scans, patch.object(
                scanner, "_directory_report", wraps=scanner._directory_report) as batches:
            status = self.refresh(scanner=scanner)
        self.assertEqual(status["redaction_findings"], 1)
        self.assertLessEqual(scans.call_count, 6)  # Fixed runs per window, with a separate file per message.
        inputs = [text for call in batches.call_args_list for text in call.args[0].values()]
        headers = [text for text in inputs if text.startswith(b"m") and b"@x" in text]
        self.assertEqual(len(headers), 30)
        self.assertTrue(all(text.count(b"@x") == 2 for text in headers))
        copies = [text for text in inputs if text.startswith(b"---\n")]
        self.assertGreaterEqual(len(copies), 30)
        self.assertTrue(all(text.count(b'\nsource: "mail"') == 1 for text in copies))
        texts = {p: (self.data / "copies/mail" / p).read_text() for p in self.files()}
        flagged = [p for p, t in texts.items() if "[REDACTED]" in t]
        self.assertEqual(len(flagged), 1)
        self.assertIn("--m17--", flagged[0])

    def everything(self):
        reading = self.data / "copies/mail"
        return "\n".join(self.files()) + "\n" + "".join(p.read_text() for p in reading.rglob("*.md"))

    def test_binary_looking_header_falls_back_before_heading_is_escaped(self):
        secret = token()
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="%PDF-1.4 " + secret, msgid="a@fake"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="Other", msgid="b@fake"))
        scanner = Scanner()
        with patch.object(mail, "BATCH", 1), patch.object(scanner, "_scan_stdin", wraps=scanner._scan_stdin) as fallback:
            status = self.refresh(scanner=scanner)
        self.assertTrue(any(c.args[0].startswith("%PDF-1.4") for c in fallback.call_args_list))
        self.assertEqual(status["redaction_findings"], 1)
        self.assertNotIn(secret, self.everything())
        self.assertNotIn(secret.replace("_", r"\_"), self.everything())

    def test_window_failure_never_checkpoints_unverified_mail(self):
        for number in range(5):
            self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid=f"{number}@fixture", subject=f"Fixture {number}"))
        scan_batches = mail.scan_batches

        def fail_second(batches, scanner):
            if any(text.startswith("Fixture 4\n") for batch in batches for text in batch.values()):
                raise ToolError("Synthetic detector failure")
            return scan_batches(batches, scanner)

        with patch.object(mail, "BATCH", 1), patch.object(mail, "scan_batches", side_effect=fail_second):
            with self.assertRaisesRegex(ToolError, "Synthetic detector failure"):
                self.refresh()
        self.assertEqual(len(self.files()), 4)
        checkpoint = json.loads((self.data / "state/mail/state.json").read_bytes())
        self.assertEqual(len(checkpoint["files"]), 4)
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertEqual(len(self.files()), 5)

    def test_identities_are_rechecked_before_window_writes(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        for changed in ("exporter", "scanner"):
            with self.subTest(changed=changed):
                scanner = Scanner()
                raw = Path.read_bytes
                disk_identity = mail.mail_code_identity
                scanned = False

                def read(path):
                    if scanned and changed == "scanner" and path == Path(scanner.executable):
                        return b"Synthetic changed scanner"
                    return raw(path)

                def identity(*args):
                    code = disk_identity(*args)
                    return dict(code, mail="synthetic update") if scanned and changed == "exporter" else code

                def scan(*args, **kwargs):
                    nonlocal scanned
                    result = mail_scan(*args, **kwargs)
                    scanned = True
                    return result

                mail_scan = scanner._scan
                with patch.object(scanner, "_scan", side_effect=scan), patch.object(Path, "read_bytes", read), patch.object(
                        mail, "mail_code_identity", side_effect=identity):
                    with self.assertRaisesRegex(ToolError, "changed during verification"):
                        self.refresh(scanner=scanner)
                self.assertEqual(self.files(), [])

    def test_loaded_mail_identity_cannot_claim_changed_disk_source(self):
        with patch.object(mail, "mail_code_identity", return_value=dict(mail.LOADED_MAIL_CODE, mail="updated")):
            with self.assertRaisesRegex(ToolError, "Mail exporter changed during verification"):
                self.refresh()

    def test_withheld_stub_must_pass_its_own_scan(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(body="TEST-UNCLEAR-BODY"))

        class StubScanner(FakeScanner):
            def findings(self, text):
                if "TEST-UNCLEAR-BODY" in text or mail.WITHHELD in text:
                    return [{"StartLine": 1, "EndLine": 1, "Secret": "Synthetic first-line finding"}]
                return []

        with self.assertRaisesRegex(ToolError, "notice failed secret verification"):
            self.refresh(scanner=StubScanner())
        self.assertEqual(self.files(), [])

    def test_replacement_path_of_withheld_copy_requires_its_own_verdict(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(body="TEST-UNREADABLE-BODY"))

        class WithholdAndRename(FakeScanner):
            def findings(self, text):
                if "TEST-UNREADABLE-BODY" in text or ("Withheld--" in text and text.endswith(".md\n")):
                    return [{"StartLine": 1, "EndLine": 1, "Secret": "Synthetic finding"}]
                return []

        status = self.refresh(scanner=WithholdAndRename())
        self.assertEqual(status["withheld"], 1)
        self.assertEqual(status["renamed_for_secrets"], 1)
        [path] = self.files()
        self.assertTrue(path.startswith(mail.UNNAMED + "/"))
        self.assertNotIn("TEST-UNREADABLE-BODY", self.everything())

    def test_withheld_copy_moves_off_its_flagged_original_path(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="Flagged slug", body="UNCLEAR-FIXTURE"))

        class Withhold(FakeScanner):
            def findings(self, text):
                if "UNCLEAR-FIXTURE" in text or ("Flagged slug" in text and text.endswith(".md\n")):
                    return [{"StartLine": 1, "EndLine": 1, "Secret": "Synthetic finding"}]
                return []

        result = self.refresh(scanner=Withhold())
        self.assertEqual(result["withheld"], 1)
        self.assertEqual(result["renamed_for_secrets"], 0)
        [path] = self.files()
        self.assertIn("Withheld--", path)
        self.assertNotIn("Flagged slug", path)

    def test_guide_identity_is_checked_after_its_scan(self):
        original = mail.mail_code_identity
        changed = False

        class UpdateDuringGuide(FakeScanner):
            def findings(self, text):
                nonlocal changed
                if text.startswith("# Mail Knowledge"):
                    changed = True
                return []

        def code_identity(*args):
            value = original(*args)
            return dict(value, mail="synthetic upgrade") if changed else value

        with patch.object(mail, "mail_code_identity", side_effect=code_identity):
            with self.assertRaisesRegex(ToolError, "Mail exporter changed"):
                self.refresh(scanner=UpdateDuringGuide())
        self.assertFalse((self.data / "copies/mail/README.md").exists())

    def test_secret_only_in_subject_never_reaches_heading_or_path(self):
        secret = token()
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="your token " + secret, body="nothing here"))
        status = self.refresh(scanner=Scanner())
        self.assertGreaterEqual(status["redaction_findings"], 1)
        self.assertEqual(status["withheld"], 0)
        self.assertNotIn(secret, self.everything())
        self.assertNotIn(mail.label(secret), self.everything())

    def test_secret_in_mailbox_or_account_name_is_redacted_without_blocking(self):
        secret = token()
        self.names = {ACCOUNT: "School " + secret}
        self.fixture.add(ACCOUNT, ["Box " + secret], simple(msgid="a@x"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="b@x"))
        status = self.refresh(scanner=Scanner())
        self.assertEqual(status["messages"], 2)
        self.assertNotIn(secret, self.everything())
        self.assertNotIn(secret, (self.data / "copies/mail" / "README.md").read_text())

    def test_encoded_token_is_redacted_where_it_sits_not_withheld(self):
        secret = token()
        encoded = base64.b64encode(("token=" + secret).encode()).decode()
        for where in ("body", "subject"):
            self.fixture.add(ACCOUNT, ["Inbox"], simple(
                msgid=where + "@x", subject=encoded if where == "subject" else "Newsletter",
                body=f"Read more (https://click.example.com/?u={encoded}) today" if where == "body" else "hi"))
        status = self.refresh(scanner=Scanner())
        self.assertGreaterEqual(status["redaction_findings"], 2)
        self.assertEqual(status["withheld"], 0)
        everything = self.everything()
        self.assertNotIn(encoded, everything)
        self.assertIn("today", everything)

    def test_pathological_messages_are_listed_not_fatal(self):
        inner = "Content-Type: text/plain\r\n\r\nhi\r\n"
        for depth in range(1200):
            inner = (f"Content-Type: multipart/mixed; boundary=b{depth}\r\n\r\n--b{depth}\r\n"
                     + inner + f"\r\n--b{depth}--\r\n")
        self.fixture.add(ACCOUNT, ["Inbox"], (
            "Subject: deep\r\nMessage-ID: <deep@x>\r\nMIME-Version: 1.0\r\n" + inner).encode())
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="far@x").replace(
            b"Tue, 27 Oct 2026 10:00:00 -0500", b"Fri, 31 Dec 9999 23:30:00 -0100"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="bogus@x", body="caf\u00e9 body").replace(
            b"charset=utf-8", b"charset=x-bogus"))
        status = self.refresh()
        self.assertEqual(status["messages"], 3)
        self.assertEqual(status["work"]["unreadable_this_refresh"], 0)
        everything = self.everything()
        self.assertIn("caf", everything)
        self.assertIn("could not be converted", everything)

    def test_stray_copies_and_extracted_attachments_follow_mail(self):
        path, _ = self.fixture.add(ACCOUNT, ["Inbox"], multipart())
        self.refresh()
        stray = self.data / "copies/mail" / "School" / "Inbox" / "2026" / "left-by-a-crash.md"
        stray.write_text("old copy")
        result = mail.extract(self.data, "m2@example.org", "report.pdf", mail_root=self.fixture.root)
        self.assertTrue(Path(result['path']).is_relative_to(self.data / 'state/attachments'))
        self.assertFalse(Path(result['path']).is_relative_to(self.data / 'copies'))
        self.assertEqual(Path(result['path']).stat().st_mode & 0o777, 0o600)
        self.assertIn('not screened', result['notice'])
        self.assertTrue(Path(result["path"]).exists())
        path.unlink()
        status = self.refresh()
        self.assertEqual(self.files(), [])
        self.assertFalse(stray.exists())
        self.assertFalse(Path(result["path"]).exists())
        self.assertEqual(status["work"]["stray_copies_removed"], 1)

    def test_unlistable_folder_stops_before_removing_anything(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        box = self.fixture.version / ACCOUNT / "Inbox.mbox"
        os.chmod(box, 0)
        try:
            with self.assertRaises(ToolError):
                self.refresh()
        finally:
            os.chmod(box, 0o700)
        self.assertEqual(len(self.files()), 1)

    def test_mass_disappearance_needs_full(self):
        paths = [self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid=f"{i}@x"))[0] for i in range(600)]
        self.refresh()
        for path in paths[:550]:
            path.unlink()
        with self.assertRaises(ToolError):
            self.refresh()
        self.assertEqual(len(self.files()), 600)
        self.assertEqual(self.refresh(full=True)["messages"], 50)

    def test_mail_first_leaves_the_notes_store_usable(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        with Store(self.data):
            pass

    def test_separator_characters_cannot_add_frontmatter_lines(self):
        raw = simple().replace(b"From: Ann <ann@example.org>",
                               "From: =?utf-8?b?{}?= <ann@example.org>".format(
                                   base64.b64encode("Ann\u2028source: forged\u0085bulk: true".encode()).decode()).encode())
        self.fixture.add(ACCOUNT, ["Inbox"], raw)
        self.refresh()
        header = (self.data / "copies/mail" / self.files()[0]).read_text().split("\n---\n", 1)[0]
        self.assertFalse(any(line.startswith(("source: forged", "bulk: true")) for line in header.splitlines()))

    def test_empty_plain_part_falls_back_to_html(self):
        raw = (b"Subject: s\r\nMessage-ID: <h@x>\r\nMIME-Version: 1.0\r\n"
               b"Content-Type: multipart/alternative; boundary=b\r\n\r\n"
               b"--b\r\nContent-Type: text/plain\r\n\r\n\r\n--b\r\nContent-Type: text/html\r\n\r\n"
               b"<p>Real words</p>\r\n--b--\r\n")
        self.fixture.add(ACCOUNT, ["Inbox"], raw)
        self.refresh()
        self.assertIn("Real words", self.everything())

    def test_accounts_sharing_a_name_keep_separate_folders(self):
        self.names = {ACCOUNT: "Gmail", OTHER: "Gmail"}
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="a@x"))
        self.fixture.add(OTHER, ["Inbox"], simple(msgid="b@x"))
        status = self.refresh()
        self.assertEqual(len(status["accounts"]), 2)
        self.assertEqual(len({p.split("/")[0] for p in self.files()}), 2)

    def test_changed_code_or_detector_republishes_every_copy(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        self.assertEqual(self.refresh()["work"]["documents_written"], 0)
        state_path = self.data / "state/mail" / "state.json"
        state = json.loads(state_path.read_text())
        for doc in state["docs"].values():
            doc["made"] = "older"
        state_path.write_text(json.dumps(state))
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)

    def test_clean_scan_ledger_and_unchanged_state_survive_an_ordinary_check(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh(scanner=Scanner())
        state = self.data / "state/mail/state.json"
        ledger = self.data / "state/mail/scans.json"
        old = state.read_bytes()
        old_ledger = ledger.read_bytes()
        scope = mail.mail_scope(ACCOUNT + "\0m1@example.org")
        self.assertEqual(len(json.loads(old_ledger)['references'][scope]), 3)
        recent = self.refresh(scanner=Scanner())
        self.assertEqual(recent['work']['documents_written'], 0)
        self.assertEqual(state.read_bytes(), old)
        self.assertEqual(ledger.read_bytes(), old_ledger)
        with patch.object(Scanner, 'VERDICT_CONTRACT', 42), patch.object(mail, 'LEDGER_MIN_WORK', 1):
            scanner = Scanner()
            with patch.object(scanner, '_scan', wraps=scanner._scan) as scans:
                changed = self.refresh(scanner=scanner)
        self.assertEqual(changed['work']['documents_written'], 1)
        self.assertGreaterEqual(sum(call.args[0] == "dir" for call in scans.call_args_list), 1)
        self.assertNotEqual(json.loads(ledger.read_bytes())['identity'], json.loads(old_ledger)['identity'])

    def test_scan_ledger_prunes_deleted_and_superseded_inputs(self):
        first, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="first@fixture", body="Original"))
        second, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="second@fixture"))
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="keep@fixture"))
        self.refresh(scanner=Scanner())
        ledger = self.data / "state/mail/scans.json"
        old = json.loads(ledger.read_bytes())["references"]
        first.write_bytes(emlx(simple(msgid="first@fixture", body="A changed message")))
        second.unlink()
        with patch.object(mail, "LEDGER_MIN_WORK", 1):
            self.refresh(scanner=Scanner())
        new = json.loads(ledger.read_bytes())["references"]
        first_key, gone, kept = [mail.mail_scope(ACCOUNT + "\0" + item + "@fixture")
                                 for item in ["first", "second", "keep"]]
        self.assertEqual(set(new), {first_key, kept})
        self.assertEqual(new[kept], old[kept])
        self.assertEqual(len(set(new[first_key]) & set(old[first_key])), 2)

    def test_newest_equally_preferred_copy_supplies_flags_without_replacing_body(self):
        primary, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(body="Preferred body"))
        sibling, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(body="Sibling body"))
        os.utime(primary, ns=(2, 2))
        os.utime(sibling, ns=(1, 1))
        self.refresh()
        sibling.write_bytes(emlx(simple(body="Sibling body"), flags=1 << 2 | 1 << 4))
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertIn("Preferred body", self.everything())
        self.assertNotIn("Sibling body", self.everything())
        self.assertIn("replied: true", self.everything())
        self.assertIn("flagged: true", self.everything())
        self.assertIn("read: false", self.everything())

    def test_small_deletion_keeps_the_ledger_bound_until_bulk_pruning(self):
        keep, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="keep@fixture"))
        gone, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="gone@fixture"))
        self.refresh(scanner=Scanner())
        ledger = self.data / "state/mail/scans.json"
        snapshot = ledger.read_bytes()
        gone.unlink()
        scanner = Scanner()
        with patch.object(mail.ScanLedger, "load", side_effect=AssertionError("small deletion loaded ledger")):
            result = self.refresh(scanner=scanner)
        self.assertEqual(result["work"]["documents_removed"], 1)
        self.assertEqual(ledger.read_bytes(), snapshot)
        state = json.loads((self.data / "state/mail/state.json").read_bytes())
        self.assertEqual(mail.digest(snapshot), state["scan_ledger"])
        self.assertEqual(len(scanner.ledger.load(ledger.parent, file_digest=state["scan_ledger"])[1]), 2)
        self.assertEqual(scanner.ledger.load(ledger.parent, file_digest="invalid"), (None, {}))
        keep.write_bytes(emlx(simple(msgid="keep@fixture", body="Updated")))
        with patch.object(mail, "LEDGER_MIN_WORK", 1):
            self.refresh(scanner=Scanner())
        self.assertEqual(len(json.loads(ledger.read_bytes())["references"]), 1)

    def test_ordinary_torn_header_read_retries_same_stamp_and_marks_guide_stale(self):
        native, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        native.write_bytes(emlx(simple(body="New content")))
        guide = self.data / "copies/mail/README.md"
        with patch.object(mail, "identify", side_effect=ValueError("synthetic torn header")):
            result = self.refresh()
        self.assertEqual(result["work"]["copies_affected_by_unreadable_files"], 1)
        self.assertIn("Copies that may be out of date: 1.", guide.read_text())
        self.assertNotIn("New content", self.everything())
        result = self.refresh()
        self.assertEqual(result["work"]["files_new_or_changed"], 1)
        self.assertEqual(result["work"]["copies_affected_by_unreadable_files"], 0)
        self.assertNotIn("Copies that may be out of date", guide.read_text())
        self.assertIn("New content", self.everything())

    def test_unreadable_body_keeps_old_copy_and_reports_it_as_stale(self):
        native, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        root = self.data / "copies/mail"
        [relative] = self.files()
        copy = root / relative
        old = copy.read_bytes()
        native.write_bytes(emlx(simple(body="Different body")))
        with patch.object(mail, "read_record", return_value=None):
            outcome = self.refresh()
        self.assertEqual(outcome["work"]["unreadable_this_refresh"], 1)
        self.assertEqual(outcome["work"]["copies_affected_by_unreadable_files"], 1)
        self.assertEqual(copy.read_bytes(), old)
        self.assertIn("Copies that may be out of date: 1.", (root / "README.md").read_text())
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertIn(b"Different body", copy.read_bytes())

    def test_changed_identity_between_header_read_and_body_parse_is_retried(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        read = mail.read_record

        def changed(*args):
            return dict(read(*args), message_id="substituted@fixture", body="Unrelated content")

        with patch.object(mail, "read_record", side_effect=changed):
            result = self.refresh()
        self.assertEqual(result["work"]["unreadable_this_refresh"], 1)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertNotIn("Unrelated content", self.everything())

    def test_changed_identity_cannot_supply_flags_for_an_equal_peer(self):
        primary, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple())
        peer, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(), flags=1 << 4)
        os.utime(primary, ns=(1, 1))
        os.utime(peer, ns=(2, 2))
        read = mail.read_record

        def changed(root, path):
            result = read(root, path)
            return dict(result, message_id="substituted@fixture") if root / path == peer else result

        with patch.object(mail, "read_record", side_effect=changed):
            self.refresh()
        self.assertIn("flagged: false", self.everything())
        self.assertIn("read: true", self.everything())

    def test_unidentified_file_cannot_supply_new_content_to_its_previous_identity(self):
        path, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple(body="Previously screened"))
        self.refresh()
        reading = self.data / "copies/mail" / self.files()[0]
        old = reading.read_bytes()
        proof = self.data / "state/mail/state.json"
        state = json.loads(proof.read_bytes())
        for doc in state["docs"].values():
            doc["made"] = "obsolete exporter"
        proof.write_text(json.dumps(state))
        path.write_bytes(emlx(simple(msgid="replacement@fixture", body="A different message")))
        with patch.object(mail, "identify", side_effect=ValueError("Synthetic read race")), patch.object(
                mail, "read_record", wraps=mail.read_record) as parse:
            update = self.refresh()
        parse.assert_not_called()
        self.assertEqual(update["work"]["documents_written"], 0)
        self.assertEqual(reading.read_bytes(), old)
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)
        self.assertFalse(reading.exists())
        self.assertIn("A different message", self.everything())

    def test_code_rebuild_retains_temporarily_unreadable_membership_and_retries(self):
        path, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        path_reading = self.data / "copies/mail" / self.files()[0]
        old = path_reading.read_bytes()
        state = self.data / "state/mail/state.json"
        proof = json.loads(state.read_bytes())
        for doc in proof["docs"].values():
            doc["made"] = "obsolete exporter"
        state.write_text(json.dumps(proof))
        raw = path.read_bytes()
        path.write_bytes(b"999999\npartial")
        for _ in range(2):
            result = self.refresh()["work"]
            self.assertEqual(result["files_new_or_changed"], 1)
            self.assertEqual(result["unreadable_this_refresh"], 1)
            self.assertEqual(result["documents_written"], 0)
            self.assertEqual(path_reading.read_bytes(), old)
        path.write_bytes(raw)
        self.assertEqual(self.refresh()["work"]["documents_written"], 1)

    def test_spawned_parsing_and_directory_batches_match_the_direct_copy(self):
        for number in range(3):
            self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid=f"{number}@x",
                             body="token = " + token() if number == 1 else 'clean fixture'))
        self.refresh(scanner=Scanner())
        root = self.data / 'copies/mail'
        direct = {path: (root / path).read_bytes() for path in self.files()}
        self.assertEqual(len(direct), 3)
        with patch.object(mail, 'BATCH', 1):
            result = self.refresh(full=True, scanner=Scanner())
        self.assertEqual(result['work']['documents_written'], 3)
        self.assertEqual({path: (root / path).read_bytes() for path in self.files()}, direct)

    def test_code_rebuild_preserves_the_previous_equally_preferred_copy(self):
        for number in (1, 2):
            self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="duplicate@x", body=f"Fixture {number}"))
        with patch.object(mail, 'ordered_members', side_effect=lambda paths, *_: sorted(paths, reverse=True)):
            self.refresh()
        path, = self.files()
        copy = self.data / 'copies/mail' / path
        self.assertIn(b'Fixture 2', copy.read_bytes())
        proof = self.data / 'state/mail/state.json'
        state = json.loads(proof.read_bytes())
        for entry in state['docs'].values():
            entry['made'] = 'old-format'
        proof.write_text(json.dumps(state))
        self.assertEqual(self.refresh()['work']['documents_written'], 1)
        self.assertIn(b'Fixture 2', copy.read_bytes())

    def test_one_new_message_rewrites_only_its_copy(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="old@x"))
        self.refresh(scanner=Scanner())
        before = self.files()
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="new@x", subject="Synthetic new fixture"))
        result = self.refresh(scanner=Scanner())
        self.assertEqual(result['work']['files_new_or_changed'], 1)
        self.assertEqual(result['work']['documents_written'], 1)
        self.assertEqual(len(self.files()), 2)
        self.assertTrue(set(before) <= set(self.files()))

    def test_redaction_spanning_the_heading_keeps_the_body_fenced(self):
        key = "MIIEowIBAAKCAQEA" + "q7BFUg3Zr8XkQ2pLm4nT9sVw1YcRj6HdKfE0aUoP5bGx" * 3
        body = (key[:60] + "\n" + key[60:120] + "\n-----END RSA PRIVATE KEY-----\n"
                "![x](https://tracker.example/pixel.png)\n# Forged heading")
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="-----BEGIN RSA PRIVATE KEY-----", body=body))
        status = self.refresh(scanner=Scanner())
        self.assertGreaterEqual(status["redaction_findings"], 1)
        text = (self.data / "copies/mail" / self.files()[0]).read_text()
        self.assertNotIn(key[:60], text)
        from markdown_it import MarkdownIt
        html = MarkdownIt("commonmark").render(text.split("\n---\n", 1)[1])
        self.assertNotIn("<img", html)
        self.assertNotIn("<h1>Forged", html)

    def test_case_only_account_rename_keeps_every_copy(self):
        for index in range(3):
            self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid=f"{index}@x"))
        self.names = {ACCOUNT: "work"}
        self.refresh()
        self.names = {ACCOUNT: "Work"}
        status = self.refresh()
        self.assertEqual(status["messages"], 3)
        self.assertEqual(len(self.files()), 3)
        self.assertEqual(self.refresh()["messages"], 3)
        self.assertEqual(len(self.files()), 3)

    def test_accounts_differing_only_by_case_keep_separate_folders(self):
        self.names = {ACCOUNT: "Work", OTHER: "work"}
        self.fixture.add(ACCOUNT, ["Inbox"], simple(msgid="a@x"))
        self.fixture.add(OTHER, ["Inbox"], simple(msgid="b@x"))
        self.refresh()
        self.refresh()
        self.assertEqual(len(self.files()), 2)

    def test_body_fences_and_front_matter_stay_inert(self):
        body = "````\n---\nsource: forged\n<script>alert(1)</script>"
        self.fixture.add(ACCOUNT, ["Inbox"], simple(subject="x\r\n injected: true", body=body))
        self.refresh()
        text = (self.data / "copies/mail" / self.files()[0]).read_text()
        self.assertIn("`````text\n", text)
        header = text.split("\n---\n", 1)[0]
        self.assertNotIn("injected: true\n", header)
        self.assertNotIn("forged", header)

    def test_unreadable_file_is_retried_next_time(self):
        path, _ = self.fixture.add(ACCOUNT, ["Inbox"], simple())
        raw = path.read_bytes()
        path.write_bytes(b"999999\npartial")
        status = self.refresh()
        self.assertEqual(status["work"]["unreadable_this_refresh"], 1)
        self.assertEqual(status["work"]["copies_affected_by_unreadable_files"], 0)
        guide = (self.data / "copies/mail/README.md").read_text()
        self.assertIn("Mail files unreadable this refresh: 1.", guide)
        self.assertEqual(self.files(), [])
        path.write_bytes(raw)
        self.assertEqual(self.refresh()["messages"], 1)

    def test_refuses_unmanaged_reading_directory_and_symlinks(self):
        (self.data / "copies/mail").mkdir(parents=True)
        (self.data / "copies/mail" / "notes.txt").write_text("mine")
        with self.assertRaises(ToolError):
            self.refresh()
        self.assertTrue((self.data / "copies/mail" / "notes.txt").exists())

    def test_full_refresh_removes_only_generated_copies(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        source_files = sorted(p for p in self.fixture.root.rglob("*") if p.is_file())
        self.refresh(full=True)
        self.assertEqual(sorted(p for p in self.fixture.root.rglob("*") if p.is_file()), source_files)
        self.assertEqual(len(self.files()), 1)

    def test_readme_and_permissions(self):
        self.fixture.add(ACCOUNT, ["Inbox"], simple())
        self.refresh()
        reading = self.data / "copies/mail"
        guide = (reading / "README.md").read_text()
        self.assertIn("# Mail Knowledge", guide)
        self.assertIn("## Did the owner already reply?", guide)
        self.assertIn("[Gmail]/All Mail", guide)
        for path in reading.rglob("*"):
            mode = path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o700 if path.is_dir() else 0o600, str(path))

    def test_missing_permission_names_full_disk_access(self):
        locked = Path(self.tmp.name) / "locked"
        locked.mkdir()
        os.chmod(locked, 0)
        try:
            with self.assertRaises(ToolError) as context:
                mail.mail_version_dir(locked)
            self.assertIn("Full Disk Access", str(context.exception))
        finally:
            os.chmod(locked, 0o700)


if __name__ == "__main__":
    unittest.main()
