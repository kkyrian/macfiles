import copy
import hashlib
import inspect
import json
import os
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles import secrets
from macfiles.common import ToolError
from macfiles.config import DEFAULT
from macfiles.secrets import BATCH_WORKERS, Scanner, NeedsRedaction, _complete_traversal, _run_cancellable
from macfiles.store import Store
from test_secrets import token
from test_store import record


@unittest.skipUnless(shutil.which('gitleaks'), 'Gitleaks required')
class ScannerBatchTests(unittest.TestCase):
    def test_multiple_exact_clean_inputs_use_one_detector_and_cache(self):
        scanner=Scanner(); scanner._batch_supported=True
        texts=['ordinary text','Unicode 中文 😀','line one\nline two']
        with patch('macfiles.secrets.subprocess.run',wraps=subprocess.run) as run:
            with scanner.staged_batch():
                for text in texts: self.assertEqual(scanner.findings(text),[])
                scanner.verify_pending()
            self.assertEqual(run.call_count,1)
            for text in texts: self.assertEqual(scanner.findings(text),[])
            self.assertEqual(run.call_count,1)

    def test_positive_batch_retains_only_proven_clean_inputs(self):
        scanner = Scanner(); scanner._batch_supported = True
        with self.assertRaises(NeedsRedaction):
            with scanner.staged_batch():
                scanner.findings('ordinary clean text')
                scanner.findings('token = ' + token())
                scanner.verify_pending()
        with patch('macfiles.secrets.subprocess.run', wraps=subprocess.run) as calls:
            self.assertEqual(scanner.findings('ordinary clean text'), [])
            self.assertEqual(calls.call_count, 0)
            self.assertTrue(scanner.findings('token = ' + token()))
            self.assertEqual(calls.call_count, 1)

    def test_batch_matches_standalone_on_encoded_multiline_and_path_sensitive_inputs(self):
        import base64
        texts=['token = '+token(), 'token = '+token()+' # gitleaks:allow',
               base64.b64encode(('token = '+token()).encode()).decode(),
               'x'*150000+'\ntoken = '+token(), 'ordinary text',
               "'secret_key' => '" + "".join(["sk_", "0123456789", "abcdefghijklmnopqrs"]) + "'", 'api_key = "'+token()+'"']
        for text in texts:
            with self.subTest(length=len(text)):
                expected=bool(Scanner().findings(text)); scanner=Scanner(); scanner._batch_supported=True
                try:
                    with scanner.staged_batch(): scanner.findings(text); scanner.verify_pending()
                except NeedsRedaction: found=True
                else: found=False
                self.assertEqual(found,expected)

    def test_skip_trace_and_unknown_version_fall_back_to_stdin(self):
        scanner=Scanner(); scanner._batch_supported=True; original=subprocess.run
        def run(args, **kwargs):
            result=original(args,**kwargs)
            if args[1]=='dir': result.stderr+='\nskipping file: synthetic failure\n'
            return result
        with patch('macfiles.secrets.subprocess.run',side_effect=run) as calls:
            with scanner.staged_batch(): scanner.findings('ordinary text'); scanner.verify_pending()
            self.assertEqual([c.args[0][1] for c in calls.call_args_list],['dir','stdin'])
        scanner=Scanner(); scanner._batch_supported=False
        with patch('macfiles.secrets.subprocess.run',wraps=subprocess.run) as calls:
            with scanner.staged_batch(): scanner.findings('ordinary text'); scanner.verify_pending()
            self.assertEqual([c.args[0][1] for c in calls.call_args_list],['stdin'])

    def test_traversal_checks_exact_paths_and_message_kinds(self):
        trace = ("12:00AM TRC scanning path path=/batch/one.txt\n"
                 "12:00AM TRC skipping finding: low entropy path=/batch/one.txt\n"
                 "12:00AM DBG decode warning is part of a fragment preview\n"
                 "12:00AM INF scanned ~11 bytes (11 bytes) in 1ms\n"
                 "12:00AM WRN leaks found: 1\n")
        expected = [Path("/batch/one.txt")]
        self.assertTrue(_complete_traversal(trace, expected, 1, 11))
        self.assertFalse(_complete_traversal(trace.replace("path=/batch/one.txt", "path=/batch/one.txt.unexpected"), expected, 1, 11))
        for message in ("WRN issue reading file", "DBG skipping binary file", "TRC skipping fragment: size",
                        "WRN no leaks found in partial scan", "ERR other error", "TRC skipping empty fragment"):
            self.assertFalse(_complete_traversal(trace + "12:00AM " + message, expected, 1, 11))

    def test_positive_in_first_chunk_preserves_proofs_from_the_rest(self):
        scanner = Scanner()
        scanner._batch_supported = True
        clean = "ordinary text for another batch"
        with patch("macfiles.secrets.BATCH_BYTES", 16):
            with self.assertRaises(NeedsRedaction):
                with scanner.staged_batch():
                    scanner.findings("token = " + token())
                    scanner.findings(clean)
                    scanner.verify_pending()
        with patch("macfiles.secrets.subprocess.run") as run:
            self.assertEqual(scanner.findings(clean), [])
            run.assert_not_called()

    def test_positive_in_drained_early_batch_forces_redaction(self):
        scanner = Scanner()
        clean = [f"Ordinary clean input {i}" for i in range(BATCH_WORKERS)]
        with patch("macfiles.secrets.BATCH_BYTES", 16), self.assertRaises(NeedsRedaction):
            with scanner.staged_batch():
                for text in ["token = " + token(), *clean]:
                    scanner.findings(text)
                scanner.verify_pending()
        self.assertEqual(scanner._clean_inputs, {hashlib.sha256(text.encode()).digest() for text in clean})

    def test_pid_interrupt_stops_concurrent_processes_promptly(self):
        scanner = Scanner()
        real_popen = subprocess.Popen
        children = []
        ready = threading.Event()

        def spawn(args, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(4)"], **kwargs)
            children.append(child)
            if len(children) == 2:
                ready.set()
            return child

        def interrupt():
            if ready.wait(2):
                os.kill(os.getpid(), signal.SIGINT)

        sender = threading.Thread(target=interrupt)
        sender.start()
        started = time.monotonic()
        try:
            with patch("macfiles.secrets.BATCH_BYTES", 16), patch("subprocess.Popen", side_effect=spawn):
                with self.assertRaises(KeyboardInterrupt), scanner.staged_batch():
                    scanner.findings("First synthetic fixture")
                    scanner.findings("Second synthetic fixture")
                    scanner.verify_pending()
        finally:
            sender.join()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.poll() is not None for child in children))
        self.assertFalse(scanner._clean_inputs)

    def test_parallel_stdin_fallback_keeps_the_same_verdicts(self):
        scanner = Scanner()
        clean = "Synthetic clean input for parallel fallback"
        with patch("macfiles.secrets.BATCH_BYTES", 16), patch(
                "macfiles.secrets._complete_traversal", return_value=False):
            with self.assertRaises(NeedsRedaction), scanner.staged_batch():
                scanner.findings("token = " + token())
                scanner.findings(clean)
                scanner.verify_pending()
        self.assertEqual(scanner._clean_inputs, {hashlib.sha256(clean.encode()).digest()})

    def test_stop_during_fallback_prevents_next_stdin_scan(self):
        scanner = Scanner()
        stop = threading.Event()

        def scan(mode, directory, **kwargs):
            (Path(directory) / 'report.json').write_text('[]')
            if mode == 'dir':
                return subprocess.CompletedProcess([], 0, '', '')
            stop.set()
            size = len(kwargs['input'].encode())
            return subprocess.CompletedProcess([], 0, '', f'12:00AM INF scanned ~{size} bytes ({size} bytes) in 1ms')

        with patch.object(scanner, '_scan', side_effect=scan) as calls:
            with self.assertRaisesRegex(ToolError, 'scan cancelled'):
                scanner._verify_batch({b'one': b'First fixture', b'two': b'Second fixture'}, stop)
        self.assertEqual([call.args[0] for call in calls.call_args_list], ['dir', 'dir', 'stdin'])

    def test_stop_during_left_half_prevents_any_further_scan(self):
        scanner = Scanner()
        stop = threading.Event()
        calls = []

        def scan(mode, directory, **kwargs):
            calls.append(mode)
            if len(calls) == 2:
                stop.set()
            (Path(directory) / "report.json").write_text("[]")
            return subprocess.CompletedProcess([], 0, "", "")

        with patch.object(scanner, "_scan", side_effect=scan):
            with self.assertRaisesRegex(ToolError, "scan cancelled"):
                scanner._verify_batch({bytes([i]): b"synthetic text" for i in range(4)}, stop)
        self.assertEqual(calls, ["dir", "dir"])

    def test_findings_many_rejects_a_missing_report_before_caching(self):
        scanner = Scanner()
        texts = ["An independently checked fixture", "A fixture with no report"]
        with patch.object(scanner, "_batch_reports", side_effect=lambda pending, stop: {next(iter(pending)): []}):
            with self.assertRaisesRegex(ToolError, "missing or unexpected input reports"):
                scanner.findings_many(texts, batch_bytes=10000)
        self.assertEqual(scanner._clean_inputs, set())

    def test_cancellable_stdin_delivers_all_pending_input(self):
        text = 'Synthetic fixture Η' * 10000
        result = _run_cancellable(
            [sys.executable, '-c', 'import sys,time; time.sleep(.40); sys.stdout.write(sys.stdin.read())'],
            {'timeout': 5, 'encoding': 'utf-8'}, threading.Event(), text)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, text)

    def test_directory_reports_match_stdin_and_fall_back_on_ambiguous_attribution(self):
        import base64
        texts = ["ordinary clean fixture", "set key\ntoken = " + token(),
                 base64.b64encode(("token = " + token()).encode()).decode()]
        fields = ('RuleID', 'Secret', 'StartLine', 'EndLine', 'StartColumn', 'EndColumn')

        def compare(reports):
            return [sorted(tuple(row[k] for k in fields) for row in report) for report in reports]

        expected = compare([Scanner().findings(text) for text in texts])
        self.assertTrue(expected[1] and expected[2])
        scanner = Scanner()
        self.assertEqual(compare(scanner.findings_many(texts, batch_bytes=80)), expected)
        self.assertEqual(scanner._clean_inputs, {hashlib.sha256(texts[0].encode()).digest()})
        scanner = Scanner()
        original = scanner._directory_report

        def wrong_file(*args):
            complete, rows, labels, skipped = original(*args)
            for row in rows:
                row['File'] = 'unverified path'
            return complete, rows, labels, skipped

        with patch.object(scanner, '_directory_report', side_effect=wrong_file), patch.object(
                scanner, '_scan_stdin', wraps=scanner._scan_stdin) as fallback:
            self.assertEqual(compare(scanner.findings_many(texts, batch_bytes=10000)), expected)
            self.assertEqual(fallback.call_count, 2)

    def test_directory_report_voids_binary_skip_and_uses_checked_stdin(self):
        scanner = Scanner()
        scanner._batch_supported = True
        secret = token()
        text = "%PDF-1.4 fixture\ntoken = " + secret + "\n"
        with patch.object(scanner, '_scan_stdin', wraps=scanner._scan_stdin) as fallback:
            found, clean = scanner.findings_many([text, "synthetic harmless"], batch_bytes=1000)
        self.assertEqual([row["Secret"] for row in found], [secret])
        self.assertEqual(clean, [])
        self.assertTrue(any(call.args[0] == text for call in fallback.call_args_list))
        self.assertNotIn(hashlib.sha256(text.encode()).digest(), scanner._clean_inputs)

    def test_binary_skip_hint_uses_two_directory_runs_in_both_routes(self):
        ordinary = "Synthetic clean header"
        binary = "MZ synthetic subject\ntoken = " + token()
        positive = "Ordinary subject\ntoken = " + token()
        for staged in (False, True):
            scanner = Scanner()
            with self.subTest(staged=staged), patch.object(
                    scanner, "_scan_stdin", wraps=scanner._scan_stdin) as fallback, patch.object(
                    scanner, "_directory_report", wraps=scanner._directory_report) as directory:
                if staged:
                    with scanner.staged_batch(), self.assertRaises(NeedsRedaction):
                        for text in (ordinary, binary, positive):
                            scanner.findings(text)
                        scanner.verify_pending()
                else:
                    reports = scanner.findings_many([ordinary, binary, positive], batch_bytes=10000)
                    self.assertEqual([bool(rows) for rows in reports], [False, True, True])
                self.assertEqual([call.args[0] for call in fallback.call_args_list], [binary, "\n" + binary])
                self.assertEqual(directory.call_count, 2)
                self.assertEqual(scanner._clean_inputs, {hashlib.sha256(ordinary.encode()).digest()})

    def test_binary_skip_hint_supplies_no_verdict_for_either_partition(self):
        scanner = Scanner()
        texts = ["First token = " + token(), "Second token = " + token(), "A clean fixture"]
        scan = scanner._scan
        calls = []

        def incomplete_parent(mode, directory, **kwargs):
            calls.append(mode)
            if len(calls) == 1:
                (Path(directory) / "report.json").write_text("[]")
                trace = ("12:00AM DBG skipping binary file mime_type=application/pdf path=inputs/0.txt\n"
                         "12:00AM DBG skipping binary file mime_type=application/pdf path=foreign.txt")
                return subprocess.CompletedProcess([], 0, "", trace)
            return scan(mode, directory, **kwargs)

        with patch.object(scanner, "_scan", side_effect=incomplete_parent):
            reports = scanner.findings_many(texts, batch_bytes=10000)
        self.assertEqual(calls, ["dir", "stdin", "dir"])
        self.assertEqual([bool(rows) for rows in reports], [True, True, False])
        self.assertEqual(scanner._clean_inputs, {hashlib.sha256(texts[-1].encode()).digest()})

    def test_verdict_contract_covers_changes_to_proof_and_attribution(self):
        sources = (Scanner.findings, Scanner.findings_many, Scanner._batch_reports,
                   Scanner._directory_report, Scanner._verify_batch, Scanner._checked_stdin,
                   Scanner._scan_stdin, secrets._diagnostics, secrets._complete_traversal,
                   secrets._binary_skip_hints)
        parts = [*map(inspect.getsource, sources), secrets.LOG_LINE.pattern, secrets.BYTE_SUMMARY.pattern,
                 secrets.BINARY_SKIP_PATH.pattern]
        actual = hashlib.sha256("\n".join(parts).encode()).hexdigest()
        contracts = {2: "bf250286869d40fa3efb03141932445933c10366951c12a39f0f3486a6575dfc"}
        self.assertEqual(actual, contracts.get(Scanner.VERDICT_CONTRACT),
                         "Review any change to coverage or findings, then pin the source digest and contract.")

    def test_stopped_batch_never_starts_stdin_fallback(self):
        scanner = Scanner()
        stop = threading.Event()

        def scan(mode, directory, **kwargs):
            self.assertEqual(mode, 'dir')
            (Path(directory) / 'report.json').write_text('[]')
            stop.set()
            return subprocess.CompletedProcess([], 0, '', '')

        with patch.object(scanner, '_scan', side_effect=scan) as scans:
            with self.assertRaisesRegex(ToolError, 'scan cancelled'):
                scanner._verify_batch({b'digest': b'Synthetic incomplete batch'}, stop)
        scans.assert_called_once()

    def test_directory_workers_overlap_and_failed_batch_cannot_seed_verdicts(self):
        scanner = Scanner()
        scanner._batch_supported = True
        rendezvous = threading.Barrier(2)
        texts = ["first concurrent input", "failing concurrent input"]
        verify = scanner._verify_batch

        def scan(pending, stop):
            rendezvous.wait(5)
            if next(iter(pending.values())).decode() == texts[1]:
                raise ToolError("Synthetic batch failure")
            return verify(pending, stop)

        with patch("macfiles.secrets.BATCH_BYTES", 16), patch.object(scanner, "_verify_batch", side_effect=scan):
            with self.assertRaisesRegex(ToolError, "Synthetic batch failure"):
                with scanner.staged_batch():
                    for text in texts:
                        scanner.findings(text)
                    scanner.verify_pending()
        with patch.object(scanner, "_scan", wraps=scanner._scan) as scans:
            self.assertEqual(scanner.findings(texts[1]), [])
            self.assertEqual([call.args[0] for call in scans.call_args_list], ["stdin"])

    def test_batch_uses_stable_relative_paths_under_an_ignored_parent(self):
        scanner = Scanner()
        scanner._batch_supported = True
        with tempfile.TemporaryDirectory() as root:
            ignored = Path(root) / "node_modules"
            ignored.mkdir()
            with patch("tempfile.tempdir", str(ignored)), patch(
                "macfiles.secrets.subprocess.run", wraps=subprocess.run
            ) as run:
                with scanner.staged_batch():
                    scanner.findings("ordinary text")
                    scanner.verify_pending()
            self.assertEqual([call.args[0][1:3] for call in run.call_args_list], [["dir", "inputs"]])

    def test_batch_falls_back_if_a_staged_file_cannot_be_reverified(self):
        scanner = Scanner()
        scanner._batch_supported = True
        real = subprocess.run
        def run(args, **kwargs):
            result = real(args, **kwargs)
            if args[1] == "dir":
                (Path(kwargs["cwd"]) / args[2] / "0.txt").unlink()
            return result
        with patch("macfiles.secrets.subprocess.run", side_effect=run) as detector:
            with scanner.staged_batch():
                scanner.findings("ordinary synthetic text")
                scanner.verify_pending()
        self.assertEqual([call.args[0][1] for call in detector.call_args_list], ["dir", "stdin"])

    def test_both_modes_disable_ambient_color(self):
        original = subprocess.run
        with patch.dict(os.environ, {"NO_COLOR": "0"}), patch(
            "macfiles.secrets.subprocess.run", wraps=original
        ) as run:
            scanner = Scanner()
            scanner.findings("ordinary stdin")
            with scanner.staged_batch():
                scanner.findings("ordinary directory")
                scanner.verify_pending()
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["version", "stdin", "dir"])
        self.assertTrue(all(call.kwargs["env"]["NO_COLOR"] == "1" for call in run.call_args_list))

    def test_byte_count_is_required_even_when_each_path_was_visited(self):
        trace = ("12:00AM TRC scanning path path=inputs/0.txt\n"
                 "12:00AM INF scanned ~5 bytes (5 bytes) in 1ms\n")
        self.assertTrue(_complete_traversal(trace, ["inputs/0.txt"], 0, 5))
        self.assertFalse(_complete_traversal(trace, ["inputs/0.txt"], 0, 6))
        self.assertFalse(_complete_traversal(trace.splitlines()[0], ["inputs/0.txt"], 0, 5))

    def test_duplicate_byte_count_cannot_supply_traversal_proof(self):
        trace = ("12:00AM TRC scanning path path=inputs/0.txt\n"
                 "12:00AM INF scanned ~2 bytes (2 bytes) in 1ms\n"
                 "12:00AM INF scanned ~5 bytes (5 bytes) in 1ms\n")
        self.assertFalse(_complete_traversal(trace, ["inputs/0.txt"], 0, 5))

    def test_unattributed_batch_finding_cannot_seed_clean_inputs(self):
        scanner = Scanner()
        clean = "ordinary candidate"
        real = subprocess.run
        def run(args, **kwargs):
            result = real(args, **kwargs)
            if args[1] == "dir":
                report = Path(args[args.index("--report-path") + 1])
                findings = json.loads(report.read_bytes())
                for finding in findings:
                    finding["File"] = "unknown.txt"
                report.write_text(json.dumps(findings))
            return result
        with patch("macfiles.secrets.subprocess.run", side_effect=run):
            with self.assertRaises(NeedsRedaction):
                with scanner.staged_batch():
                    scanner.findings(clean)
                    scanner.findings("token = " + token())
                    scanner.verify_pending()
        with patch("macfiles.secrets.subprocess.run", wraps=real) as run:
            self.assertEqual(scanner.findings(clean), [])
            run.assert_not_called()  # The independently proved half is clean.
        self.assertNotIn(hashlib.sha256(("token = " + token()).encode()).digest(), scanner._clean_inputs)

    def test_binary_directory_skip_reaches_stdin_detection(self):
        scanner = Scanner()
        text = "x" * 32769 + "CD001\ntoken = " + token()
        with patch("macfiles.secrets.subprocess.run", wraps=subprocess.run) as run:
            with self.assertRaises(NeedsRedaction):
                with scanner.staged_batch():
                    scanner.findings(text)
                    scanner.verify_pending()
        modes = [call.args[0][1] for call in run.call_args_list]
        self.assertEqual(modes[0], "dir")
        self.assertIn("stdin", modes)
        self.assertTrue(scanner.findings(text))

    def test_scanner_failure_does_not_publish_and_generator_retry_retains_source(self):
        with tempfile.TemporaryDirectory() as d, Store(Path(d)/'data') as store:
            row=record(); row['html']='<p>token = '+token()+'</p>'
            store.publish((r for r in [row]),copy.deepcopy(DEFAULT),Scanner(),{})
            manifest=store.load(DEFAULT); self.assertEqual(manifest['counts']['notes'],1)
            self.assertNotIn(token(),store.read_private(Path('records')/(manifest['records'][0]['record_id']+'.json')))
            prior=(store.current/'manifest.json').read_bytes()
            scanner=Scanner(); scanner._batch_supported=True
            with patch.object(scanner,'verify_pending',side_effect=ToolError('failed')):
                with self.assertRaises(ToolError): store.publish([record('other')],DEFAULT,scanner,{})
            self.assertEqual((store.current/'manifest.json').read_bytes(),prior)

    def test_policy_change_during_batch_revokes_before_publication(self):
        with tempfile.TemporaryDirectory() as d, Store(Path(d)/'data') as store:
            allowed=[True]; scanner=Scanner(); original=scanner.verify_pending
            def verify(): original(); allowed[0]=False
            with patch.object(scanner,'verify_pending',side_effect=verify), self.assertRaisesRegex(ToolError,'Config changed'):
                store.publish([record()],DEFAULT,scanner,{},policy_guard=lambda:allowed[0])
            self.assertFalse(store.current.exists())

    def test_stable_manifest_only_secret_blocks_all_publication_paths(self):
        from macfiles.common import encoded
        from macfiles.source_refresh import refresh_source
        from macfiles.scan_ledger import REFRESH_METADATA
        config = copy.deepcopy(DEFAULT)
        config['notes'].update(enabled=True, include='all')
        config['reminders']['enabled'] = False
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'data'
            config_path = root.parent / 'config.json'
            config_path.write_bytes(encoded(config))
            with Store(root) as store:
                store.publish([record()], config, Scanner(), {})
                paths = (Path('manifest.json'), REFRESH_METADATA, Path('reading/README.md'))
                before = {path: (store.current / path).read_bytes() for path in paths}
            write_metadata = Store.write_metadata

            def inject(store, manifest, scanner):
                if not store.private_worker:
                    manifest['records'][0]['title'] = 'token = ' + token()
                return write_metadata(store, manifest, scanner)

            with patch.object(Store, 'write_metadata', new=inject):
                for source in (None, 'notes'):
                    with self.subTest(direct_source=source), Store(root) as store:
                        with self.assertRaisesRegex(ToolError, 'Merged export metadata failed'):
                            store.publish([record()], config, Scanner(), {}, refreshed_source=source)
                        self.assertEqual({path: (store.current / path).read_bytes() for path in paths}, before)
                with patch('macfiles.source_refresh._small', return_value=False), patch(
                        'macfiles.source_refresh.Notes.read_incremental', return_value=([record()], {}, {}, {})):
                    with self.assertRaisesRegex(ToolError, 'Merged export metadata failed'):
                        refresh_source(root, config, config_path, 'notes')
                current = root / 'state/current'
                self.assertEqual({path: (current / path).read_bytes() for path in paths}, before)

    def test_private_worker_metadata_still_scanned_at_final_publication(self):
        from macfiles.source_refresh import refresh_source
        from macfiles.common import encoded
        row = {'source': 'reminders', 'source_id': 'test', 'title': 'ordinary', 'text': '', 'attachments': []}
        config = copy.deepcopy(DEFAULT)
        config['reminders'].update(enabled=True, include='all')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'data'
            path = Path(directory) / 'config.json'
            path.write_bytes(encoded(config))
            with Store(root) as store:
                store.publish([row], config, Scanner(), {})
                before = (store.current / 'manifest.json').read_bytes()
            with patch('macfiles.source_refresh.Reminders.read', return_value=([row], {'untrusted': 'token = ' + token()})):
                with self.assertRaises(ToolError):
                    refresh_source(root, config, path, 'reminders')
            self.assertEqual((root / 'state/current/manifest.json').read_bytes(), before)
            self.assertFalse(list((root / 'state').glob('work-*')))
