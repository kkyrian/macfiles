import copy
import hashlib
import json
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles.common import ToolError
from macfiles.config import DEFAULT
from macfiles.store import Store, record_key
from macfiles.secrets import Scanner


class CleanScanner:
    redactions = 0

    def sanitize(self, value):
        return value

    def findings(self, text):
        return []


def record(rid="one"):
    return {"source": "notes", "source_id": rid, "title": "Synthetic example",
            "html": "<div>hello</div>", "attachments": []}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "data"
        self.config = copy.deepcopy(DEFAULT)
        self.config["reminders"]["enabled"] = False

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_replaces_not_accumulates(self):
        with Store(self.root) as s:
            s.publish([record("one"), record("two")], self.config, CleanScanner(), {})
            s.publish([record("two")], self.config, CleanScanner(), {})
            self.assertEqual(len(list((s.current / "records").iterdir())), 1)
            self.assertFalse(s.previous.exists())
            self.assertFalse(s.stage.exists())

    def test_stable_manifest_refuses_changes_from_corpus_screening(self):
        class ChangedIndex(CleanScanner):
            def sanitize(self, value):
                if isinstance(value, dict) and value.get('version') == 3:
                    return dict(value, state='unexpected index rewrite')
                return value

        with Store(self.root) as store:
            store.publish([record()], self.config, CleanScanner(), {})
            before = (store.current / 'manifest.json').read_bytes()
            with self.assertRaisesRegex(ToolError, 'Merged export metadata failed'):
                store.publish([record()], self.config, ChangedIndex(), {})
            self.assertEqual((store.current / 'manifest.json').read_bytes(), before)

    def test_note_source_tree_is_consumed_before_the_next_parse(self):
        from macfiles import knowledge

        items = [record(str(n)) for n in range(3)]
        items[0]["html"] = "<p>" + "x" * 100 + "</p>"
        items[1]["html"] = items[2]["html"] = "<p>small</p>"
        trees = []
        redact = knowledge.redact_visible_html
        def visible(*args):
            self.assertTrue(all(tree.decomposed for tree in trees))
            tree = redact(*args)
            trees.append(tree)
            return tree
        with Store(self.root) as store, patch.object(knowledge, "redact_visible_html", side_effect=visible), patch.object(
            knowledge, "render", wraps=knowledge.render
        ) as render:
            store.publish(items, DEFAULT, CleanScanner(), {}, full=True)
        self.assertEqual([call.kwargs["soup"] for call in render.call_args_list], trees)
        self.assertEqual(len(trees), len(items))
        self.assertTrue(all(tree.decomposed for tree in trees))

    def test_unchanged_file_reuses_inode(self):
        with Store(self.root) as s:
            r = record()
            s.publish([r], self.config, CleanScanner(), {})
            path = s.current / "records" / (record_key(r) + ".json")
            inode = path.stat().st_ino
            s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(path.stat().st_ino, inode)

    def test_inline_images_copy_deduplicate_and_reference_policy(self):
        import base64
        import io
        from PIL import Image
        output = io.BytesIO()
        Image.new("RGB", (2, 2), "red").save(output, format="PNG")
        raw = output.getvalue()
        r = record()
        r["html"] = ('<img src="data:image/png;base64,' + base64.b64encode(raw).decode() + '">') * 2
        self.config["attachments"] = "copy-local-images"
        with Store(self.root) as s:
            s.publish([r], self.config, CleanScanner(), {})
            safe = s.record(record_key(r), self.config)
            self.assertNotIn("base64", safe["html"])
            self.assertEqual(len(safe["attachments"]), 2)
            assets = list((s.current / "reading").rglob("*.png"))
            self.assertEqual(len(assets), 1)
            self.assertEqual(assets[0].read_bytes(), raw)
            inode = assets[0].stat().st_ino
            s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(assets[0].stat().st_ino, inode)
            self.config["attachments"] = "reference"
            manifest = s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(list((s.current / "reading").rglob("*.png")), [])
            self.assertEqual(manifest["coverage_warnings"]["notes.attachment:native-reference"], 2)

    def test_policy_change_revokes_old_files(self):
        with Store(self.root) as s:
            s.publish([record()], self.config, CleanScanner(), {})
            self.config["notes"]["exclude"] = [{"id": "new-private-folder", "label": "Private"}]
            with self.assertRaises(ToolError):
                s.load(self.config)
            self.assertFalse(s.current.exists())

    def test_scanner_failure_preserves_same_policy_export(self):
        class FailedScanner(CleanScanner):
            def sanitize(self, value):
                raise ToolError("scanner failed")
        with Store(self.root) as s:
            s.publish([record("one")], self.config, CleanScanner(), {})
            with self.assertRaises(ToolError):
                s.publish([record("two")], self.config, FailedScanner(), {})
            self.assertEqual(s.load(self.config)["counts"]["notes"], 1)
            self.assertEqual(s.record(record_key(record("one")), self.config)["source_id"], "one")
            self.assertFalse(s.stage.exists())

    def test_duplicate_identity_rejected(self):
        with Store(self.root) as s:
            with self.assertRaises(ToolError):
                s.publish([record(), record()], self.config, CleanScanner(), {})
            self.assertFalse(s.current.exists())

    def test_lock(self):
        with Store(self.root):
            with self.assertRaises(ToolError):
                with Store(self.root):
                    pass

    def test_nonempty_directory_not_adopted(self):
        self.root.mkdir()
        (self.root / "precious").write_text("keep")
        with self.assertRaises(ToolError):
            with Store(self.root):
                pass
        self.assertTrue((self.root / "precious").exists())

    def test_data_in_git_rejected(self):
        (Path(self.tmp.name) / ".git").mkdir()
        with self.assertRaises(ToolError):
            with Store(self.root):
                pass

    def test_root_symlink_rejected(self):
        target = Path(self.tmp.name) / "target"
        target.mkdir()
        self.root.symlink_to(target)
        with self.assertRaises(ToolError):
            with Store(self.root):
                pass

    def test_ancestor_symlink_into_git_rejected(self):
        repo = Path(self.tmp.name) / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "subdir").mkdir()
        alias = Path(self.tmp.name) / "alias"
        alias.symlink_to(repo / "subdir")
        with self.assertRaises(ToolError):
            with Store(alias / "data"):
                pass
        self.assertFalse((repo / "subdir/data").exists())

    def test_policy_change_during_publish_revokes(self):
        with Store(self.root) as s:
            s.publish([record()], self.config, CleanScanner(), {})
            with self.assertRaises(ToolError):
                s.publish([record()], self.config, CleanScanner(), {}, policy_guard=lambda: False)
            self.assertFalse(s.current.exists())

    def test_unsupported_copy_is_in_summary(self):
        raw = b"%PDF-1.7 synthetic fixture"
        source = Path(self.tmp.name) / "source.pdf"
        source.write_bytes(raw)
        r = record()
        r["attachments"] = [{"id": "a", "status": "local-reference", "sha512": hashlib.sha512(raw).hexdigest(), "_local_path": str(source)}]
        self.config["attachments"] = "copy-local-images"
        with Store(self.root) as s:
            manifest = s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(manifest["coverage_warnings"]["notes.attachment:unsupported-binary-reference"], 1)
            self.assertEqual(manifest["state"], "ready-with-coverage-limits")

    def test_key_traversal_rejected(self):
        with Store(self.root) as s:
            s.publish([record()], self.config, CleanScanner(), {})
            with self.assertRaises(ToolError):
                s.record("../../config", self.config)

    def test_interrupted_swap_recovers(self):
        with Store(self.root) as s:
            s.publish([record()], self.config, CleanScanner(), {})
            s.current.rename(s.previous)
            self.assertEqual(s.load(self.config)["counts"]["notes"], 1)

    def test_asset_copy_dedup_and_removal(self):
        blob = b"\x89PNG\r\n\x1a\nsynthetic fixture bytes"
        source = Path(self.tmp.name) / "source.png"
        source.write_bytes(blob)
        sha = hashlib.sha512(blob).hexdigest()
        r = record()
        r["attachments"] = [{"id": "a", "status": "local-reference", "sha512": sha, "_local_path": str(source)},
                            {"id": "b", "status": "local-reference", "sha512": sha, "_local_path": str(source)}]
        self.config["attachments"] = "copy-local-images"
        with Store(self.root) as s:
            s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(len(list((s.current / "reading").rglob("*.png"))), 1)
            saved = s.record(record_key(r), self.config)
            self.assertNotIn("_local_path", json.dumps(saved))
            s.publish([record()], self.config, CleanScanner(), {})
            self.assertEqual(list((s.current / "reading").rglob("*.png")), [])

    def test_bad_asset_hash_fails(self):
        source = Path(self.tmp.name) / "source.png"
        source.write_bytes(b"not expected")
        r = record()
        r["attachments"] = [{"id": "a", "status": "local-reference", "sha512": "0" * 128, "_local_path": str(source)}]
        self.config["attachments"] = "copy-local-images"
        with Store(self.root) as s:
            with self.assertRaises(ToolError):
                s.publish([r], self.config, CleanScanner(), {})

    @unittest.skipUnless(shutil.which("gitleaks"), "Gitleaks required")
    def test_real_detector_preserves_generated_references(self):
        r = record("synthetic-id")
        r["source"] = "reminders"
        with Store(self.root) as s:
            manifest = s.publish([r], self.config, Scanner(), {})
            key = manifest["records"][0]["record_id"]
            self.assertEqual(key, record_key(r))
            self.assertEqual(s.record(key, self.config)["source_id"], "synthetic-id")

    def test_reference_only_is_in_summary(self):
        r = record()
        r["attachments"] = [{"id": "a", "status": "local-reference"}]
        with Store(self.root) as s:
            manifest = s.publish([r], self.config, CleanScanner(), {})
            self.assertEqual(manifest["coverage_warnings"]["notes.attachment:local-reference"], 1)
