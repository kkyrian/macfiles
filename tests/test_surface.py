import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from macfiles import calendar_store, cli, config, generations, helper, mail, messages, reading_root
from macfiles.common import ToolError, command_argv, encoded, write_private
from macfiles.secrets import Scanner
from test_store import CleanScanner, record
from macfiles.store import Store


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.data = self.root / 'data'
        self.path = self.root / 'config.json'
        self.path.write_bytes(encoded(config.DEFAULT))
        self.enterContext(patch.dict(os.environ, {'MACFILES_CONFIG_DIR': str(self.root), 'MACFILES_DATA_DIR': str(self.data)}))
        self.enterContext(patch('macfiles.commands.Scanner', CleanScanner))
        self.enterContext(patch('macfiles.configuration.Scanner', CleanScanner))

    def run_cli(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(list(args))
        return code, output.getvalue(), errors.getvalue()

    def seed(self, source):
        generations.initialize(self.data)
        write_private(self.data / 'state/setup.json', b'{}')
        cls = calendar_store.Store if source == 'calendar' else mail.MailStore if source == 'mail' else messages.Store
        with cls(self.data) as store:
            if source == 'calendar':
                with store.staged():
                    write_private(store.stage / calendar_store.READING / 'secret.md', b'synthetic old text')
                    store.publish()
            else:
                write_private(store.reading / 'secret.md', b'synthetic old text')

    def test_only_v1_commands_are_exposed_and_env_variables_replace_path_flags(self):
        parser = cli.parser()
        actions = next(action for action in parser._actions if hasattr(action, 'choices') and isinstance(action.choices, dict))
        self.assertEqual(set(actions.choices), {'setup', 'refresh', 'status', 'configure', 'open', 'attachment', 'demo'})
        args = parser.parse_args(['refresh', '--json'])
        self.assertEqual((args.config, args.data, args.json), (self.path, self.data, True))
        for command in ('init', 'doctor', 'authorize', 'inventory', 'search', 'get'):
            code, _, error = self.run_cli('--json', command)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(error)['error'], 'usage')
        for words in (('--config', str(self.path), 'status'), ('status', '--data', str(self.data)),
                      ('attachment', 'mail/file.md', '--out', str(self.data / 'copies'))):
            self.assertEqual(self.run_cli(*words)[0], 2)

    def test_json_works_before_and_after_command(self):
        for args in (('--json', 'status'), ('status', '--json')):
            code, output, error = self.run_cli(*args)
            self.assertEqual((code, error), (0, ''))
            self.assertIn('sources', json.loads(output))

    def test_off_hides_each_independent_source_before_committing_settings_and_refresh_cannot_restore_it(self):
        for source in ('calendar', 'mail', 'messages'):
            with self.subTest(source=source):
                self.seed(source)
                old_replace = reading_root.os.replace
                checked_paths = []
                def checked(staged, path):
                    if path.name == source + ".json":
                        checked_paths.append(path)
                        self.assertFalse((self.data / "copies" / source).exists())
                    old_replace(staged, path)
                with patch.object(reading_root.os, "replace", side_effect=checked):
                    code, _, error = self.run_cli('configure', source, '--off', '--json')
                self.assertEqual((code, error), (0, ''))
                self.assertEqual(len(checked_paths), 1)
                self.assertFalse(config.auxiliary_enabled(self.path, source))
                guide = (self.data / 'copies/README.md').read_text()
                self.assertIn('| ' + source + '/', guide)
                row = next(line for line in guide.splitlines() if line.startswith('| ' + source + '/'))
                self.assertIn('no, turned off', row)
                with patch.object(helper, 'run', side_effect=AssertionError('must not read EventKit')), patch.object(
                        mail, 'mail_version_dir', side_effect=AssertionError('must not read Mail')), patch.object(
                        messages, '_refresh', side_effect=AssertionError('must not read Messages')):
                    code, output, error = self.run_cli('refresh', '--source', source, '--json')
                self.assertEqual((code, error), (0, ''))
                self.assertEqual(json.loads(output)['sources'][source]['state'], 'off')
                self.assertFalse((self.data / 'copies' / source).exists())
                code, _, error = self.run_cli('configure', source, '--on', '--json')
                self.assertEqual((code, error), (0, ''))
                self.assertTrue(config.auxiliary_enabled(self.path, source))

    def test_invalid_independent_policy_hides_the_affected_copy(self):
        for source in ('calendar', 'mail', 'messages'):
            with self.subTest(source=source):
                for settings in ('calendar.json', 'mail.json', 'messages.json'):
                    (self.root / settings).unlink(missing_ok=True)
                self.seed(source)
                (self.root / (source + '.json')).write_text('{')
                with patch.object(helper, 'run', side_effect=AssertionError('must not read native data')), patch.object(
                        mail, 'mail_version_dir', side_effect=AssertionError('must not read Mail')):
                    code, _, error = self.run_cli('refresh', '--source', source, '--json')
                self.assertEqual(code, 1, error)
                self.assertFalse((self.data / 'copies' / source).exists())

    def test_root_index_is_fixed_words_from_committed_settings_and_scanned_before_replacement(self):
        reading_root.write_index(self.data, self.path, CleanScanner())
        target = self.data / 'copies/README.md'
        first = target.read_bytes()
        changed = copy.deepcopy(config.DEFAULT)
        changed['notes']['enabled'] = True
        self.path.write_bytes(encoded(changed))
        class Failed(CleanScanner):
            def findings(self, text):
                raise ToolError('synthetic scan failure')
        with self.assertRaises(ToolError):
            reading_root.write_index(self.data, self.path, Failed())
        self.assertEqual(target.read_bytes(), first)
        reading_root.write_index(self.data, self.path, CleanScanner())
        self.assertIn('| notes/ | note, in your Notes folders | yes |', target.read_text())
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertFalse(target.is_symlink())

    def test_reminders_open_uses_native_scheme_and_failure_returns_scanned_title_and_list(self):
        row = dict(record(), source='reminders', account='Example', properties={'listName': 'Work'}, title='Synthetic task')
        with Store(self.data) as store:
            entry = store.publish([row], config.DEFAULT, CleanScanner(), {})['records'][0]
        with patch.object(cli, 'command', return_value='private native output') as command:
            code, output, error = self.run_cli('open', entry['path'], '--json')
        self.assertEqual((code, error), (0, ''))
        command.assert_called_once_with(['open', 'x-apple-reminderkit://REMCDReminder/one'])
        self.assertNotIn('private native', output)
        with patch.object(cli, 'command', side_effect=ToolError('open failed')):
            code, output, error = self.run_cli('--json', 'open', entry['path'])
        self.assertEqual((code, error), (0, ''))
        result = json.loads(output)
        self.assertFalse(result['open_requested'])
        self.assertIn('Synthetic task', result['guidance'])
        self.assertIn('Example / Work', result['guidance'])

    def test_helper_override_is_hashed_and_still_runs_as_its_own_responsible_process(self):
        binary = self.root / 'custom-helper'
        binary.write_bytes(b'synthetic helper bytes')
        binary.chmod(0o700)
        with patch.dict(os.environ, {'MACFILES_HELPER': str(binary)}):
            from macfiles.common import digest
            self.assertEqual(helper.identity(), digest(binary.read_bytes()))
            argv = command_argv(['macfiles-eventkit', 'status'])
        self.assertIn('disclaim.py', argv[3])
        self.assertEqual(argv[-2:], [str(binary), 'status'])

    def test_scanner_override_still_requires_a_file_named_gitleaks(self):
        fake = self.root / 'gitleaks'
        fake.write_text('#!/bin/sh\nprintf "8.30.1\\n"\n')
        fake.chmod(0o700)
        with patch.dict(os.environ, {'MACFILES_GITLEAKS': str(fake)}):
            self.assertEqual(Scanner().executable, str(fake.resolve()))
        wrong = fake.with_name('other-detector')
        fake.rename(wrong)
        with patch.dict(os.environ, {'MACFILES_GITLEAKS': str(wrong)}), self.assertRaises(ToolError):
            Scanner()

    def test_concurrent_index_writer_cannot_overwrite_a_newer_settings_commit(self):
        import threading
        reading_root.write_index(self.data, self.path, CleanScanner())
        entered, release, committing = threading.Event(), threading.Event(), threading.Event()
        failures = []
        class Paused(CleanScanner):
            def findings(self, text):
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test timeout')
                return []
        def old_writer():
            try:
                reading_root.write_index(self.data, self.path, Paused())
            except BaseException as error:
                failures.append(error)
        changed = copy.deepcopy(config.DEFAULT)
        changed['notes']['enabled'] = True
        def new_writer():
            try:
                committing.set()
                reading_root.commit_settings(self.data, self.path, changed, self.path, CleanScanner())
            except BaseException as error:
                failures.append(error)
        first, second = threading.Thread(target=old_writer), threading.Thread(target=new_writer)
        first.start()
        try:
            self.assertTrue(entered.wait(5))
            second.start()
            self.assertTrue(committing.wait(5))
            self.assertEqual(json.loads(self.path.read_text()), config.DEFAULT)
        finally:
            release.set()
            first.join(10)
            if second.ident is not None:
                second.join(10)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(failures, [])
        self.assertIn('| notes/ | note, in your Notes folders | yes |', (self.data / 'copies/README.md').read_text())
