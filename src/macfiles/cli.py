from __future__ import annotations

import argparse
import os
import shlex
import sys
from datetime import date
from pathlib import Path

from . import __version__
from .common import ToolError, command
from .config import CONFIG, DATA, load
from .readers import Notes
from .store import Store


class UsageError(ToolError):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse diagnostics can echo arbitrary arguments, including pasted secrets.
        raise UsageError("Invalid command or arguments; run macfiles [command] --help for options and examples")


TOP_HELP = """macfiles: read-only copies of your Mac's Notes, Reminders, Calendar, Mail and
Messages, as files you and your AI agents can search.

Start
  macfiles setup                        first run: permissions, then the first copies
  macfiles refresh                      bring every copy up to date
  macfiles refresh --source reminders   one source only; repeat --source for more
  macfiles status                       how current each copy is, and what is missing

Commands
  setup        Ask macOS for access and make the first copies; safe to run again
  refresh      Update the copies; only what changed is read again
  status       Each source's state, last refresh and anything blocking it
  configure    See or change what is copied: leave folders, lists, calendars or people out
  open         Show a copied note, reminder or email in its Apple app
  attachment   Copy one email attachment out for reading
  demo         Build a synthetic example folder; needs no permissions

Copies
  ~/Library/Application Support/macfiles/copies   start with its README.md

Every command takes --json for scripts. Nothing runs in the background.
"""


def top_help():
    from . import ui
    with ui.human():
        paint = ui.Paint(sys.stdout)
        if not paint.on:
            return TOP_HELP
        lines = TOP_HELP.splitlines()
        heads = {'Start', 'Commands', 'Copies'}
        out = [paint.bold(lines[0].split(':', 1)[0]) + ':' + lines[0].split(':', 1)[1]]
        for line in lines[1:]:
            if line in heads:
                out.append(paint.bold(line))
            elif line.startswith('Every command'):
                out.append(paint.dim(line))
            elif line.startswith('  ') and '   ' in line.strip():
                command, _, rest = line.strip().partition('  ')
                gap = len(line.strip()) - len(command) - len(rest.lstrip())
                out.append('  ' + command + ' ' * gap + paint.dim(rest.lstrip()))
            else:
                out.append(line)
        return '\n'.join(out) + '\n'


def parser():
    p = ArgumentParser(prog="macfiles")
    p.format_help = top_help
    p.add_argument("--version", action="version", version="macfiles " + __version__)
    p.set_defaults(config=Path(os.environ.get("MACFILES_CONFIG_DIR", CONFIG.parent)) / "config.json",
                   data=Path(os.environ.get("MACFILES_DATA_DIR", DATA)))
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="action", required=True)
    def add(name, description):
        child = sub.add_parser(name, description=description)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                           help="Structured result on stdout; progress and errors on stderr")
        return child
    setup = add("setup", "Ask macOS for access and make the first copies (safe to run again)")
    setup.add_argument("--sources", action="append", help="Comma-separated source names; repeat to add more")
    setup.add_argument("--non-interactive", action="store_true")
    refresh_parser = add("refresh", "Update every enabled source, without prompting")
    refresh_parser.add_argument("--source", action="append", help="Source name or comma-separated names; repeat for more")
    refresh_parser.add_argument("--full", action="store_true")
    add("status", "Each source's state and dependency health; reads no Apple data")
    conf = add("configure", "See or change what is copied, by name")
    conf.add_argument("source", nargs="?", choices=["notes", "reminders", "calendar", "mail", "messages"])
    choose = conf.add_mutually_exclusive_group()
    choose.add_argument("--on", action="store_true")
    choose.add_argument("--off", action="store_true")
    choose.add_argument("--exclude", nargs="+")
    choose.add_argument("--include", nargs="+")
    conf.add_argument("--images", choices=["copy", "reference"])
    conf.add_argument("--service-senders", choices=["exclude", "include"])
    conf.add_argument("--past-days", type=int)
    conf.add_argument("--future-days", type=int)
    op = add("open", "Show an original in its Apple app")
    op.add_argument("key", metavar="PATH")
    attach = add("attachment", "Copy an email attachment into private state")
    attach.add_argument("key", metavar="PATH")
    attach.add_argument("--name")
    demo = add("demo", "Build a synthetic example folder; needs no permissions")
    demo.add_argument("directory", nargs="?", type=Path, default=Path("macfiles-demo"))
    demo.add_argument("--today", type=date.fromisoformat)
    return p


