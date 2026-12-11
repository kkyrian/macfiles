import shutil
import subprocess
import unittest
from pathlib import Path


class ScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node required for JXA contract test")
    def test_jxa_content_boundary(self):
        root = Path(__file__).resolve().parents[1]
        p = subprocess.run(["node", str(root / "tests/test_notes_contract.js"),
                            str(root / "src/macfiles/notes.js")], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
