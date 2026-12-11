"""Regression cases from the release adversarial reviews; all content is synthetic."""
import contextlib
import copy
import errno
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from macfiles import commands, configuration, disclaim, helper, permissions, setup_flow
from macfiles.common import ToolError, encoded
from macfiles.config import DEFAULT, load, validate
import test_cli_v1 as fixtures
from test_store import CleanScanner, record
from macfiles.store import Store


class PermissionRegressionTests(unittest.TestCase):
    def test_notes_launch_race_polls_only_current_uid_and_never_prompts(self):
        api = SimpleNamespace(AECreateDesc=Mock(return_value=0), AEDisposeDesc=Mock(),
                              AEDeterminePermissionToAutomateTarget=Mock(side_effect=[-600, -600, -1744]))
        clock = iter([0, 0, .1])
        with patch('macfiles.permissions.sys.platform', 'darwin'), patch('macfiles.permissions.ctypes.CDLL', return_value=api), \
             patch('macfiles.permissions.subprocess.run', return_value=SimpleNamespace(returncode=1)) as run:
            sleep = Mock()
            self.assertEqual(permissions.notes_preflight(clock=lambda: next(clock), sleep=sleep), -1744)
        self.assertEqual(run.call_args_list[0].args[0], ['/usr/bin/pgrep', '-u', str(os.getuid()), '-x', 'Notes'])
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/open', '-g', '-j', '-b', 'com.apple.Notes'])
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(call.args[-1] is False for call in api.AEDeterminePermissionToAutomateTarget.call_args_list))
        api.AEDisposeDesc.assert_called_once()

    def test_notes_proc_not_found_poll_is_bounded(self):
        api = SimpleNamespace(AECreateDesc=Mock(return_value=0), AEDisposeDesc=Mock(),
                              AEDeterminePermissionToAutomateTarget=Mock(return_value=-600))
        with patch('macfiles.permissions.sys.platform', 'darwin'), patch('macfiles.permissions.ctypes.CDLL', return_value=api), \
             patch('macfiles.permissions.subprocess.run', return_value=SimpleNamespace(returncode=0)):
            clock = iter([0, 0, 5])
            sleep = Mock()
            self.assertEqual(permissions.notes_preflight(clock=lambda: next(clock), sleep=sleep), -600)
        self.assertEqual(api.AEDeterminePermissionToAutomateTarget.call_count, 2)
        sleep.assert_called_once_with(.1)

    def test_signature_requires_packaged_valid_requirement_and_explicit_development_opt_in(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'MACFILES_ALLOW_ADHOC_HELPER': '0'}):
            requirement = Path(folder) / 'requirement.txt'
            with patch('macfiles.permissions.REQUIREMENT', requirement):
                for value in (None, '', 'TODO placeholder', 'identifier "org.synthetic.other"'):
                    if value is not None:
                        requirement.write_text(value)
                    with self.assertRaises(permissions.CommandError) as error:
                        permissions.helper_signature('/synthetic/helper')
                    self.assertEqual(error.exception.details['error'], 'helper_signature')
                requirement.write_text('identifier "org.macfiles.eventkit" and certificate leaf = H"' + 'a' * 40 + '"')
                for failure in (SimpleNamespace(returncode=1), OSError('codesign unavailable')):
                    with patch('macfiles.permissions.subprocess.run', **({'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure})):
                        with self.assertRaises(permissions.CommandError):
                            permissions.helper_signature('/synthetic/helper')
                done = SimpleNamespace(returncode=0, stderr='Authority=MacFiles Release\n')
                with patch('macfiles.permissions.subprocess.run', return_value=done) as run:
                    value = permissions.helper_signature('/synthetic/helper')
                    self.assertEqual(value['signing_authority'], 'MacFiles Release')
                    self.assertIn(f'-R={requirement.read_text()}', run.call_args_list[0].args[0])
                with patch.dict(os.environ, {'MACFILES_ALLOW_ADHOC_HELPER': '1'}), patch('macfiles.permissions.subprocess.run') as run:
                    self.assertEqual(permissions.helper_signature('/synthetic/helper')['signing'], 'development opt-in')
                    run.assert_not_called()

    def test_disclaim_spawn_denial_is_distinct_from_other_launch_failures(self):
        for number, expected in ((errno.EPERM, 125), (errno.EACCES, 125), (errno.ENOENT, 126)):
            libc = SimpleNamespace(posix_spawnattr_init=Mock(return_value=0),
                                   responsibility_spawnattrs_setdisclaim=Mock(return_value=0),
                                   posix_spawnattr_setflags=Mock(return_value=0), posix_spawn=Mock(return_value=number))
            with patch('macfiles.disclaim.ctypes.CDLL', return_value=libc), patch('macfiles.disclaim.signal.signal'):
                self.assertEqual(disclaim.main(['/synthetic/macfiles-eventkit']), expected)
        with patch('macfiles.helper.subprocess.run', return_value=SimpleNamespace(returncode=125)):
            with self.assertRaises(permissions.CommandError) as error:
                helper._call(['synthetic'], ['version'], 1, {})
        self.assertEqual(error.exception.details['error'], 'blocked_by_sandbox')

    def test_store_permission_denial_has_full_disk_access_fix(self):
        with patch('macfiles.commands.launching_app', return_value='Terminal'):
            for source in ('notes', 'reminders', 'mail', 'messages'):
                result = commands.error_details(PermissionError(errno.EACCES, 'synthetic'), source=source)
                self.assertEqual(result['error'], 'needs_permission')
                self.assertIn('Full Disk Access', result['fix'])
        self.assertEqual(commands.error_details(PermissionError())['error'], 'failed')

    def test_removed_selection_formats_are_rejected(self):
        for include, exclude in (([], []), (['folder'], []), ('all', [{'account': 'Synthetic', 'path': ['Folder']}])):
            value = copy.deepcopy(DEFAULT)
            value['notes'].update(include=include, exclude=exclude)
            with self.assertRaises(ToolError):
                validate(value)


class PackagingRegressionTests(unittest.TestCase):
    def test_demo_itinerary_review_precedes_lisbon_weekend(self):
        from datetime import date
        from zoneinfo import ZoneInfo
        from macfiles.demo import _calendar
        captured = {}
        def capture(scanner, window, jobs, has_selection):
            captured.update(jobs)
            return iter(())
        with tempfile.TemporaryDirectory() as folder, patch('macfiles.calendar_store._render_changed', side_effect=capture):
            _calendar(Path(folder) / 'data', CleanScanner(), date(2026, 12, 10), ZoneInfo('America/Chicago'), '2026-12-10T00:00:00+00:00')
        dates = lambda title: [day.isoformat() for day, (rows, _) in captured.items() if any(row['title'] == title for row in rows)]
        self.assertEqual(dates('Lisbon itinerary review with Jordan'), ['2026-12-17'])
        self.assertEqual(dates('Lisbon weekend'), ['2026-12-19', '2026-12-20'])

    def test_build_hook_syncs_committed_requirement_and_rejects_placeholders(self):
        import runpy
        import sys
        interface = SimpleNamespace(BuildHookInterface=object)
        with patch.dict(sys.modules, {'hatchling.builders.hooks.plugin.interface': interface}):
            hook_type = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/build_hook.py'))['CustomBuildHook']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'helper').mkdir()
            target = root / 'src/macfiles/data/designated-requirement.txt'
            target.parent.mkdir(parents=True)
            target.write_text('placeholder')
            hook = hook_type()
            hook.root = str(root)
            source = root / 'helper/designated-requirement.txt'
            requirement = 'identifier "org.macfiles.eventkit" and certificate leaf = H"' + 'a' * 40 + '"'
            source.write_text(requirement)
            hook.initialize('standard', {})
            self.assertEqual(target.read_text().strip(), requirement)
            source.write_text('TODO placeholder')
            with self.assertRaises(ValueError):
                hook.initialize('standard', {})


class SurfaceRegressionTests(fixtures.Fixture):
    def test_fresh_status_and_refresh_guide_setup_without_reading_sources(self):
        with patch('macfiles.commands.refresh_one', side_effect=AssertionError('native read')):
            code, value, err = self.parsed('status')
            self.assertEqual(code, 0, err)
            self.assertTrue(all(row['state'] == 'never copied' for row in value['sources'].values()))
            self.assertEqual(value['next'], 'macfiles setup')
            self.assertFalse(self.root.exists())
            code, value, err = self.parsed('refresh')
            self.assertEqual(code, 1)
            self.assertIn('macfiles setup', value['message'])
        self.assertEqual(self.parsed('configure', 'notes', '--off')[0], 0)
        value = self.parsed('status')[1]
        self.assertEqual(value['sources']['notes']['state'], 'off')
        self.assertEqual(value['sources']['calendar']['state'], 'never copied')
        self.assertEqual(value['sources']['reminders']['state'], 'never copied')
        self.assertEqual(value['next'], 'macfiles setup')

    def test_include_and_exclude_echo_resolved_labels_and_match_leaf_symmetrically(self):
        self.save(('notes',))
        rows = [dict(id='folder', label='Synthetic / Work / Journal', count=1, kind='folder')]
        with patch('macfiles.configuration.inventory', return_value=rows):
            code, value, err = self.parsed('configure', 'notes', '--exclude', 'journal')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['left_out_added'], [rows[0]['label']])
        with patch('macfiles.configuration.inventory', side_effect=AssertionError('include needs no native access')):
            code, value, err = self.parsed('configure', 'notes', '--include', 'JOURNAL')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['brought_back'], [rows[0]['label']])
        self.assertEqual(load(self.config)['notes']['exclude'], [])

    def test_include_ambiguous_leaf_refuses_and_listing_marks_excluded_rows_and_hints(self):
        value = self.save(('notes',))
        value['notes']['exclude'] = [{'id': 'a', 'label': 'One / Journal'}, {'id': 'b', 'label': 'Two / Journal'}]
        self.config.write_bytes(encoded(value))
        code, result, err = self.parsed('configure', 'notes', '--include', 'Journal')
        self.assertEqual(code, 3)
        self.assertIn('matches 2', result['message'])
        rows = [dict(id=r['id'], label=r['label'], count=1, kind='folder') for r in value['notes']['exclude']]
        with patch('macfiles.configuration.inventory', return_value=rows):
            code, out, err = self.invoke('configure', 'notes')
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertTrue(any(line.strip() == 'One' for line in lines))
        self.assertTrue(any(re.fullmatch(r'#1 +Journal \(1\)  left out', line.strip()) for line in lines))
        self.assertLess(lines.index(next(l for l in lines if l.strip() == 'One')), lines.index(next(l for l in lines if '#1' in l)))
        for hint in ('Leave a folder out', 'Bring one back', 'Stop copying Notes'):
            self.assertIn(hint, out)

    def test_notes_reference_revokes_but_copy_keeps_existing_copies(self):
        value = self.save(('notes',))
        with Store(self.root) as store:
            store.publish([record()], value, CleanScanner(), {})
        self.assertEqual(self.parsed('configure', 'notes', '--images', 'copy')[0], 0)
        self.assertTrue((self.root / 'copies/notes').exists())
        self.assertEqual(self.parsed('configure', 'notes', '--images', 'reference')[0], 0)
        self.assertFalse((self.root / 'copies/notes').exists())

    def test_attachment_permission_denial_is_not_misreported_as_sandbox(self):
        with patch('macfiles.mail.extract', side_effect=PermissionError(errno.EPERM, 'synthetic')):
            code, value, err = self.parsed('attachment', 'mail/example.md')
        self.assertEqual(code, 4)
        self.assertEqual(value['error'], 'needs_permission')
        self.assertIn('Full Disk Access', value['fix'])

    def test_index_failure_is_visible_in_human_output(self):
        self.save(('notes',))
        with patch('macfiles.commands.refresh_one', return_value=dict(state='ready', count=1)), \
             patch('macfiles.commands.write_index', side_effect=ToolError('Index could not be written')):
            code, out, err = self.invoke('refresh')
        self.assertEqual(code, 1)
        self.assertIn('Index could not be written', err)

    def test_calendar_diagnostics_and_bundled_scanner_health_are_reported(self):
        self.save(('calendar',))
        diagnostics = dict(synced={'from': '2026-01-01', 'to': '2026-12-31'}, kept={'days': 2},
                           repairing={'days': 1}, work={}, coverage_changes=['Synthetic / Work'],
                           unverified_kept_days=['2025-12-31'])
        with patch('macfiles.calendar_store.status', return_value={'export': dict(diagnostics, refreshed='2026-12-01T00:00:00+00:00', occurrences=1)}):
            row = commands.observed(SimpleNamespace(data=self.root, config=self.config), 'calendar')
        for key in ('coverage_changes', 'unverified_kept_days'):
            self.assertEqual(row[key], diagnostics[key])
        with patch.dict(os.environ, {'MACFILES_GITLEAKS': '/synthetic/gitleaks'}), \
             patch('macfiles.permissions.helper_signature', return_value={'signing': 'verified', 'signing_authority': 'MacFiles Release'}), \
             patch('macfiles.common.resolve_executable', return_value='/synthetic/helper'):
            code, value, err = self.parsed('status')
        self.assertEqual(code, 0, err)
        self.assertEqual(value['gitleaks']['state'], 'bundled')
        self.assertEqual(value['helper']['signing_authority'], 'MacFiles Release')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands.print_table({'root': '/synthetic', 'sources': {'calendar': row}})
        self.assertIn('coverage changes: Synthetic / Work', output.getvalue())
        self.assertIn('1 older day could not be verified', output.getvalue())
        self.assertIn('2 older days kept', output.getvalue())

    def test_human_ages(self):
        for seconds, text in ((0, 'just now'), (59, 'just now'), (60, '1 min ago'), (3599, '59 min ago'),
                              (3600, '1 h ago'), (86399, '23 h ago'), (86400, '1 d ago')):
            self.assertEqual(commands.human_age(seconds), text)


class SetupRegressionTests(fixtures.Fixture):
    def setUp(self):
        super().setUp()
        from macfiles.generations import initialize
        self.enterContext(patch('macfiles.setup_flow.helper_preflight', side_effect=initialize))
        self.enterContext(patch('macfiles.setup_flow.notes_preflight', return_value=0))
        self.enterContext(patch('macfiles.setup_flow.full_disk_access', return_value='allowed'))
        self.enterContext(patch('macfiles.setup_flow.open_settings', return_value=True))
        self.enterContext(patch('macfiles.commands.refresh_one', return_value={'state': 'ready', 'count': 1, 'outcome': 'updated'}))
    def test_failed_source_is_named_in_say_and_human_setup_is_not_ready(self):
        with patch('macfiles.commands.refresh_one', side_effect=ToolError('Synthetic source failure')):
            code, value, err = self.parsed('setup', '--sources', 'notes')
            self.assertEqual(code, 1)
            self.assertIn('Notes could not be copied: Synthetic source failure', value['say'])
            self.assertEqual(value['next'], 'macfiles setup --json')
            code, out, err = self.invoke('setup', '--non-interactive', '--sources', 'notes')
        self.assertEqual(code, 1)
        self.assertIn('Notes', out)
        self.assertIn('stale', out)
        self.assertIn('Needs attention', out)
        self.assertIn('Synthetic source failure', out)
        self.assertNotIn('3. Ready', out)
        self.assertNotIn('Ready. Give', out)

    def test_finished_setup_has_no_next_or_next_when(self):
        code, value, err = self.parsed('setup')
        self.assertEqual(code, 0, err)
        self.assertNotIn('next', value)
        self.assertNotIn('next_when', value)
        self.assertTrue(Path(value['skill']).is_file())
        code, out, err = self.invoke('setup', '--non-interactive')
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r'Notes\s+ready')
