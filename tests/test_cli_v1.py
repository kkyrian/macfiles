"""Synthetic coverage for both setup doors and the non-prompting CLI contract."""
import contextlib
import copy
import ctypes
import errno
import io
import json
import os
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from macfiles import cli, commands, configuration, helper, locks, permissions, setup_flow
from macfiles.common import ToolError, encoded, write_private
from macfiles.config import DEFAULT, load, select
from macfiles.readers import Notes
from test_store import CleanScanner, record
from macfiles.store import Store


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.config = self.base / 'data', self.base / 'config/config.json'
        self.enterContext(patch.dict(os.environ, {'MACFILES_DATA_DIR': str(self.root), 'MACFILES_CONFIG_DIR': str(self.config.parent)}))
        for module in ('commands', 'configuration', 'setup_flow', 'calendar_store', 'source_refresh'):
            self.enterContext(patch('macfiles.' + module + '.Scanner', CleanScanner))
        self.enterContext(patch('macfiles.permissions.require_notes'))
        self.enterContext(patch('macfiles.configuration.require_notes'))
        self.enterContext(patch('macfiles.permissions.launching_app', return_value='Terminal'))
        self.enterContext(patch('macfiles.commands.launching_app', return_value='Terminal'))
        self.enterContext(patch('macfiles.setup_flow.launching_app', return_value='Terminal'))
        self.enterContext(patch('macfiles.helper.run', side_effect=self.helper))
        self.enterContext(patch('macfiles.commands.full_disk_access', return_value='allowed'))
        self.enterContext(patch('macfiles.configuration.full_disk_access', return_value='allowed'))

    def helper(self, args, **kwargs):
        if args == ['version']:
            return {'helper': helper.NAME, 'version': '1.0.0', 'protocol': 1}
        if args == ['status']:
            return {'reminders': 'fullAccess', 'calendar': 'fullAccess', 'protocol': 1}
        raise AssertionError('Unexpected helper read: ' + repr(args))

    def save(self, enabled=(), *, setup=True):
        self.config.parent.mkdir(exist_ok=True)
        config = copy.deepcopy(DEFAULT)
        for source in configuration.ORDER:
            if source in ('notes', 'reminders'):
                config[source].update(enabled=source in enabled, include='all')
        self.config.write_bytes(encoded(config))
        for source in ('calendar', 'mail', 'messages'):
            path, section, value = configuration.settings(self.config, source)
            section['enabled'] = source in enabled
            path.write_bytes(encoded(value))
        if setup:
            self.mark_setup()
        return config

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def parsed(self, *args):
        code, out, err = self.invoke(*args, '--json')
        return code, json.loads(out), err

    def mark_setup(self):
        from macfiles.generations import initialize
        initialize(self.root)
        write_private(self.root / 'state/setup.json', b'{}')


