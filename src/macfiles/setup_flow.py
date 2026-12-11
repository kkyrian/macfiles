"""One setup flow, with terminal and agent output doors."""
from __future__ import annotations
import copy
import select
import subprocess
import sys
import time
from pathlib import Path

from . import calendar_source, helper, ui
from .commands import refresh_all
from .common import ToolError, encoded, write_private
from .configuration import ORDER, enabled, settings, inventory, _commit
from .permissions import (CommandError, launching_app, helper_preflight, notes_preflight,
                          request_notes, full_disk_access, fresh_probe)
from .secrets import Scanner

SKILL = Path('/opt/homebrew/share/macfiles/skills/macfiles/SKILL.md')
PERMISSION = 17
PANES = {'reminders': 'Reminders', 'calendar': 'Calendars', 'automation': 'Automation', 'full_disk_access': 'AllFiles'}


def _say(text):
    print(text, file=sys.stderr, flush=True)


def _paint():
    return ui.Paint(sys.stderr)


def _step(number, title):
    if ui.HUMAN.get():
        _say('\n  ' + _paint().bold(f'{number}. {title}') + '\n')


def _waiting(name, text):
    """Shown while a macOS prompt is open; replaced by the answer on a terminal."""
    paint = _paint()
    line = '    ' + paint.dim('◌ ' + name.ljust(PERMISSION) + ' ' + text)
    if ui.HUMAN.get() and ui.terminal(sys.stderr):
        sys.stderr.write(line)
        sys.stderr.flush()
    else:
        _say(line)


def _answer(name, state, *notes):
    paint = _paint()
    clear = '\r\x1b[2K' if ui.HUMAN.get() and ui.terminal(sys.stderr) else ''
    _say(clear + '    ' + paint.glyph(state) + ' ' + paint.bold(name.ljust(PERMISSION)) + ' ' + paint.state(state, 0))
    for note in notes:
        _say(paint.note(note, indent=6))


