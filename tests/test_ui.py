"""Terminal styling stays out of pipes, NO_COLOR, TERM=dumb and --json; all content is synthetic."""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

from macfiles import cli, commands, ui
import test_cli_v1 as fixtures

ESC = '\x1b['


class TTY(io.StringIO):
    def isatty(self):
        return True


def clean_env(**values):
    env = {k: v for k, v in os.environ.items() if k not in ('NO_COLOR', 'TERM')}
    env.update({'TERM': 'xterm-256color', **values})
    return patch.dict(os.environ, env, clear=True)


class PaintTests(unittest.TestCase):
    def test_color_only_for_a_human_run_on_a_real_terminal(self):
        cases = [
            (dict(), TTY(), True, True),
            (dict(), io.StringIO(), True, False),          # piped
            (dict(NO_COLOR='1'), TTY(), True, False),
            (dict(TERM='dumb'), TTY(), True, False),
            (dict(), TTY(), False, False),                 # --json
        ]
        for env, stream, human, expected in cases:
            with self.subTest(env=env, tty=stream.isatty(), human=human), clean_env(**env), ui.human(human):
                paint = ui.Paint(stream)
                self.assertIs(bool(paint.on), expected)
                text = paint.row('stale', 'Notes', 'Synthetic detail') + paint.note(['one', 'two'])
                self.assertEqual(ESC in text, expected)
                self.assertIn('✗ Notes', ui.Paint(io.StringIO()).row('stale', 'Notes'))

    def test_empty_no_color_still_allows_color(self):
        with clean_env(NO_COLOR=''), ui.human():
            self.assertTrue(ui.Paint(TTY()).on)

    def test_rows_align_and_notes_pack_whole_items(self):
        with ui.human(False), patch('macfiles.ui.width', return_value=60):
            paint = ui.Paint(io.StringIO())
            rows = [paint.row(s, n, 'x') for s, n in (('ready', 'Notes'), ('needs permission', 'Mail'))]
            self.assertEqual(rows[0].index('x'), rows[1].index('x'))
            items = ['synced 2026-01-01 to 2026-12-31', '2 older days kept', 'coverage changes: Synthetic / Work']
            lines = paint.note(items).splitlines()
            self.assertTrue(all(len(line) <= 60 for line in lines))
            self.assertFalse(any(line.rstrip().endswith('·') for line in lines))
            self.assertIn('coverage changes: Synthetic / Work', '\n'.join(lines))

    def test_home_is_shortened_for_display_only(self):
        self.assertEqual(ui.home(os.path.expanduser('~/Library/x')), '~/Library/x')
        self.assertEqual(ui.home('/elsewhere/x'), '/elsewhere/x')
        self.assertEqual(ui.home(os.path.expanduser('~') + 'other'), os.path.expanduser('~') + 'other')


class LiveTests(unittest.TestCase):
    def test_progress_becomes_one_cleared_line_only_on_a_human_terminal(self):
        terminal = TTY()
        with clean_env(), ui.human(), patch('sys.stderr', terminal):
            with ui.live() as status:
                self.assertIs(sys.stderr, status)
                status.begin('Notes')
                print('Reading notes: 1 of 2', file=sys.stderr)
                print('Read notes: 2 records in 0.1s', file=sys.stderr)
                status.end()
            self.assertIs(sys.stderr, terminal)
        written = terminal.getvalue()
        self.assertNotIn('\n', written)
        self.assertIn('Reading notes: 1 of 2', written)
        self.assertTrue(written.endswith('\r\x1b[2K'))

    def test_pipes_json_and_dumb_terminals_keep_plain_progress(self):
        for env, stream, human in ((dict(), io.StringIO(), True), (dict(), TTY(), False), (dict(TERM='dumb'), TTY(), True)):
            with self.subTest(env=env, human=human), clean_env(**env), ui.human(human), patch('sys.stderr', stream):
                with ui.live() as status:
                    self.assertIsNone(status)
                    self.assertIs(sys.stderr, stream)

    def test_interrupted_source_restores_stderr_and_clears_line(self):
        terminal = TTY()
        with clean_env(), ui.human(), patch('sys.stderr', terminal):
            with self.assertRaises(KeyboardInterrupt), ui.live() as status:
                status.begin('Mail')
                raise KeyboardInterrupt
            self.assertIs(sys.stderr, terminal)
        self.assertTrue(terminal.getvalue().endswith('\r\x1b[2K'))

    def test_long_progress_is_truncated_to_the_terminal(self):
        terminal = TTY()
        with clean_env(), ui.human(False), patch('macfiles.ui.width', return_value=50):
            status = ui.Live(terminal)
            status.label = 'Notes'
            status.show('x' * 200)
        self.assertLessEqual(len(terminal.getvalue().replace('\r\x1b[2K', '')), 50)


class CliStylingTests(fixtures.Fixture):
    def run_on(self, *args, stdout=None, stderr=None):
        stdout, stderr = stdout or TTY(), stderr or TTY()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_json_on_a_terminal_has_no_escape_codes(self):
        self.save(('notes',))
        with clean_env():
            code, out, err = self.run_on('status', '--json')
        self.assertEqual(code, 0, err)
        self.assertNotIn(ESC, out + err)
        json.loads(out)

    def test_status_is_colored_on_a_terminal_and_plain_with_no_color(self):
        self.save(('notes',))
        with clean_env():
            colored = self.run_on('status')[1]
        with clean_env(NO_COLOR='1'):
            plain = self.run_on('status')[1]
        self.assertIn(ESC, colored)
        self.assertNotIn(ESC, plain)
        self.assertIn('Next: macfiles setup', plain)
        self.assertFalse(ui.HUMAN.get())  # nothing leaks into the next command

    def test_help_is_exact_text_when_piped_and_styled_on_a_terminal(self):
        with clean_env():
            styled = self.run_on('--help')[1]
            piped = self.run_on('--help', stdout=io.StringIO())[1]
        self.assertEqual(piped, cli.TOP_HELP)
        self.assertIn(ESC, styled)
        strip = __import__('re').sub(r'\x1b\[[0-9;]*m', '', styled)
        self.assertEqual(strip, cli.TOP_HELP)

    def test_human_error_is_plain_when_piped(self):
        code, out, err = self.run_on('refresh', stdout=io.StringIO(), stderr=io.StringIO())
        self.assertNotEqual(code, 0)
        self.assertTrue(err.startswith('Error: '))
        self.assertNotIn(ESC, err)

    def test_status_rows_stack_details_instead_of_semicolons(self):
        value = {'root': '/synthetic', 'sources': {'calendar': dict(
            state='ready', count=1, synced={'from': '2026-01-01', 'to': '2026-12-31'}, kept={'days': 1},
            age_seconds=60, coverage_changes=['Synthetic / Work'])}}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            commands.print_table(value)
        lines = output.getvalue().splitlines()
        row = next(line for line in lines if 'Calendar' in line)
        self.assertIn('1 event', row)
        self.assertNotIn(';', output.getvalue())
        self.assertIn('1 older day kept', lines[lines.index(row) + 1])


if __name__ == '__main__':
    unittest.main()