class SurfaceV1Tests(Fixture):
    def test_exact_help_version_and_seven_commands(self):
        self.assertEqual(self.invoke('--help'), (0, cli.TOP_HELP, ''))
        self.assertEqual(self.invoke('--version'), (0, 'macfiles 1.0.0\n', ''))
        for command in ('setup', 'refresh', 'status', 'configure', 'open', 'attachment', 'demo'):
            self.assertEqual(self.invoke(command, '--help')[0], 0)
        for flag in ('--config', '--data'):
            self.assertNotIn(flag, cli.TOP_HELP)
            code, out, err = self.invoke('status', flag, 'synthetic-private-value', '--json')
            self.assertEqual(code, 2)
            self.assertNotIn('synthetic-private-value', out + err)
            self.assertEqual(json.loads(err)['error'], 'usage')

    def test_source_flags_repeat_comma_and_unknown_values_never_echo(self):
        for raw in (['notes,reminders', 'calendar'], ['notes', 'notes']):
            self.assertEqual(len(cli.source_names(raw)), len(set(','.join(raw).split(','))))
        code, value, err = self.parsed('refresh', '--source', 'synthetic-private-value')
        self.assertEqual(code, 2)
        self.assertNotIn('synthetic-private-value', err)

    def test_json_channels_and_five_source_order(self):
        self.save(configuration.ORDER)
        calls = []
        def refresh(args, source):
            calls.append(source)
            print('synthetic progress', file=__import__('sys').stderr)
            return {'state': 'ready', 'outcome': 'updated', 'count': 3}
        with patch('macfiles.commands.refresh_one', side_effect=refresh):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, list(configuration.ORDER))
        self.assertEqual(len(value['sources']), 5)
        self.assertIn('synthetic progress', err)
        with patch('macfiles.commands.refresh_one', side_effect=refresh):
            calls.clear()
            self.assertEqual(self.parsed('refresh', '--source', 'mail,calendar', '--source', 'reminders')[0], 0)
            self.assertEqual(calls, ['reminders', 'calendar', 'mail'])

    def test_permission_skip_does_not_block_other_source_or_request(self):
        self.save(('notes', 'reminders'))
        def refresh(args, source):
            if source == 'notes':
                raise permissions.CommandError('needs_permission', 'Notes needs access.', 'Run macfiles setup from Terminal.')
            return {'state': 'ready', 'count': 3, 'outcome': 'updated'}
        with patch('macfiles.commands.refresh_one', side_effect=refresh), patch('macfiles.helper.authorize') as request:
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 4)
        self.assertEqual(value['sources']['reminders']['state'], 'ready')
        self.assertEqual(value['sources']['notes']['outcome'], 'skipped')
        self.assertEqual(json.loads(err.splitlines()[-1])['error'], 'needs_permission')
        request.assert_not_called()

    def test_failure_beats_permission_and_json_errors_end_stderr(self):
        self.save(('notes', 'reminders'))
        with patch('macfiles.commands.refresh_one', side_effect=[ToolError('synthetic failure'), permissions.CommandError('needs_permission', 'needs permission')]):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err.splitlines()[-1])['error'], 'failed')
        self.assertEqual(value['sources']['notes']['state'], 'needs permission')

    def test_refresh_checks_notes_gate_before_reader(self):
        self.save(('notes',))
        with patch('macfiles.configuration.require_notes', side_effect=permissions.CommandError('needs_permission', 'Notes needs permission.')), patch('macfiles.source_refresh.refresh_source') as reader:
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 4)
        reader.assert_not_called()

    def test_off_refresh_never_checks_native_access(self):
        self.save()
        with patch('macfiles.commands.permission', side_effect=AssertionError('must not probe')):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 0, err)
        self.assertTrue(all(r['state'] == 'off' for r in value['sources'].values()))

    def test_status_reads_no_apple_data_and_is_under_twenty_lines(self):
        self.save(('notes',))
        with patch('macfiles.commands.full_disk_access', side_effect=AssertionError('native probe')), patch('macfiles.configuration.permission', side_effect=AssertionError('native probe')):
            code, value, err = self.parsed('status')
            human = self.invoke('status')[1]
        self.assertEqual(code, 0, err)
        self.assertEqual(value['sources']['notes']['state'], 'never copied')
        self.assertEqual(value['sources']['mail']['state'], 'off')
        self.assertLessEqual(len(human.splitlines()), 20)
        self.assertIn('Gitleaks ', human)
        self.assertIn('Next: macfiles setup', human)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['.macfiles-data', 'copies', 'state'])

    def test_status_observes_lock_without_waiting_or_creating_one(self):
        import fcntl
        self.save(('notes',))
        self.mark_setup()
        path = self.root / 'state/notes.lock'
        with path.open('w') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            code, value, err = self.parsed('status')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['refresh_in_progress'][0]['source'], 'notes')

    def test_demo_cli_defaults_and_date(self):
        with patch('macfiles.demo.run_demo', return_value={'demo': 'synthetic'}) as demo:
            self.assertEqual(self.parsed('demo', '--today', '2026-12-10')[0], 0)
        self.assertEqual(str(demo.call_args.args[0]), 'macfiles-demo')
        self.assertEqual(demo.call_args.kwargs['today'].isoformat(), '2026-12-10')
        self.assertEqual(self.parsed('demo', '--today', 'bad-date')[0], 2)

    def test_interrupt_contract(self):
        self.save(('notes',))
        with patch('macfiles.commands.refresh_one', side_effect=KeyboardInterrupt):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 130)
        self.assertIn('Check macfiles status before retrying', json.loads(err.splitlines()[-1])['message'])


