import copy
import contextlib
import io
import base64
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles.common import encoded, ToolError
from macfiles.config import DEFAULT
from macfiles.secrets import Scanner
from macfiles.store import Store
from macfiles import knowledge, reuse
from test_store import record
from test_media import png


@unittest.skipUnless(shutil.which('gitleaks'), 'Gitleaks required')
class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'data'
        self.config = copy.deepcopy(DEFAULT)
        self.enterContext(patch("macfiles.helper.identity", return_value="synthetic-helper-identity"))

    def tearDown(self):
        self.temp.cleanup()

    def publish(self, rows, full=False):
        with Store(self.root) as store:
            result = store.publish(rows, self.config, Scanner(), {}, full=full)
            output = {str(p.relative_to(store.current)): p.read_bytes()
                      for top in ('records', 'reading') for p in (store.current / top).rglob('*')
                      if p.is_file() and p.name not in ('README.md', 'refresh.json')}
            return result, output

    def test_unchanged_and_changed_match_full_rebuild(self):
        rows = [record('one'), record('two')]
        self.publish(rows)
        with patch.object(knowledge, 'render', wraps=knowledge.render) as render:
            result, before = self.publish(rows)
            self.assertEqual(result['refresh_work']['records_reused'], 2)
            render.assert_not_called()
        rows[0]['html'] = '<div>Changed content</div>'
        with patch.object(knowledge, 'render', wraps=knowledge.render) as render:
            result, incremental = self.publish(rows)
            self.assertEqual(result['refresh_work']['records_rebuilt'], 1)
            self.assertEqual(render.call_count, 1)
        self.assertNotEqual(before, incremental)
        result, rebuilt = self.publish(rows, full=True)
        self.assertEqual(incremental, rebuilt)
        self.assertEqual(result['refresh_work']['records_reused'], 0)

    def test_corrupt_record_markdown_and_receipt_rebuild(self):
        for target in ('records', 'reading', 'reuse.json'):
            with self.subTest(target=target):
                self.publish([record()])
                current = self.root / 'state/current'
                file = current / target
                if target == 'records': file = next(file.glob('*.json'))
                if target == 'reading': file = next(p for p in file.rglob('*.md') if p.name != 'README.md')
                file.write_text('CORRUPTED')
                result, incremental = self.publish([record()])
                self.assertEqual(result['refresh_work']['records_rebuilt'], 1)
                _, full = self.publish([record()], full=True)
                self.assertEqual(incremental, full)

    def test_policy_and_environment_invalidate(self):
        self.publish([record()])
        self.config['attachments'] = 'reference'
        result, _ = self.publish([record()])
        self.assertEqual(result['refresh_work']['records_rebuilt'], 1)
        with patch('macfiles.reuse.environment', return_value='changed-rules'):
            result, _ = self.publish([record()])
        self.assertEqual(result['refresh_work']['records_rebuilt'], 1)

    def test_deleted_records_and_receipts_disappear(self):
        self.publish([record('one'), record('two')])
        result, _ = self.publish([record('two')])
        self.assertEqual(result['counts']['notes'], 1)
        receipt = json.loads((self.root / 'state/current/reuse.json').read_text())
        self.assertEqual(len(receipt['records']), 1)

    def test_inline_asset_reuse_rename_and_corruption_match_full(self):
        self.config['attachments'] = 'copy-local-images'
        item = record()
        item['html'] = '<div>Image<img src="data:image/png;base64,' + base64.b64encode(png()).decode() + '"></div>'
        self.publish([item])
        result, _ = self.publish([item])
        self.assertEqual(result['refresh_work']['records_reused'], 1)
        item['title'] = 'Moved title'
        _, incremental = self.publish([item])
        _, full = self.publish([item], full=True)
        self.assertEqual(incremental, full)
        asset = next((self.root / 'state/current/reading').rglob('*.png'))
        asset.write_bytes(b'broken asset')
        result, repaired = self.publish([item])
        self.assertEqual(result['refresh_work']['records_rebuilt'], 1)
        self.assertEqual(full, repaired)

    def test_overlapping_code_upgrade_never_creates_receipts(self):
        self.publish([record()])
        with patch('macfiles.reuse.code_identity', return_value={'changed': 'code'}):
            result, _ = self.publish([record()])
        self.assertEqual(result['refresh_work']['records_reused'], 0)
        self.assertFalse((self.root / 'state/current/reuse.json').exists())

    def test_upgrade_during_render_does_not_label_old_results_as_new(self):
        original = knowledge.render
        with patch('macfiles.reuse.code_identity', wraps=__import__('macfiles.reuse', fromlist=['code_identity']).code_identity) as identity:
            def render(*args, **kwargs):
                identity.return_value = {'changed': 'code'}
                return original(*args, **kwargs)
            with patch.object(knowledge, 'render', side_effect=render):
                self.publish([record()])
        self.assertFalse((self.root / 'state/current/reuse.json').exists())

    def test_package_files_are_covered_or_explicitly_excluded(self):
        package = Path(reuse.__file__).parent
        files = {path.relative_to(package).as_posix() for path in package.rglob("*")
                 if path.is_file() and "__pycache__" not in path.relative_to(package).parts}
        excluded = {str(path) for path in reuse.EXCLUDED_PACKAGE_FILES}
        self.assertEqual(excluded, {"mail.py", "messages.py"})
        covered = set(reuse.code_identity())
        self.assertFalse(covered & excluded)
        self.assertEqual(covered | excluded, files)

    def test_identity_excludes_mail_and_messages_and_detects_new_package_files(self):
        scanner = Scanner()
        source = Path(reuse.__file__).parent
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "package"
            shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__"))
            with patch.object(reuse, '__file__', str(package / 'reuse.py')):
                initial = {name: reuse.environment(scanner, 'policy', name)
                           for name in ('notes', 'reminders')}
                self.assertTrue(all(initial.values()))
                self.assertNotEqual(initial['notes'], initial['reminders'])
                for name in ('mail.py', 'messages.py'):
                    (package / name).write_text('# unrelated change')
                for name in initial:
                    self.assertEqual(reuse.environment(scanner, 'policy', name), initial[name])
                new_file = package / "renderers" / "rules.toml"
                new_file.parent.mkdir()
                new_file.write_text("example = 1")
                self.assertIn("renderers/rules.toml", reuse.code_identity())
                for name in initial:
                    self.assertIsNone(reuse.environment(scanner, 'policy', name))
                new_file.unlink()
                for name in initial:
                    self.assertEqual(reuse.environment(scanner, 'policy', name), initial[name])
                (package / 'notes.js').write_text('// overlapping Notes upgrade')
                self.assertIsNone(reuse.environment(scanner, 'policy', 'notes'))
                self.assertEqual(reuse.environment(scanner, 'policy', 'reminders'), initial['reminders'])

    def test_mdurl_version_is_part_of_the_environment(self):
        scanner = Scanner()
        original = reuse.version
        self.assertIn("mdurl", reuse.LOADED_DEPENDENCIES)
        with patch.object(reuse, "version",
                          side_effect=lambda name: "changed" if name == "mdurl" else original(name)):
            self.assertIsNone(reuse.environment(scanner, "policy", "notes"))

    def test_notes_preparation_progress_uses_stderr(self):
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            self.publish([record(str(i)) for i in range(26)])
        self.assertEqual(stream.getvalue().splitlines(),
                         ['Preparing notes: 25 of 26', 'Preparing notes: 26 of 26'])

    def test_parent_rename_invalidates_child_link(self):
        parent = {'source': 'reminders', 'source_id': 'parent', 'title': 'Parent', 'text': '', 'attachments': []}
        child = {'source': 'reminders', 'source_id': 'child', 'title': 'Child', 'text': '', 'attachments': [],
                 'rich': {'parent_id': 'parent'}}
        self.publish([parent, child])
        parent['title'] = 'Renamed'
        result, incremental = self.publish([parent, child])
        self.assertEqual(result['refresh_work']['records_rebuilt'], 2)
        _, full = self.publish([parent, child], full=True)
        self.assertEqual(incremental, full)

    def test_redacted_record_reused_and_new_secret_redacted(self):
        secret = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
        item = record()
        item['html'] = '<div>token = ' + secret + '</div>'
        initial, _ = self.publish([item])
        reused, output = self.publish([item])
        self.assertEqual(reused['refresh_work']['records_reused'], 1)
        self.assertEqual(initial['redaction_findings'], reused['redaction_findings'])
        self.assertFalse(any(secret.encode() in raw for raw in output.values()))
        item['title'] = secret
        changed, output = self.publish([item])
        self.assertEqual(changed['refresh_work']['records_rebuilt'], 1)
        self.assertFalse(any(secret.encode() in raw for raw in output.values()))

    def test_reused_files_do_not_hide_scanner_failure_on_changed_input(self):
        self.publish([record()])
        item = record()
        item['html'] = '<div>Changed</div>'
        with patch.object(Scanner, 'sanitize', side_effect=ToolError('scanner unavailable')):
            with self.assertRaises(ToolError): self.publish([item])
        with Store(self.root) as store:
            self.assertEqual(store.load(self.config)['counts']['notes'], 1)
