"""Calm terminal output: color only on a real terminal, never for --json, NO_COLOR or TERM=dumb."""
from __future__ import annotations
import contextvars
import os
import shutil
import sys
import textwrap
import threading
from contextlib import contextmanager
from pathlib import Path

# Set by the CLI for human output; JSON runs leave it False so nothing below styles or rewrites.
HUMAN = contextvars.ContextVar('macfiles_human', default=False)

CODES = {'bold': '1', 'dim': '2', 'green': '32', 'cyan': '36', 'amber': '33', 'red': '31'}
STATES = {
    'ready': ('✓', 'green'), 'allowed': ('✓', 'green'), 'updated': ('✓', 'green'), 'empty': ('✓', 'green'),
    'on': ('✓', 'green'),
    'unchanged': ('·', 'cyan'), 'off': ('·', 'cyan'), 'skipped': ('·', 'cyan'), 'never copied': ('·', 'cyan'),
    'partial': ('◐', 'amber'), 'needs permission': ('!', 'amber'), 'repairing': ('!', 'amber'),
    'stale': ('✗', 'red'), 'failed': ('✗', 'red'), 'unsupported': ('✗', 'red'),
}
NAME, STATE = 12, 17  # column widths for source tables


def terminal(stream):
    """A real terminal that understands cursor control."""
    try:
        return stream.isatty() and os.environ.get('TERM') != 'dumb'
    except (AttributeError, ValueError):
        return False


def colors(stream):
    return HUMAN.get() and terminal(stream) and not os.environ.get('NO_COLOR')


def width():
    return max(48, min(shutil.get_terminal_size((88, 24)).columns, 100))


def home(path):
    """Shorten the home folder to ~ for display only."""
    text, base = str(path), str(Path.home())
    return '~' + text[len(base):] if text == base or text.startswith(base + os.sep) else text


class Paint:
    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.on = colors(self.stream)

    def __call__(self, text, *names):
        if not self.on or not names or not text:
            return text
        return '\x1b[' + ';'.join(CODES[n] for n in names) + 'm' + text + '\x1b[0m'

    def bold(self, text):
        return self(text, 'bold')

    def dim(self, text):
        return self(text, 'dim')

    def glyph(self, state):
        mark, tone = STATES.get(state, ('·', 'dim'))
        return self(mark, tone)

    def state(self, state, pad=STATE):
        _, tone = STATES.get(state, ('·', 'dim'))
        return self(state.ljust(pad), tone)

    def row(self, state, name, detail='', *, indent=2, shown=None, pad=STATE):
        """One aligned line: glyph, name, state word, detail."""
        shown = shown or state
        line = ' ' * indent + self.glyph(state) + ' ' + self.bold(name.ljust(NAME)) + ' ' + self.state(shown, pad)
        return (line + ' ' + detail if detail else line).rstrip()

    def note(self, text, *, indent=2 + 2 + NAME + 1):
        """A muted sub-line under the column it belongs to; a list packs its items whole."""
        room = width() - indent
        items = [text] if isinstance(text, str) else list(text)
        lines, current = [], ''
        for item in items:
            joined = current + (' ' if current.endswith('.') else ' · ') + item if current else item
            if current and len(joined) > room:
                lines.append(current)
                current = item
            else:
                current = joined
        lines.append(current)
        wrapped = [part for line in lines for part in (textwrap.wrap(line, room, break_on_hyphens=False) or [''])]
        return '\n'.join(' ' * indent + self.dim(line) for line in wrapped)

    def wrap(self, text, *, indent=2):
        return '\n'.join(' ' * indent + line for line in textwrap.wrap(text, width() - indent, break_on_hyphens=False))

    def pairs(self, rows, *, indent=2):
        """Aligned label / value lines, such as example commands."""
        size = max(len(label) for label, _ in rows)
        return '\n'.join(' ' * indent + self.dim(label.ljust(size)) + '  ' + value for label, value in rows)


class Live:
    """Turns progress lines into one transient status line, cleared when the source finishes."""

    def __init__(self, stream):
        self.stream, self.paint = stream, Paint(stream)
        self.label, self.pending, self.shown = '', '', False
        self.lock = threading.Lock()  # the Notes reader forwards progress from its own thread

    def begin(self, label):
        self.label = label
        self.show('checking access')

    def write(self, text):
        with self.lock:
            self.pending += text
            while '\n' in self.pending:
                line, self.pending = self.pending.split('\n', 1)
                if line.strip():
                    self.show(line.strip())
        return len(text)

    def show(self, text):
        prefix = '  ◌ ' + self.label.ljust(NAME) + ' '
        room = max(0, width() - len(prefix) - 1)
        if len(text) > room:
            text = text[:max(0, room - 1)] + '…'
        self.stream.write('\r\x1b[2K' + self.paint.dim(prefix) + self.paint.dim(text))
        self.stream.flush()
        self.shown = True

    def end(self):
        with self.lock:
            if self.shown:
                self.stream.write('\r\x1b[2K')
                self.stream.flush()
            self.shown, self.pending = False, ''

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


@contextmanager
def live():
    """Inside human runs on a terminal, route stderr progress to one transient line."""
    stream = sys.stderr
    if not HUMAN.get() or not terminal(stream) or isinstance(stream, Live):
        yield None
        return
    status = Live(stream)
    sys.stderr = status
    try:
        yield status
    finally:
        status.end()
        sys.stderr = stream


@contextmanager
def human(enabled=True):
    token = HUMAN.set(enabled)
    try:
        yield
    finally:
        HUMAN.reset(token)
