"""Human names at the CLI; resolved identities and fail-closed pending rules in settings."""
from __future__ import annotations
import copy
import difflib
import json
from pathlib import Path

from . import calendar_source, calendar_store, generations, mail, messages
from .common import ToolError, encoded, write_private
from .config import DEFAULT, load, auxiliary_settings
from .permissions import CommandError, require_notes, full_disk_access, launching_app
from .readers import Notes, Reminders
from .reading_root import commit_settings
from .secrets import Scanner
from .store import Store

ORDER = ('reminders', 'calendar', 'notes', 'messages', 'mail')


def settings(config_path, source):
    if source in ('notes', 'reminders'):
        config = load(config_path) if config_path.exists() else copy.deepcopy(DEFAULT)
        return config_path, config[source], config
    path, value = auxiliary_settings(config_path, source)
    return path, value, value


def enabled(config_path):
    return {s: settings(config_path, s)[1]['enabled'] for s in ORDER}


def permission(source):
    from . import helper
    if source == 'notes':
        require_notes()
    elif source in ('calendar', 'reminders'):
        if helper.run(['status'])[source] != 'fullAccess':
            raise CommandError('needs_permission', f'{source.title()} needs read access.', 'Run macfiles setup.')
    elif full_disk_access(source) == 'needs_permission':
        app = launching_app()
        raise CommandError('needs_permission', f'{source.title()} needs Full Disk Access for {app}.',
                           f'System Settings > Privacy & Security > Full Disk Access: switch on {app}, then run macfiles setup.')


def inventory(source):
    permission(source)
    if source == 'notes':
        return [dict(id=key, label=' / '.join([row['account'], *row['path']]),
                     count=row.get('note_count'), kind='folder') for key, row in Notes().inventory().items()]
    if source == 'reminders':
        return [dict(id=key, label=' / '.join(filter(None, [row.get('source', {}).get('title'), row['title']])),
                     count=row.get('count'), kind='list') for key, row in Reminders().inventory().items()]
    if source == 'calendar':
        rows = calendar_store._calendars()
        accounts = {r['source']['id']: r['source'] for r in rows if 'source' in r}
        return ([dict(id=r['id'], label=calendar_source.calendar_label(r), count=None, kind='calendar') for r in rows] +
                [dict(id=k, label=r['title'], count=None, kind='account') for k, r in accounts.items()])
    if source == 'messages':
        contacts, readable = messages.contact_names()
        from contextlib import closing
        with closing(messages.connect(messages.MESSAGES_ROOT / 'chat.db')) as connection:
            messages.check_layout(connection)
            rows, _ = messages.conversations(connection, contacts)
        result = []
        for c in rows.values():
            labels = {c['title'], *c['handles'], *c['names']}
            for label in sorted(labels):
                result.append(dict(id=label, label=label, count=c['messages'], kind='person'))
        combined = {}
        for row in result:
            key = row['label'].casefold()
            if key in combined:
                combined[key]['count'] += row['count']
            else:
                combined[key] = row
        return list(combined.values())
    return []


def safe_rows(rows, scanner):
    result = []
    for index, row in enumerate(rows, 1):
        label = scanner.sanitize(row['label'])
        result.append(dict(label=label, selector=f'#{index}', count=row.get('count'),
                           redacted=label != row['label'], left_out=row.get('left_out', False)))
    if hasattr(scanner, 'verify_pending'):
        scanner.verify_pending()
    return result


def resolve(name, rows, scanner):
    safe = safe_rows(rows, scanner)
    if name.startswith('#') and name[1:].isdigit():
        index = int(name[1:]) - 1
        if 0 <= index < len(rows):
            return rows[index]
    folded = name.casefold()
    matches = [r for r in rows if r['label'].casefold() == folded]
    if not matches:
        matches = [r for r in rows if r['label'].split(' / ')[-1].casefold() == folded]
    if len(matches) == 1:
        return matches[0]
    labels = [r['label'] for r in safe]
    if len(matches) > 1:
        candidates = ', '.join(safe[i]['label'] for i, r in enumerate(rows) if r in matches)
        raise CommandError('not_found', f'That name matches {len(matches)} entries: {candidates}. Use the full name.')
    closest = difflib.get_close_matches(folded, [r['label'].casefold() for r in rows], n=3, cutoff=.2)
    candidates = ', '.join(labels[i] for i, r in enumerate(rows) if r['label'].casefold() in closest)
    raise CommandError('not_found', 'That name matches nothing. Closest: ' + (candidates or 'no similar names') + '.')


def label(rule):
    return rule.get('label', 'Saved folder selection') if isinstance(rule, dict) else rule


