import copy
import os
import stat
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from macfiles import reuse, secrets
from macfiles.common import ToolError, digest, encoded
from macfiles.config import DEFAULT
from macfiles.scan_ledger import FILENAME, REFRESH_METADATA
from macfiles.secrets import Scanner
from macfiles.source_refresh import refresh_source
from macfiles.store import Store, record_key
from test_secrets import token
from test_store import record


@unittest.skipUnless(shutil.which("gitleaks"), "Gitleaks required")
class ScanLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch("macfiles.helper.identity", return_value="synthetic-helper-identity"))
        self.root = Path(directory.name) / "data"

    def publish(self, records, full=False):
        with Store(self.root) as store:
            scanner = Scanner()
            m = store.publish(records, DEFAULT, scanner, {}, full=full)
            return m, scanner.ledger.load(store.current)[1]

    def test_exact_detector_input_survives_exporter_change(self):
        item = record()
        _, first = self.publish([item])
        self.assertTrue(first)
        # Force the ordinary output receipts cold while leaving the detector identity alone.
        with patch("macfiles.reuse.environment", return_value="new-exporter"), patch(
            "macfiles.secrets.subprocess.run", wraps=subprocess.run
        ) as detector:
            m, second = self.publish([item])
            self.assertEqual(m["refresh_work"]["records_rebuilt"], 1)
        self.assertEqual(first[f"{record_key(item)}/source"], second[f"{record_key(item)}/source"])
        data = [call for call in detector.call_args_list if call.args[0][1] == "stdin"]
        self.assertEqual(data, [])
        scanner = Scanner()
        with Store(self.root) as store:
            scanner.ledger.begin(store.current, full=False)
            self.assertIn(bytes.fromhex(digest(encoded(item))), scanner._clean_inputs)
            self.assertNotIn(bytes.fromhex(digest(encoded(item) + b" ")), scanner._clean_inputs)

    def test_visible_text_verdict_stays_in_its_notes_source_scope(self):
        notes = [record('one'), record('two')]
        for item in notes:
            item['html'] = '<span>Visible text </span><em>' + item['source_id'] + '</em>'
        _, ledger = self.publish(notes)
        for item in notes:
            value = encoded('Visible text ' + item['source_id'])
            scope = f"{record_key(item)}/source"
            self.assertIn(bytes.fromhex(digest(value)), ledger[scope])

    def test_warm_refresh_scans_only_the_changed_refresh_metadata(self):
        config = copy.deepcopy(DEFAULT)
        config['notes'].update(enabled=True, include='all')
        config['reminders']['enabled'] = False
        config_path = self.root.parent / 'config.json'
        config_path.write_bytes(encoded(config))
        with Store(self.root) as store:
            store.publish([record()], config, Scanner(), {})
            manifest = (store.current / 'manifest.json').read_bytes()
            guide = (store.knowledge / 'notes/README.md').read_bytes()
        for direct in (False, True):
            with self.subTest(direct=direct):
                scanner = Scanner()
                received = []
                original = scanner._scan

                def scan(mode, directory, **kwargs):
                    self.assertEqual(mode, 'dir')
                    received.extend(path.read_text() for path in (Path(directory) / 'inputs').iterdir())
                    return original(mode, directory, **kwargs)

                with patch.object(scanner, '_scan', side_effect=scan), patch(
                        'macfiles.source_refresh.Scanner', return_value=scanner), patch(
                        'macfiles.source_refresh._small', return_value=direct), patch(
                        'macfiles.source_refresh.Notes.read_incremental', return_value=([record()], {}, {}, {})):
                    refresh_source(self.root, config, config_path, 'notes')
                with Store(self.root) as store:
                    self.assertEqual((store.current / 'manifest.json').read_bytes(), manifest)
                    self.assertIn(b'Last refreshed:', (store.knowledge / 'notes/README.md').read_bytes())
                    status_bytes = (store.current / REFRESH_METADATA).read_bytes()
                    status = json.loads(status_bytes)
                    self.assertIn(status_bytes.decode(), received)
                    self.assertTrue(any('Last refreshed:' in value for value in received))
                    self.assertGreater(status['reading_bytes'], 0)
                    self.assertEqual(store.load(config)['refreshed'], status['refreshed'])

    def test_refresh_metadata_requires_all_observation_fields(self):
        self.publish([record()])
        with Store(self.root) as store:
            sidecar = store.current / REFRESH_METADATA
            status = json.loads(sidecar.read_bytes())
            status.pop('sources')
            sidecar.write_bytes(encoded(status))
            with self.assertRaisesRegex(ToolError, 'invalid refresh metadata'):
                store.load(DEFAULT)

    def test_unknown_manifest_version_cannot_load(self):
        self.publish([record()])
        with Store(self.root) as store:
            path = store.current / 'manifest.json'
            data = encoded(dict(json.loads(path.read_bytes()), version=4))
            path.write_bytes(data)
            sidecar = store.current / REFRESH_METADATA
            sidecar.write_bytes(encoded(dict(json.loads(sidecar.read_bytes()), manifest_sha256=digest(data))))
            with self.assertRaisesRegex(ToolError, 'Export format changed'):
                store.load(DEFAULT)

    def test_refresh_metadata_cannot_be_reused_with_another_manifest(self):
        self.publish([record()])
        with Store(self.root) as store:
            scanner = Scanner()
            self.assertTrue(scanner.ledger.load(store.current)[1])
            path = store.current / REFRESH_METADATA
            status = json.loads(path.read_bytes())
            status['manifest_sha256'] = '0' * 64
            path.write_bytes(encoded(status))
            self.assertEqual(scanner.ledger.load(store.current), (None, {}))
            with self.assertRaisesRegex(ToolError, 'invalid refresh metadata'):
                store.load(DEFAULT)

    def test_existing_v2_manifest_is_rejected_and_rebuilt_on_refresh(self):
        self.publish([record()])
        with Store(self.root) as store:
            old = store.load(DEFAULT)
            (store.current / REFRESH_METADATA).unlink()
            (store.current / 'manifest.json').write_bytes(encoded(dict(old, version=2)))
            with self.assertRaisesRegex(ToolError, "Export format changed"):
                store.load(DEFAULT)
            store.publish([record()], DEFAULT, Scanner(), {})
            self.assertEqual(store.load(DEFAULT)['version'], 3)
            self.assertTrue((store.current / REFRESH_METADATA).is_file())

    def test_binary_config_and_flags_bind_the_ledger(self):
        self.publish([record()])
        with Store(self.root) as store:
            for field, value in (
                ("RULES", secrets.RULES + b"\n"),
                ("ARGV", dict(secrets.ARGV, stdin=secrets.ARGV["stdin"] + ("--redact",))),
            ):
                with self.subTest(field=field), patch.object(secrets, field, value):
                    self.assertEqual(Scanner().ledger.load(store.current), (None, {}))
            real = secrets.hashlib.sha256
            with patch.object(secrets.hashlib, "sha256", side_effect=lambda data=b"": real(data + b"binary update")):
                self.assertEqual(Scanner().ledger.load(store.current), (None, {}))

    def test_verdict_contract_invalidates_shared_ledger(self):
        self.publish([record()])
        with Store(self.root) as store:
            original = Scanner()
            self.assertTrue(original.ledger.load(store.current)[1])
            with patch.object(Scanner, "VERDICT_CONTRACT", Scanner.VERDICT_CONTRACT + 1):
                updated = Scanner()
                self.assertNotEqual(updated.identity, original.identity)
                self.assertEqual(updated.ledger.load(store.current), (None, {}))

    def test_overlapping_package_change_cannot_load_or_mint_ledger(self):
        item = record()
        self.publish([item])
        changed = dict(reuse.LOADED_CODE, **{"new/module.py": "new code"})
        scanner = Scanner()
        with Store(self.root) as store, patch.object(reuse, "code_identity", return_value=changed):
            self.assertEqual(scanner.ledger.load(store.current), (None, {}))
            store.publish([item], DEFAULT, scanner, {})
            self.assertFalse((store.current / FILENAME).exists())

    def test_full_ignores_prior_clean_proofs(self):
        item = record()
        self.publish([item])
        with Store(self.root) as store:
            scanner = Scanner()
            scanner.ledger.begin(store.current, full=True)
            self.assertFalse(scanner._clean_inputs)
        with patch("macfiles.secrets.subprocess.run", wraps=subprocess.run) as detector:
            self.publish([item], full=True)
        scanned = [call for call in detector.call_args_list if call.args[0][1] in ("dir", "stdin")]
        self.assertTrue(scanned)

    def test_positive_and_failed_inputs_do_not_seed_the_ledger(self):
        item = record()
        item["html"] = "<p>token = " + token() + "</p>"
        _, references = self.publish([item])
        self.assertTrue(references)
        self.assertNotIn(bytes.fromhex(digest(encoded(item))), set().union(*references.values()))
        with Store(self.root) as store:
            before = (store.current / FILENAME).read_bytes()
            scanner = Scanner()
            with patch.object(scanner, "verify_pending", side_effect=secrets.ToolError("synthetic failure")):
                with self.assertRaises(secrets.ToolError):
                    store.publish([record("new item")], DEFAULT, scanner, {})
            self.assertEqual((store.current / FILENAME).read_bytes(), before)

    def test_digests_of_deleted_or_replaced_records_are_pruned(self):
        old, other = record("old"), record("other")
        _, prior = self.publish([old, other])
        key = record_key(old)
        prior_source = prior[f"{key}/source"]
        other_refs = set().union(*(values for scope, values in prior.items() if not scope.startswith(key)))
        unique_old = prior_source - other_refs
        self.assertTrue(unique_old)
        old["html"] = "<p>changed entirely</p>"
        _, newer = self.publish([old, other])
        self.assertTrue(prior_source - newer[f"{key}/source"])
        _, final = self.publish([other])
        self.assertFalse(any(scope.startswith(key) for scope in final))
        self.assertFalse(unique_old & set().union(*final.values()))

    def test_source_worker_preserves_other_current_scopes_until_full_refresh(self):
        config = copy.deepcopy(DEFAULT)
        for source in ("notes", "reminders"):
            config[source].update(enabled=True, include="all")
        path = self.root.parent / "config.json"
        path.write_bytes(encoded(config))
        reminder = {"source": "reminders", "source_id": "reminder", "title": "Reminder", "attachments": []}
        scanner = Scanner()
        with Store(self.root) as store:
            store.publish([record(), reminder], config, scanner, {})
            old = scanner.ledger.load(store.current)[1]
        key = record_key(reminder)
        reminder_scopes = {k: v for k, v in old.items() if k.startswith(key)}
        self.assertTrue(reminder_scopes)
        with patch("macfiles.source_refresh._small", return_value=False), patch(
            "macfiles.source_refresh.Notes.read_incremental", return_value=([record("two")], {}, {}, {})
        ):
            refresh_source(self.root, config, path, "notes")
        with Store(self.root) as store:
            after = scanner.ledger.load(store.current)[1]
            self.assertEqual(reminder_scopes, {k: v for k, v in after.items() if k.startswith(key)})
        with patch("macfiles.source_refresh.Notes.read", return_value=([record("two")], {})):
            refresh_source(self.root, config, path, "notes", full=True)
        with Store(self.root) as store:
            self.assertEqual(reminder_scopes, {k: v for k, v in scanner.ledger.load(store.current)[1].items() if k.startswith(key)})

    def test_invalid_integrity_and_public_mode_are_ignored(self):
        self.publish([record()])
        with Store(self.root) as store:
            file = store.current / FILENAME
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            raw = file.read_bytes()
            value = json.loads(raw)
            value["references"]["metadata"] = ["0" * 64]
            file.write_bytes(encoded(value))
            self.assertEqual(Scanner().ledger.load(store.current), (None, {}))
            file.write_bytes(raw)
            file.chmod(0o644)
            self.assertEqual(Scanner().ledger.load(store.current), (None, {}))
            file.chmod(0o600)
            manifest = store.current / "manifest.json"
            manifest.write_bytes(manifest.read_bytes() + b" ")
            self.assertEqual(Scanner().ledger.load(store.current), (None, {}))

    def test_full_publication_clears_a_reused_scanners_clean_memo(self):
        item = record()
        scanner = Scanner()
        with Store(self.root) as store:
            store.publish([item], DEFAULT, scanner, {})
            self.assertTrue(scanner._clean_inputs)
            record_bytes = encoded(item)
            seen = []
            real = subprocess.run
            def run(args, **kwargs):
                if args[1] == "dir":
                    seen.extend(path.read_bytes() for path in (Path(kwargs["cwd"]) / args[2]).iterdir())
                return real(args, **kwargs)
            with patch("macfiles.secrets.subprocess.run", side_effect=run):
                store.publish([item], DEFAULT, scanner, {}, full=True)
            self.assertIn(record_bytes, seen)

    def test_binary_replacement_before_save_is_rejected(self):
        executable = self.root.parent / "gitleaks"
        shutil.copyfile(Scanner().executable, executable)
        executable.chmod(0o700)
        scanner = Scanner(executable=str(executable))
        with executable.open("ab") as output:
            output.write(b"replacement")
        with Store(self.root) as store:
            store.stage.mkdir()
            (store.stage / "manifest.json").write_bytes(b"{}")
            with self.assertRaisesRegex(secrets.ToolError, "changed"):
                scanner.save_ledger(store)
            self.assertFalse((store.stage / FILENAME).exists())

    def test_ledger_requires_a_private_regular_file_owned_by_current_user(self):
        self.publish([record()])
        with Store(self.root) as store:
            scanner = Scanner()
            original = os.fstat
            for owner, mode in ((os.getuid() + 1, stat.S_IFREG), (os.getuid(), stat.S_IFDIR)):
                def fake(fd):
                    actual = original(fd)
                    return SimpleNamespace(st_uid=owner, st_mode=mode | 0o600, st_size=actual.st_size)
                with self.subTest(owner=owner, mode=mode), patch("macfiles.scan_ledger.os.fstat", side_effect=fake):
                    self.assertEqual(scanner.ledger.load(store.current), (None, {}))
            file = store.current / FILENAME
            target = self.root / "ledger-target"
            file.rename(target)
            file.symlink_to(target)
            self.assertEqual(scanner.ledger.load(store.current), (None, {}))

    def test_ledger_rejects_bad_hash_or_scope_with_valid_checksum(self):
        self.publish([record()])
        with Store(self.root) as store:
            file = store.current / FILENAME
            original = file.read_bytes()
            for key, value in (("metadata", ["ab"]), ("unexpected-scope", ["a" * 64])):
                payload = json.loads(original)
                payload.pop("checksum")
                payload["references"][key] = value
                file.write_bytes(encoded(dict(payload, checksum=digest(encoded(payload)))))
                self.assertEqual(Scanner().ledger.load(store.current), (None, {}))

    def test_ledger_ignores_deep_json_and_bounds_file_reads(self):
        self.publish([record()])
        with Store(self.root) as store:
            file = store.current / FILENAME
            scanner = Scanner()
            with patch("macfiles.scan_ledger.MAX_LEDGER_BYTES", 8):
                self.assertEqual(scanner.ledger.load(store.current), (None, {}))
            file.write_bytes(b"[" * 4096 + b"0" + b"]" * 4096)
            self.assertEqual(scanner.ledger.load(store.current), (None, {}))
