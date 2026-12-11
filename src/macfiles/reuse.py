"""Disposable per-generation verification receipts, never a source-content cache."""
from __future__ import annotations

import json
import sys
from importlib.metadata import version
from pathlib import Path

from .common import digest, encoded


# Only the standalone Mail and Messages sources are outside this publisher.
EXCLUDED_PACKAGE_FILES = frozenset({Path("mail.py"), Path("messages.py")})


SOURCE_FILES = {
    "notes": {"notes.js", "notes_delta.py", "readers.py", "media.py"},
    "reminders": {"readers.py", "reminders_rich.py", "helper.py", "disclaim.py"},
}
SHARED_FILES = {"__init__.py", "common.py", "config.py", "store.py", "source_refresh.py",
                "knowledge.py", "reuse.py", "scan_ledger.py", "secrets.py", "generations.py"}


def code_identity(source=None):
    package = Path(__file__).parent
    files = {}
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        known = SHARED_FILES | set().union(*SOURCE_FILES.values()) | {"calendar_source.py", "calendar_store.py", "cli.py", "reading_root.py"}
        selected = SHARED_FILES | SOURCE_FILES.get(source, set())
        if (relative in EXCLUDED_PACKAGE_FILES or "__pycache__" in relative.parts
                or (source is not None and relative.as_posix() in known and relative.as_posix() not in selected)):
            continue
        if path.is_file() or path.is_symlink():
            files[relative.as_posix()] = digest(path.read_bytes())
    return files


LOADED_CODE = code_identity()
LOADED_DEPENDENCIES = {name: version(name) for name in
                       ('pillow', 'markdownify', 'markdown-it-py', 'beautifulsoup4', 'mdurl')}


def code_is_current():
    """Use the full package census to guard verification by already-loaded code."""
    try:
        return code_identity() == LOADED_CODE
    except OSError:
        return False


def environment(scanner, policy, source):
    executable = getattr(scanner, 'executable', None)
    if not isinstance(executable, str):
        return None  # Synthetic/nonstandard scanners must not seed trusted receipts.
    try:
        code = code_identity(source)
        dependencies = {name: version(name) for name in LOADED_DEPENDENCIES}
        binary = digest(Path(executable).read_bytes())
    except (OSError, ModuleNotFoundError):
        return None
    known = SHARED_FILES | set().union(*SOURCE_FILES.values()) | {"calendar_source.py", "calendar_store.py", "cli.py", "reading_root.py"}
    loaded = {key: value for key, value in LOADED_CODE.items() if key in SHARED_FILES | SOURCE_FILES[source] or key not in known}
    if code != loaded or dependencies != LOADED_DEPENDENCIES or binary != scanner.binary_hash:
        return None  # Do not label already-loaded behavior with an overlapping upgrade's identity.
    helper_identity = None
    if source == 'reminders':
        from . import helper
        try:
            helper_identity = helper.identity()
        except Exception:
            return None
    return digest(encoded({
        'helper': helper_identity, 'source': source, 'policy': policy, 'python': sys.version,
        'code': code, 'dependencies': dependencies, 'scanner': scanner.identity,
    }))


class Reuse:
    def __init__(self, store, scanner, policy, sources, full=False):
        self.store = store
        self.scanner = scanner
        self.policy = policy
        self.identities = {source: environment(scanner, policy, source) for source in sorted(sources)}
        self.old = {}
        self.new = {}
        if any(self.identities.values()) and not full:
            try:
                receipt = json.loads(store.read_private(Path('reuse.json')))
                if isinstance(receipt.get('records'), dict):
                    environments = receipt.get('environments', {})
                    self.old = {key: entry for key, entry in receipt['records'].items()
                                if self.identities.get(key.split('-', 1)[0])
                                and environments.get(key.split('-', 1)[0], receipt.get('environment'))
                                == self.identities[key.split('-', 1)[0]]}
            except (OSError, ValueError, AttributeError):
                pass

    def get(self, key, fingerprint):
        entry = self.old.get(key)
        if not isinstance(entry, dict) or entry.get('input') != fingerprint:
            return None
        try:
            raw = self.store.read_private(Path('records') / (key + '.json'))
            if digest(raw.encode()) != entry['record_hash']:
                return None
            safe = json.loads(raw)
            markdown = self.store.read_private(Path('reading') / entry['document'])
            if digest(markdown.encode()) != entry['markdown_hash']:
                return None
            # Assets are checked independently of metadata/record equality.
            for asset in safe.get('attachments', []):
                if asset.get('path'):
                    relative = Path('reading') / asset['path']
                    path = self.store.current / relative
                    if relative.is_absolute() or '..' in relative.parts or any(
                            p.is_symlink() for p in [path, *path.parents] if p.is_relative_to(self.store.current)):
                        return None
                    if digest(self.store.read_private_bytes(relative)) != asset['sha256']:
                        return None
            if any(type(entry.get(k)) is not int or entry[k] < 0 for k in ('source_redactions', 'render_redactions')):
                return None
            return safe, markdown, entry
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def current(self):
        return all(identity and environment(self.scanner, self.policy, source) == identity
                   for source, identity in self.identities.items())

    def save(self, preserved_environments):
        if self.current():
            self.store.put(Path('reuse.json'), encoded({
                'environments': self.identities | preserved_environments, 'records': self.new}))
