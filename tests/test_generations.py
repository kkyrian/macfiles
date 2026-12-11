import copy
import ctypes
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from macfiles import generations
from macfiles.common import ToolError, encoded, private_dir, write_private
from macfiles.config import DEFAULT
from macfiles.source_refresh import refresh_source
from macfiles.store import Store
from test_store import CleanScanner, record


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp) / 'data'
        self.config = copy.deepcopy(DEFAULT)
        for source in ('notes', 'reminders'):
            self.config[source].update(enabled=True, include='all')
        self.path = Path(self.temp) / 'config.json'
        self.path.write_bytes(encoded(self.config))

    def rows(self, title):
        return [dict(record(), title=title), {'source': 'reminders', 'source_id': 'task',
                'title': title, 'text': '', 'properties': {'listName': 'Work'}, 'attachments': []}]

    def publish(self, title):
        with Store(self.root) as store:
            return store.publish(self.rows(title), self.config, CleanScanner(),
                                 {source: {'checked_at': title} for source in ('notes', 'reminders')})

    def titles(self):
        with Store(self.root) as store:
            manifest = store.load(self.config)
            return {row['source']: row['title'] for row in manifest['records']}

    def test_first_publish_uses_rename_then_subsequent_publish_uses_rename_swap(self):
        libc = ctypes.CDLL(None, use_errno=True)
        swap = Mock(wraps=libc.renamex_np)
        proxy = Mock(renamex_np=swap)
        with patch.object(generations.ctypes, 'CDLL', return_value=proxy), patch.object(
                generations.os, 'rename', wraps=os.rename) as rename:
            self.publish('first')
            swap.assert_not_called()
            destinations = [Path(call.args[1]) for call in rename.call_args_list]
            self.assertIn(self.root / 'copies/notes', destinations)
            self.assertIn(self.root / 'copies/reminders', destinations)
            self.publish('second')
            self.assertEqual(swap.call_count, 2)
            self.assertTrue(all(call.args[2] == 2 for call in swap.call_args_list))
        for source in ('notes', 'reminders'):
            reading = self.root / 'copies' / source
            self.assertTrue(reading.is_dir())
            self.assertFalse(reading.is_symlink())
            token = (reading / '.generation').read_text().strip()
            self.assertTrue((self.root / 'state/generations' / token).is_dir())
        self.assertEqual((self.root / 'copies').stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / 'state').stat().st_mode & 0o777, 0o700)

    def test_interrupt_before_and_after_swap_reconciles_from_visible_tokens(self):
        self.publish('old')
        publish = generations.publish
        for after in (False, True):
            with self.subTest(after=after):
                self.publish('old')
                def interrupted(root, source, reading, generation):
                    if after:
                        publish(root, source, reading, generation)
                    raise KeyboardInterrupt()
                with patch.object(generations, 'publish', side_effect=interrupted):
                    with self.assertRaises(KeyboardInterrupt):
                        self.publish('new')
                titles = self.titles()
                self.assertEqual(titles, {'notes': 'new' if after else 'old', 'reminders': 'old'})
                live = generations.live_generations(self.root)
                self.assertEqual(set((self.root / 'state/generations').iterdir()), set(live.values()))
                self.assertEqual(list((self.root / 'state/staging').iterdir()), [])

    def test_interrupted_first_publish_never_recovers_an_unpublished_snapshot(self):
        with patch.object(generations, 'swap', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.publish('not committed')
        with Store(self.root) as store:
            self.assertFalse(store.current.exists())
            self.assertFalse((self.root / 'copies/notes').exists())
            self.assertEqual(list((self.root / 'state/generations').iterdir()), [])

    def test_interruption_after_first_rename_preserves_committed_source(self):
        publish = generations.publish
        def interrupted(*args):
            publish(*args)
            raise KeyboardInterrupt()
        with patch.object(generations, 'publish', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.publish('committed')
        self.assertEqual(self.titles(), {'notes': 'committed'})

    def test_reader_keeps_open_descriptor_after_old_directory_and_generation_removed(self):
        self.publish('old')
        reading = self.root / 'copies/notes'
        old_token = (reading / '.generation').read_text().strip()
        path = next(reading.rglob('*--*.md'))
        with path.open('rb') as stream:
            old = stream.read()
            self.publish('new')
            self.assertFalse(path.exists())
            self.assertFalse((self.root / 'state/generations' / old_token).exists())
            stream.seek(0)
            self.assertEqual(stream.read(), old)
        self.assertEqual(self.titles()['notes'], 'new')

    def test_source_policy_change_hides_only_affected_source_before_settings_write(self):
        self.publish('old')
        changed = copy.deepcopy(self.config)
        changed['notes']['exclude'] = [{'id': 'newly-private', 'label': 'newly-private'}]
        with Store(self.root) as store:
            store.prepare(changed)
            self.assertFalse((self.root / 'copies/notes').exists())
            self.assertTrue((self.root / 'copies/reminders').is_dir())
            self.assertEqual(json.loads(self.path.read_text()), self.config)
        # A crash before settings commit leaves the source hidden, even with the old settings.
        self.assertEqual(self.titles(), {'reminders': 'old'})

    def test_revoke_then_interrupted_settings_commit_does_not_restore_hidden_copies(self):
        self.publish('old')
        with Store(self.root) as store:
            store.revoke()
        with Store(self.root) as store:
            self.assertFalse(store.current.exists())
            self.assertFalse((self.root / 'copies/notes').exists())
            self.assertEqual(list((self.root / 'state/generations').iterdir()), [])

    def test_concurrent_refresh_cannot_republish_revoked_selection(self):
        self.enterContext(patch('macfiles.reuse.environment', return_value='synthetic-environment'))
        self.publish('old')
        entered, release = threading.Event(), threading.Event()
        failures = []
        def read(_):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test timed out')
            return [dict(record(), title='must stay hidden')], {}
        def refresh():
            try:
                refresh_source(self.root, self.config, self.path, 'notes')
            except ToolError as error:
                failures.append(str(error))
        with patch('macfiles.source_refresh.Scanner', CleanScanner), patch(
                'macfiles.source_refresh.Notes.read_incremental', side_effect=lambda section, previous: (*read(section), {}, {})):
            thread = threading.Thread(target=refresh)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                changed = copy.deepcopy(self.config)
                changed['notes']['enabled'] = False
                with Store(self.root) as store:
                    store.prepare(changed)
                    self.path.write_bytes(encoded(changed))
                self.assertFalse((self.root / 'copies/notes').exists())
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(failures)
        with Store(self.root):
            self.assertFalse((self.root / 'copies/notes').exists())

    def test_orphan_cleanup_preserves_other_sources_live_generation(self):
        self.publish('old')
        with Store(self.root):
            generation = generations.new_generation(self.root)
            reading = private_dir(self.root / 'state/staging' / generation.name)
            write_private(reading / 'README.md', b'Synthetic Calendar\n')
            generations.publish(self.root, 'calendar', reading, generation)
            orphan = generations.new_generation(self.root)
        with Store(self.root):
            self.assertFalse(orphan.exists())
            self.assertTrue(generation.is_dir())
            self.assertTrue((self.root / 'copies/calendar/README.md').is_file())

    def test_unscreened_and_private_files_are_never_inside_reading_root(self):
        self.publish('safe')
        reading = self.root / 'copies'
        self.assertFalse(any(path.suffix == '.json' for path in reading.rglob('*')))
        self.assertFalse(any(path.is_symlink() for path in reading.rglob('*')))
        self.assertTrue((self.root / 'state/current/manifest.json').is_file())

    def test_scanner_failure_does_not_swap_either_source(self):
        self.publish('old')
        before = {source: (self.root / 'copies' / source / '.generation').read_bytes()
                  for source in ('notes', 'reminders')}
        class Failed(CleanScanner):
            def findings(self, value):
                raise ToolError('synthetic scanner failure')
        with Store(self.root) as store:
            with self.assertRaises(ToolError):
                store.publish(self.rows('unsafe'), self.config, Failed(), {})
        self.assertEqual(before, {source: (self.root / 'copies' / source / '.generation').read_bytes()
                                 for source in before})
