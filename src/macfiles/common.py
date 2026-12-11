from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import stat
import sys
from pathlib import Path

# These answer to macOS privacy for themselves, so one owner grant serves every launching app.
SELF_RESPONSIBLE = {"macfiles-eventkit"}


class ToolError(Exception):
    """A bounded diagnostic that must not embed raw source content."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def private_dir(path: Path) -> Path:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode):
        raise ToolError("Private directory cannot be a symlink or file")
    if stat.S_IMODE(mode) != 0o700:
        path.chmod(0o700)
    return path


def write_private(path: Path, data: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def write_tree_file(root: Path, relative: Path, data: bytes, directories: set):
    """Materialize captured bytes, preparing each private parent once per new tree."""
    if relative.is_absolute() or '..' in relative.parts:
        raise ToolError('Unsafe generated path; nothing published')
    directory = ''
    for part in relative.parts[:-1]:
        directory = os.path.join(directory, part)
        if directory not in directories:
            private_dir(root / directory)
            directories.add(directory)
    write_private(root / relative, data)


def resolve_executable(name: str) -> str:
    requested = os.environ.get("MACFILES_HELPER", name) if name == "macfiles-eventkit" else name
    path = shutil.which(requested)
    if path is None:
        raise ToolError(f"Required executable missing: {Path(name).name}")
    return os.path.abspath(path)


def command_argv(args: list[str]) -> list[str]:
    if Path(args[0]).name in SELF_RESPONSIBLE:
        path = resolve_executable(args[0])
        return [sys.executable, "-I", "-S", str(Path(__file__).with_name("disclaim.py")), path, *args[1:]]
    return args


def command(args: list[str], *, input: str | None = None, timeout=120, cwd=None, env=None):
    name = Path(args[0]).name
    args = command_argv(args)
    try:
        result = subprocess.run(args, input=input, text=True, capture_output=True,
                                timeout=timeout, cwd=cwd, env=env)
    except FileNotFoundError:
        raise ToolError(f"Required executable missing: {name}") from None
    except subprocess.TimeoutExpired:
        raise ToolError(f"Reader timed out: {name}") from None
    if result.returncode:
        # Child stderr can contain note titles, paths, or credentials.
        raise ToolError(f"{name} failed (exit {result.returncode}); check permissions and status")
    return result.stdout


def command_json(args, **kwargs):
    try:
        return json.loads(command(args, **kwargs))
    except json.JSONDecodeError:
        raise ToolError("Reader returned malformed JSON") from None
