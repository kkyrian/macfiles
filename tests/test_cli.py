import contextlib
import copy
import io
import json
import os
import shlex
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from macfiles.cli import main as cli_main
from macfiles.common import ToolError, encoded
from macfiles.config import DEFAULT
from macfiles.store import Store
from test_store import CleanScanner, record


def main(argv):
    # Tests exercise env wiring; the removed flags are rejected by cli_main itself.
    argv = list(argv)
    env = {}
    for flag, variable in (("--config", "MACFILES_CONFIG_DIR"), ("--data", "MACFILES_DATA_DIR")):
        if flag in argv:
            i = argv.index(flag)
            value = argv[i + 1]
            env[variable] = str(Path(value).parent) if flag == "--config" else value
            del argv[i:i + 2]
    # These legacy publisher scenarios concern Notes and Reminders only.
    if 'refresh' in argv and '--source' not in argv:
        argv += ['--source', 'notes', '--source', 'reminders']
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, env))
        stack.enter_context(patch('macfiles.permissions.require_notes'))
        stack.enter_context(patch('macfiles.configuration.require_notes'))
        from macfiles import source_refresh
        for module in ('commands', 'configuration', 'source_refresh'):
            stack.enter_context(patch('macfiles.' + module + '.Scanner', source_refresh.Scanner))
        stack.enter_context(patch('macfiles.commands.full_disk_access', return_value='allowed'))
        stack.enter_context(patch('macfiles.reuse.environment', return_value='synthetic-test-environment'))
        stack.enter_context(patch('macfiles.commands.launching_app', return_value='Terminal'))
        if 'refresh' in argv:
            from macfiles.generations import initialize
            from macfiles.config import DATA
            data_root = Path(env.get('MACFILES_DATA_DIR', DATA))
            initialize(data_root)
            (data_root / 'state/setup.json').write_text('{}')
        return cli_main(argv)


@contextlib.contextmanager
def local_timezone(name):
    try:
        with patch.dict(os.environ, {"TZ": name}):
            time.tzset()
            yield
    finally:
        time.tzset()


class CLITests(unittest.TestCase):



    def test_open_discards_unscanned_wrapper_output(self):
        with tempfile.TemporaryDirectory() as d:
            config, root = Path(d) / "config.json", Path(d) / "data"
            config.write_bytes(encoded(DEFAULT))
            r = record()
            r["source"] = "reminders"
            with Store(root) as s:
                manifest = s.publish([r], DEFAULT, CleanScanner(), {})
            output = io.StringIO()
            with patch("macfiles.cli.command", return_value="private native title"), contextlib.redirect_stdout(output):
                code = main(["--config", str(config), "--data", str(root), "open", manifest["records"][0]["record_id"]])
            self.assertEqual(code, 0)
            self.assertNotIn("private native title", output.getvalue())

    def test_reader_failure_after_policy_change_revokes(self):
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as d:
                config = copy.deepcopy(DEFAULT)
                config["notes"]["enabled"] = True
                path, root = Path(d) / "config.json", Path(d) / "data"
                path.write_bytes(encoded(config))
                with Store(root) as s:
                    s.publish([record()], config, CleanScanner(), {})
                def read(*args):
                    config["notes"]["exclude"] = ["newly-private"]
                    path.write_bytes(b"{" if corrupt else encoded(config))
                    raise ToolError("reader failed")
                with patch("macfiles.source_refresh.Scanner", CleanScanner), patch("macfiles.cli.Notes.read", side_effect=read), contextlib.redirect_stderr(io.StringIO()):
                    code = main(["--config", str(path), "--data", str(root), "refresh"])
                self.assertEqual(code, 1)
                self.assertFalse((root / "state/current").exists())
                self.assertFalse((root / "reading").is_symlink())

    def test_corrupt_config_at_entry_revokes(self):
        with tempfile.TemporaryDirectory() as d:
            config, root = Path(d) / "config.json", Path(d) / "data"
            with Store(root) as s:
                s.publish([record()], copy.deepcopy(DEFAULT), CleanScanner(), {})
            config.write_text("{")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--config", str(config), "--data", str(root), "refresh"]), 1)
            self.assertFalse((root / "state/current").exists())
            self.assertFalse((root / "reading").is_symlink())

    def test_interrupt_after_policy_change_revokes(self):
        with tempfile.TemporaryDirectory() as d:
            config = copy.deepcopy(DEFAULT)
            config["notes"]["enabled"] = True
            path, root = Path(d) / "config.json", Path(d) / "data"
            path.write_bytes(encoded(config))
            with Store(root) as s:
                s.publish([record()], config, CleanScanner(), {})
            def read(*args):
                config["notes"]["exclude"] = ["newly-private"]
                path.write_bytes(encoded(config))
                raise KeyboardInterrupt()
            with patch("macfiles.source_refresh.Scanner", CleanScanner), patch("macfiles.cli.Notes.read", side_effect=read), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--config", str(path), "--data", str(root), "refresh"]), 130)
            self.assertFalse((root / "state/current").exists())
            self.assertFalse((root / "reading").is_symlink())


