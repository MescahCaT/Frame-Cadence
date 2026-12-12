from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from frame_cadence import workflow_output as output
from frame_cadence.workflow_output import cleanup_staged, publish_staged, stage_outputs, write_outputs


class WorkflowOutputTests(unittest.TestCase):
    def graph(self):
        return {"nodes": [{"id": name, "data": {"mode": "generate"}} for name in ("middle", "text", "image", "video")],
                "edges": [{"source": "middle", "target": "text"}]}

    def test_all_terminal_outputs_and_collision_does_not_overwrite(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            source = root / "source.png"
            source.write_bytes(b"fixture image")
            video = root / "source.mp4"
            video.write_bytes(b"fixture video")
            directory = root / "new-output"
            results = [{"node_id": "middle", "kind": "text", "text": "not exported"},
                       {"node_id": "text", "kind": "text", "text": "你好"},
                       {"node_id": "image", "kind": "image", "outputs": [str(source)]},
                       {"node_id": "video", "kind": "video", "outputs": [str(video)]}]
            written = write_outputs(self.graph(), results, str(directory), "batch-row1")
            self.assertEqual(len(written), 3)
            self.assertEqual((directory / "batch-row1-text.txt").read_text(encoding="utf-8"), "你好")
            self.assertEqual((directory / "batch-row1-image-1.png").read_bytes(), b"fixture image")
            self.assertEqual(write_outputs(self.graph(), results, str(directory), "batch-row1"), written)
            results[1]["text"] = "changed"
            with self.assertRaises(FileExistsError):
                write_outputs(self.graph(), results, str(directory), "batch-row1")
            self.assertEqual(len(list(directory.iterdir())), 3)
            self.assertEqual(source.read_bytes(), b"fixture image")

    def test_idempotent_files_are_not_removed_when_later_file_conflicts(self):
        with TemporaryDirectory() as area:
            graph = {"nodes": [{"id": name, "data": {"mode": "generate"}} for name in ("a", "b")], "edges": []}
            results = [{"node_id": "a", "kind": "text", "text": "same"},
                       {"node_id": "b", "kind": "text", "text": "different"}]
            (Path(area) / "batch-a.txt").write_text("same")
            (Path(area) / "batch-b.txt").write_text("prior")
            with self.assertRaises(FileExistsError):
                write_outputs(graph, results, area, "batch")
            self.assertEqual((Path(area) / "batch-a.txt").read_text(), "same")
            self.assertFalse(list(Path(area).glob("*.partial")))

    def test_multiple_images_from_one_terminal_are_all_saved(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            sources = [root / "a.png", root / "b.png"]
            for index, source in enumerate(sources):
                source.write_bytes(bytes([index + 1]))
            graph = {"nodes": [{"id": "images", "data": {"mode": "generate"}}], "edges": []}
            outputs = write_outputs(graph, [{"node_id": "images", "kind": "image", "outputs": sources}],
                                    str(root / "out"), "batch-row")
            self.assertEqual([Path(value).read_bytes() for value in outputs], [b"\x01", b"\x02"])
            self.assertTrue(all(source.exists() for source in sources))

    def test_missing_results_do_not_create_final_directory(self):
        with TemporaryDirectory() as area:
            directory = Path(area) / "not-created"
            with self.assertRaises(ValueError):
                write_outputs(self.graph(), [], str(directory), "row")
            self.assertFalse(directory.exists())

    def test_parallel_rows_have_stable_distinct_files(self):
        with TemporaryDirectory() as area:
            graph = {"nodes": [{"id": "terminal", "data": {"mode": "generate"}}], "edges": []}
            result = [{"node_id": "terminal", "kind": "text", "text": "result"}]
            with ThreadPoolExecutor(max_workers=4) as pool:
                outputs = list(pool.map(lambda row: write_outputs(graph, result, area, f"batch-{row}"), range(12)))
            self.assertEqual(len({files[0] for files in outputs}), 12)
            self.assertTrue(all(Path(files[0]).read_text() == "result" for files in outputs))
            self.assertEqual(len(list(Path(area).iterdir())), 12)

    def test_failure_rolls_back_only_this_call_and_no_path_escape(self):
        with TemporaryDirectory() as area:
            graph = {"nodes": [{"id": "a", "data": {"mode": "generate"}},
                               {"id": "b", "data": {"mode": "generate"}}], "edges": []}
            results = [{"node_id": "a", "kind": "text", "text": "first"},
                       {"node_id": "b", "kind": "text", "text": "second"}]
            collision = Path(area) / "batch-b.txt"
            collision.write_text("prior")
            with self.assertRaises(FileExistsError):
                write_outputs(graph, results, area, "batch")
            self.assertFalse((Path(area) / "batch-a.txt").exists())
            self.assertEqual(collision.read_text(), "prior")
            outputs = write_outputs(graph, results, area, "../../escape")
            self.assertTrue(all(Path(value).parent == Path(area) for value in outputs))

    def test_staging_does_not_publish_and_can_be_discarded(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            graph = {"nodes": [{"id": "a", "data": {"mode": "generate"}}], "edges": []}
            staged = stage_outputs(graph, [{"node_id": "a", "kind": "text", "text": "value"}], area, "row")
            self.assertFalse((root / "row-a.txt").exists())
            self.assertEqual((staged.temporary / "row-a.txt").read_text(), "value")
            cleanup_staged(staged)
            self.assertEqual(list(root.iterdir()), [])

    def test_publish_reuses_prechecked_output_without_slow_io(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            graph = {"nodes": [{"id": "a", "data": {"mode": "generate"}}], "edges": []}
            results = [{"node_id": "a", "kind": "text", "text": "value"}]
            expected = write_outputs(graph, results, area, "row")
            staged = stage_outputs(graph, results, area, "row")
            try:
                with patch.object(output, "_digest", side_effect=AssertionError("hash during publish")), \
                     patch.object(output.shutil, "copyfileobj", side_effect=AssertionError("copy during publish")), \
                     patch.object(output.os, "fsync", side_effect=AssertionError("fsync during publish")):
                    self.assertEqual(publish_staged(staged), expected)
            finally:
                cleanup_staged(staged)
            self.assertEqual(list(root.iterdir()), [root / "row-a.txt"])

    def test_changed_existing_output_is_not_accepted_after_staging(self):
        with TemporaryDirectory() as area:
            graph = {"nodes": [{"id": "a", "data": {"mode": "generate"}}], "edges": []}
            results = [{"node_id": "a", "kind": "text", "text": "original"}]
            destination = Path(write_outputs(graph, results, area, "row")[0])
            staged = stage_outputs(graph, results, area, "row")
            destination.write_text("changed content")
            try:
                with self.assertRaises(FileExistsError):
                    publish_staged(staged)
            finally:
                cleanup_staged(staged)
            self.assertEqual(destination.read_text(), "changed content")

    def test_publish_conflict_rolls_back_new_files_only(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            graph = {"nodes": [{"id": name, "data": {"mode": "generate"}} for name in ("a", "b")], "edges": []}
            results = [{"node_id": name, "kind": "text", "text": name} for name in ("a", "b")]
            staged = stage_outputs(graph, results, area, "row")
            (root / "row-b.txt").write_text("arrived after stage")
            try:
                with self.assertRaises(FileExistsError):
                    publish_staged(staged)
            finally:
                cleanup_staged(staged)
            self.assertFalse((root / "row-a.txt").exists())
            self.assertEqual((root / "row-b.txt").read_text(), "arrived after stage")

    def test_cleanup_rejects_directory_outside_staging_root(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            graph = {"nodes": [{"id": "a", "data": {"mode": "generate"}}], "edges": []}
            staged = stage_outputs(graph, [{"node_id": "a", "kind": "text", "text": "value"}], area, "row")
            original = staged.temporary
            staged.temporary = root
            try:
                with self.assertRaises(ValueError):
                    cleanup_staged(staged)
                self.assertTrue(original.is_dir())
            finally:
                staged.temporary = original
                cleanup_staged(staged)


if __name__ == "__main__":
    unittest.main()