def open_settings(permission):
    try:
        subprocess.run(['/usr/bin/open', 'x-apple.systempreferences:com.apple.preference.security?Privacy_' + PANES[permission]],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _wait_return(text):
    _say(text)
    try:
        input()
    except EOFError:
        pass


def wait_for_disk(capabilities):
    paint = _paint()
    _say(paint.note('Waiting for the switch. Press Return to skip for now.', indent=6))
    _say(paint.note('If macOS asks to quit and reopen this app, do it, then run macfiles setup again.', indent=6))
    while True:
        try:
            readable, _, _ = select.select([sys.stdin], [], [], 1)
            if readable:
                sys.stdin.readline()
                return
        except (OSError, ValueError):
            return
        # A new process is required: the parent's capability view can be cached by macOS.
        if all(fresh_probe(capability) != 'needs_permission' for capability in capabilities):
            return


def _defaults(args, selected, fresh):
    scanner = Scanner()
    if getattr(scanner, 'version', '8.30.1') != '8.30.1':
        raise CommandError('scanner', 'This Gitleaks version has not been checked with macfiles.', 'Install Gitleaks 8.30.1.')
    existing = {s: (settings(args.config, s)[0].exists(), settings(args.config, s)[1]['enabled']) for s in ORDER}
    for source in ORDER:
        path, section, value = settings(args.config, source)
        args._expected = copy.deepcopy(value)
        if fresh:
            section['enabled'] = source in selected or all(existing[source])
        elif source in selected:
            section['enabled'] = True
        if source in ('notes', 'reminders'):
            section['include'] = 'all'
            if not args.config.exists():
                value['attachments'] = 'copy-local-images'
        _commit(args, source, path, value, revoke=not section['enabled'])
    # Presence marks setup, not readiness; individual permissions are checked for this app on reruns.
    write_private(args.data / 'state/setup.json', encoded({'version': 1}))


def _needs(source, app, *, reason=None):
    permission = 'automation' if source == 'notes' else 'full_disk_access' if source in ('mail', 'messages') else source
    fix = f'Run macfiles setup from {app}.' if source == 'notes' else f'System Settings > Privacy & Security > Full Disk Access: switch on {app}.' if permission == 'full_disk_access' else f'System Settings > Privacy & Security > {PANES[permission]}: enable macfiles-eventkit' + (' with Full Access.' if source == 'calendar' else '.')
    message = f'{source.title()} needs permission.' if not reason else f'{source.title()}: {reason}. Run macfiles setup again when you are at the Mac.'
    error = dict(error='needs_permission', message=message, fix=fix, retryable=False)
    if reason:
        error['reason'] = reason
    return dict(state='needs permission', permission=permission, fix=fix, error=error)


def setup(args):
    app = launching_app()
    interactive = sys.stdin.isatty() and not (args.non_interactive or args.json)
    helper_preflight(args.data)
    fresh = not (args.data / 'state/setup.json').is_file()
    selected = args.sources or ([s for s in ORDER if enabled(args.config)[s]] if not fresh else list(ORDER))
    _defaults(args, selected, fresh)
    if interactive:
        paint = _paint()
        table = [('Reminders', 'pop-up for macfiles-eventkit'),
                 ('Calendar', 'pop-up for macfiles-eventkit; macOS calls reading "Full Access"'),
                 ('Notes', f'pop-up for {app}: "control Notes"'),
                 ('Full Disk Access', f'System Settings, for {app}: Mail, Messages, faster Notes; optional')]
        _say('\n  ' + paint.bold('macfiles setup') + '\n'
             '  Read-only copies of your Mac apps, kept on this Mac in\n'
             '  ' + paint.dim('~/Library/Application Support/macfiles/copies') + '\n\n'
             '  macOS asks four things. macfiles only reads; it never changes your apps.\n')
        for name, how in table:
            _say(f'    {name.ljust(PERMISSION)} ' + paint.dim(how))
        _say('')
        _wait_return('  Press Return to start, or Ctrl-C to stop.')
    outcomes, settings_opened = {}, None
    status = helper.run(['status']) if any(s in selected for s in ('reminders', 'calendar')) else {}
    _step(1, 'Permissions')
    for source in ('reminders', 'calendar'):
        if source not in selected:
            continue
        auth = status[source]
        reason = None
        if auth == 'notDetermined':
            _waiting(source.title(), 'answer the macOS pop-up for macfiles-eventkit' + (' (Full Access)' if source == 'calendar' else ''))
            try:
                auth = helper.authorize(source)['status']
            except ToolError as error:
                reason = 'prompt not answered' if 'timed out' in str(error) else 'permission request failed'
                auth = 'unknown'
        notes = []
        if auth != 'fullAccess':
            outcomes[source] = _needs(source, app, reason=reason)
            notes.append(reason.capitalize() + '. Run macfiles setup again when you are at the Mac.' if reason else outcomes[source]['fix'])
            if auth in ('denied', 'restricted', 'writeOnly') and open_settings(source):
                settings_opened = source
                notes.append('System Settings is open there.')
        _answer(source.title(), 'allowed' if auth == 'fullAccess' else 'needs permission', *notes)
    if 'notes' in selected:
        auth = notes_preflight()
        if auth in (-1744, -600):
            _waiting('Notes', f'answer the macOS pop-up: may {app} control Notes? macfiles only reads')
            auth = request_notes()
        notes = []
        if auth != 0:
            outcomes['notes'] = _needs('notes', app, reason='prompt not answered' if auth == -1744 else None)
            notes.append(outcomes['notes']['error']['message'] if auth == -1744 else 'System Settings > Privacy & Security > Automation: allow ' + app + ' to control Notes.')
            if auth == -1743 and open_settings('automation'):
                settings_opened = 'automation'
                notes.append('System Settings is open there.')
        _answer('Notes', 'allowed' if auth == 0 else 'needs permission', *notes)
    capabilities = {s: full_disk_access(s) for s in ('mail', 'messages', 'notes_db', 'reminders_db')}
    denied = [s for s in ('mail', 'messages') if s in selected and capabilities[s] == 'needs_permission']
    if denied:
        opened = open_settings('full_disk_access')
        if opened:
            settings_opened = 'full_disk_access'
        _answer('Full Disk Access', 'needs permission',
                ('System Settings is open at Full Disk Access. Switch' if opened else 'System Settings > Privacy & Security > Full Disk Access: switch') +
                f' on {app} to add Mail and Messages, faster Notes refreshes, and Reminders sections and tags.',
                f'This lets {app} read all your files; that is how macOS grants it. You can skip it for now.')
        if interactive:
            wait_for_disk(denied)
            capabilities.update({s: fresh_probe(s) for s in capabilities})
            if not any(capabilities[s] == 'needs_permission' for s in denied):
                _answer('Full Disk Access', 'allowed')
    elif any(s in selected for s in ('mail', 'messages')):
        _answer('Full Disk Access', 'allowed')
    for source in ('mail', 'messages'):
        if source in selected:
            capability = capabilities[source]
            if capability == 'needs_permission':
                outcomes[source] = _needs(source, app)
            elif capability in ('empty', 'unsupported'):
                outcomes[source] = dict(state=capability, count=0, outcome='skipped')
    _step(2, 'First copy')
    if interactive:
        paint = _paint()
        for source in ('notes', 'reminders', 'calendar', 'mail', 'messages'):
            if source not in selected:
                continue
            if source in outcomes:
                detail = paint(outcomes[source]['state'], ui.STATES.get(outcomes[source]['state'], ('', 'dim'))[1]) + paint.dim(', not copied now')
            else:
                try:
                    rows = inventory(source) if source in ('notes', 'reminders', 'calendar') else []
                    counts = [row['count'] for row in rows if isinstance(row.get('count'), int)]
                    if source == 'calendar':
                        from datetime import datetime
                        from zoneinfo import ZoneInfo
                        zone = helper._mac_time_zone()
                        window = calendar_source.make_window(settings(args.config, source)[1], datetime.now(ZoneInfo(zone)).date(), zone)
                        detail = f"{sum(r['kind'] == 'calendar' for r in rows)} calendars, {window.first:%b %d, %Y} to {window.stop - calendar_source.DAY:%b %d, %Y}"
                    else:
                        unit = 'folders' if source == 'notes' else 'lists'
                        detail = (f'{sum(counts):,} {source} in ' if counts else '') + f'{len(rows)} {unit}' if rows else 'ready to copy'
                        if source == 'notes':
                            detail += paint.dim('; locked notes are skipped')
                except ToolError:
                    detail = 'ready to check and copy'
            _say(f'    {source.title().ljust(PERMISSION)} {detail}')
        _say('\n' + paint.note('To leave something out first, press Ctrl-C, run macfiles configure notes (or reminders, calendar), then macfiles setup.', indent=2))
        _wait_return('  Press Return to copy all of this.')
    args.full = False
    started = time.monotonic()
    value = refresh_all(args, selected=[s for s in selected if s not in outcomes])
    if ui.HUMAN.get() and ui.terminal(sys.stderr):
        # Progress was transient; leave one quiet line so the step does not look skipped.
        _say('    ' + _paint().dim(f'copied in {time.monotonic() - started:.1f}s'))
    value['sources'].update(outcomes)
    from .commands import observed
    for source, on in enabled(args.config).items():
        if on and source not in value['sources']:
            value['sources'][source] = observed(args, source)
    for source, row in value['sources'].items():
        if row['state'] in ('ready', 'empty') and source in ('notes', 'reminders') and capabilities[source + '_db'] != 'allowed' and row.get('count', 0):
            row['state'] = 'partial'
            row['coverage'] = 'Every refresh rereads every note.' if source == 'notes' else 'Sections, tags and attachments need Full Disk Access.'
    from .commands import _remember
    from datetime import datetime, timezone
    for source, row in value['sources'].items():
        row.setdefault('checked_at', datetime.now(timezone.utc).isoformat())
        _remember(args, source, row)
    ready = [s.title() for s, row in value['sources'].items() if row['state'] in ('ready', 'partial', 'empty')]
    missing = [s.title() for s, row in value['sources'].items() if row['state'] == 'needs permission']
    say = ', '.join(ready) + ' are copied.' if ready else 'No sources are copied yet.'
    if missing:
        say += f' {", ".join(missing)} still need permission.'
    if denied and settings_opened == 'full_disk_access':
        say += f' System Settings is open at Full Disk Access: switch on {app} there to add Mail and Messages. macOS may ask to quit and reopen {app}; afterwards, ask me to finish setting up macfiles.'
    for source, row in value['sources'].items():
        if row['state'] in ('stale', 'unsupported') or row.get('outcome') == 'failed':
            say += f" {source.title()} could not be copied: {row.get('error', {}).get('message', row['state'])}"
    if value.get('error'):
        say += ' The reading index could not be written: ' + value['error']['message']
    installed_skill = next((p for p in (Path(__file__).resolve().parent / 'data/skills/macfiles/SKILL.md', SKILL,
                            Path(__file__).resolve().parents[2] / 'skills/macfiles/SKILL.md') if p.is_file()), SKILL)
    if not installed_skill.is_file():
        installed_skill = SKILL
    value.update(settings_opened=settings_opened, skill=str(installed_skill), say=say)
    unfinished = any(row['state'] not in ('ready', 'partial', 'empty', 'off') for row in value['sources'].values()) or value.get('error')
    value.pop('next', None)
    value.pop('next_when', None)
    if unfinished:
        value['next'] = 'macfiles setup --json'
    if missing:
        value['next_when'] = f'the person says the required permissions are granted for {app} (and the app was reopened if macOS asked)'
    return value
