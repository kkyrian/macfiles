import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles.common import ToolError, encoded
from macfiles.config import DEFAULT
from macfiles.readers import Reminders
from macfiles.source_refresh import refresh_source
from macfiles.store import Store
from test_store import CleanScanner, record


READ = Reminders.read  # Captured before setUp replaces it.


def reminder(title='Reminder', rid='r'):
    return {'source': 'reminders', 'source_id': rid, 'title': title, 'text': '', 'attachments': []}


class SourceRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'data'
        self.path = Path(self.temp.name) / 'config.json'
        self.config = copy.deepcopy(DEFAULT)
        for name in ('notes', 'reminders'):
            self.config[name].update(enabled=True, include='all')
        self.path.write_bytes(encoded(self.config))
        self.identity = patch('macfiles.reuse.environment', return_value='test-environment').start()
        self.addCleanup(patch.stopall)
        patch('macfiles.source_refresh.Scanner', CleanScanner).start()
        self.notes = patch('macfiles.source_refresh.Notes.read', return_value=([record()], {})).start()
        self.reminders = patch('macfiles.source_refresh.Reminders.read', return_value=([reminder()], {})).start()
        patch('macfiles.source_refresh.Notes.read_incremental', side_effect=lambda section, previous: (*self.notes(section), {}, {})).start()

    def filed(self, rid, lid, account_id, account, status):
        return dict(reminder(rid, rid), account_id=account_id, account=account,
                    properties={'listID': lid, 'listName': 'Synthetic list'}, coverage={'account': status})




    def bootstrap(self):
        with Store(self.root) as store:
            store.publish([record(), reminder()], self.config, CleanScanner(), {
                'notes': {'checked_at': 'old-notes'}, 'reminders': {'checked_at': 'old-reminders'}})

    def refresh(self, source, **kwargs):
        return refresh_source(self.root, self.config, self.path, source, **kwargs)

    def snapshot(self):
        with Store(self.root) as store:
            return store.load(self.config), {str(p.relative_to(store.current)): p.read_bytes()
                                           for p in store.current.rglob('*') if p.is_file()}

    def test_incremental_notes_progress_distinguishes_changes_from_total(self):
        from macfiles.source_refresh import _read_message
        message = _read_message('notes', [record()], {
            'native_records_read': 1, 'native_records_reused': 430, 'read_seconds': 1.25})
        self.assertEqual(message,
                         'Read notes incrementally: 1 read; 430 retained (431 total) in 1.25s')

    def command_refresh(self, selected=None):
        from macfiles import commands, generations
        from macfiles.cli import parser
        from unittest.mock import patch
        generations.initialize(self.root)
        (self.root / 'state/setup.json').write_text('{}')
        args = parser().parse_args(['refresh'])
        args.data, args.config = self.root, self.path
        with patch('macfiles.commands.permission'), patch('macfiles.commands.resolve_pending'), \
             patch('macfiles.commands.Scanner', CleanScanner), \
             patch('macfiles.commands.full_disk_access', return_value='allowed'):
            return commands.refresh_all(args, selected=selected or ['notes', 'reminders'])

    def test_commands_refresh_publishes_each_source_in_order(self):
        self.bootstrap()
        original, calls = Store.publish, []
        def publish(store, *args, **kwargs):
            calls.append(kwargs.get('refreshed_source'))
            return original(store, *args, **kwargs)
        with patch.object(Store, 'publish', new=publish):
            result = self.command_refresh()
        self.assertEqual(list(result['sources'])[-2:], ['reminders', 'notes'])
        self.assertEqual(calls, ['reminders', 'notes'])
        self.assertEqual(result['sources']['notes']['count'], 1)
        self.assertEqual(result['sources']['reminders']['count'], 1)

    def test_commands_notes_failure_keeps_fresh_reminders_and_old_notes(self):
        self.bootstrap()
        self.notes.side_effect = ToolError('Native failure')
        result = self.command_refresh()
        self.assertEqual(result['sources']['notes']['state'], 'stale')
        self.assertEqual(result['sources']['reminders']['state'], 'ready')
        manifest, _ = self.snapshot()
        self.assertNotEqual(manifest['sources']['reminders']['checked_at'], 'old-reminders')
        self.assertEqual(manifest['sources']['notes']['checked_at'], 'old-notes')
        self.assertFalse(list((self.root / 'state').glob('work-*')))

    def test_commands_continue_after_reminders_failure(self):
        self.bootstrap()
        self.reminders.side_effect = ToolError('Native failure')
        result = self.command_refresh()
        self.assertEqual(result['sources']['reminders']['state'], 'stale')
        self.assertEqual(result['sources']['notes']['state'], 'ready')

    def test_commands_interruption_cleans_work_and_releases_source_lock(self):
        self.bootstrap()
        self.notes.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.command_refresh()
        self.assertFalse(list((self.root / 'state').glob('work-*')))
        self.notes.side_effect = None
        self.assertEqual(self.command_refresh()['sources']['notes']['state'], 'ready')

    def test_unknown_batch_scanner_uses_private_preparation(self):
        self.bootstrap()
        original, calls = Store.publish, []
        def publish(store, *args, **kwargs):
            calls.append(store.root)
            return original(store, *args, **kwargs)
        with patch.object(CleanScanner, 'can_batch', return_value=False, create=True), patch.object(Store, 'publish', new=publish):
            self.refresh('reminders')
        self.assertNotIn(self.root, calls)

    def test_small_warm_update_publishes_once_and_preserves_other_environment(self):
        self.bootstrap()
        current = self.root / 'state/current'
        receipt = json.loads((current / 'reuse.json').read_text())
        receipt['environments']['notes'] = 'older-environment'
        (current / 'reuse.json').write_bytes(encoded(receipt))
        token = (self.root / 'copies/notes/.generation').read_text().strip()
        (self.root / 'state/generations' / token / 'snapshot/reuse.json').write_bytes(encoded(receipt))
        original, calls = Store.publish, []
        def publish(store, *args, **kwargs):
            calls.append(store.root)
            return original(store, *args, **kwargs)
        with patch.object(Store, 'publish', new=publish):
            self.refresh('reminders')
        self.assertEqual(calls, [self.root])
        receipt = json.loads((current / 'reuse.json').read_text())
        self.assertEqual(receipt['environments'], {'notes': 'older-environment', 'reminders': 'test-environment'})
        self.assertEqual(self.snapshot()[0]['sources']['notes']['checked_at'], 'old-notes')

    def test_positive_direct_batch_retries_outside_shared_lock(self):
        from macfiles.secrets import NeedsRedaction
        self.bootstrap()
        original, calls = Store.publish, []
        def publish(store, *args, **kwargs):
            calls.append(store.root)
            if store.root == self.root:
                self.assertFalse(kwargs['retry_redaction'])
                raise NeedsRedaction()
            with Store(self.root):
                pass  # A redaction retry must not own the shared publication lock.
            return original(store, *args, **kwargs)
        with patch.object(Store, 'publish', new=publish):
            self.refresh('reminders')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], self.root)
        self.assertNotEqual(calls[1], self.root)

    def test_warm_notes_allows_four_small_native_reads_under_the_byte_limit(self):
        self.bootstrap()
        self.notes.return_value = ([dict(record(), source_id=str(i)) for i in range(4)], {})
        calls = []
        original = Store.publish

        def publish(store, *args, **kwargs):
            calls.append(store.root)
            return original(store, *args, **kwargs)

        with patch.object(Store, 'publish', new=publish):
            self.refresh('notes')
        self.assertEqual(calls, [self.root])

    def test_four_notes_over_the_byte_limit_still_use_private_build(self):
        self.bootstrap()
        rows = [dict(record(), source_id=str(i)) for i in range(4)]
        rows[0]['html'] = '<p>' + 'x' * 262144 + '</p>'
        self.notes.return_value = (rows, {})
        calls = []
        original = Store.publish

        def publish(store, *args, **kwargs):
            calls.append(store.root)
            return original(store, *args, **kwargs)

        with patch.object(Store, 'publish', new=publish):
            self.refresh('notes')
        self.assertEqual(calls, [self.root / 'state/work-notes'])

    def test_missing_environment_cannot_count_as_warm(self):
        self.bootstrap()
        current = self.root / 'state/current'
        receipt = json.loads((current / 'reuse.json').read_text())
        del receipt['environments']['reminders']
        (current / 'reuse.json').write_bytes(encoded(receipt))
        self.identity.return_value = None
        original, calls = Store.publish, []
        def publish(store, *args, **kwargs):
            calls.append(store.root)
            return original(store, *args, **kwargs)
        with patch.object(Store, 'publish', new=publish), self.assertRaises(ToolError):
            self.refresh('reminders')
        self.assertNotIn(self.root, calls)

    def test_direct_upgrade_after_warm_gate_preserves_generation(self):
        self.bootstrap()
        before = self.snapshot()
        self.identity.side_effect = ['test-environment', None]
        with self.assertRaisesRegex(ToolError, 'Exporter changed'):
            self.refresh('reminders')
        self.assertEqual(self.snapshot(), before)

    def test_retained_selected_asset_is_rechecked_after_native_read(self):
        import base64
        from test_media import png
        item = record()
        item['html'] = '<img src="data:image/png;base64,' + base64.b64encode(png()).decode() + '">'
        self.config['attachments'] = 'copy-local-images'
        self.path.write_bytes(encoded(self.config))
        with Store(self.root) as store:
            store.publish([item, reminder()], self.config, CleanScanner(), {})
        current = self.root / 'state/current'
        before = (current / 'manifest.json').read_bytes()
        def read(section, previous):
            next((current / 'reading').rglob('*.png')).write_bytes(b'changed after verification')
            return [], {}, previous, {}
        with patch('macfiles.source_refresh.Notes.read_incremental', side_effect=read), self.assertRaisesRegex(ToolError, 'Retained attachment changed'):
            self.refresh('notes')
        self.assertEqual((current / 'manifest.json').read_bytes(), before)

    def test_reminders_does_not_read_notes_and_retains_freshness_and_bytes(self):
        self.bootstrap()
        before, files = self.snapshot()
        self.reminders.return_value = ([reminder('Changed')], {})
        result = self.refresh('reminders')['export']
        self.notes.assert_not_called()
        self.assertEqual(result['sources']['notes']['checked_at'], 'old-notes')
        self.assertNotEqual(result['sources']['reminders']['checked_at'], 'old-reminders')
        self.assertNotEqual(result['refreshed'], before['refreshed'])
        _, after = self.snapshot()
        for path, data in files.items():
            if path.startswith(('records/notes-', 'reading/notes/')):
                self.assertEqual(data, after[path])
        self.assertFalse(list((self.root / 'state').glob('work-*')))

    def test_retains_old_environment_and_selected_full_still_preserves_other(self):
        self.bootstrap()
        self.identity.return_value = 'new-environment'
        self.refresh('reminders', full=True)
        _, files = self.snapshot()
        proof = json.loads(files['reuse.json'])
        self.assertEqual(proof['environments'], {'notes': 'test-environment', 'reminders': 'new-environment'})
        self.assertEqual(self.snapshot()[0]['sources']['notes']['checked_at'], 'old-notes')

    def test_untouched_index_corruption_is_rejected(self):
        import base64
        import io
        from PIL import Image
        png = io.BytesIO()
        Image.new('RGB', (2, 2), 'red').save(png, format='PNG')
        note = record()
        note['html'] = '<img src="data:image/png;base64,' + base64.b64encode(png.getvalue()).decode() + '">'
        note['coverage'] = {'native_tags': 'unsupported'}
        self.config['attachments'] = 'copy-local-images'
        self.path.write_bytes(encoded(self.config))
        for field in ('files', 'warnings'):
            with self.subTest(field=field):
                with Store(self.root) as store:
                    store.publish([note, reminder()], self.config, CleanScanner(), {})
                current = self.root / 'state/current'
                receipt = json.loads((current / 'reuse.json').read_text())
                proof = next(v for k, v in receipt['records'].items() if k.startswith('notes-'))
                if field == 'files':
                    path = next(p for p in proof['files'] if p.endswith('.png'))
                    del proof['files'][path]
                else:
                    self.assertTrue(proof['warnings'])
                    proof['warnings'] = {}
                (current / 'reuse.json').write_bytes(encoded(receipt))
                before = (current / 'manifest.json').read_bytes()
                with self.assertRaises(ToolError):
                    self.refresh('reminders')
                self.assertEqual((current / 'manifest.json').read_bytes(), before)

    def test_missing_or_corrupt_untouched_receipts_preserve_generation(self):
        for corrupt in ('receipt', 'record', 'markdown'):
            with self.subTest(corrupt=corrupt):
                self.bootstrap()
                current = self.root / 'state/current'
                if corrupt == 'receipt':
                    (current / 'reuse.json').unlink()
                elif corrupt == 'record':
                    next((current / 'records').glob('notes-*.json')).write_text('corrupt')
                else:
                    next((current / 'reading/notes').rglob('*--*.md')).write_text('corrupt')
                before = self.snapshot()
                with self.assertRaisesRegex(ToolError, 'rebuild both sources'):
                    self.refresh('reminders')
                self.assertEqual(self.snapshot(), before)

    def test_native_failure_retains_generation_and_reports_source(self):
        self.bootstrap()
        before = self.snapshot()
        self.notes.side_effect = ToolError('Notes unavailable')
        with self.assertRaisesRegex(ToolError, 'Notes unavailable'):
            self.refresh('notes')
        self.assertEqual(before, self.snapshot())
        with Store(self.root) as store:
            self.assertEqual(store.status(self.config)['last_attempt']['state'], 'failed-notes')

    def test_source_creation_then_other_refresh_and_empty_deletion(self):
        result = self.refresh('reminders')['export']
        self.assertEqual(result['state'], 'partially-refreshed')
        self.assertIsNone(result['sources']['notes']['checked_at'])
        self.refresh('reminders')  # Not-yet-refreshed Notes need no nonexistent receipt.
        result = self.refresh('notes')['export']
        self.assertEqual(result['counts'], {'notes': 1, 'reminders': 1})
        self.reminders.return_value = ([], {})
        result = self.refresh('reminders')['export']
        self.assertEqual(result['counts'], {'notes': 1, 'reminders': 0})
        self.assertEqual(self.refresh('notes')['export']['counts'], result['counts'])

    def test_notes_read_does_not_block_reminders_and_merge_uses_latest_reminders(self):
        self.bootstrap()
        reading, release = threading.Event(), threading.Event()
        failures = []
        def slow_notes(_):
            reading.set()
            if not release.wait(10):
                raise AssertionError('test timeout')
            return [record('new-note')], {}
        self.notes.side_effect = slow_notes
        def notes_refresh():
            try:
                self.refresh('notes')
            except BaseException as error:
                failures.append(error)
        thread = threading.Thread(target=notes_refresh)
        thread.start()
        try:
            self.assertTrue(reading.wait(5))
            self.reminders.return_value = ([reminder('Newest reminder')], {})
            result = self.refresh('reminders')['export']
            self.assertEqual(result['sources']['notes']['checked_at'], 'old-notes')
            with self.assertRaisesRegex(ToolError, 'Another notes refresh'):
                self.refresh('notes')
            self.assertTrue(thread.is_alive())
        finally:
            release.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        final = self.snapshot()[0]
        self.assertEqual(next(r for r in final['records'] if r['source'] == 'reminders')['title'], 'Newest reminder')
        self.assertEqual(final['counts'], {'notes': 1, 'reminders': 1})

    def test_policy_change_during_read_revokes_main_and_cleans_work(self):
        self.bootstrap()
        def change_policy(_, **kwargs):
            changed = copy.deepcopy(self.config)
            changed['notes']['enabled'] = False
            self.path.write_bytes(encoded(changed))
            return [reminder()], {}
        self.reminders.side_effect = change_policy
        with self.assertRaises(ToolError):
            self.refresh('reminders')
        self.assertFalse((self.root / 'reading').exists())
        self.assertFalse((self.root / 'state/current').exists())
        self.assertFalse(list((self.root / 'state').glob('work-*')))

    def test_untouched_asset_tampering_fails_closed(self):
        # A valid record receipt still cannot hide an altered copied image.
        import base64
        from test_media import png
        item = record()
        item['html'] = '<img src="data:image/png;base64,' + base64.b64encode(png()).decode() + '">'
        self.config['attachments'] = 'copy-local-images'
        self.path.write_bytes(encoded(self.config))
        with Store(self.root) as store:
            store.publish([item, reminder()], self.config, CleanScanner(), {
                'notes': {'checked_at': 'old-notes'}, 'reminders': {'checked_at': 'old-reminders'}})
            next((store.current / 'reading').rglob('*.png')).write_bytes(b'corrupt')
        before = self.snapshot()
        with self.assertRaisesRegex(ToolError, 'rebuild both sources'):
            self.refresh('reminders')
        self.assertEqual(self.snapshot(), before)

    def test_notes_conversion_does_not_block_reminders_publication(self):
        from macfiles import knowledge
        self.bootstrap()
        entered, release = threading.Event(), threading.Event()
        failures = []
        original = knowledge.render
        def slow_render(safe, *args, **kwargs):
            if safe['source'] == 'notes':
                entered.set()
                if not release.wait(10):
                    raise AssertionError('test timeout')
            return original(safe, *args, **kwargs)
        def notes_refresh():
            try:
                self.refresh('notes', full=True)
            except BaseException as error:
                failures.append(error)
        with patch.object(knowledge, 'render', side_effect=slow_render):
            thread = threading.Thread(target=notes_refresh)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                self.reminders.return_value = ([reminder('Published during Notes conversion')], {})
                result = self.refresh('reminders')['export']
                self.assertEqual(result['counts']['reminders'], 1)
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(next(r for r in self.snapshot()[0]['records'] if r['source'] == 'reminders')['title'],
                         'Published during Notes conversion')

    def test_recovers_owned_abandoned_work_but_preserves_unmanaged_or_symlink(self):
        self.bootstrap()
        abandoned = self.root / 'state/work-reminders'
        with Store(abandoned):
            pass
        (abandoned / 'incomplete').write_text('left by interrupted process')
        self.refresh('reminders')
        self.assertFalse(abandoned.exists())
        abandoned.mkdir()
        (abandoned / 'unmanaged').write_text('preserve me')
        with self.assertRaisesRegex(ToolError, 'Unmanaged source work'):
            self.refresh('reminders')
        self.assertEqual((abandoned / 'unmanaged').read_text(), 'preserve me')
        (abandoned / 'unmanaged').unlink()
        abandoned.rmdir()
        elsewhere = Path(self.temp.name) / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'original').write_text('preserve me')
        abandoned.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ToolError, 'Unexpected source work'):
            self.refresh('reminders')
        self.assertTrue(abandoned.is_symlink())
        self.assertEqual((elsewhere / 'original').read_text(), 'preserve me')

    def test_cleanup_failure_does_not_hide_native_failure(self):
        self.bootstrap()
        self.notes.side_effect = ToolError('Original native read failure')
        import shutil
        original = shutil.rmtree
        def fail_work_cleanup(path, *args, **kwargs):
            if Path(path).name == 'work-notes':
                raise OSError('synthetic cleanup failure')
            return original(path, *args, **kwargs)
        with patch('macfiles.source_refresh.shutil.rmtree', side_effect=fail_work_cleanup):
            with self.assertRaisesRegex(ToolError, 'Original native read failure'):
                self.refresh('notes')
        self.assertTrue((self.root / 'state/work-notes').exists())
        self.notes.side_effect = None
        self.refresh('notes')
        self.assertFalse((self.root / 'state/work-notes').exists())

    def test_failed_source_status_preserves_safe_error_reason(self):
        self.reminders.side_effect = ToolError('macfiles-eventkit failed (exit 1); check permissions and status')
        with self.assertRaises(ToolError):
            self.refresh('reminders')
        with Store(self.root) as store:
            attempt = store.status(self.config)['last_attempt']
        self.assertEqual(attempt['state'], 'failed-reminders')
        self.assertEqual(attempt['error'], 'macfiles-eventkit failed (exit 1); check permissions and status')

        self.reminders.side_effect = ValueError('private native content')
        with self.assertRaises(ValueError):
            self.refresh('reminders')
        with Store(self.root) as store:
            attempt = store.status(self.config)['last_attempt']
        self.assertEqual(attempt['error'], 'ValueError')

    def test_full_and_cold_refresh_cannot_overtake_inflight_notes(self):
        from macfiles.cli import parser
        import time
        for mode in ('full', 'legacy-bootstrap'):
            with self.subTest(mode=mode):
                if mode == 'legacy-bootstrap':
                    self.config['reminders']['enabled'] = False
                    self.path.write_bytes(encoded(self.config))
                    with Store(self.root) as store:
                        store.publish([record()], self.config, CleanScanner(), {
                            'notes': {'checked_at': 'old-notes'}})
                        (store.current / 'reuse.json').unlink()
                else:
                    self.bootstrap()
                before = self.snapshot()
                entered, release = threading.Event(), threading.Event()
                failures = []
                self.notes.reset_mock()
                self.reminders.reset_mock()
                def paused_notes(_):
                    # An incorrectly unlocked full refresh must not stall the test itself.
                    if self.notes.call_count > 1:
                        return [record('incorrect-overtaking-full')], {}
                    entered.set()
                    if not release.wait(10):
                        raise AssertionError('test timeout')
                    return [record('inflight-notes')], {}
                self.notes.side_effect = paused_notes
                def source_refresh():
                    try:
                        self.refresh('notes')
                    except BaseException as error:
                        failures.append(error)
                thread = threading.Thread(target=source_refresh)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    flags = ['--full'] if mode == 'full' else []
                    args = parser().parse_args(['refresh', *flags])
                    args.data, args.config = self.root, self.path
                    started = time.monotonic()
                    with self.assertRaisesRegex(ToolError, 'Another notes refresh is running'):
                        self.refresh('notes', full=mode == 'full')
                    self.assertLess(time.monotonic() - started, 2)
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(self.notes.call_count, 1)
                    self.reminders.assert_not_called()
                    self.assertTrue(thread.is_alive())
                finally:
                    release.set()
                    thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                with Store(self.root) as store:
                    entries = store.load(self.config)['records']
                    note = next(r for r in entries if r['source'] == 'notes')
                    self.assertEqual(store.record(note['record_id'], self.config)['source_id'], 'inflight-notes')

    def test_actual_cli_retries_short_global_lock_contention(self):
        from macfiles.cli import parser
        self.bootstrap()
        contended = threading.Event()
        results, failures = [], []
        from macfiles import locks
        original_flock = locks.fcntl.flock
        def observe_contention(fd, flags):
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                contended.set()
                raise
        args = parser().parse_args(['refresh', '--source', 'reminders'])
        args.data, args.config = self.root, self.path
        def cli_refresh():
            try:
                results.append(self.command_refresh(['reminders']))
            except BaseException as error:
                failures.append(error)
        # Model another source briefly pinning its snapshot under the global lock.
        with patch('macfiles.locks.fcntl.flock', side_effect=observe_contention):
            with Store(self.root):
                thread = threading.Thread(target=cli_refresh)
                thread.start()
                saw_contention = contended.wait(2)
            thread.join(10)
        self.assertTrue(saw_contention, 'CLI must actually encounter the held global lock')
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['sources']['reminders']['count'], 1)
        self.notes.assert_not_called()
        self.reminders.assert_called_once()