def source_names(raw):
    if raw is None:
        return None
    from .configuration import ORDER
    names = [name.strip() for value in raw for name in value.split(',')]
    if not names or any(name not in ORDER for name in names):
        raise UsageError('Choose notes, reminders, calendar, mail or messages.')
    return list(dict.fromkeys(names))


def main(argv=None):
    from . import ui
    raw = list(sys.argv[1:] if argv is None else argv)
    options = raw[:raw.index("--")] if "--" in raw else raw
    token = ui.HUMAN.set("--json" not in options)
    try:
        return _main(raw)
    finally:
        ui.HUMAN.reset(token)


def _main(argv):
    import json
    from .commands import error_details, exit_code, severity, refresh_all, status, print_table
    from .permissions import CommandError, require_notes
    from . import ui
    argv = list(sys.argv[1:] if argv is None else argv)
    options = argv[:argv.index("--")] if "--" in argv else argv
    json_errors = "--json" in options
    value = None
    try:
        args = parser().parse_args(argv)
        json_errors = args.json
        ui.HUMAN.set(not args.json)
        if args.action == 'setup':
            from .setup_flow import setup
            args.sources = source_names(args.sources)
            value = setup(args)
        elif args.action == 'refresh':
            args.source = source_names(args.source)
            # A corrupt policy cannot leave old copies accessible.
            if args.config.exists():
                try:
                    load(args.config)
                except ToolError:
                    with Store(args.data) as store:
                        store.revoke()
                    raise
            value = refresh_all(args, selected=args.source)
        elif args.action == 'status':
            value = status(args)
        elif args.action == 'configure':
            from .configuration import configure
            if args.source is None and any((args.on, args.off, args.exclude, args.include, args.images,
                    args.service_senders, args.past_days is not None, args.future_days is not None)):
                raise UsageError('Choose a source before changing its settings.')
            if (args.on or args.off) and any((args.images, args.service_senders, args.past_days is not None, args.future_days is not None)):
                raise UsageError('Use --on or --off on its own.')
            value = configure(args)
        elif args.action == 'demo':
            from .demo import run_demo
            value = run_demo(args.directory, today=args.today)
        elif args.action == 'attachment':
            from . import mail
            key = args.key[len('mail/'):] if args.key.startswith('mail/') else args.key
            value = mail.extract(args.data, key, args.name)
        elif args.action == 'open':
            from . import mail
            from urllib.parse import quote
            key = args.key
            requested = Path(key)
            if requested.is_absolute():
                try:
                    requested = requested.relative_to(args.data / 'copies')
                except ValueError:
                    raise CommandError('not_found', 'That path is outside the copies folder.') from None
            source_prefix = requested.parts[0] if requested.parts else ''
            for source in ('calendar', 'messages'):
                if source_prefix == source:
                    copied = args.data / 'copies' / requested
                    if '..' in requested.parts or copied.is_symlink() or not copied.is_file():
                        raise CommandError('not_found', 'That copy was not found.')
                    value = dict(open_requested=False, source=source,
                                 guidance='Open ' + source.title() + ' and find this day or conversation.')
                    break
            if value is None and source_prefix == 'mail':
                relative = str(Path(*requested.parts[1:]))
                with mail.MailStore(args.data) as mail_store:
                    native, _ = mail.locate(mail_store, relative)
                    message_id = native.split('\0', 1)[1]
                    command(['open', 'message://' + quote('<' + message_id + '>', safe='')])
                value = dict(open_requested=True, source='mail')
            if value is None:
                with Store(args.data) as store:
                    config = load(args.config)
                    try:
                        record = store.record(args.key, config)
                    except ToolError:
                        raise CommandError('not_found', 'That copy was not found in the current selection.', 'Run macfiles refresh and choose a current copy.') from None
                    if record['source'] == 'notes':
                        require_notes()
                        Notes().open(record['source_id'])
                    else:
                        try:
                            command(['open', 'x-apple-reminderkit://REMCDReminder/' + record['source_id']])
                        except ToolError:
                            location = ' / '.join(filter(None, (record.get('account'), record.get('properties', {}).get('listName'))))
                            value = dict(open_requested=False, source='reminders', guidance=f"Open Reminders and find {record.get('title', 'Untitled')} in {location or 'its list'}.")
                    value = value or dict(open_requested=True, source=record['source'])
        if args.json:
            print(json.dumps(value, ensure_ascii=False, sort_keys=True))
        elif args.action == 'setup':
            show_setup(value)
        elif args.action in ('refresh', 'status'):
            print_table(value, status_mode=args.action == 'status')
        elif args.action == 'configure':
            show_configure(value)
        elif args.action == 'demo':
            print('Demo: ' + value['demo'])
        elif args.action == 'open':
            print(value.get('guidance') or 'Open requested in ' + value['source'] + '.')
        elif args.action == 'attachment':
            print('Attachment: ' + value['path'] + '\nAttachments are not screened.')
        if args.action in ('refresh', 'setup'):
            code = 1 if value.get('error') else severity(value['sources'])
            if code:
                errors = ([value['error']] if value.get('error') else []) + [r['error'] for r in value['sources'].values() if r.get('error')]
                details = next((e for e in errors if exit_code(e) == code), errors[0] if errors else dict(error='failed', message='A source could not be copied.', fix='Run macfiles status.', retryable=False))
                if args.json:
                    print(json.dumps(details), file=sys.stderr)
                elif value.get('error'):
                    print(error_line(value['error']), file=sys.stderr)
            return code
        return 0
    except SystemExit as error:
        return error.code
    except (ToolError, KeyboardInterrupt, OSError, ValueError, KeyError, TypeError) as error:
        if isinstance(error, KeyboardInterrupt):
            details = dict(error='interrupted', message='Interrupted. Check macfiles status before retrying.', fix='Run macfiles status.', retryable=True)
        elif isinstance(error, UsageError):
            details = dict(error='usage', message=str(error), fix='Run macfiles [command] --help.', retryable=False)
        else:
            context = locals().get('args')
            source = 'mail' if getattr(context, 'action', None) == 'attachment' else getattr(context, 'source', None)
            details = error_details(error, source=source if isinstance(source, str) else None)
        if json_errors:
            # A single result object on stdout, and a compact final error line on stderr.
            print(json.dumps({'error': details['error'], 'message': details['message'], 'fix': details['fix'], 'retryable': details['retryable']}))
            print(json.dumps(details), file=sys.stderr)
        else:
            print(error_line(details), file=sys.stderr)
        return exit_code(details)