def _commit(args, source, path, value, *, revoke=False):
    # The source's existing publication lock also protects settings changes.
    scanner = Scanner()
    if any((p / '.git').exists() for p in [path.resolve(), *path.resolve().parents]):
        raise ToolError('Private configuration must live outside Git repositories')
    removed = 0
    cls = Store if source in ('notes', 'reminders') else calendar_store.Store if source == 'calendar' else messages.Store if source == 'messages' else mail.MailStore
    with cls(args.data) as store:
        # Reject a stale read/modify/write rather than overwriting a concurrent command.
        expected = getattr(args, '_expected', None)
        if expected is not None and settings(args.config, source)[2] != expected:
            raise CommandError('failed', 'Settings changed during configure; retry.', retryable=True)
        if revoke:
            reading = args.data / 'copies' / source
            removed = sum(1 for p in reading.rglob('*.md') if p.name != 'README.md') if reading.exists() else 0
            if source in ('notes', 'reminders'):
                store.revoke((source,))
            elif source == 'calendar':
                if value['enabled'] and any(r['kind'] == 'pending' for r in value['exclude']):
                    # Identity is unknown until permission is available. Hide every day,
                    # retaining the receipts and repair dates for synced and kept history.
                    prior = store.manifest(store.current())
                    if prior is None:
                        store.hold()
                    else:
                        calendar_store._hide_excluded(store, value, prior, None)
                else:
                    store.hold()
            elif source == 'messages' and value['enabled']:
                try:
                    removed = messages.revoke(args.data, value, store=store)
                except (OSError, ToolError):
                    # Without metadata, nothing can establish which copies remain allowed.
                    store.reset()
                    generations.remove(reading)
                    raise
            else:
                store.reset()
                generations.remove(reading)
        commit_settings(args.data, path, value, args.config, scanner)
    return removed