class ConfigureV1Tests(Fixture):
    rows = [dict(id='a', label='Cloud / Personal', count=2, kind='folder'),
            dict(id='b', label='Other / Personal', count=3, kind='folder'),
            dict(id='c', label='Cloud / Personal / Journal', count=1, kind='folder')]

    def test_exact_case_insensitive_resolution_ambiguity_and_fuzzy_candidates(self):
        self.save(('notes',))
        self.mark_setup()
        with patch('macfiles.configuration.inventory', return_value=self.rows):
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', 'cloud / personal / journal')[0], 0)
            rule = load(self.config)['notes']['exclude'][0]
            self.assertEqual(rule, {'id': 'c', 'label': self.rows[2]['label']})
            code, value, err = self.parsed('configure', 'notes', '--exclude', 'Personal')
            self.assertEqual(code, 3)
            self.assertIn('matches 2', value['message'])
            self.assertIn('Cloud / Personal', value['message'])
            code, value, err = self.parsed('configure', 'notes', '--exclude', 'Journl')
            self.assertEqual(code, 3)
            self.assertIn('Closest:', value['message'])

    def test_pre_setup_names_are_pending_and_resolve_before_content(self):
        self.save(('notes',), setup=False)
        with patch('macfiles.configuration.inventory', side_effect=AssertionError('pre-setup native read')):
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', self.rows[0]['label'])[0], 0)
        pending = load(self.config)['notes']['exclude'][0]
        self.assertIn('pending', pending)
        with self.assertRaisesRegex(ToolError, 'pending'):
            select(load(self.config)['notes'], {'a': {}}, notes=True)
        args = cli.parser().parse_args(['refresh'])
        with patch('macfiles.configuration.inventory', return_value=self.rows):
            configuration.resolve_pending(args, 'notes')
        self.assertEqual(load(self.config)['notes']['exclude'][0]['id'], 'a')

    def test_unmatched_pending_exclusion_fails_before_content_and_keeps_rule(self):
        self.save(('notes',), setup=False)
        self.parsed('configure', 'notes', '--exclude', 'Missing')
        self.mark_setup()
        with patch('macfiles.configuration.inventory', return_value=self.rows), patch('macfiles.source_refresh.refresh_source') as reader:
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 1)
        reader.assert_not_called()
        self.assertIn('pending', load(self.config)['notes']['exclude'][0])

    def test_include_removes_saved_label_after_rename_or_deletion(self):
        self.save(('notes',), setup=False)
        self.parsed('configure', 'notes', '--exclude', self.rows[0]['label'], self.rows[2]['label'])
        with patch('macfiles.configuration.inventory', side_effect=AssertionError('include needs no native inventory')):
            code, value, err = self.parsed('configure', 'notes', '--include', self.rows[2]['label'])
        self.assertEqual(code, 0, err)
        self.assertIn('still left out because', value['notices'][0])
        self.assertEqual(len(load(self.config)['notes']['exclude']), 1)
        self.assertEqual(self.parsed('configure', 'notes', '--include', 'Already included')[0], 0)

    def test_idempotent_exclusion(self):
        self.save(('notes',), setup=False)
        self.parsed('configure', 'notes', '--exclude', 'Cloud / Personal')
        code, value, err = self.parsed('configure', 'notes', '--exclude', 'cloud / personal')
        self.assertEqual(code, 0, err)
        self.assertIn('already left out', value['notices'])
        self.assertEqual(len(load(self.config)['notes']['exclude']), 1)

    def test_listing_requires_permission_and_redacted_label_has_number_selector(self):
        class Redacting(CleanScanner):
            def sanitize(self, value):
                return '[REDACTED]' if isinstance(value, str) and 'Personal' in value else value
        self.save(('notes',))
        self.mark_setup()
        with patch('macfiles.configuration.inventory', return_value=self.rows), patch('macfiles.configuration.Scanner', Redacting):
            code, value, err = self.parsed('configure', 'notes')
            self.assertEqual(code, 0, err)
            self.assertEqual(value['entries'][0]['label'], '[REDACTED]')
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', '#1')[0], 0)
            with patch('macfiles.configuration.inventory', return_value=list(reversed(self.rows))):
                code, value, err = self.parsed('configure', 'notes', '--exclude', '#2')
                self.assertEqual(code, 3)
                self.assertIn('listing has changed', value['message'])
        with patch('macfiles.configuration.inventory', side_effect=permissions.CommandError('needs_permission', 'Notes needs permission.')):
            self.assertEqual(self.parsed('configure', 'notes')[0], 4)
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', 'Pending while denied')[0], 0)

    def test_off_revokes_before_settings_commit_and_preserves_other_source(self):
        config = self.save(('notes', 'reminders'))
        row = dict(record('r'), source='reminders')
        with Store(self.root) as store:
            store.publish([record(), row], config, CleanScanner(), {})
        original = configuration.commit_settings
        def commit(root, path, value, config_path, scanner):
            self.assertFalse((self.root / 'copies/notes').exists())
            self.assertTrue((self.root / 'copies/reminders').exists())
            self.assertTrue(load(self.config)['notes']['enabled'])
            return original(root, path, value, config_path, scanner)
        with patch('macfiles.configuration.commit_settings', side_effect=commit):
            code, value, err = self.parsed('configure', 'notes', '--off')
        self.assertEqual(code, 0, err)
        self.assertFalse(load(self.config)['notes']['enabled'])
        self.assertIn('no, turned off', (self.root / 'copies/README.md').read_text())

    def test_new_exclusion_revokes_before_commit_even_if_commit_fails(self):
        config = self.save(('notes',))
        with Store(self.root) as store:
            store.publish([record()], config, CleanScanner(), {})
        with patch('macfiles.configuration.inventory', return_value=self.rows), patch('macfiles.configuration.commit_settings', side_effect=ToolError('commit failed')):
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', 'Cloud / Personal')[0], 1)
        self.assertFalse((self.root / 'copies/notes').exists())
        self.assertEqual(load(self.config)['notes']['exclude'], [])

    def test_on_and_source_options_do_not_refresh(self):
        self.save()
        self.assertEqual(self.parsed('configure', 'notes', '--on')[0], 0)
        self.assertEqual(self.parsed('configure', 'notes', '--images', 'copy')[0], 0)
        self.assertEqual(load(self.config)['attachments'], 'copy-local-images')
        self.assertTrue(load(self.config)['notes']['enabled'])
        self.assertEqual(self.parsed('configure', 'messages', '--service-senders', 'include')[0], 0)
        self.assertEqual(configuration.settings(self.config, 'messages')[1]['service_senders'], 'include')
        self.assertEqual(self.parsed('configure', 'mail', '--exclude', 'Folder')[0], 2)
        self.assertEqual(self.parsed('configure', '--off')[0], 2)
        self.assertEqual(self.parsed('configure', 'notes', '--past-days', '12')[0], 2)

    def test_calendar_window_and_pending_exclusions(self):
        self.save(('calendar',))
        code, value, err = self.parsed('configure', 'calendar', '--past-days', '1825')
        self.assertEqual(code, 0, err)
        self.assertIn('read in 2 parts', value['window_message'])
        self.assertEqual(configuration.settings(self.config, 'calendar')[1]['past_days'], 1825)
        self.assertEqual(self.parsed('configure', 'calendar', '--future-days', '1096')[0], 1)
        with patch('macfiles.configuration.inventory', side_effect=permissions.CommandError('needs_permission', 'Calendar needs access.')):
            self.assertEqual(self.parsed('configure', 'calendar', '--exclude', 'Work / Holidays')[0], 4)
        self.assertEqual(configuration.settings(self.config, 'calendar')[1]['exclude'], [])


