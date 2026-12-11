"""Replace this process with a command that is its own macOS responsible process.

macOS attributes a privacy request to the app that launched the process tree and refuses to
prompt when that app's bundle lacks the usage string. Disclaiming makes the command answer for
itself, so its own embedded usage string and its own grant apply under every launching app.
Run as a script; stdio, PID and exit status stay those of the command.
"""
import ctypes
import errno
import os
import signal
import sys

POSIX_SPAWN_SETEXEC = 0x0040


def main(argv):
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(ignored, signal.SIG_DFL)  # As subprocess restores them for an ordinary child.
    environment = os.environ
    eventkit = os.path.basename(argv[0]) == "macfiles-eventkit"
    if eventkit:
        # Python startup on macOS adds locale variables after the parent scrub.
        environment = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "TZ") if key in os.environ}
    libc = ctypes.CDLL(None, use_errno=True)
    attr = ctypes.c_void_p()
    try:
        disclaim = libc.responsibility_spawnattrs_setdisclaim
    except AttributeError:
        if eventkit:
            os.execve(argv[0], argv, environment)
        os.execv(argv[0], argv)  # Without the symbol the launching app stays responsible.
    if libc.posix_spawnattr_init(ctypes.byref(attr)) or disclaim(ctypes.byref(attr), 1) or \
            libc.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(POSIX_SPAWN_SETEXEC)):
        return 126
    arguments = (ctypes.c_char_p * (len(argv) + 1))(*map(os.fsencode, argv), None)
    entries = [os.fsencode(k) + b"=" + os.fsencode(v) for k, v in environment.items()]
    result = libc.posix_spawn(None, os.fsencode(argv[0]), None, ctypes.byref(attr), arguments,
                     (ctypes.c_char_p * (len(entries) + 1))(*entries, None))
    if result in (errno.EPERM, errno.EACCES):
        return 125
    return 126  # SETEXEC returns only when the command could not be executed.


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
