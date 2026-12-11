import copy
import json
import shutil
import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

from macfiles import knowledge
from macfiles.common import ToolError, encoded
from macfiles.config import DEFAULT, signature
from macfiles.store import Store, record_key
from test_store import CleanScanner, record


def note(rid, title, ids, names, account="iCloud", aid="account"):
    result = record(rid)
    result.update(title=title, folder_id=ids[-1], folder={"id": ids[-1], "name": names[-1],
        "account": account, "account_id": aid, "ancestors": ids[:-1], "path": names,
        "parent_id": ids[-2] if len(ids) > 1 else None})
    return result


class KnowledgeTests(unittest.TestCase):
    def test_parent_notes_and_nested_folders_coexist(self):
        a = note("a", "Reflections", ["personal"], ["Personal"])
        b = note("b", "Japan plans", ["personal", "travel"], ["Personal", "Travel"])
        result = knowledge.paths({record_key(r): r for r in [a, b]})
        self.assertEqual(result[record_key(a)].parent, Path("notes/iCloud/Personal"))
        self.assertEqual(result[record_key(b)].parent, Path("notes/iCloud/Personal/Travel"))

    def test_duplicate_and_case_colliding_accounts_folders_titles(self):
        rows = [note("a", "Same", ["p"], ["Work"], "iCloud", "a"),
                note("b", "Same", ["p"], ["Work"], "icloud", "b"),
                note("c", "Same", ["p2"], ["work"], "iCloud", "a"),
                note("d", "Same", ["p"], ["Work"], "iCloud", "a")]
        result = knowledge.paths({record_key(r): r for r in rows})
        self.assertEqual(len({str(p).casefold() for p in result.values()}), 4)
        self.assertTrue(all("--" in p.parts[1] for p in result.values()))
        self.assertIn("--", result[record_key(rows[0])].parts[2])

    def test_filename_is_unicode_readable_but_not_traversal(self):
        r = note("a", "../../研究\x1b[31m / ideas", ["p"], ["../Personal\n"], "~/iCloud")
        path = knowledge.paths({record_key(r): r})[record_key(r)]
        self.assertFalse(path.is_absolute())
        self.assertNotIn("..", path.parts)
        self.assertNotIn("\x1b", str(path))
        self.assertIn("研究", str(path))

    def test_clean_source_tree_is_shared_without_losing_render_warnings(self):
        class Clean:
            def sanitize(self, text):
                return text

        item = {"html": "<!--a--><p>before<script>hidden</script>after</p><input checked>"}
        document = Path("Note.md")
        expected = knowledge.note_body(item, document)
        tree = knowledge.redact_visible_html(item, Clean())
        self.assertIsNotNone(tree)
        self.assertIn("<!--a-->", item["html"])
        self.assertEqual(knowledge.note_body(item, document, soup=tree), expected)
        self.assertTrue(expected[1])

    def test_source_attachments_folder_name_disambiguated(self):
        r = note("a", "File", ["p"], ["attachments"])
        path = knowledge.paths({record_key(r): r})[record_key(r)]
        self.assertTrue(path.parent.name.startswith("attachments--"))

    def test_markdown_retains_structure_and_removes_active_or_huge_targets(self):
        r = record()
        r["html"] = '<h2>Heading</h2><p>Hello <b>world</b></p><ul><li>First</li></ul><table><tr><th>A</th></tr><tr><td>B</td></tr></table><a href="https://example.org/a?q=b">Link</a><img src="https://example.org/tracker"><a href="data:text/html;base64,' + 'x'*20000 + '">opaque</a><script>alert(1)</script>'
        body, warnings = knowledge.note_body(r, Path("notes/iCloud/Note.md"))
        for part in ["## Heading", "**world**", "- First", "| A |", "https://example.org/a?q=b", "opaque"]:
            self.assertIn(part, body)
        self.assertNotIn("tracker", body)
        self.assertNotIn("alert(1)", body)
        self.assertNotIn("base64", body)
        self.assertLess(len(body), 1000)
        self.assertTrue(warnings)

    def test_all_day_due_and_unknown_values_not_fabricated(self):
        r = {"source": "reminders", "source_id": "id", "title": "Read", "text": "<script>literal</script>",
             "properties": {"listName": "Research", "dueDate": "2026-09-09T00:00:00Z", "dueDateIsAllDay": True,
                            "isCompleted": False}, "coverage": {"account": "unavailable-permission-or-schema"}}
        data = knowledge.metadata(r)
        self.assertEqual(data["due"], "2026-09-09")
        self.assertFalse(data["completed"])
        self.assertNotIn("tags", data)
        self.assertIn("Unknown account", data["list"])
        md = knowledge.render(r, Path("reminders/Unknown account/Research/Read.md"))
        self.assertIn("not evidence", md)
        self.assertNotIn("<script>", md)

    def test_one_reading_file_per_item_and_only_root_metadata(self):
        config = copy.deepcopy(DEFAULT)
        config["reminders"]["enabled"] = False
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/"data") as store:
            a = note("a", "Reflections", ["p"], ["Personal"])
            b = note("b", "Travel", ["p", "t"], ["Personal", "Travel"])
            manifest = store.publish([a,b], config, CleanScanner(), {})
            self.assertFalse(store.knowledge.is_symlink())
            self.assertFalse((store.knowledge / "notes").is_symlink())
            files = [p.relative_to(store.knowledge) for p in store.knowledge.rglob("*") if p.is_file()]
            self.assertEqual(len(files), 4)
            self.assertEqual({p for p in files if len(p.parts) == 1}, set())
            self.assertTrue(all(p.suffix == ".md" or p.name == ".generation" for p in files))
            guide = (store.knowledge / "notes/README.md").read_text()
            self.assertLess(len(guide.splitlines()), 80)
            self.assertIn("## Metadata", guide)
            self.assertIn("Native tags are not copied", guide)
            self.assertNotIn("macfiles search research", guide)
            for entry in manifest["records"]:
                self.assertEqual(store.entry(entry["path"], config), entry)
                self.assertEqual(store.entry(str(store.knowledge / entry["path"]), config), entry)
                native = store.record(entry["path"], config)["source_id"]
                self.assertEqual(store.entry(native, config), entry)
                self.assertIn("# ", store.markdown(entry))

    def test_completed_reminders_remain_in_the_same_list(self):
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/"data") as store:
            rows = [{"source": "reminders", "source_id": str(done), "title": "Task",
                     "text": "", "properties": {"listName": "Research", "isCompleted": done,
                     **({"completionDate": "2026-09-08T10:00:00Z"} if done else {})}}
                    for done in (False, True)]
            manifest = store.publish(rows, DEFAULT, CleanScanner(), {})
            self.assertEqual(manifest["counts"]["reminders"], 2)
            self.assertEqual(len({Path(r["path"]).parent for r in manifest["records"]}), 1)
            for entry in manifest["records"]:
                header = store.markdown(entry).split("---\n", 2)[1]
                data = {key: json.loads(value) for key, value in
                        (line.split(": ", 1) for line in header.splitlines())}
                self.assertEqual(data["completed"], entry["completed"])
                self.assertEqual("completed_at" in data, entry["completed"])

    def test_rename_move_and_delete_do_not_leave_stale_reading_copies(self):
        config = copy.deepcopy(DEFAULT)
        config["reminders"]["enabled"] = False
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/"data") as store:
            r = note("same", "Old", ["p"], ["Personal"])
            before = store.publish([r], config, CleanScanner(), {})["records"][0]
            r.update(title="New")
            r["folder"]["path"] = ["Work"]
            r["folder"]["name"] = "Work"
            after = store.publish([r], config, CleanScanner(), {})["records"][0]
            self.assertEqual(before["record_id"], after["record_id"])
            self.assertNotEqual(before["path"], after["path"])
            self.assertFalse((store.knowledge/before["path"]).exists())
            self.assertEqual(len(list(store.knowledge.rglob("*.md"))), 2)
            store.publish([], config, CleanScanner(), {})
            self.assertFalse(list(store.knowledge.rglob("*--*.md")))


    def test_public_link_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)/"data"
            with Store(root) as s:
                s.publish([record()], DEFAULT, CleanScanner(), {})
                shutil.rmtree(s.knowledge)
                s.knowledge.symlink_to(Path(temp))
            with self.assertRaises(ToolError):
                with Store(root):
                    pass

    def test_nested_reading_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/"data") as s:
            entry = s.publish([record()], DEFAULT, CleanScanner(), {})["records"][0]
            p = s.knowledge/entry["path"]
            p.unlink()
            p.symlink_to(Path(temp)/"sensitive")
            with self.assertRaises(ToolError):
                s.markdown(entry)

    def test_final_markdown_scanned_after_html_conversion(self):
        from macfiles.secrets import Scanner
        from test_secrets import token
        r = record()
        t = token()
        r["html"] = '<p>api_key = <span>' + t[:12] + '</span><span>' + t[12:] + '</span></p>'
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/"data") as s:
            manifest = s.publish([r], DEFAULT, Scanner(), {})
            entry = manifest["records"][0]
            proof = json.loads((s.current / "reuse.json").read_bytes())["records"][entry["record_id"]]
            self.assertGreater(proof["source_redactions"], 0)
            self.assertEqual(manifest["redaction_findings"], proof["source_redactions"] + proof["render_redactions"])
            self.assertNotIn(t, s.markdown(entry))
            self.assertNotIn(t, s.markdown(entry).replace("\\", ""))

    def test_generated_suffix_cannot_merge_native_folders(self):
        suffix = knowledge.short_id(("notes", "account", "p"))
        a = note("a", "A", ["p"], ["attachments"])
        b = note("b", "B", ["q"], ["attachments--" + suffix])
        with self.assertRaises(ToolError):
            knowledge.paths({record_key(r): r for r in [a,b]})

    def test_embedded_code_fences_stay_literal(self):
        r = record()
        r["html"] = '<pre>```\n![x](https://example.org/pixel)\n```\n&lt;img src="https://example.org/pixel"&gt;</pre>'
        body, _ = knowledge.note_body(r, Path("Note.md"))
        self.assertTrue(body.startswith("````text\n"))
        self.assertTrue(body.endswith("\n````"))
        self.assertIn("```\n![x]", body)


    def test_removed_html_cannot_hide_visible_secret(self):
        from macfiles.secrets import Scanner
        from test_secrets import token
        t = token()
        for removed in ['<script>void(0)</script>', '<style>/* layout */</style>', '<!-- hidden -->']:
            r = record()
            r['html'] = '<p>api_key = ' + t[:12] + removed + t[12:] + '</p>'
            with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/'data') as store:
                entry = store.publish([r], DEFAULT, Scanner(), {})['records'][0]
                self.assertNotIn(t, store.markdown(entry).replace('\\', ''))

    def test_reading_directory_symlink_revokes_instead_of_recovering(self):
        import shutil
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/'data') as store:
            store.publish([record()], DEFAULT, CleanScanner(), {})
            shutil.rmtree(store.current/'reading')
            external = Path(temp)/'external'
            external.mkdir()
            (external/'README.md').write_text('not an export')
            (store.current/'reading').symlink_to(external)
            self.assertEqual(store.status(DEFAULT)['export']['state'], 'not-refreshed')
            self.assertFalse((store.knowledge / "notes").exists())
            self.assertTrue((external/'README.md').exists())

    def test_rendered_gate_rejects_escaped_secret_and_remote_images(self):
        from macfiles.secrets import Scanner
        from test_secrets import token
        with self.assertRaises(ToolError):
            knowledge.verify_markdown(token().replace('_', '\\_'), Scanner())
        with self.assertRaises(ToolError):
            knowledge.verify_markdown('![image](https://example.org/tracker)', CleanScanner())

    def test_video_poster_is_not_an_auto_loading_image(self):
        r = record()
        r['html'] = '<video src="https://example.org/movie" poster="https://example.org/tracker">movie</video>'
        body, warnings = knowledge.note_body(r, Path('Note.md'))
        self.assertTrue(warnings)
        knowledge.verify_markdown(body, CleanScanner())

    def test_frontmatter_metadata_is_inert_in_plain_markdown_readers(self):
        for payload in ["<img src='attachments/missing' onerror='alert(1)'>", "<link rel='stylesheet' href='https://example.org/x.css'>"]:
            r = note('a', 'Title', ['folder'], [payload])
            body = knowledge.render(r, Path('Note.md'))
            self.assertNotIn(payload, body)
            self.assertIn('\\u003c', body)
            knowledge.verify_markdown(body, CleanScanner())
            with self.assertRaises(ToolError):
                knowledge.verify_markdown(payload, CleanScanner())

    def test_nonobject_manifest_revokes(self):
        with tempfile.TemporaryDirectory() as temp, Store(Path(temp)/'data') as store:
            store.publish([record()], DEFAULT, CleanScanner(), {})
            (store.current/'manifest.json').write_text('[]')
            self.assertEqual(store.status(DEFAULT)['export']['state'], 'not-refreshed')
            self.assertFalse((store.knowledge / "notes").exists())


if __name__ == "__main__":
    unittest.main()
