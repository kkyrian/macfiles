"""Non-prompting capability checks and setup's bounded, metadata-only requests."""
from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import time
import sqlite3
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from .common import ToolError, private_dir, resolve_executable

FALLBACK_APP = 'the app running this command'
# Only recognized interactive bundle names are eligible. Detached/unknown hosts stay anonymous.
HOSTS = {'Terminal', 'Claude', 'Codex', 'Cursor', 'iTerm', 'iTerm2', 'Ghostty', 'Warp',
         'Visual Studio Code', 'T3 Code'}


class CommandError(ToolError):
    def __init__(self, error, message, fix='Run macfiles status, then retry.', *, retryable=False, step=None, reason=None):
        super().__init__(message)
        self.details = dict(error=error, message=message, fix=fix, retryable=retryable)
        if step:
            self.details['step'] = step
        if reason:
            self.details['reason'] = reason


def launching_app():
    pid, seen = os.getppid(), set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'ppid=', '-o', 'comm='],
                                    capture_output=True, text=True, timeout=2)
            parent, executable = result.stdout.strip().split(None, 1)
            # Require an executable inside the bundle, not an .app string in arguments.
            if '.app/Contents/' in executable:
                name = Path(executable.split('.app/Contents/', 1)[0]).name
                return name if name in HOSTS else FALLBACK_APP
            pid = int(parent)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
    return FALLBACK_APP


class AEDesc(ctypes.Structure):
    # AEDataModel.h packs AEDesc to two bytes, including on arm64.
    _pack_ = 2
    _fields_ = [('descriptorType', ctypes.c_uint32), ('dataHandle', ctypes.c_void_p)]


def notes_preflight(*, clock=time.monotonic, sleep=time.sleep):
    """Launch without an Apple Event, then ask for permission without showing a prompt."""
    if sys.platform != 'darwin':
        return -600
    desc, created = AEDesc(), False
    try:
        running = subprocess.run(['/usr/bin/pgrep', '-u', str(os.getuid()), '-x', 'Notes'], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=5)
        if running.returncode != 0:
            subprocess.run(['/usr/bin/open', '-g', '-j', '-b', 'com.apple.Notes'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)
        api = ctypes.CDLL('/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
        api.AECreateDesc.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(AEDesc)]
        api.AECreateDesc.restype = ctypes.c_int32
        api.AEDisposeDesc.argtypes = [ctypes.POINTER(AEDesc)]
        api.AEDeterminePermissionToAutomateTarget.argtypes = [ctypes.POINTER(AEDesc), ctypes.c_uint32,
                                                            ctypes.c_uint32, ctypes.c_bool]
        api.AEDeterminePermissionToAutomateTarget.restype = ctypes.c_int32
        bundle = b'com.apple.Notes'
        if api.AECreateDesc(int.from_bytes(b'bund', 'big'), bundle, len(bundle), ctypes.byref(desc)):
            return -600
        created = True
        deadline = clock() + 5
        while True:
            status = int(api.AEDeterminePermissionToAutomateTarget(ctypes.byref(desc),
                         int.from_bytes(b'****', 'big'), int.from_bytes(b'****', 'big'), False))
            if status != -600 or clock() >= deadline:
                return status
            sleep(.1)
    except (OSError, AttributeError, subprocess.SubprocessError):
        return -600
    finally:
        if created:
            api.AEDisposeDesc(ctypes.byref(desc))


def require_notes():
    if notes_preflight() != 0:
        app = launching_app()
        raise CommandError('needs_permission', f'Notes needs Automation permission for {app}.',
                           f'Run macfiles setup from {app}.')


def request_notes():
    # This is the only Apple Event allowed before the gate, and only setup calls it.
    try:
        subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e',
                        'Application("com.apple.Notes").accounts.length'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True)
        return notes_preflight()
    except subprocess.TimeoutExpired:
        return -1744
    except (OSError, subprocess.CalledProcessError):
        return -1743


def _probe(capability, home):
    if capability == 'mail':
        root = home / 'Library/Mail'
        versions = [p for p in root.iterdir() if p.name.startswith('V') and p.name[1:].isdigit()]
        if not versions:
            return 'empty'
        # Probe the same directory enumeration needed by the reader.
        list(max(versions, key=lambda p: int(p.name[1:])).iterdir())
    elif capability == 'messages':
        path = home / 'Library/Messages/chat.db'
        # Open first: sqlite otherwise conflates denied and absent files.
        with path.open('rb'):
            pass
        from contextlib import closing
        from .messages import check_layout, read_only
        with closing(read_only(path, 1)) as connection:
            check_layout(connection)
    else:
        roots = {'notes_db': 'Library/Group Containers/group.com.apple.notes',
                 'reminders_db': 'Library/Group Containers/group.com.apple.reminders/Container_v1/Stores'}
        if capability not in roots:
            return 'unsupported'
        root = home / roots[capability]
        entries = list(root.iterdir())
        paths = [p for p in entries if p.name == 'NoteStore.sqlite'] if capability == 'notes_db' else list(root.glob('*.sqlite'))
        if not paths:
            return 'empty' if not entries else 'unsupported'
        for path in paths:
            with path.open('rb'):
                pass
            from contextlib import closing
            from .messages import read_only
            with closing(read_only(path, 1)) as connection:
                if capability == 'notes_db':
                    from .notes_delta import SCHEMA
                    from .common import digest
                    columns = {table: [r[1] for r in connection.execute('PRAGMA table_info(' + table + ')')]
                               for table in ('ZICCLOUDSYNCINGOBJECT', 'ZICNOTEDATA', 'ZICLOCATION')}
                    if digest(json.dumps(columns, sort_keys=True).encode()) != SCHEMA:
                        return 'unsupported'
                else:
                    from .reminders_rich import columns
                    required = {'Z_PK', 'ZCKIDENTIFIER', 'ZMARKEDFORDELETION', 'ZPARENTREMINDER', 'ZFLAGGED', 'ZICSURL', 'ZLIST'}
                    if not required <= columns(connection, 'ZREMCDREMINDER'):
                        return 'unsupported'
    return 'allowed'