def error_line(details):
    from . import ui
    paint = ui.Paint(sys.stderr)
    # A prompt line left open by an interrupted pop-up wait is cleared first.
    clear = '\r\x1b[2K' if ui.HUMAN.get() and ui.terminal(sys.stderr) else ''
    return clear + paint('Error:', 'red', 'bold') + ' ' + details['message'] + '\n' + paint.dim('  ' + details['fix'])


def show_setup(value):
    from . import ui
    from .commands import source_rows
    paint = ui.Paint(sys.stdout)
    finished = not value.get('next')
    out = ['', '  ' + paint.bold('3. Ready' if finished else '3. Needs attention'), '']
    out += source_rows(value, paint, indent=4)
    out.append('')
    if finished:
        skill = shlex.quote(str(Path(value['skill']).parent))
        out += ['  Give your agent this folder:', '    ' + paint.bold(ui.home(value['root'])),
                '  ' + paint.dim('Try: ') + '"What did I promise people this week, and is it on my reminders?"', '',
                paint.pairs([('Stay current', 'your agent runs macfiles refresh; nothing runs in the background'),
                             ('Other apps', 'run macfiles setup once from each app your agent works in'),
                             ('Claude Code', 'cp -R ' + skill + ' ~/.claude/skills/')])]
    else:
        permission = any(r.get('state') == 'needs permission' for r in value['sources'].values())
        out += ['  Copies so far:', '    ' + ui.home(value['root']), '',
                '  Next: ' + paint.bold(('grant the permissions marked above' if permission else 'follow the fix above') +
                                        ', then run macfiles setup again')]
    print('\n'.join(out))