class SetupV1Tests(Fixture):
    def setUp(self):
        super().setUp()
        def preflight(root):
            from macfiles.generations import initialize
            initialize(root)
        self.preflight = self.enterContext(patch('macfiles.setup_flow.helper_preflight', side_effect=preflight))
        self.enterContext(patch('macfiles.setup_flow.notes_preflight', return_value=0))
        self.enterContext(patch('macfiles.setup_flow.full_disk_access', return_value='allowed'))
        self.enterContext(patch('macfiles.setup_flow.inventory', return_value=[]))
        self.reads = []
        def refresh(args, source):
            self.reads.append(source)
            return {'state': 'ready', 'outcome': 'updated', 'count': 2}
        self.enterContext(patch('macfiles.commands.refresh_one', side_effect=refresh))
        self.settings_open = self.enterContext(patch('macfiles.setup_flow.open_settings', return_value=True))

    def test_agent_door_is_one_object_and_all_fields_with_fastest_first_copies(self):
        with patch('builtins.input', side_effect=AssertionError('JSON must not read input')):
            code, value, err = self.parsed('setup')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.reads, list(configuration.ORDER))
        self.assertEqual(set(value), {'root', 'readme', 'app', 'sources', 'settings_opened', 'skill', 'say'})
        self.assertEqual(value['app'], 'Terminal')
        self.assertNotIn('next', value)
        self.assertIn('Notes', value['say'])
        self.assertEqual(load(self.config)['attachments'], 'copy-local-images')
        self.assertIn('| mail/', (self.root / 'copies/README.md').read_text())

    def test_terminal_door_has_two_returns_intro_plan_handoff(self):
        with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='') as enter:
            code, out, err = self.invoke('setup')
        self.assertEqual(code, 0, err)
        self.assertEqual(enter.call_count, 2)
        for text in ('macfiles setup', 'Reminders', 'Calendar', 'Notes', 'Full Disk Access', 'Press Return to start',
                     '1. Permissions', '2. First copy', 'Press Return to copy'):
            self.assertIn(text, err)
        self.assertLess(err.index('Full Disk Access'), err.index('Press Return to start'))
        for text in ('3. Ready', 'Give your agent this folder', 'What did I promise people this week',
                     'run macfiles setup once from each app', 'cp -R'):
            self.assertIn(text, out)
        # One summary, not the agent-facing say text and a table on top of it.
        self.assertNotIn(json.loads(self.invoke('setup', '--json')[1])['say'], out)

    def test_non_tty_and_noninteractive_skip_returns(self):
        for tty, flags in ((False, []), (True, ['--non-interactive'])):
            with patch('sys.stdin.isatty', return_value=tty), patch('builtins.input', side_effect=AssertionError('no input')):
                self.assertEqual(self.invoke('setup', *flags)[0], 0)

    def test_explicit_sources_only_and_rerun_never_enables_off_sources(self):
        self.assertEqual(self.parsed('setup', '--sources', 'notes,reminders')[0], 0)
        self.assertEqual(self.reads, ['reminders', 'notes'])
        self.assertFalse(configuration.enabled(self.config)['mail'])
        self.parsed('configure', 'notes', '--off')
        self.reads.clear()
        self.assertEqual(self.parsed('setup')[0], 0)
        self.assertEqual(self.reads, ['reminders'])
        self.assertEqual(self.parsed('setup', '--sources', 'calendar', '--sources', 'mail')[0], 0)
        self.assertFalse(configuration.enabled(self.config)['notes'])

    def test_setup_preserves_preconfigured_exclusions(self):
        self.parsed('configure', 'notes', '--exclude', 'Cloud / Private')
        self.assertEqual(self.parsed('setup', '--sources', 'notes')[0], 0)
        self.assertEqual(load(self.config)['notes']['exclude'], [{'pending': 'Cloud / Private', 'label': 'Cloud / Private'}])

    def test_requests_order_only_undetermined_and_timeout_never_retried(self):
        def status(args, **kwargs):
            return {'protocol': 1, 'reminders': 'notDetermined', 'calendar': 'notDetermined'}
        requests = []
        def authorize(source):
            requests.append(source)
            if source == 'reminders':
                raise ToolError(helper.TIMEOUT)
            return {'status': 'fullAccess'}
        with patch('macfiles.helper.run', side_effect=status), patch('macfiles.helper.authorize', side_effect=authorize):
            code, value, err = self.parsed('setup', '--sources', 'reminders,calendar')
        self.assertEqual(code, 4)
        self.assertEqual(requests, ['reminders', 'calendar'])
        self.assertEqual(value['sources']['reminders']['error']['reason'], 'prompt not answered')
        self.assertEqual(self.reads, ['calendar'])

    def test_denied_and_write_only_open_specific_panes_without_request(self):
        with patch('macfiles.helper.run', return_value={'reminders': 'denied', 'calendar': 'writeOnly'}), patch('macfiles.helper.authorize') as request:
            code, value, err = self.parsed('setup', '--sources', 'reminders,calendar')
        self.assertEqual(code, 4)
        self.assertIn('Full Access', value['sources']['calendar']['fix'])
        self.assertEqual([call.args[0] for call in self.settings_open.call_args_list], ['reminders', 'calendar'])
        request.assert_not_called()

    def test_notes_metadata_request_only_for_undetermined(self):
        for auth, expected in ((0, 0), (-1743, 0), (-600, 1), (-1744, 1)):
            with patch('macfiles.setup_flow.notes_preflight', return_value=auth), patch('macfiles.setup_flow.request_notes', return_value=0) as request:
                code, value, err = self.parsed('setup', '--sources', 'notes')
            self.assertEqual(request.call_count, expected)
            self.assertEqual(code, 0 if auth in (0, -600, -1744) else 4)

    def test_fda_noninteractive_continues_ready_sources_and_reports_next_when(self):
        def fda(source):
            return 'needs_permission' if source in ('mail', 'messages', 'notes_db') else 'allowed'
        with patch('macfiles.setup_flow.full_disk_access', side_effect=fda), patch('macfiles.setup_flow.wait_for_disk') as wait:
            code, value, err = self.parsed('setup')
        self.assertEqual(code, 4)
        self.assertEqual(self.reads, ['reminders', 'calendar', 'notes'])
        wait.assert_not_called()
        self.assertEqual(value['settings_opened'], 'full_disk_access')
        self.assertEqual(value['sources']['notes']['state'], 'partial')
        self.assertIn('next_when', value)
        self.assertIn('all your files', err)

    def test_fda_unused_empty_is_success_not_permission_or_failure(self):
        with patch('macfiles.setup_flow.full_disk_access', return_value='empty'):
            code, value, err = self.parsed('setup', '--sources', 'mail,messages')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['sources']['mail']['state'], 'empty')
        self.settings_open.assert_not_called()
        self.assertEqual(self.reads, [])

    def test_preflight_failure_happens_before_any_question_or_defaults(self):
        self.preflight.side_effect = permissions.CommandError('blocked_by_sandbox', 'Sandbox blocked helper.', 'Run outside sandbox.', step='helper_start')
        with patch('builtins.input', side_effect=AssertionError('must not ask')):
            code, value, err = self.parsed('setup')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)['step'], 'helper_start')
        self.assertFalse(self.config.exists())
        self.assertEqual(self.reads, [])


