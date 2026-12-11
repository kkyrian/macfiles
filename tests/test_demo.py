import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from macfiles.common import ToolError
from macfiles.demo import NOTICE, MARKER, _planted_token, demo_ground_truth, run_demo


def metadata(path):
    return dict((key, json.loads(value)) for key, value in
                (line.split(': ', 1) for line in path.read_text().split('---\n', 2)[1].splitlines()))


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.target = self.base / 'demo'

    def test_end_to_end_real_scanner_and_reuse(self):
        # Any attempted native process, contact lookup or helper call fails this test.
        with patch('macfiles.readers.Notes.invoke', side_effect=AssertionError('native Notes read')), patch(
                'macfiles.helper.run', side_effect=AssertionError('native helper read')), patch(
                'macfiles.messages.contact_names', side_effect=AssertionError('native Contacts read')), patch(
                'macfiles.mail.account_names', side_effect=AssertionError('native account read')):
            result = run_demo(self.target, today='2026-12-10')
        self.assertEqual(result['demo'], str(self.target.resolve()))
        self.assertEqual(result['readme'], str(self.target / 'README.md'))
        self.assertEqual(result['today'], '2026-12-10')
        self.assertEqual(result['counts'], dict(notes=40, reminders=30, calendar=9, mail=120, messages=9, conversations=8))
        for source in ('notes', 'reminders', 'calendar', 'mail', 'messages'):
            self.assertTrue((self.target / source).is_dir())
            self.assertFalse((self.target / source).is_symlink())
            self.assertTrue((self.target / source / 'README.md').read_text().startswith(NOTICE))
        self.assertTrue((self.target / 'README.md').read_text().startswith(NOTICE))
        self.assertFalse((self.target / 'state').exists())
        self.assertFalse((self.target / '.macfiles-data').exists())
        self.assertEqual((self.target / '.macfiles-demo').read_bytes(), MARKER)
        images = list((self.target / 'notes/iCloud/Personal/Travel/attachments').rglob('*.png'))
        self.assertEqual(len(images), 1)
        with Image.open(images[0]) as image:
            image.verify()
        for path in self.target.rglob('*'):
            if path.is_file():
                self.assertNotIn(_planted_token().encode(), path.read_bytes())
        notes = list((self.target / 'notes').rglob('*--*.md'))
        self.assertEqual(len(notes), 40)
        proof = next(p.read_text() for p in notes if 'Redaction proof begins' in p.read_text())
        self.assertIn('Redaction proof begins [REDACTED] redaction proof ends', proof.replace('\\', ''))
        packing = next(p.read_text() for p in notes if p.name.startswith('Lisbon packing list'))
        for item in demo_ground_truth(date(2026, 12, 10))['checks'][4]['answer']['items']:
            self.assertIn(item, packing)
        reminders = list((self.target / 'reminders').rglob('*--*.md'))
        self.assertEqual(len(reminders), 30)
        rows = [(p, metadata(p)) for p in reminders]
        overdue = sorted((r['due'], p.name.split('--')[0]) for p, r in rows if not r['completed'] and r['due'] < '2026-12-10')
        self.assertEqual(overdue, [('2026-12-07', 'Return library books'), ('2026-12-09', 'Pay water bill')])
        self.assertEqual(len({r['list'] for _, r in rows}), 4)
        self.assertTrue(any(r['completed'] for _, r in rows))
        sam = next(p.read_text() for p in (self.target / 'messages').rglob('*.md') if p.name != 'README.md' and 'cafe shortlist' in p.read_text())
        self.assertIn('trail map', sam)
        self.assertIn('2026-12-07', sam)
        self.assertFalse(any('cafe shortlist' in p.read_text() for p in reminders))
        week = self.target / 'calendar/2026-12/2026-12-17.md'
        self.assertEqual(metadata(week)['entries'], 1)
        self.assertIn('[14:00', week.read_text())
        self.assertIn('Lisbon itinerary review with Jordan', week.read_text())
        calendar_text = '\n'.join(p.read_text() for p in (self.target / 'calendar').rglob('*.md'))
        for text in ('cancelled', 'declined', 'all day', 'day 2 of 2', 'repeats:', 'Sam trail map follow-up'):
            self.assertIn(text, calendar_text)
        emails = list((self.target / 'mail').rglob('*--*.md'))
        self.assertEqual(len(emails), 120)
        dana = next(p for p in emails if p.name.split('--')[1] == 'Lease renewal')
        self.assertTrue(metadata(dana)['replied'])
        self.assertTrue(any(metadata(p).get('in_reply_to') == 'demo-mail-0@example.org' for p in emails))
        self.assertTrue(any(metadata(p).get('attachments') for p in emails))
        self.assertTrue(any(metadata(p)['forwarded'] for p in emails))
        chats = [p for p in (self.target / 'messages').rglob('*.md') if p.name != 'README.md']
        self.assertEqual(len(chats), 8)
        self.assertEqual(sum(metadata(p)['group'] for p in chats), 1)
        priya = next(p for p in chats if metadata(p)['conversation'] == 'Priya')
        self.assertEqual(metadata(priya)['last'], '2026-12-09T00:30:00Z')
        self.assertIn('tomato seedlings', priya.read_text())
        (self.target / 'obsolete.txt').write_text('owned demo content')
        run_demo(self.target, today=date(2026, 12, 10))
        self.assertFalse((self.target / 'obsolete.txt').exists())

    def test_protected_roots_and_symlinks(self):
        for variable in ('MACFILES_DATA_DIR', 'MACFILES_CONFIG_DIR'):
            protected = self.base / 'protected' / 'data'
            with patch.dict(os.environ, {variable: str(protected)}):
                for target in (protected, protected / 'child', protected.parent):
                    with self.subTest(variable=variable, target=target), self.assertRaisesRegex(ToolError, 'overlaps'):
                        run_demo(target)
                alias = self.base / 'alias'
                alias.symlink_to(protected, target_is_directory=True)
                with self.assertRaisesRegex(ToolError, 'overlaps'):
                    run_demo(alias / 'child')
                alias.unlink()
        for target in (Path.home() / 'Library/Application Support/macfiles', Path.home() / '.config/macfiles'):
            with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ToolError, 'overlaps'):
                run_demo(target)

    def test_git_and_nonempty_and_markers(self):
        repo = self.base / 'repo'
        repo.mkdir()
        (repo / '.git').write_text('gitdir: elsewhere')
        with self.assertRaisesRegex(ToolError, 'Git'):
            run_demo(repo / 'demo')
        self.target.mkdir()
        valuable = self.target / 'keep.txt'
        valuable.write_text('keep')
        with self.assertRaisesRegex(ToolError, 'empty'):
            run_demo(self.target)
        self.assertEqual(valuable.read_text(), 'keep')
        (self.target / '.macfiles-demo').write_bytes(MARKER)
        (self.target / '.macfiles-data').write_text('macfiles-v1\n')
        with self.assertRaisesRegex(ToolError, 'data directory'):
            run_demo(self.target)
        (self.target / '.macfiles-data').unlink()
        (self.target / 'link').symlink_to(valuable)
        with self.assertRaisesRegex(ToolError, 'symlink'):
            run_demo(self.target)

    def test_scanner_failure_leaves_target_untouched(self):
        self.target.mkdir()
        (self.target / '.macfiles-demo').write_bytes(MARKER)
        (self.target / 'keep.txt').write_text('keep')
        with patch('macfiles.demo.Scanner', side_effect=ToolError('scanner unavailable')):
            with self.assertRaisesRegex(ToolError, 'scanner'):
                run_demo(self.target)
        self.assertEqual((self.target / 'keep.txt').read_text(), 'keep')

    def test_ground_truth_and_invalid_dates(self):
        truth = demo_ground_truth(date(2026, 12, 10))
        self.assertEqual(truth, demo_ground_truth(date(2026, 12, 10)))
        self.assertEqual(len(truth['checks']), 6)
        self.assertEqual(truth['checks'][0]['answer']['date'], '2026-12-17')
        self.assertEqual(truth['checks'][1]['answer']['week_start'], '2026-12-07')
        self.assertEqual(truth['checks'][5]['answer']['date'], '2026-12-08')
        other = demo_ground_truth(date(2027, 1, 1))
        self.assertEqual(other['checks'][0]['answer']['date'], '2027-01-08')
        self.assertEqual(other['checks'][1]['answer']['week_start'], '2026-12-28')
        for today in ('bad-date', '2026-02-30', 42):
            with self.assertRaises(ToolError):
                run_demo(self.target, today=today)
        with self.assertRaises(ToolError):
            run_demo(self.target, time_zone='No/SuchZone')
        self.assertFalse(self.target.exists())
