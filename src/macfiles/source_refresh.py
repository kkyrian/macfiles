"""Source-scoped reads, combined preparation and independently swapped reading directories."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import shutil
import sys
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import knowledge, reuse
from .locks import acquire
from .common import ToolError, digest, encoded, private_dir, write_private, write_tree_file
from .config import load, signature
from .readers import Notes, Reminders
from .secrets import Scanner, NeedsRedaction
from .scan_ledger import FILENAME as SCAN_LEDGER, REFRESH_METADATA
from .store import Store, record_key, utcnow, record_warnings


@contextmanager
def _store(root):
    # The global lock covers publication only; briefly retry two simultaneous publishers.
    deadline = time.monotonic() + 5
    while True:
        store = Store(root)
        try:
            store.__enter__()
            break
        except ToolError as error:
            if str(error) != 'Another macfiles operation is running' or time.monotonic() >= deadline:
                raise
            time.sleep(.05)
    try:
        yield store
    finally:
        store.__exit__(None, None, None)


def _unchanged(config_path, config):
    try:
        return load(config_path) == config
    except ToolError:
        return False


def _attempt_error(error):
    # ToolError is the public, bounded diagnostic contract. Other exception text may
    # contain native content or local paths, so status exposes only its class.
    return str(error) if isinstance(error, ToolError) else type(error).__name__


def _read_message(source, rows, detail):
    reused = detail.get('native_records_reused', 0) if source == 'notes' else 0
    if reused:
        return (f'Read notes incrementally: {len(rows)} read; {reused} retained '
                f'({len(rows) + reused} total) in {detail["read_seconds"]}s')
    return f'Read {source}: {len(rows)} records in {detail["read_seconds"]}s'


def _check_policy(store, config_path, config):
    if not _unchanged(config_path, config):
        store.revoke()
        raise ToolError('Config changed during refresh; export revoked, retry')
    store.prepare(config)


def _pin_source(source, target, name, ledger=None):
    # The untouched source is merged from the latest generation at commit, so do not pin it.
    private_dir(target)
    for filename in ('manifest.json', 'reuse.json'):
        path = source / filename
        if path.is_symlink():
            raise ToolError('Unexpected symlink in previous export')
        if path.is_file():
            write_private(target / filename, path.read_bytes())
    if ledger is not None:
        raw, _ = ledger.load(source)
        if raw is not None:
            write_private(target / SCAN_LEDGER, raw)
    private_dir(target / 'records')
    if (source / 'records').is_symlink():
        raise ToolError('Unexpected symlink in previous export')
    for path in (source / 'records').glob(name + '-*.json'):
        if path.is_symlink():
            raise ToolError('Unexpected symlink in previous export')
        write_private(target / 'records' / path.name, path.read_bytes())
    private_dir(target / 'reading')
    title = 'notes' if name == 'notes' else 'reminders'
    if (source / 'reading').is_symlink():
        raise ToolError('Unexpected symlink in previous export')
    if (source / 'reading' / title).exists():
        _copy_tree(source / 'reading' / title, target / 'reading' / title)
    # Store.prepare requires the guide in a pinned generation.
    guide = source / 'reading/README.md'
    if guide.is_symlink():
        raise ToolError('Unexpected symlink in previous export')
    write_private(target / 'reading/README.md', guide.read_bytes())
    refresh = source / REFRESH_METADATA
    if refresh.is_symlink():
        raise ToolError('Unexpected symlink in previous export')
    if refresh.is_file():
        write_private(target / REFRESH_METADATA, refresh.read_bytes())



def _copy_tree(source, target):
    """Pin immutable old bytes before a different source replaces the current generation."""
    if source.is_symlink():
        raise ToolError('Unexpected symlink in previous export; run a full refresh')
    private_dir(target)
    for item in source.iterdir():
        destination = target / item.name
        if item.is_symlink():
            raise ToolError('Unexpected symlink in previous export; run a full refresh')
        if item.is_dir():
            _copy_tree(item, destination)
        elif item.is_file():
            write_private(destination, item.read_bytes())
        else:
            raise ToolError('Unexpected file in previous export; run a full refresh')


def _read_bytes(store, relative):
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise ToolError('Unexpected path in previous export; run a full refresh')
    return store.read_private_bytes(relative)


def _verified_source(store, config, source, metadata_only=False):
    """Retain untouched verified bytes under their original environment, never relabel them."""
    try:
        manifest = store.load(config)
        receipt = json.loads(store.read_private(Path('reuse.json')))
        environment = receipt.get('environments', {}).get(source, receipt.get('environment'))
        if not isinstance(environment, str) or not environment:
            raise ValueError()
        entries = {r['record_id']: r for r in manifest['records'] if r['source'] == source}
        receipts = {key: value for key, value in receipt['records'].items() if key.startswith(source + '-')}
        if set(entries) != set(receipts) or manifest['counts'][source] != len(entries):
            raise ValueError()
        verified = []
        for key, item in entries.items():
            proof = receipts[key]
            if metadata_only and 'verification' in item and 'files' in proof and 'entry_hash' in proof and 'warnings' in proof:
                if digest(encoded(item)) != proof['entry_hash'] or item['verification'] != digest(encoded({k: proof[k] for k in ('files', 'warnings')})):
                    raise ValueError()
                document = Path(proof['document'])
                root = 'notes' if source == 'notes' else 'reminders'
                if not document.parts or document.parts[0] != root or item['path'] != str(document):
                    raise ValueError()
                core = {str(Path('records') / (key + '.json')): proof['record_hash'],
                        str(Path('reading') / proof['document']): proof['markdown_hash']}
                if any(proof['files'].get(path) != value for path, value in core.items()):
                    raise ValueError()
                files = {}
                for relative, expected in proof['files'].items():
                    path = Path(relative)
                    root = 'notes' if source == 'notes' else 'reminders'
                    if str(path) not in core and path.parts[:2] != ('reading', root):
                        raise ValueError()
                    data = _read_bytes(store, path)
                    if digest(data) != expected:
                        raise ValueError()
                    files[path] = data
                if any(type(proof.get(k)) is not int or proof[k] < 0 for k in ('source_redactions', 'render_redactions')):
                    raise ValueError()
                if not isinstance(proof['warnings'], dict) or any(type(n) is not int or n < 0 for n in proof['warnings'].values()):
                    raise ValueError()
                verified.append((item, None, proof, files))
                continue
            raw = _read_bytes(store, Path('records') / (key + '.json'))
            safe = json.loads(raw)
            if safe['source'] != source or record_key(safe) != key or digest(raw) != proof['record_hash']:
                raise ValueError()
            document = Path(proof['document'])
            expected_root = 'notes' if source == 'notes' else 'reminders'
            if not document.parts or document.parts[0] != expected_root or item['path'] != str(document):
                raise ValueError()
            markdown = _read_bytes(store, Path('reading') / document)
            if digest(markdown) != proof['markdown_hash']:
                raise ValueError()
            if any(type(proof.get(k)) is not int or proof[k] < 0 for k in ('source_redactions', 'render_redactions')):
                raise ValueError()
            files = {Path('records') / (key + '.json'): raw,
                     Path('reading') / document: markdown}
            for asset in safe.get('attachments', []):
                if asset.get('path'):
                    relative = Path('reading') / asset['path']
                    if Path(asset['path']).parts[0] != expected_root:
                        raise ValueError()
                    data = _read_bytes(store, relative)
                    if digest(data) != asset['sha256']:
                        raise ValueError()
                    files[relative] = data
            entry = {'record_id': key, 'source': source, 'title': safe['title'],
                     'created': safe.get('created'), 'modified': safe.get('modified'),
                     'path': str(document), 'bytes': len(markdown),
                     'location': ' / '.join([knowledge.location(safe)[0], *knowledge.location(safe)[1]])}
            if source == 'reminders':
                meta = knowledge.metadata(safe)
                entry.update({k: meta[k] for k in ('completed', 'due') if k in meta})
            if 'verification' in item:
                details = {'files': {str(path): digest(data) for path, data in files.items()},
                           'warnings': record_warnings(safe)}
                entry['verification'] = digest(encoded(details))
                if entry['verification'] != item['verification'] or digest(encoded(entry)) != proof.get('entry_hash'):
                    raise ValueError()
            verified.append((entry, safe, proof, files))
        return manifest, environment, verified
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ToolError):
        raise ToolError('Cannot retain verified ' + source + ' files; run macfiles refresh --full to rebuild both sources') from None


def _commit(store, built, config, config_path, source, scanner, full=False):
    from .secrets import NeedsRedaction, Scanner as BatchScanner
    if type(scanner) is BatchScanner:
        try:
            with scanner.staged_batch():
                return _commit_scanned(store, built, config, config_path, source, scanner, full)
        except NeedsRedaction:
            raise ToolError('Merged export metadata failed secret verification') from None
    return _commit_scanned(store, built, config, config_path, source, scanner, full)


def _commit_scanned(store, built, config, config_path, source, scanner, full):
    ledger = getattr(scanner, "ledger", None)
    selected, selected_environment, selected_rows = _verified_source(built, config, source, metadata_only=True)
    identity = reuse.environment(scanner, signature(config), source)
    if identity is None or identity != selected_environment:
        raise ToolError('Exporter changed during refresh; retry with the current installed version')
    sources = {source: (selected, selected_environment, selected_rows)}
    other = 'notes' if source == 'reminders' else 'reminders'
    prior = store.load(config) if store.current.exists() else None
    if prior is not None and config[other]['enabled'] and (
            prior.get('counts', {}).get(other, 0) or
            (other in prior.get('sources', {}) and prior['sources'][other].get('state') != 'not-refreshed')):
        sources[other] = _verified_source(store, config, other, metadata_only=True)
    private_dir(store.stage)
    private_dir(store.stage / 'records')
    private_dir(store.stage / 'reading')
    try:
        records, proofs, environments, stats, warnings = [], {}, {}, {}, {}
        redactions = 0
        created_dirs = {''}
        for name, (manifest, environment, rows) in sources.items():
            environments[name] = environment
            stats[name] = copy.deepcopy(manifest.get('sources', {}).get(name, {}))
            for entry, safe, proof, files in rows:
                records.append(entry)
                proofs[entry['record_id']] = proof
                redactions += proof['source_redactions'] + proof['render_redactions']
                for path, data in files.items():
                    if not (store.stage / path).exists():
                        # Materialize the verified bytes, not a path that could have changed
                        # since validation. Prepare each new parent only once.
                        write_tree_file(store.stage, path, data, created_dirs)
                    elif (store.stage / path).read_bytes() != data:
                        raise ToolError('Conflicting attachment paths; nothing published')
                source_warnings = proof['warnings'] if safe is None else record_warnings(safe)
                for label, count in source_warnings.items():
                    warnings[label] = warnings.get(label, 0) + count
        for name in ('notes', 'reminders'):
            if name not in stats and config[name]['enabled']:
                stats[name] = {'state': 'not-refreshed', 'checked_at': None}
        records.sort(key=lambda r: (str(r.get('modified') or ''), r['record_id']), reverse=True)
        manifest = {'version': 2, 'policy': signature(config), 'refreshed': utcnow(), 'records': records,
                    'counts': {name: sum(r['source'] == name for r in records) for name in ('notes', 'reminders')},
                    'sources': stats, 'redaction_findings': redactions, 'coverage_warnings': warnings,
                    'image_screening': 'not-performed',
                    'state': 'ready-with-coverage-limits' if warnings else 'ready',
                    'refresh_work': dict(selected['refresh_work'], source=source)}
        if any(s.get('state') == 'not-refreshed' for s in stats.values()):
            manifest['state'] = 'partially-refreshed'
        store.put(Path('reuse.json'), encoded({'environments': environments, 'records': proofs}))
        store.write_metadata(manifest, scanner)
        if hasattr(scanner, 'verify_pending'):
            scanner.verify_pending()
        if not _unchanged(config_path, config):
            store.revoke()
            raise ToolError('Config changed during publication; export revoked')
        if reuse.environment(scanner, signature(config), source) != identity:
            raise ToolError('Exporter changed during publication; retry')
        if ledger is not None:
            if not full and other in sources:
                _, previous = ledger.load(store.current)
                ledger.preserve((row[0]["record_id"] for row in sources[other][2]), previous)
            scanner.save_ledger(store)
        store.commit_stage(config, scanner, source, lambda: _unchanged(config_path, config))
        store.attempt('success')
        return store.status(config)
    except BaseException:
        store.remove(store.stage)
        raise


@contextmanager
def _read_source(root, config, config_path, source, full=False):
    """Keep the source lock and private workspace alive through publication."""
    if source not in ('notes', 'reminders') or not config[source]['enabled']:
        raise ToolError('Requested source is disabled; configure it before refreshing')
    work_path, worker, source_lock = None, None, None
    source_locked = False
    previous = {}
    started = time.perf_counter()
    try:
        with _store(root) as store:
            _check_policy(store, config_path, config)
            source_lock = os.open(store.internal / (source + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                acquire(source_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                source_locked = True
            except BlockingIOError:
                raise ToolError('Another ' + source + ' refresh is running; retry after it finishes') from None
            work_path = store.internal / ('work-' + source)
            if work_path.is_symlink() or (work_path.exists() and not work_path.is_dir()):
                raise ToolError('Unexpected source work directory; restore private state before retrying')
            if work_path.exists():
                marker = work_path / '.macfiles-data'
                if marker.is_symlink() or (any(work_path.iterdir()) and
                        (not marker.is_file() or marker.read_bytes() != b'macfiles-v1\n')):
                    raise ToolError('Unmanaged source work directory; restore private state before retrying')
                shutil.rmtree(work_path)
            candidate = Store(work_path, private_worker=True)
            candidate.__enter__()
            worker = candidate
            scanner = Scanner()
            if source == 'notes' and not full:
                try:
                    _, identity, prior_rows = _verified_source(store, config, source)
                    if identity == reuse.environment(scanner, signature(config), source):
                        previous = {entry['record_id']: (safe, files[Path('reading') / proof['document']].decode(), proof)
                                    for entry, safe, proof, files in prior_rows}
                    del prior_rows
                except ToolError:
                    pass  # Corrupt selected output rebuilds from the native source.
        print('Reading ' + source + '...', file=sys.stderr)
        retained, native_inputs = {}, {}
        if source == 'notes' and not full:
            rows, detail, retained, native_inputs = Notes().read_incremental(config[source], previous)
        else:
            rows, detail = Notes().read(config[source]) if source == 'notes' else Reminders().read(config[source])
        if any(r.get('source') != source for r in rows):
            raise ToolError('Native reader returned an unexpected source; nothing published')
        detail = dict(detail, read_seconds=round(time.perf_counter() - started, 3), checked_at=utcnow())
        print(_read_message(source, rows, detail), file=sys.stderr)
        print('Building and scanning ' + source + ' files...', file=sys.stderr)
        yield _SourceRead(rows, detail, retained, native_inputs, worker, scanner)
    except BaseException as error:
        if source_locked:
            with _store(root) as store:
                if not _unchanged(config_path, config):
                    store.revoke()
                store.attempt('failed-' + source, _attempt_error(error))
        raise
    finally:
        primary_failure = sys.exc_info()[0] is not None
        cleanup_failed = False
        if worker is not None:
            try:
                worker.__exit__(None, None, None)
            except OSError:
                cleanup_failed = True
            try:
                if work_path.is_symlink():
                    raise ToolError('Unexpected source work directory symlink')
                shutil.rmtree(work_path)
            except (OSError, ToolError):
                cleanup_failed = True
        if source_lock is not None:
            try:
                acquire(source_lock, fcntl.LOCK_UN)
            finally:
                os.close(source_lock)
        if cleanup_failed and not primary_failure:
            raise ToolError('Source refreshed but temporary cleanup failed; inspect status before retrying')


@dataclass
class _SourceRead:
    rows: list
    detail: dict
    retained: dict
    native_inputs: dict
    worker: Store
    scanner: Scanner


def _small(read, source):
    return ((source == 'reminders' or len(read.rows) <= 4)
            and len(encoded(read.rows)) <= 262144
            and getattr(read.scanner, 'can_batch', lambda: True)())


def _warm(store, config, scanner, sources):
    try:
        receipt = json.loads(store.read_private(Path('reuse.json')))
        policy = signature(config)
        return all((identity := reuse.environment(scanner, policy, source)) is not None
                   and receipt.get('environments', {}).get(source) == identity for source in sources)
    except (OSError, ValueError, TypeError, AttributeError, ToolError):
        return False


def _publish_warm(root, config, config_path, reads):
    if not all(_small(read, source) for source, read in reads.items()):
        return None
    scanner = next(iter(reads.values())).scanner
    with _store(root) as store:
        _check_policy(store, config_path, config)
        if not _warm(store, config, scanner, reads):
            return None
        preserved, stats = {}, {source: read.detail for source, read in reads.items()}
        prior = store.load(config)
        for source in ('notes', 'reminders'):
            if source not in reads and config[source]['enabled']:
                if prior.get('sources', {}).get(source, {}).get('state') != 'not-refreshed':
                    preserved[source] = _verified_source(store, config, source, metadata_only=True)
                    stats[source] = copy.deepcopy(prior.get('sources', {}).get(source, {}))
                else:
                    stats[source] = {'state': 'not-refreshed', 'checked_at': None}
        store.reuse_links = False
        try:
            store.publish([row for read in reads.values() for row in read.rows], config, scanner, stats,
                          policy_guard=lambda: _unchanged(config_path, config),
                          retained={k: v for read in reads.values() for k, v in read.retained.items()},
                          native_inputs={k: v for read in reads.values() for k, v in read.native_inputs.items()},
                          preserved=preserved, refreshed_source='both' if len(reads) == 2 else next(iter(reads)),
                          retry_redaction=False)
        except NeedsRedaction:
            return None  # Redaction retries use private preparation outside the shared lock.
        return store.status(config)


def _publish_source(root, config, config_path, source, read, full=False):
    if not full:
        status = _publish_warm(root, config, config_path, {source: read})
        if status is not None:
            return status
    with _store(root) as store:
        _check_policy(store, config_path, config)
        if store.current.exists():
            _pin_source(store.current, read.worker.current, source, None if full else getattr(read.scanner, "ledger", None))
    read.worker.publish(read.rows, config, read.scanner, {source: read.detail},
                        policy_guard=lambda: _unchanged(config_path, config), full=full,
                        retained=read.retained, native_inputs=read.native_inputs)
    with _store(root) as store:
        _check_policy(store, config_path, config)
        return _commit(store, read.worker, config, config_path, source, read.scanner, full)


def refresh_source(root, config, config_path, source, full=False):
    """Refresh one enabled source without waiting for the other source."""
    with _read_source(root, config, config_path, source, full) as read:
        return _publish_source(root, config, config_path, source, read, full)
