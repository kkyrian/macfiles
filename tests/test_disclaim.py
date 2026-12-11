import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from macfiles import disclaim
from macfiles.common import ToolError, command

SCRIPT = str(Path(disclaim.__file__))


class CommandTests(unittest.TestCase):
    def test_eventkit_runs_through_the_trampoline_by_resolved_path(self):
        done = SimpleNamespace(returncode=0, stdout="[]")
        with patch("macfiles.common.shutil.which", return_value="/synthetic/bin/macfiles-eventkit") as which, \
             patch("macfiles.common.subprocess.run", return_value=done) as run:
            self.assertEqual(command(["macfiles-eventkit", "export", "--json", "--no-input"], timeout=7), "[]")
        which.assert_called_once_with("macfiles-eventkit")
        self.assertEqual(run.call_args.args[0], [sys.executable, "-I", "-S", SCRIPT, "/synthetic/bin/macfiles-eventkit",
                                                 "export", "--json", "--no-input"])
        self.assertEqual(run.call_args.kwargs["timeout"], 7)

    def test_other_readers_keep_the_launching_app_grant(self):
        done = SimpleNamespace(returncode=0, stdout="")
        with patch("macfiles.common.shutil.which") as which, \
             patch("macfiles.common.subprocess.run", return_value=done) as run:
            command(["/usr/bin/osascript", "-l", "JavaScript", "reader.js"])
        which.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/osascript", "-l", "JavaScript", "reader.js"])

    def test_diagnostics_name_eventkit_and_never_the_interpreter(self):
        with patch("macfiles.common.shutil.which", return_value=None), \
             patch("macfiles.common.subprocess.run") as run:
            with self.assertRaisesRegex(ToolError, "^Required executable missing: macfiles-eventkit$"):
                command(["macfiles-eventkit", "status", "--json"])
        run.assert_not_called()
        for outcome, expected in (({"return_value": SimpleNamespace(returncode=126, stdout="")},
                                   r"^macfiles-eventkit failed \(exit 126\); check permissions and status$"),
                                  ({"side_effect": subprocess.TimeoutExpired("x", 1)}, "^Reader timed out: macfiles-eventkit$"),
                                  ({"side_effect": FileNotFoundError()}, "^Required executable missing: macfiles-eventkit$")):
            with self.subTest(expected=expected), \
                 patch("macfiles.common.shutil.which", return_value="/synthetic/bin/macfiles-eventkit"), \
                 patch("macfiles.common.subprocess.run", **outcome):
                with self.assertRaisesRegex(ToolError, expected):
                    command(["macfiles-eventkit", "status", "--json"])


class TrampolineTests(unittest.TestCase):
    def run_script(self, *args, **kwargs):
        return subprocess.run([sys.executable, "-I", "-S", SCRIPT, *args], capture_output=True, text=True, **kwargs)

    def test_stdio_arguments_environment_and_exit_status_belong_to_the_command(self):
        result = self.run_script("/bin/sh", "-c", 'cat; printf "%s|%s" "$1" "$KK_SYNTHETIC"; exit 7', "sh", "ünï cödé",
                                 input="piped ✓\n", env={**os.environ, "KK_SYNTHETIC": "a b=c"})
        self.assertEqual((result.returncode, result.stdout), (7, "piped ✓\nünï cödé|a b=c"))

    def test_command_becomes_its_own_responsible_process(self):
        probe = ("import ctypes, os\n"
                 "print(ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid(os.getpid()) == os.getpid())")
        target = [sys.executable, "-I", "-S", "-c", probe]
        if subprocess.run(target, capture_output=True, text=True).stdout != "False\n":
            self.skipTest("launching context cannot show a change of responsible process")
        self.assertEqual(self.run_script(*target).stdout, "True\n")

    def test_command_starts_with_default_pipe_signal_like_an_ordinary_child(self):
        # An inherited ignore would let the writer survive its closed pipe and exit 1, not 141.
        writer = "/usr/bin/yes 2>/dev/null | /usr/bin/head -n 1 >/dev/null; echo ${PIPESTATUS[0]}"
        self.assertEqual(self.run_script("/bin/bash", "-c", writer).stdout, "141\n")

    def test_unexecutable_command_fails_without_output(self):
        for target in ("/nonexistent/synthetic/command", os.path.dirname(SCRIPT)):
            with self.subTest(target=target):
                result = self.run_script(target)
                self.assertEqual((result.returncode, result.stdout), (125 if os.path.isdir(target) else 126, ""))

    def test_timeout_kills_the_command_itself(self):
        marker = "31.0" + str(os.getpid())
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_script("/bin/sleep", marker, timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        survivors = subprocess.run(["/usr/bin/pgrep", "-f", "sleep " + marker], capture_output=True, text=True)
        self.assertEqual(survivors.stdout, "")

    def test_missing_disclaim_symbol_execs_under_the_launching_app(self):
        class Library:
            def __getattr__(self, name):
                raise AttributeError(name)
        with patch("macfiles.disclaim.ctypes.CDLL", return_value=Library()), \
             patch("macfiles.disclaim.signal.signal"), \
             patch("macfiles.disclaim.os.execv", side_effect=SystemExit(0)) as execv:
            with self.assertRaises(SystemExit):
                disclaim.main(["/bin/echo", "synthetic"])
        execv.assert_called_once_with("/bin/echo", ["/bin/echo", "synthetic"])


if __name__ == "__main__":
    unittest.main()
