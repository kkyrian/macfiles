"""Real reading directories with an atomic, token-bound publication point."""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

from .common import ToolError, encoded, private_dir, write_private

TOKEN = re.compile(r"[0-9a-f]{32}")
SOURCES = ("notes", "reminders", "calendar")
RENAME_SWAP = 0x00000002


def initialize(root):
    root = Path(root)
    if root.is_symlink():
        raise ToolError("Private directory cannot be a symlink")
    marker = root / ".macfiles-data"
    if not marker.exists():
        if root.exists() and any(root.iterdir()):
            raise ToolError("Refusing to adopt a nonempty data directory")
        private_dir(root)
        write_private(marker, b"macfiles-v1\n")
    if marker.is_symlink() or marker.read_bytes() != b"macfiles-v1\n":
        raise ToolError("Invalid data directory marker")
    for path in (root, root / "copies", root / "state", root / "state/generations", root / "state/staging"):
        private_dir(path)


def token_at(reading):
    if reading.is_symlink():
        raise ToolError("Unexpected symlink in reading copies")
    if not reading.exists():
        return None
    path = reading / ".generation"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            import stat
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError()
            token = stream.read(34).decode("ascii").strip()
        if not TOKEN.fullmatch(token):
            raise ValueError()
        return token
    except (OSError, ValueError, UnicodeError):
        raise ToolError("Invalid reading generation; rebuild this source") from None


def live_generations(root):
    found = {}
    for source in SOURCES:
        token = token_at(root / "copies" / source)
        if token is not None:
            generation = root / "state/generations" / token
            if source == "calendar" and not generation.exists():
                generation = root / "state/calendar/held" / token
            if generation.is_symlink() or not generation.is_dir():
                raise ToolError("Missing private reading generation; rebuild this source")
            found[source] = generation
    return found


def prune(root):
    """Caller holds state/lock, shared by all whole-generation publishers."""
    keep = set(live_generations(root).values())
    for child in (root / "state/generations").iterdir():
        if child not in keep and TOKEN.fullmatch(child.name):
            remove(child)
    for child in (root / "state/staging").iterdir():
        if TOKEN.fullmatch(child.name) or (child.name.endswith("-reading") and TOKEN.fullmatch(child.name[:-8])):
            remove(child)


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def clone(source, target):
    """Hard links are safe only for immutable captured bytes; never rewrite these files."""
    if source.is_symlink():
        raise ToolError("Unexpected symlink in a generation")
    private_dir(target)
    for item in source.iterdir():
        if item.is_symlink():
            raise ToolError("Unexpected symlink in a generation")
        if item.is_dir():
            clone(item, target / item.name)
        elif item.is_file():
            os.link(item, target / item.name, follow_symlinks=False)
        else:
            raise ToolError("Unexpected special file in a generation")


def swap(staged, live):
    """Darwin/APFS renamex_np: an absent destination needs the initial plain rename."""
    if live.is_symlink() or staged.is_symlink():
        raise ToolError("Reading directories must be real directories")
    if not live.exists():
        os.rename(staged, live)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renamex_np
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(os.fsencode(staged), os.fsencode(live), RENAME_SWAP):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def publish(root, source, reading, generation):
    token = generation.name
    if not TOKEN.fullmatch(token) or generation.parent != root / "state/generations":
        raise ToolError("Invalid private generation")
    write_private(reading / ".generation", (token + "\n").encode())
    # Close all generated files before exposing the directory. The matching state already exists.
    swap(reading, root / "copies" / source)
    remove(reading)  # after a swap this name holds the old reading folder


def new_generation(root):
    return private_dir(root / "state/generations" / uuid4().hex)
