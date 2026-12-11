import contextlib
import io
import sys
import threading
import time
import unittest
from unittest.mock import patch

from macfiles.common import ToolError
from macfiles.config import hierarchy
from macfiles.readers import Notes, Reminders
from test_config import inventory


class NotesProgressTests(unittest.TestCase):
    def test_forwards_only_the_count_protocol(self):
        from macfiles.readers import _notes_with_progress

        code = (
            "import sys; "
            "print('Reading notes: 25 of 30', file=sys.stderr); "
            "print('synthetic private diagnostic', file=sys.stderr); "
            "print('Reading notes: 30 of 30', file=sys.stderr); "
            "print('{\"records\": []}')"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = _notes_with_progress([sys.executable, "-c", code], timeout=5)
        self.assertEqual(result, {"records": []})
        self.assertEqual(stderr.getvalue().splitlines(),
                         ["Reading notes: 25 of 30", "Reading notes: 30 of 30"])


    def test_cancellable_reader_preserves_stdout_across_poll_timeouts(self):
        from macfiles.readers import _notes_with_progress

        code = (
            "import time; "
            "print('{', flush=True); "
            "time.sleep(.35); "
            "print('\"records\": []}')"
        )
        result = _notes_with_progress([sys.executable, "-c", code], timeout=5, cancel=threading.Event())
        self.assertEqual(result, {"records": []})

    def test_child_is_stopped_after_cancellation(self):
        from macfiles.readers import _notes_with_progress

        cancel = threading.Event()
        timer = threading.Timer(.35, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(ToolError, "Notes read cancelled"):
                _notes_with_progress([sys.executable, "-c", "import time; time.sleep(4)"],
                                     timeout=5, cancel=cancel)
        finally:
            timer.cancel()
            timer.join()
        self.assertLess(time.monotonic() - started, 2)


class ParallelNotesTests(unittest.TestCase):
    def setUp(self):
        self.reader = Notes()
        self.ids = [str(i) for i in range(51)]
        self.request = {"op": "read", "ids": self.ids, "folders": ["test"], "expected": {}}

    def test_reads_disjoint_ids_concurrently_under_one_snapshot_in_original_order(self):
        ready = threading.Barrier(4)

        def invoke(request, **kwargs):
            index, count = kwargs["shard"]
            self.assertEqual(request, dict(self.request, op="read-selected", ids=self.ids[index-1::count]))
            ready.wait(5)
            return {"records": [{"source_id": sid} for sid in request["ids"]]}

        with patch.object(self.reader, "invoke", side_effect=invoke):
            result = self.reader.invoke_delta(self.request)
        self.assertEqual([row["source_id"] for row in result["records"]], self.ids)
        self.assertEqual(result["read_calls"], 4)

    def test_swapped_records_abort_and_cancel_the_other_shards(self):
        ready = threading.Barrier(4)
        cancelled = []

        def invoke(request, **kwargs):
            ready.wait(5)
            if kwargs["shard"][0] == 2:
                return {"records": [{"source_id": sid} for sid in self.ids[::4]]}
            if kwargs["cancel"].wait(5):
                cancelled.append(kwargs["shard"][0])
            raise ToolError("Stopped synthetic reader")

        with patch.object(self.reader, "invoke", side_effect=invoke):
            with self.assertRaisesRegex(ToolError, "unexpected identities"):
                self.reader.invoke_delta(self.request)
        self.assertCountEqual(cancelled, [1, 3, 4])

    def test_duplicate_within_shard_is_rejected(self):
        def invoke(request, **kwargs):
            rows = [{"source_id": sid} for sid in request["ids"]]
            return {"records": rows + [rows[0]]}
        with patch.object(self.reader, "invoke", side_effect=invoke):
            with self.assertRaisesRegex(ToolError, "unexpected identities"):
                self.reader.invoke_delta(self.request)

    def test_small_read_keeps_the_one_process_path(self):
        request = dict(self.request, ids=self.ids[:4])
        with patch.object(self.reader, "invoke") as invoke:
            self.reader.invoke_delta(request)
            invoke.assert_called_once_with(dict(request, op="read-selected"))


class ReaderTests(unittest.TestCase):
    def test_excluded_folders_never_requested(self):
        reader = Notes()
        calls = []
        def invoke(request, **kwargs):
            calls.extend(request["folders"])
            return {"records": [], "skipped_locked": 0}
        with patch.object(reader, "inventory", return_value=hierarchy(inventory())), patch.object(reader, "invoke", side_effect=invoke) as read:
            _, stats = reader.read({"include": "all", "exclude": ["secret"]})
        self.assertEqual(read.call_count, 1)
        self.assertEqual(stats["content_read_calls"], 1)
        self.assertNotIn("secret", calls)
        self.assertNotIn("deep", calls)
        self.assertEqual(set(calls), {"root", "other", "slash"})

    def test_unresolved_selection_never_calls_content(self):
        reader = Notes()
        with patch.object(reader, "inventory", return_value=hierarchy(inventory())), patch.object(reader, "invoke") as read:
            with self.assertRaises(ToolError):
                reader.read({"include": "all", "exclude": ["missing"]})
            read.assert_not_called()

    def test_folder_change_aborts(self):
        reader = Notes()
        before = hierarchy(inventory())
        after = hierarchy(inventory())
        after["root"]["name"] = "moved"
        with patch.object(reader, "inventory", side_effect=[before, after]), patch.object(reader, "invoke", return_value={"records": [], "skipped_locked": 0}):
            with self.assertRaises(ToolError):
                reader.read({"include": "all", "exclude": [{"id": "secret", "label": "Secret"}]})

    def test_empty_notes_selection_does_not_request_content(self):
        reader = Notes()
        with patch.object(reader, "inventory", return_value=hierarchy(inventory())), patch.object(reader, "invoke") as read:
            records, stats = reader.read({"include": "all", "exclude": [{"id": key, "label": key} for key in hierarchy(inventory())]})
        read.assert_not_called()
        self.assertEqual(records, [])
        self.assertEqual(stats["content_read_calls"], 0)

    def test_batch_validates_every_record_and_preserves_folder_metadata(self):
        reader = Notes()
        folders = hierarchy(inventory())
        result = {"records": [{"folder_id": "root"}, {"folder_id": "slash"}], "skipped_locked": 2}
        with patch.object(reader, "inventory", return_value=folders), patch.object(reader, "invoke", return_value=result) as read:
            records, stats = reader.read({"include": "all", "exclude": ["secret"]})
        read.assert_called_once_with({"op": "read", "folders": ["other", "root", "slash"], "expected": folders})
        self.assertEqual([r["folder"] for r in records], [folders["root"], folders["slash"]])
        self.assertEqual(stats["skipped_locked"], 2)
        result["records"].append({"folder_id": "secret"})
        with patch.object(reader, "inventory", return_value=folders), patch.object(reader, "invoke", return_value=result):
            with self.assertRaisesRegex(ToolError, "escaped"):
                reader.read({"include": "all", "exclude": ["secret"]})