def full_disk_access(capability, *, home=None):
    try:
        return _probe(capability, Path.home() if home is None else Path(home))
    except OSError as error:
        if error.errno in (errno.EPERM, errno.EACCES):
            return 'needs_permission'
        if error.errno == errno.ENOENT:
            return 'empty'
        return 'unsupported'
    except (sqlite3.Error, ToolError):
        return 'unsupported'


def fresh_probe(capability):
    try:
        result = subprocess.run([sys.executable, '-m', 'macfiles.permissions', capability],
                                capture_output=True, text=True, timeout=5)
        state = result.stdout.strip()
        return state if result.returncode == 0 and state in {'allowed', 'needs_permission', 'empty', 'unsupported'} else 'unsupported'
    except (OSError, subprocess.TimeoutExpired):
        return 'unsupported'


def arm64(path):
    with Path(path).open('rb') as stream:
        header = stream.read(8)
        if len(header) != 8:
            return False
        magic = header[:4]
        if magic in (b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf'):
            endian = '<' if magic[0] == 0xcf else '>'
            return struct.unpack(endian + 'I', header[4:])[0] == 0x0100000c
        if magic not in (b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf'):
            return False
        count = struct.unpack('>I', header[4:])[0]
        if count > 32:
            return False
        size = 32 if magic[-1] == 0xbf else 20
        for _ in range(count):
            entry = stream.read(size)
            if len(entry) != size:
                return False
            if struct.unpack('>I', entry[:4])[0] == 0x0100000c:
                return True
        return False


REQUIREMENT = Path(__file__).resolve().parent / 'data/designated-requirement.txt'


def helper_signature(path):
    """Trust only the requirement shipped with this package, never the helper's directory."""
    if os.environ.get('MACFILES_ALLOW_ADHOC_HELPER') == '1':
        return {'signing': 'development opt-in'}
    try:
        requirement = REQUIREMENT.read_text().strip()
        if not re.fullmatch(r'identifier "org\.macfiles\.eventkit" and certificate leaf = H"[a-fA-F0-9]{40}"', requirement):
            raise ValueError()
        result = subprocess.run(['/usr/bin/codesign', '--verify', '--strict', f'-R={requirement}', str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        if result.returncode != 0:
            raise ValueError()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CommandError('helper_signature', 'macfiles-eventkit does not meet its signature requirement.',
                           'Run brew reinstall macfiles; do not run an altered helper.', step='helper_signature') from None
    details = {'signing': 'verified'}
    try:
        signature = subprocess.run(['/usr/bin/codesign', '-d', '--verbose=4', str(path)],
                                   capture_output=True, text=True, timeout=15)
        authorities = [line.removeprefix('Authority=') for line in signature.stderr.splitlines()
                       if line.startswith('Authority=')]
        if signature.returncode == 0 and authorities:
            details['signing_authority'] = authorities[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return details


def helper_preflight(root):
    from . import helper
    from .generations import initialize
    try:
        resolved = Path(root).resolve()
        if any((p / '.git').exists() for p in [resolved, *resolved.parents]):
            raise ToolError('Copies must live outside Git repositories')
        initialize(root)
        with tempfile.TemporaryFile(dir=Path(root) / 'state') as stream:
            stream.write(b'check')
    except (OSError, ToolError):
        raise CommandError('failed', 'The copies folder is not writable.', 'Choose a writable data folder.', step='data_folder') from None
    try:
        path = resolve_executable(helper.NAME)
    except ToolError:
        raise CommandError('helper_missing', 'macfiles-eventkit is missing.', 'Run brew reinstall macfiles.', step='helper_path') from None
    try:
        compatible = arm64(path)
    except OSError:
        compatible = False
    if not compatible:
        raise CommandError('failed', 'macfiles-eventkit needs a readable Apple silicon build.', 'Run brew reinstall macfiles.', step='helper_architecture')
    helper_signature(path)
    try:
        helper.run(['version'])
    except PermissionError:
        raise CommandError('blocked_by_sandbox', 'macfiles could not start its Reminders and Calendar reader from inside this command sandbox.',
                           'Run the same command outside the sandbox.', step='helper_start') from None
    except CommandError:
        raise
    except (OSError, ToolError):
        raise CommandError('failed', 'macfiles-eventkit could not start or is from another version.',
                           'Run brew reinstall macfiles.', step='helper_start') from None
    return path


if __name__ == '__main__':
    print(full_disk_access(sys.argv[1]))
