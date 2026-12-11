"""Generation-local references to clean, exact detector inputs."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from . import reuse
from .common import digest, encoded, write_private


FILENAME = Path("scans.json")
REFRESH_METADATA = Path("refresh.json")
KEY = re.compile(r"(?:notes|reminders)-[0-9a-f]{24}/(?:source|markdown|record)|calendar-[0-9]{4}-[0-9]{2}-[0-9]{2}/(?:source|markdown)|metadata|mail-[0-9a-f]{64}")
HASH = re.compile(r"[0-9a-f]{64}")
MAX_LEDGER_BYTES = 64 * 1024 * 1024


def refresh_hash(root):
    path = root / REFRESH_METADATA
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Unexpected refresh metadata symlink")
    return digest(path.read_bytes()) if path.is_file() else None


class ScanLedger:
    def __init__(self, identity, clean_inputs, *, state_file=Path("manifest.json")):
        self.identity = identity
        self.state_file = state_file
        self.clean_inputs = clean_inputs
        self.previous = {}
        self.references = {}
        self.scope = None

    def _read(self, root, file_digest):
        # Open the file itself without following symlinks or blocking on replaced special files.
        with os.fdopen(os.open(root / FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Scan ledger file is not private")
            if info.st_size > MAX_LEDGER_BYTES:
                raise ValueError("Scan ledger exceeds the size limit")
            raw = file.read(MAX_LEDGER_BYTES + 1)
            if len(raw) > MAX_LEDGER_BYTES:
                raise ValueError("Scan ledger exceeds the size limit")
        if file_digest is not None and digest(raw) != file_digest:
            raise ValueError("Scan ledger file digest mismatch")
        manifest = digest((root / self.state_file).read_bytes()) if file_digest is None else None
        payload = json.loads(raw)
        check = payload.pop("checksum")
        if (payload["identity"] != self.identity or check != digest(encoded(payload)) or
                payload["manifest"] != manifest or
                payload.get("refresh_metadata") != self._refresh_hash(root)):
            raise ValueError("Scan ledger integrity or identity mismatch")
        references = payload["references"]
        if not isinstance(references, dict):
            raise ValueError("Invalid scan ledger references")
        clean = {}
        for key, values in references.items():
            if not KEY.fullmatch(key) or not isinstance(values, list) or any(
                    not isinstance(value, str) or not HASH.fullmatch(value) for value in values):
                raise ValueError("Invalid scan ledger reference")
            clean[key] = {bytes.fromhex(value) for value in values}
        return raw, clean

    def load(self, root, *, file_digest=None):
        # The detector namespace survives exporter-only upgrades. The current
        # process still must not rely on a mixed package during an upgrade.
        try:
            if reuse.code_is_current():
                return self._read(root, file_digest)
        except Exception:
            # A damaged or unavailable cache cannot prevent a fresh detector run.
            pass
        return None, {}

    def begin(self, root, full, *, file_digest=None):
        self.scope = None
        self.references = {}
        self.previous = {} if full else self.load(root, file_digest=file_digest)[1]
        for values in self.previous.values():
            self.clean_inputs.update(values)

    def select(self, key, phase, retain=False):
        self.scope = f"{key}/{phase}"
        if retain:
            self.references[self.scope] = self.previous.get(self.scope, set())

    def observe(self, fingerprint, scope=None):
        if scope is None:
            scope = self.scope
        if scope is not None:
            self.references.setdefault(scope, set()).add(fingerprint)

    def preserve(self, keys, references):
        for key in keys:
            for phase in ("source", "markdown", "record"):
                scope = f"{key}/{phase}"
                if scope in references:
                    self.references[scope] = references[scope]
                    self.clean_inputs.update(references[scope])

    def _refresh_hash(self, root):
        return refresh_hash(root) if self.state_file == Path("manifest.json") else None

    def save(self, store):
        self.save_to(store.stage)

    def save_to(self, root, *, bind_state=True):
        if not reuse.code_is_current():
            return
        references = {}
        for key, values in self.references.items():
            clean = values & self.clean_inputs
            if clean:
                references[key] = sorted(value.hex() for value in clean)
        manifest = digest((root / self.state_file).read_bytes()) if bind_state else None
        payload = {"identity": self.identity, "manifest": manifest, "references": references}
        if (metadata := self._refresh_hash(root)) is not None:
            payload["refresh_metadata"] = metadata
        data = encoded(dict(payload, checksum=digest(encoded(payload))))
        if len(data) <= MAX_LEDGER_BYTES:
            temporary = root / (FILENAME.name + ".tmp")
            write_private(temporary, data)
            os.replace(temporary, root / FILENAME)
            return digest(data) if not bind_state else None