class PermissionTests(unittest.TestCase):
    def test_no_request_retry_and_fixed_120_second_timeout(self):
        with patch('macfiles.helper.command_argv', return_value=['synthetic-helper']), patch('macfiles.helper.subprocess.run', side_effect=subprocess.TimeoutExpired('helper', 120)) as run, patch('macfiles.helper.time.sleep') as sleep:
            with self.assertRaisesRegex(ToolError, 'timed out'):
                helper.run(['request', 'reminders'], timeout=1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs['timeout'], 120)
        sleep.assert_not_called()

    def test_fda_errno_states_and_unknown_layout(self):
        for number, state in ((errno.EPERM, 'needs_permission'), (errno.EACCES, 'needs_permission'), (errno.ENOENT, 'empty'), (errno.EIO, 'unsupported')):
            with patch('macfiles.permissions._probe', side_effect=OSError(number, 'synthetic')):
                self.assertEqual(permissions.full_disk_access('messages'), state)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertEqual(permissions.full_disk_access('messages', home=home), 'empty')
            folder = home / 'Library/Mail'
            folder.mkdir(parents=True)
            (folder / 'unknown').touch()
            self.assertEqual(permissions.full_disk_access('mail', home=home), 'empty')
            folder = home / 'Library/Messages'
            folder.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(folder / 'chat.db')):
                pass
            self.assertEqual(permissions.full_disk_access('messages', home=home), 'unsupported')

    def test_notes_gate_fails_closed_for_every_nonzero_result(self):
        for status in (-1744, -1743, -600, -9999):
            with patch('macfiles.permissions.notes_preflight', return_value=status), patch('macfiles.permissions.launching_app', return_value='Terminal'):
                with self.assertRaisesRegex(permissions.CommandError, 'Notes needs Automation') as error:
                    permissions.require_notes()
                self.assertIn('setup from Terminal', error.exception.details['fix'])
        with patch('macfiles.permissions.notes_preflight', return_value=0):
            permissions.require_notes()

    def test_notes_preflight_never_asks_and_disposes_descriptor(self):
        self.assertEqual(permissions.AEDesc.dataHandle.offset, 4)
        self.assertEqual(ctypes.sizeof(permissions.AEDesc), 12)
        api = SimpleNamespace(AECreateDesc=Mock(return_value=0), AEDisposeDesc=Mock(),
                              AEDeterminePermissionToAutomateTarget=Mock(return_value=-1744))
        with patch('macfiles.permissions.sys.platform', 'darwin'), patch('macfiles.permissions.subprocess.run') as launch, patch('macfiles.permissions.ctypes.CDLL', return_value=api):
            self.assertEqual(permissions.notes_preflight(), -1744)
        self.assertEqual(launch.call_args.args[0], ['/usr/bin/open', '-g', '-j', '-b', 'com.apple.Notes'])
        self.assertIs(api.AEDeterminePermissionToAutomateTarget.call_args.args[-1], False)
        self.assertEqual(api.AECreateDesc.call_args.args[0], int.from_bytes(b'bund', 'big'))
        api.AEDisposeDesc.assert_called_once()

    def test_reader_gate_blocks_every_operation_before_process(self):
        with patch('macfiles.permissions.require_notes', side_effect=permissions.CommandError('needs_permission', 'Notes needs permission.')), patch('macfiles.readers._notes_process') as process, patch('macfiles.readers.command_json') as command:
            for operation in ('inventory', 'read', 'read-selected', 'snapshot', 'open'):
                with self.assertRaises(permissions.CommandError):
                    Notes().invoke({'op': operation})
        process.assert_not_called()
        command.assert_not_called()

    def test_launching_app_nearest_bundle_and_unverified_fallback(self):
        for path, expected in (('/Applications/Codex.app/Contents/MacOS/Codex', 'Codex'),
                               ('/Applications/Unverified.app/Contents/MacOS/agent', permissions.FALLBACK_APP)):
            with patch('macfiles.permissions.subprocess.run', return_value=SimpleNamespace(stdout='1 ' + path)):
                self.assertEqual(permissions.launching_app(), expected)
        responses = [SimpleNamespace(stdout='9 /bin/zsh'), SimpleNamespace(stdout='1 /Applications/Terminal.app/Contents/MacOS/Terminal')]
        with patch('macfiles.permissions.os.getppid', return_value=10), patch('macfiles.permissions.subprocess.run', side_effect=responses):
            self.assertEqual(permissions.launching_app(), 'Terminal')

    def test_arm64_thin_fat_and_malformed_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'helper'
            for data, expected in ((b'\xcf\xfa\xed\xfe' + struct.pack('<I', 0x0100000c), True),
                                   (b'\xcf\xfa\xed\xfe' + struct.pack('<I', 0x01000007), False),
                                   (b'\xca\xfe\xba\xbe' + struct.pack('>I', 1) + struct.pack('>I', 0x0100000c) + bytes(16), True),
                                   (b'shell script', False)):
                path.write_bytes(data)
                self.assertEqual(permissions.arm64(path), expected)

    def test_preflight_missing_architecture_version_signature_and_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'data'
            with patch('macfiles.permissions.resolve_executable', side_effect=ToolError('missing')):
                with self.assertRaises(permissions.CommandError) as error:
                    permissions.helper_preflight(root)
                self.assertEqual(error.exception.details['error'], 'helper_missing')
            path = Path(directory) / 'helper'
            path.write_bytes(b'not mach o')
            with patch('macfiles.permissions.resolve_executable', return_value=str(path)):
                with self.assertRaises(permissions.CommandError) as error:
                    permissions.helper_preflight(root)
                self.assertEqual(error.exception.details['step'], 'helper_architecture')
                path.write_bytes(b'\xcf\xfa\xed\xfe' + struct.pack('<I', 0x0100000c))
                for failure, category in ((PermissionError(errno.EPERM, 'sandbox'), 'blocked_by_sandbox'), (ToolError('wrong protocol'), 'failed')):
                    with patch.dict(os.environ, {'MACFILES_ALLOW_ADHOC_HELPER': '1'}), patch('macfiles.helper.run', side_effect=failure):
                        with self.assertRaises(permissions.CommandError) as error:
                            permissions.helper_preflight(root)
                        self.assertEqual(error.exception.details['error'], category)
                requirement = path.with_name('designated-requirement.txt')
                requirement.write_text('identifier "org.synthetic.helper"')
                with patch('macfiles.permissions.subprocess.run', return_value=SimpleNamespace(returncode=1)):
                    with self.assertRaises(permissions.CommandError) as error:
                        permissions.helper_preflight(root)
                    self.assertEqual(error.exception.details['error'], 'helper_signature')

    def test_busy_wait_note_and_timeout(self):
        with patch('macfiles.locks.fcntl.flock', side_effect=BlockingIOError), patch('macfiles.locks.time.monotonic', side_effect=[0, 301]), contextlib.redirect_stderr(io.StringIO()) as err:
            token = locks.WAIT.set(True)
            try:
                with self.assertRaises(permissions.CommandError) as error:
                    locks.acquire(1, __import__('fcntl').LOCK_EX)
            finally:
                locks.WAIT.reset(token)
        self.assertEqual(error.exception.details['error'], 'busy')
        self.assertIn('waiting up to 5 minutes', err.getvalue())

    def test_fda_poll_is_a_fresh_child_and_return_skips(self):
        with patch('macfiles.setup_flow.select.select', side_effect=[([], [], []), ([], [], [])]), patch('macfiles.setup_flow.fresh_probe', side_effect=['needs_permission', 'allowed']) as probe, contextlib.redirect_stderr(io.StringIO()):
            setup_flow.wait_for_disk(['messages'])
        self.assertEqual(probe.call_count, 2)
        with patch('macfiles.setup_flow.select.select', return_value=([1], [], [])), patch('sys.stdin', io.StringIO('\n')), patch('macfiles.setup_flow.fresh_probe') as probe, contextlib.redirect_stderr(io.StringIO()):
            setup_flow.wait_for_disk(['messages'])
        probe.assert_not_called()


