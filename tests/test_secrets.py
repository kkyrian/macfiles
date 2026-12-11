import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from macfiles import reuse
from macfiles.common import ToolError
from macfiles.secrets import Scanner


def token():
    return "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@unittest.skipUnless(shutil.which("gitleaks"), "Gitleaks integration dependency absent")
class ScannerTests(unittest.TestCase):
    def test_identical_clean_text_scanned_once_per_scanner(self):
        scanner = Scanner()
        with patch("macfiles.secrets.subprocess.run", wraps=subprocess.run) as run:
            self.assertEqual(scanner.findings("ordinary synthetic text"), [])
            self.assertEqual(scanner.findings("ordinary synthetic text"), [])
            self.assertEqual(run.call_count, 1)
            scanner.findings("different synthetic text")
            self.assertEqual(run.call_count, 2)
            Scanner().findings("ordinary synthetic text")
            self.assertEqual([call.args[0][1] for call in run.call_args_list],
                             ["stdin", "stdin", "version", "stdin"])

    def test_findings_and_failures_are_not_cached(self):
        scanner = Scanner()
        with patch("macfiles.secrets.subprocess.run", wraps=subprocess.run) as run:
            self.assertTrue(scanner.findings("token = " + token()))
            self.assertTrue(scanner.findings("token = " + token()))
            self.assertEqual(run.call_count, 2)
        with patch("macfiles.secrets.subprocess.run", return_value=SimpleNamespace(returncode=2)) as run:
            for _ in range(2):
                with self.assertRaises(ToolError):
                    scanner.findings("failed input")
            self.assertEqual(run.call_count, 2)

    def test_real_detector_redacts_title_body_url(self):
        secret = token()
        data = {"title": secret, "body": "token = " + secret,
                "link": "https://example.org/?token=" + secret}
        result = Scanner().sanitize(data)
        self.assertNotIn(secret, json.dumps(result))
        self.assertIn("REDACTED", result["title"])

    def test_clean_structure_unchanged(self):
        data = {"title": "普通工具", "completed": False, "nested": [None, 2, "nothing sensitive"]}
        self.assertEqual(Scanner().sanitize(data), data)

    def test_structured_owners_use_parsed_values_not_substrings(self):
        data = {"same": "same", "items": ['quoted "value"', "line\nvalue", "same"],
                "object": {"only-key": None}, "number": 3}
        strings, lines, owners, offset = Scanner().corpus(data)
        mapped = [strings[next(iter(owner))] for owner in owners[offset:] if owner != {-1}]
        self.assertCountEqual(mapped, ["same", 'quoted "value"', "line\nvalue", "same"])

    def test_structured_key_value_context(self):
        value = "n9Jw" + "3pV7xK2mF8qR5dL0bZ6sA4cY1eH7tU9g"
        scanner = Scanner()
        data = {"api_key": value}
        self.assertTrue(scanner.findings(json.dumps(data)))
        result = scanner.sanitize(data)
        self.assertNotIn(value, json.dumps(result))
        self.assertFalse(scanner.findings(json.dumps(result)))

    def test_allow_comments_cannot_disable_detection(self):
        data = {"body": "token = " + token() + " # gitleaks:allow"}
        self.assertNotIn(token(), Scanner().sanitize(data)["body"])

    def test_environment_cannot_replace_rules(self):
        with patch.dict(os.environ, {"GITLEAKS_CONFIG_TOML": "invalid"}):
            self.assertNotIn(token(), Scanner().sanitize({"body": token()})["body"])

    def test_unicode_and_escaped_newlines(self):
        value = "你好\n🔐 token = " + token() + "\nnext"
        self.assertNotIn(token(), Scanner().sanitize({"body": value})["body"])

    def test_large_text_does_not_skip_secret(self):
        value = "x" * 200000 + "\ntoken = " + token()
        self.assertNotIn(token(), Scanner().sanitize({"body": value})["body"])

    def test_html_and_url_encoding(self):
        value = "token = " + token().replace("_", "&#95;")
        result = Scanner().sanitize({"html": value})
        self.assertNotEqual(result["html"], value)
        self.assertIn("REDACTED", result["html"])

    def test_mixed_raw_and_encoded_occurrences(self):
        import html
        value = {"title": token(), "html": "token = " + token().replace("_", "&#95;")}
        result = Scanner().sanitize(value)
        self.assertNotIn(token(), html.unescape(json.dumps(result)))

    def test_base64(self):
        value = base64.b64encode(("token = " + token()).encode()).decode()
        result = Scanner().sanitize({"body": value})
        self.assertNotEqual(result["body"], value)

    def test_failure_is_not_clean(self):
        scanner = Scanner()
        with patch("macfiles.secrets.subprocess.run") as run:
            run.return_value.returncode = 2
            with self.assertRaises(ToolError):
                scanner.sanitize({"body": "hello"})

    def test_report_mismatch_is_failure(self):
        scanner = Scanner()
        with patch("macfiles.secrets.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = "[]"
            with self.assertRaises(ToolError):
                scanner.sanitize({"body": "hello"})

    def test_report_file_is_independent_of_stdout_noise(self):
        scanner = Scanner()
        def run(args, **kwargs):
            path = Path(args[args.index("--report-path") + 1])
            path.write_text("[]")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            return SimpleNamespace(returncode=0, stdout="unexpected library output", stderr="12:00AM INF scanned ~5 bytes (5 bytes) in 1ms\n")
        with patch("macfiles.secrets.subprocess.run", side_effect=run):
            self.assertEqual(scanner.findings("clean"), [])


    def test_resolves_real_executable_past_symlinked_shim(self):
        real = Scanner().executable
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shims, binaries = root / "shims", root / "bin"
            shims.mkdir()
            binaries.mkdir()
            wrapper = root / "mise"
            wrapper.write_text("#!/bin/sh\nexit 91\n")
            wrapper.chmod(0o700)
            (shims / "gitleaks").symlink_to(wrapper)
            (binaries / "gitleaks").symlink_to(real)
            with patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, (shims, binaries)))}), patch(
                "macfiles.secrets.subprocess.run", wraps=subprocess.run
            ) as detector:
                scanner = Scanner()
                scanner.findings("ordinary text")
            self.assertEqual(scanner.executable, real)
            self.assertEqual(scanner.binary_hash, Scanner().binary_hash)
            self.assertEqual([call.args[0][:2] for call in detector.call_args_list],
                             [[real, "version"], [real, "stdin"]])

    def test_version_output_changes_the_detector_identity(self):
        before = Scanner()
        version = SimpleNamespace(returncode=0, stdout="8.30.1-custom\n")
        with patch("macfiles.secrets.subprocess.run", return_value=version):
            after = Scanner()
        self.assertEqual(before.binary_hash, after.binary_hash)
        self.assertNotEqual(before.identity, after.identity)
        self.assertNotEqual(reuse.environment(before, "policy", "notes"),
                            reuse.environment(after, "policy", "notes"))
        self.assertFalse(after.can_batch())

    def test_stdin_rejects_skip_or_error_even_with_a_clean_report(self):
        scanner = Scanner()
        original = subprocess.run
        for line, category in (
            ("12:00AM DBG skipping file", "skip diagnostic"),
            ("12:00AM ERR issue reading file", "warning or error diagnostic"),
            ("\x1b[0m12:00AM DBG unexpected format", "diagnostic line format"),
            ("unknown diagnostic", "diagnostic line format"),
        ):
            # The explicit skip and error must fail even alongside correct byte counts.
            def run(args, **kwargs):
                result = original(args, **kwargs)
                result.stderr += line + "\n"
                return result
            with self.subTest(line=line), patch("macfiles.secrets.subprocess.run", side_effect=run):
                with self.assertRaisesRegex(ToolError, category) as error:
                    scanner.findings("clean fixture")
                self.assertNotIn(line, str(error.exception))
        with patch("macfiles.secrets.subprocess.run", wraps=original) as run:
            self.assertEqual(scanner.findings("clean fixture"), [])
            self.assertEqual(run.call_count, 1)

    def test_binary_magic_inputs_keep_original_finding_locations(self):
        control = Scanner().findings("control\ntoken = " + token())[0]
        for offset, marker in ((0, "MZ"), (0, "BZh"), (0, "%PDF-"), (0, r"{\rtf1"),
                               (128, "DICM"), (257, "ustar"), (32769, "CD001"), (300, "ustar")):
            with self.subTest(offset=offset, marker=marker):
                scanner = Scanner()
                sample = "x" * offset + marker + "\ntoken = " + token()
                rows = scanner.findings(sample)
                self.assertEqual([(row["StartLine"], row["StartColumn"], row["Secret"]) for row in rows],
                                 [(2, control["StartColumn"], token())])

    def test_binary_skip_only_caches_an_independently_verified_retry(self):
        scanner = Scanner()
        with patch("macfiles.secrets.subprocess.run", wraps=subprocess.run) as run:
            self.assertEqual(scanner.findings("x" * 257 + "ustar\nordinary"), [])
            self.assertEqual(scanner.findings("x" * 257 + "ustar\nordinary"), [])
        self.assertEqual([call.kwargs["input"][0] for call in run.call_args_list], ["x", "\n"])
        with patch.object(scanner, "_scan_stdin", return_value=([], True)) as detector:
            with self.assertRaisesRegex(ToolError, "still skipped"):
                scanner.findings("another fixture")
            self.assertEqual(detector.call_count, 4)

    def test_failed_or_empty_version_cannot_construct_scanner(self):
        for result in (SimpleNamespace(returncode=1, stdout="8.30.1\n"),
                       SimpleNamespace(returncode=0, stdout=" \n")):
            with self.subTest(returncode=result.returncode), patch(
                "macfiles.secrets.subprocess.run", return_value=result
            ):
                with self.assertRaisesRegex(ToolError, "identify the Gitleaks binary"):
                    Scanner()

    def test_stdin_requires_the_exact_byte_count(self):
        scanner = Scanner()
        original = subprocess.run
        for byte_count in (1, 1000):
            def run(args, **kwargs):
                result = original(args, **kwargs)
                result.stderr = f"12:00AM INF scanned ~{byte_count} bytes ({byte_count} bytes) in 1ms\n"
                return result
            with self.subTest(byte_count=byte_count), patch(
                "macfiles.secrets.subprocess.run", side_effect=run
            ):
                with self.assertRaisesRegex(ToolError, "byte-count"):
                    scanner.findings("synthetic input")

    def test_malformed_byte_count_names_the_category_only(self):
        scanner = Scanner()
        original = subprocess.run
        def run(args, **kwargs):
            result = original(args, **kwargs)
            result.stderr = "12:00AM INF scanned ~private fixture marker\n"
            return result
        with patch("macfiles.secrets.subprocess.run", side_effect=run):
            with self.assertRaisesRegex(ToolError, "byte-count diagnostic") as error:
                scanner.findings("synthetic input")
        self.assertNotIn("private fixture marker", str(error.exception))

    def test_binary_retry_rejects_finding_in_the_synthetic_prefix(self):
        scanner = Scanner()
        report = [{"StartLine": 2, "EndLine": 2}]
        with patch.object(scanner, "_scan_stdin", side_effect=[([], True), ([], True), (report, False)]):
            with self.assertRaisesRegex(ToolError, "invalid shifted locations"):
                scanner.findings("synthetic input")

    def test_multiple_shifts_cover_aligned_binary_signatures(self):
        scanner = Scanner()
        sample = "x" * 128 + "DICM" + "x" * 124 + "ustar\ntoken = " + token()
        with patch.object(scanner, "_scan_stdin", wraps=scanner._scan_stdin) as scans:
            rows = scanner.findings(sample)
        self.assertEqual([call.args[0] for call in scans.call_args_list],
                         [sample, "\n" + sample, "\n\n" + sample])
        self.assertEqual([(row["StartLine"], row["EndLine"], row["Secret"]) for row in rows],
                         [(2, 2, token())])