def show_configure(value):
    from . import ui
    from .commands import SHOWN
    paint = ui.Paint(sys.stdout)
    out = ['']
    if 'sources' in value:
        for source in SHOWN:
            section = value['sources'][source]
            state = 'on' if section['enabled'] else 'off'
            extras = ' · '.join(f"{k.replace('_', ' ')} {v}" for k, v in section.items() if k not in ('enabled', 'exclude', 'include', 'version'))
            out.append(paint.row(state, source.title(), paint.dim(extras), pad=4))
            left = [str(r.get('label')) if isinstance(r, dict) else r for r in section.get('exclude', [])]
            if left:
                out.append(paint.note('left out: ' + ', '.join(left), indent=2 + 2 + ui.NAME + 1))
        off = next((s for s in SHOWN if not value['sources'][s]['enabled']), None)
        out += ['', paint.pairs([('See one source', 'macfiles configure notes'),
                                 ('Turn one on', f'macfiles configure {off} --on') if off else
                                 ('Turn one off', 'macfiles configure mail --off')])]
    elif 'entries' in value:
        source = value['source']
        state = 'on' if value['enabled'] else 'off'
        out.append('  ' + paint.glyph(state) + ' ' + paint.bold(source.title()) + '  ' + paint.state(state, 0))
        notes = []
        if value.get('window_message'):
            notes.append(value['window_message'])
        if value.get('kept'):
            notes.append(f"Older days kept: {value['kept'].get('days', 0)}")
        if value.get('images'):
            notes.append('Images: ' + value['images'] + '. Image contents are not screened. Locked notes are always skipped.')
        unmatched = sorted(set(value['left_out']) - {e['label'] for e in value['entries'] if e.get('left_out')})
        if unmatched:
            notes.append('Also left out, not found right now: ' + ', '.join(unmatched))
        out += [paint.note(note, indent=4) for note in notes]
        out.append('')
        out += entry_tree(value['entries'], paint)
        unit = {'notes': 'folder', 'reminders': 'list', 'calendar': 'calendar', 'messages': 'person'}.get(source, 'source')
        hints = []
        if source != 'mail':
            hints += [(f'Leave a {unit} out', f'macfiles configure {source} --exclude "NAME"'),
                      ('Bring one back', f'macfiles configure {source} --include "NAME"')]
        hints.append((f'Stop copying {source.title()}', f'macfiles configure {source} --off'))
        out += ['', paint.pairs(hints)]
        if source != 'mail':
            out.append(paint.note('NAME is a name as shown above, or its number such as #2.', indent=2))
    else:
        out.append('  ' + paint.glyph('updated') + ' ' + paint.bold(value['configured'].title() + ' configured.') +
                   f" Removed {value.get('copies_removed', value.get('days_removed', 0))} copies now left out.")
        notes = []
        if value.get('left_out_added'):
            notes.append('Left out: ' + ', '.join(value['left_out_added']))
        if value.get('brought_back'):
            notes.append('Brought back: ' + ', '.join(value['brought_back']))
        notes += value.get('notices', [])
        for key in ('window_message', 'message'):
            if value.get(key):
                notes.append(value[key])
        out += [paint.note(note, indent=4) for note in notes]
        out += ['', '  Next: ' + paint.bold(value['next'])]
    print('\n'.join(out))


def entry_tree(entries, paint):
    """Group "Account / Folder" labels under their account, numbers in a gutter to choose by."""
    def line(entry, text, depth=0):
        count = paint.dim(f" ({entry['count']:,})") if entry['count'] is not None else ''
        tag = '  ' + paint('left out', 'amber') if entry.get('left_out') else ''
        return '  ' + paint.dim(entry['selector'].rjust(4)) + '  ' + '  ' * depth + text + count + tag
    groups, headers, out = {}, {}, []
    for entry in entries:
        head, _, rest = entry['label'].partition(' / ')
        if rest:
            groups.setdefault(head, []).append((entry, rest))
    for entry in entries:
        label = entry['label']
        if ' / ' not in label:
            if label in groups and label not in headers:
                headers[label] = entry  # an account that can itself be left out
            else:
                out.append(line(entry, label))
    for head, children in groups.items():
        out.append(line(headers[head], paint.bold(head)) if head in headers else '        ' + paint.bold(head))
        out += [line(entry, rest, 1) for entry, rest in children]
    return out

if __name__ == '__main__':
    raise SystemExit(main())