class AdversarialV1Tests(Fixture):
    def test_notes_image_setting_preserves_reminders_at_next_policy_check(self):
        config = self.save(('notes', 'reminders'))
        with Store(self.root) as store:
            store.publish([record(), dict(record('r'), source='reminders')], config, CleanScanner(), {})
        self.assertEqual(self.parsed('configure', 'notes', '--images', 'reference')[0], 0)
        with Store(self.root) as store:
            store.prepare(load(self.config))
        self.assertTrue((self.root / 'copies/reminders').is_dir())
        self.assertFalse((self.root / 'copies/notes').exists())

    def test_failed_scanner_keeps_source_outcomes_and_index_error_in_single_result(self):
        self.save(('notes',))
        with patch('macfiles.commands.Scanner', side_effect=ToolError('Required executable missing: gitleaks')):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 1)
        self.assertEqual(value['sources']['notes']['error']['error'], 'scanner')
        self.assertEqual(value['error']['error'], 'scanner')
        self.assertEqual(json.loads(err.splitlines()[-1])['error'], 'scanner')

    def test_status_reports_last_preflight_failure_without_reading_native_source(self):
        self.save(('notes',))
        with patch('macfiles.configuration.require_notes', side_effect=permissions.CommandError('needs_permission', 'Needs access.')):
            self.assertEqual(self.parsed('refresh')[0], 4)
        code, value, err = self.parsed('status')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['sources']['notes']['state'], 'needs permission')

    def test_status_invalid_policy_is_observational_and_does_not_delete_any_copy(self):
        self.save(('mail',))
        self.mark_setup()
        reading = self.root / 'copies/mail'
        reading.mkdir()
        (reading / 'example.md').write_text('synthetic copy')
        self.config.with_name('mail.json').write_text('{')
        code, value, err = self.parsed('status')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['sources']['mail']['state'], 'stale')
        self.assertTrue((reading / 'example.md').exists())

    def test_mail_refresh_cannot_send_optional_automation_event(self):
        self.save(('mail',))
        with patch('macfiles.mail.refresh', return_value={'messages': 0, 'work': {}}) as refresh:
            code, value, err = self.parsed('refresh', '--source', 'mail')
        self.assertEqual(code, 0, err)
        self.assertEqual(refresh.call_args.kwargs['names'], {})

    def test_calendar_pending_rule_resolution_uses_calendar_repair_owner(self):
        self.save((), setup=False)
        self.config.with_name('calendar.json').unlink()
        self.parsed('configure', 'calendar', '--exclude', 'Cloud / Private')
        rows = [dict(kind='calendar', id='c1', label='Cloud / Private', count=None)]
        with patch('macfiles.configuration.inventory', return_value=rows), patch('macfiles.calendar_store.configure', return_value={}) as configure:
            configuration.resolve_pending(cli.parser().parse_args(['refresh']), 'calendar')
        self.assertEqual(configure.call_args.kwargs['rules'], ['c1'])

    def test_concurrent_configuration_is_rejected_before_overwriting_newer_exclusions(self):
        self.save(('notes',))
        args = cli.parser().parse_args(['configure', 'notes', '--exclude', 'Private'])
        original = configuration._commit
        def concurrent(args, source, path, value, **kwargs):
            changed = load(self.config)
            changed['notes']['exclude'] = [{'pending': 'Other', 'label': 'Other'}]
            self.config.write_bytes(encoded(changed))
            return original(args, source, path, value, **kwargs)
        with patch('macfiles.configuration.inventory', return_value=[dict(id='private', label='Private', count=1, kind='folder')]), patch('macfiles.configuration._commit', side_effect=concurrent):
            code, value, err = self.parsed('configure', 'notes', '--exclude', 'Private')
        self.assertEqual(code, 1)
        self.assertEqual(load(self.config)['notes']['exclude'][0]['label'], 'Other')

    def test_setup_explicit_sources_never_turns_off_a_preconfigured_source(self):
        self.save(('notes',))
        def preflight(root):
            from macfiles.generations import initialize
            initialize(root)
        with patch('macfiles.setup_flow.helper_preflight', side_effect=preflight), patch('macfiles.setup_flow.notes_preflight', return_value=0), patch('macfiles.setup_flow.full_disk_access', return_value='allowed'), patch('macfiles.commands.refresh_one', return_value={'state': 'ready', 'count': 1}):
            code, value, err = self.parsed('setup', '--sources', 'reminders')
        self.assertEqual(code, 0, err)
        self.assertTrue(load(self.config)['notes']['enabled'])
        self.assertTrue(load(self.config)['reminders']['enabled'])

    def test_note_path_with_calendar_folder_still_opens_notes(self):
        config = self.save(('notes',))
        row = record()
        row['folder'] = {'id': 'f', 'account_id': 'a', 'account': 'Cloud', 'path': ['calendar']}
        with Store(self.root) as store:
            entry = store.publish([row], config, CleanScanner(), {})['records'][0]
        with patch('macfiles.cli.Notes.open') as opened:
            code, value, err = self.parsed('open', entry['path'])
        self.assertEqual(code, 0, err)
        self.assertEqual(value['source'], 'notes')
        opened.assert_called_once()

    def test_attachment_relative_mail_path_and_not_found_contract(self):
        with patch('macfiles.mail.extract', side_effect=permissions.CommandError('not_found', 'Attachment was not found.')) as extract:
            code, value, err = self.parsed('attachment', 'mail/Example/message.md')
        self.assertEqual(code, 3)
        self.assertEqual(extract.call_args.args[1], 'Example/message.md')
        self.assertEqual(json.loads(err)['error'], 'not_found')

    def test_timed_out_lock_acquisition_closes_descriptor(self):
        from macfiles import mail, messages
        from macfiles.generations import initialize
        initialize(self.root)
        for cls in (Store, mail.MailStore, messages.Store):
            with self.subTest(cls=cls.__name__), patch(cls.__module__ + '.acquire', side_effect=permissions.CommandError('busy', 'Still busy.')):
                store = cls(self.root)
                with self.assertRaises(permissions.CommandError):
                    store.__enter__()
                with self.assertRaises(OSError):
                    os.fstat(store.lock)

    def test_unsupported_source_is_failure_not_false_success(self):
        self.save(('messages',))
        with patch('macfiles.commands.full_disk_access', return_value='unsupported'):
            code, value, err = self.parsed('refresh')
        self.assertEqual(code, 1)
        self.assertEqual(value['sources']['messages']['state'], 'unsupported')
        self.assertEqual(json.loads(err.splitlines()[-1])['error'], 'failed')

    def test_pending_calendar_rule_hides_copies_even_if_prior_receipts_are_missing(self):
        from macfiles import calendar_store
        self.save(('calendar',))
        with calendar_store.Store(self.root) as store:
            with store.staged():
                write_private(store.stage / calendar_store.READING / 'example.md', b'synthetic prior copy')
                store.publish()
        with patch('macfiles.configuration.inventory', side_effect=permissions.CommandError('needs_permission', 'Calendar needs access.')):
            self.assertEqual(self.parsed('configure', 'calendar', '--exclude', 'Private')[0], 4)
        self.assertTrue((self.root / 'copies/calendar').exists())

    def test_numbered_selector_from_permitted_listing_works_before_setup(self):
        self.save(('notes',), setup=False)
        rows = [dict(id='folder-a', label='Cloud / Private', count=1, kind='folder')]
        with patch('macfiles.configuration.inventory', return_value=rows):
            self.assertEqual(self.parsed('configure', 'notes')[0], 0)
        self.assertFalse((self.root / 'state/setup.json').exists())
        with patch('macfiles.configuration.inventory', side_effect=AssertionError('reuse the permitted listing')):
            self.assertEqual(self.parsed('configure', 'notes', '--exclude', '#1')[0], 0)
        self.assertEqual(load(self.config)['notes']['exclude'], [{'id': 'folder-a', 'label': 'Cloud / Private'}])