class ReadableCLITests(unittest.TestCase):
    def setUp(self):
        self.enterContext(local_timezone("America/Chicago"))
        self.tmp = tempfile.TemporaryDirectory(prefix="macfiles-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.root = Path(self.tmp.name) / "data with spaces"
        self.config = copy.deepcopy(DEFAULT)
        for section in ("notes", "reminders"):
            self.config[section]["enabled"] = False
        self.config_path.write_bytes(encoded(self.config))
        from macfiles.generations import initialize
        initialize(self.root)
        (self.root / "state/setup.json").write_text("{}")
        self.args = ["--config", str(self.config_path), "--data", str(self.root)]

    def invoke(self, *args, base=True):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = main((self.args if base else []) + list(args))
        return code, output.getvalue(), errors.getvalue()

    def result(self, *args):
        code, output, errors = self.invoke("--json", *args)
        self.assertEqual(code, 0, errors)
        return json.loads(output)

    def publish(self, rows, *, refreshed="2026-09-01T00:00:00+00:00", stats=None):
        with Store(self.root) as store, patch("macfiles.store.utcnow", return_value=refreshed):
            return store.publish(rows, self.config, CleanScanner(), stats or {})

    def note(self, rid="one", title="Synthetic example", body="hello", folder="Research"):
        row = record(rid)
        row.update(title=title, html="<p>" + body + "</p>",
                   folder={"id": folder, "account_id": "synthetic-account", "account": "Test Account", "path": [folder]})
        return row

    def reminder(self, rid, *, due=None, completed=None):
        row = {"source": "reminders", "source_id": rid, "title": "Synthetic " + rid,
               "text": "Synthetic reminder body", "account": "Test Account", "account_id": "synthetic-account",
               "properties": {"listName": "Tasks", "listID": "test-list"}, "attachments": []}
        if due is not None:
            row["properties"]["dueDate"] = due
        if completed is not None:
            row["properties"]["isCompleted"] = completed
        return row
















    def test_status_age_counts_coverage_and_attempt_without_records(self):
        self.config['notes'].update(enabled=True, include='all')
        self.config_path.write_bytes(encoded(self.config))
        self.publish([self.note()], stats={'notes': {'skipped_locked': 2}})
        with Store(self.root) as store:
            store.attempt('failed-notes', 'Reader timed out: macfiles-eventkit')
        code, output, errors = self.invoke('status')
        self.assertEqual(code, 0, errors)
        self.assertLessEqual(len(output.splitlines()), 20)
        self.assertIn('Notes', output)
        self.assertIn('stale', output)
        self.assertNotIn('Synthetic example', output)
        status = self.result('status')['sources']['notes']
        self.assertGreater(status['age_seconds'], 0)
        self.assertEqual(status['count'], 1)
        self.assertNotIn('records', status)
        self.assertEqual(status['last_attempt']['state'], 'failed-notes')
        self.assertEqual(status['last_attempt']['error'], 'Reader timed out: macfiles-eventkit')


    def test_status_without_export_is_honest(self):
        self.config['notes']['enabled'] = True
        self.config_path.write_bytes(encoded(self.config))
        status = self.result('status')['sources']['notes']
        self.assertIsNone(status['age_seconds'])
        self.assertIsNone(status['last_attempt'])
        self.assertEqual(status['state'], 'never copied')
        self.assertIn('never copied', self.invoke('status')[1])


    def test_refresh_progress_metadata_only_and_summary(self):
        self.config['notes'].update(enabled=True, include='all')
        self.config_path.write_bytes(encoded(self.config))
        with patch('macfiles.source_refresh.Scanner', CleanScanner), patch('macfiles.cli.Notes.read', return_value=([self.note(title='Private native title')], {})):
            code, output, errors = self.invoke('refresh', '--json')
        self.assertEqual(code, 0, errors)
        self.assertIn('Reading notes...', errors)
        self.assertRegex(errors, r'Read notes: 1 records in [0-9.]+s')
        self.assertIn('Building and scanning notes files...', errors)
        self.assertNotIn('Private native title', output + errors)
        status = json.loads(output)['sources']['notes']
        self.assertNotIn('records', status)
        self.assertEqual(status['count'], 1)
        self.assertEqual(status['state'], 'partial')


    def test_scanner_required_before_read_failure_preserves_same_policy_snapshot(self):
        self.config["notes"]["enabled"] = True
        self.config_path.write_bytes(encoded(self.config))
        previous = self.publish([self.note()])
        with patch("macfiles.source_refresh.Scanner", side_effect=ToolError("Required executable missing: gitleaks")), patch("macfiles.cli.Notes.read") as reader:
            code, output, errors = self.invoke("refresh", "--json")
        self.assertEqual(code, 1)
        self.assertIn("sources", json.loads(output))
        self.assertIn("gitleaks", json.loads(errors.splitlines()[-1])["message"])
        reader.assert_not_called()
        with Store(self.root) as store:
            self.assertEqual(store.load(self.config)["refreshed"], previous["refreshed"])
            self.assertEqual(json.loads((self.root / 'state/cli-notes.json').read_text())['state'], 'stale')

    def test_configure_preserves_exclusions_and_revokes(self):
        self.config['notes']['exclude'] = [{'id': 'private-folder', 'label': 'private-folder'}]
        self.config_path.write_bytes(encoded(self.config))
        self.publish([self.note()])
        self.assertEqual(self.invoke('configure', 'notes', '--include', 'already-included', '--images', 'copy')[0], 0)
        current = json.loads(self.config_path.read_text())
        self.assertEqual(current['notes']['exclude'], [{'id': 'private-folder', 'label': 'private-folder'}])
        self.assertEqual(current['attachments'], 'copy-local-images')
        self.assertTrue((self.root / 'copies/notes').exists())
        self.assertEqual(self.invoke('configure', 'notes', '--off')[0], 0)
        current = json.loads(self.config_path.read_text())
        self.assertFalse(current['notes']['enabled'])
        self.assertEqual(current['notes']['exclude'], [{'id': 'private-folder', 'label': 'private-folder'}])


    def test_successful_read_with_config_change_revokes_before_publish(self):
        self.config["notes"]["enabled"] = True
        self.config_path.write_bytes(encoded(self.config))
        self.publish([self.note()])

        def changed_read(*args):
            changed = copy.deepcopy(self.config)
            changed["notes"]["exclude"] = ["newly-private"]
            self.config_path.write_bytes(encoded(changed))
            return [self.note()], {}

        with patch("macfiles.source_refresh.Scanner", CleanScanner), patch("macfiles.cli.Notes.read", side_effect=changed_read), patch.object(Store, "publish") as publish:
            code, output, errors = self.invoke("refresh")
        self.assertEqual(code, 1)
        self.assertIn("stale", output)
        self.assertIn("Config changed", output + errors)
        publish.assert_not_called()
        self.assertFalse((self.root / "state/current").exists())
        self.assertFalse((self.root / "reading").is_symlink())
        self.assertEqual(json.loads((self.root / "state/last-attempt.json").read_text())["state"], "failed-notes")

    def test_config_change_during_scanning_reaches_publication_guard(self):
        self.config["notes"]["enabled"] = True
        self.config_path.write_bytes(encoded(self.config))
        self.publish([self.note()])
        changed = copy.deepcopy(self.config)
        changed["notes"]["exclude"] = ["newly-private"]
        path = self.config_path

        class ChangingScanner(CleanScanner):
            def sanitize(self, value):
                path.write_bytes(encoded(changed))
                return value

        with patch("macfiles.source_refresh.Scanner", ChangingScanner), patch("macfiles.cli.Notes.read", return_value=([self.note()], {})):
            code, output, errors = self.invoke("refresh")
        self.assertEqual(code, 1)
        self.assertIn("stale", output)
        self.assertIn("Config changed", output + errors)
        self.assertFalse((self.root / "state/current").exists())
        self.assertFalse((self.root / "reading").is_symlink())


    def test_open_notes_discards_native_content(self):
        entry = self.publish([self.note()])["records"][0]
        with patch("macfiles.cli.Notes.open", return_value={"title": "private native title"}) as op:
            result = self.result("open", entry["path"])
        op.assert_called_once_with("one")
        self.assertEqual(result, {"open_requested": True, "source": "notes"})

    def test_no_enabled_sources_still_requires_scanning_without_native_reads(self):
        with patch('macfiles.source_refresh.Scanner', return_value=CleanScanner()) as scanner, patch('macfiles.cli.Notes.read') as notes, patch('macfiles.readers.Reminders.read') as reminders:
            result = self.result('refresh')
        self.assertGreaterEqual(scanner.call_count, 1)
        notes.assert_not_called()
        reminders.assert_not_called()
        self.assertEqual(result['sources']['notes']['state'], 'off')
        self.assertEqual(result['sources']['reminders']['state'], 'off')