def configure(args):
    scanner = Scanner()
    if args.source is None:
        summary = {s: copy.deepcopy(settings(args.config, s)[1]) for s in ORDER}
        summary['notes']['images'] = 'copy' if (load(args.config) if args.config.exists() else DEFAULT)['attachments'] == 'copy-local-images' else 'reference'
        return {'sources': scanner.sanitize(summary)}
    source = args.source
    path, section, value = settings(args.config, source)
    args._expected = copy.deepcopy(value)
    changing = any((args.on, args.off, args.exclude, args.include, args.images, args.service_senders,
                    args.past_days is not None, args.future_days is not None))
    if not changing:
        rows = inventory(source)
        generations.initialize(args.data)
        write_private(args.data / 'state' / ('selectors-' + source + '.json'), encoded(rows))
        listing_rows = copy.deepcopy(rows)
        for row in listing_rows:
            row['left_out'] = any((isinstance(rule, dict) and rule.get('id') == row['id'] and
                                   (source != 'calendar' or rule.get('kind') == row.get('kind'))) or
                                  label(rule).casefold() == row['label'].casefold()
                                  for rule in section.get('exclude', []))
        result = dict(source=source, enabled=section['enabled'], entries=safe_rows(listing_rows, scanner),
                      left_out=scanner.sanitize([label(r) for r in section.get('exclude', [])]),
                      settings=scanner.sanitize(section))
        if source == 'calendar':
            observed = calendar_store.status(args.data, path)
            result.update({k: observed[k] for k in ('synced', 'kept', 'repairing')})
            _window(result, args, section)
        if source == 'notes':
            result['images'] = 'copy' if value['attachments'] == 'copy-local-images' else 'reference'
        return result
    if source == 'mail' and any((args.exclude, args.include, args.images, args.service_senders,
                                  args.past_days is not None, args.future_days is not None)):
        raise CommandError('usage', 'Mail supports --on or --off only.')
    if args.images and source != 'notes' or args.service_senders and source != 'messages' or (args.past_days is not None or args.future_days is not None) and source != 'calendar':
        raise CommandError('usage', 'That option applies to a different source.')
    rules = section.get('exclude', [])
    notices, added_labels, brought_back = [], [], []
    if args.include:
        for name in args.include:
            saved = [dict(label=label(rule), rule=rule) for rule in rules]
            try:
                row = resolve(name, saved, scanner)
            except CommandError as error:
                if 'matches nothing' not in error.details['message']:
                    raise
                notices.append('That name is not left out. Left out now: ' + ', '.join(label(r) for r in rules))
                continue
            resolved_label = row['label']
            brought_back.append(resolved_label)
            rules = [r for r in rules if r != row['rule']]
            for parent in rules:
                if resolved_label.casefold().startswith(label(parent).casefold() + ' / '):
                    notices.append(f'{resolved_label} is still left out because {label(parent)} is.')
        section['exclude'] = rules
    if args.exclude:
        rows = None
        # Before setup or when access is absent, store names without touching content.
        configured = ((args.data / 'state/setup.json').is_file() or source == 'calendar' and
                      (path.exists() or calendar_store.Store(args.data).current() is not None))
        if configured:
            try:
                rows = inventory(source)
            except PermissionError:
                if source == 'calendar':
                    raise CommandError('needs_permission', 'Calendar needs read access to resolve that exclusion.', 'Run macfiles setup.') from None
                rows = None
            except CommandError as error:
                if error.details['error'] != 'needs_permission' or source == 'calendar':
                    raise
        elif any(name.startswith('#') for name in args.exclude):
            # A permitted listing can precede setup. Its private snapshot binds a
            # numbered selector without reading the native source a second time.
            selector_path = args.data / 'state' / ('selectors-' + source + '.json')
            try:
                if selector_path.is_symlink():
                    raise ValueError()
                rows = json.loads(selector_path.read_text())
                if not isinstance(rows, list):
                    raise ValueError()
            except (OSError, ValueError):
                raise CommandError('not_found', 'Numbered selectors need a current listing and permission.') from None
        for name in args.exclude:
            if any(label(r).casefold() == name.casefold() for r in rules):
                notices.append('already left out')
                continue
            if rows is None:
                if name.startswith('#'):
                    raise CommandError('not_found', 'Numbered selectors need a current listing and permission.')
                rule = name if source == 'messages' else dict(kind='pending', id=name, label=name) if source == 'calendar' else dict(pending=name, label=name)
            else:
                if name.startswith('#'):
                    selector_path = args.data / 'state' / ('selectors-' + source + '.json')
                    try:
                        if selector_path.is_symlink() or json.loads(selector_path.read_text()) != rows:
                            raise ValueError()
                    except (OSError, ValueError):
                        raise CommandError('not_found', 'That listing has changed. Run macfiles configure ' + source + ' again.') from None
                row = resolve(name, rows, scanner)
                rule = row['label'] if source == 'messages' else dict(kind=row['kind'], id=row['id'], label=row['label']) if source == 'calendar' else dict(id=row['id'], label=row['label'])
            if not any((r == rule or (isinstance(r, dict) and isinstance(rule, dict) and 'id' in r and 'id' in rule and r.get('id') == rule.get('id') and r.get('kind') == rule.get('kind'))) for r in rules):
                rules.append(rule)
                added_labels.append(label(rule))
            else:
                notices.append('already left out')
        section['exclude'] = rules
    if args.on or args.off:
        section['enabled'] = args.on
        if source in ('notes', 'reminders') and args.on:
            section['include'] = 'all'
    if args.images:
        value['attachments'] = 'copy-local-images' if args.images == 'copy' else 'reference'
    if args.service_senders:
        section['service_senders'] = args.service_senders
    if source == 'calendar':
        # Calendar's publisher owns exclusion repairs and future-cutoff removal.
        pending = any(r['kind'] == 'pending' for r in rules)
        if not pending and not (args.on or args.off):
            result = calendar_store.configure(args.data, path, rules=None,
                exclude=[r['id'] for r in rules if r['label'] in added_labels] if args.exclude else None,
                include=brought_back, past_days=args.past_days, future_days=args.future_days)
            result.update(notices=scanner.sanitize(notices), left_out_added=scanner.sanitize(added_labels),
                          brought_back=scanner.sanitize(brought_back))
            return _window(result, args, settings(args.config, source)[1])
        if args.past_days is not None:
            section['past_days'] = args.past_days
        if args.future_days is not None:
            section['future_days'] = args.future_days
        calendar_source.validate_settings(section)
    removed = _commit(args, source, path, value, revoke=bool(args.off or args.exclude or args.images == 'reference' or args.service_senders == 'exclude'))
    result = dict(configured=source, copies_removed=removed, notices=scanner.sanitize(notices),
                  left_out_added=scanner.sanitize(added_labels), brought_back=scanner.sanitize(brought_back), next='macfiles refresh --source ' + source)
    return _window(result, args, section) if source == 'calendar' else result


def _window(result, args, section):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from . import helper
    zone = helper._mac_time_zone()
    window = calendar_source.make_window(section, datetime.now(ZoneInfo(zone)).date(), zone)
    parts = len(list(calendar_source.chunk_windows(window)))
    result['synced'] = {'from': window.first.isoformat(), 'to': (window.stop - calendar_source.DAY).isoformat()}
    result['window_message'] = f"Calendar will sync {window.first:%b %d, %Y} to {window.stop - calendar_source.DAY:%b %d, %Y} ({len(window.days):,} days, read in {parts} parts). Older days already copied stay as they are."
    result['next'] = 'macfiles refresh --source calendar'
    return result


def resolve_pending(args, source):
    path, section, value = settings(args.config, source)
    pending = [r for r in section.get('exclude', []) if isinstance(r, dict) and ('pending' in r or r.get('kind') == 'pending')]
    if not pending:
        return
    expected = copy.deepcopy(value)
    scanner, rows = Scanner(), inventory(source)
    for rule in pending:
        row = resolve(rule['label'], rows, scanner)
        rule.clear()
        rule.update(id=row['id'], label=row['label'])
        if source == 'calendar':
            rule['kind'] = row['kind']
    args._expected = expected
    if source == 'calendar':
        calendar_store.configure(args.data, path, rules=[r['id'] for r in section['exclude']])
    else:
        _commit(args, source, path, value, revoke=True)
