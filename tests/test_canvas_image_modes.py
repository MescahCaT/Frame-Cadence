from base64 import b64encode
from copy import deepcopy
import unittest
from unittest.mock import Mock

from frame_cadence.canvas_inputs import upstream_inputs
from frame_cadence.config import MODEL_BY_ID
from frame_cadence.new_providers import ArkProvider
from frame_cadence.references import normalize_references, reference_params
import test_canvas_generation as canvas_tests
import test_workflows as workflow_tests


class CanvasImageModeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = canvas_tests.CanvasGenerationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def image_pair(self):
        first = self.fixture.imported("image", "first.png")
        last = self.fixture.imported("image", "last.jpg")
        first["data"].update(image_mode="first_last_frame",
                             end_file=last["data"]["file"], end_name="last.jpg")
        return first

    def test_modes_and_tail_survive_save_and_invalid_mode_is_rejected(self):
        image = self.image_pair()
        canvas = self.fixture.canvas([image])
        self.fixture.app.canvases.save(canvas)
        saved = self.fixture.app.canvases.load(canvas["id"])["graph"]["nodes"][0]["data"]
        for key in ("image_mode", "file", "name", "end_file", "end_name"):
            self.assertEqual(saved[key], image["data"][key])
        image["data"]["image_mode"] = "invalid"
        with self.assertRaises(ValueError):
            self.fixture.app.canvases.graph(canvas["graph"])

    def test_video_modes_set_attachment_roles_prompt_and_order(self):
        fixture = self.fixture
        for mode, roles, words in (
            ("reference", ["reference_image"], ["人物形象参考"]),
            ("first_frame", ["first_frame"], ["首帧"]),
            ("first_last_frame", ["first_frame", "last_frame"], ["首帧", "尾帧"]),
        ):
            with self.subTest(mode=mode):
                image = self.image_pair()
                image["data"]["image_mode"] = mode
                target = fixture.generate("video", "h3-reference", "Animate")
                graph = fixture.canvas([image, target], [(image, target)])
                result = fixture.run_card(graph, target)
                snapshot = fixture.app.tasks.attempt(result["task_id"])["snapshot"]
                references = snapshot["references"]
                self.assertEqual([item["role"] for item in references], roles)
                self.assertEqual(references[0]["file"], image["data"]["file"])
                if len(roles) == 2:
                    self.assertEqual(references[1]["file"], image["data"]["end_file"])
                prompt = snapshot["params"]["prompt"]
                for word in ["图片附件 1", "仅使用本次上传", "严禁使用历史图片", *words]:
                    self.assertIn(word, prompt)
                if len(roles) == 2:
                    self.assertIn("图片附件 2", prompt)

    def test_missing_tail_and_single_image_model_refuse_enqueue(self):
        fixture = self.fixture
        image = self.image_pair()
        target = fixture.generate("video", "h3-reference")
        graph = fixture.canvas([image, target], [(image, target)])
        image["data"].pop("end_file")
        with self.assertRaises(ValueError):
            fixture.run_card(graph, target)
        self.assertIsNone(fixture.app.tasks.claim())
        image = self.image_pair()
        target = fixture.generate("video", "h3-image")
        with self.assertRaises(ValueError):
            fixture.run_card(fixture.canvas([image, target], [(image, target)]), target)
        self.assertIsNone(fixture.app.tasks.claim())
        image["data"]["image_mode"] = "reference"
        with self.assertRaisesRegex(ValueError, "仅支持首帧"):
            fixture.run_card(fixture.canvas([image, target], [(image, target)]), target)
        self.assertIsNone(fixture.app.tasks.claim())

    def test_nonvideo_target_keeps_both_images_without_video_instructions(self):
        fixture = self.fixture
        image = self.image_pair()
        target = fixture.generate("image", "flux", "Draw")
        graph = fixture.app.canvases.graph(fixture.canvas([image, target], [(image, target)])["graph"])
        prompt, references = upstream_inputs(graph, graph["nodes"][1], fixture.app.tasks)
        self.assertEqual(prompt, "Draw")
        self.assertEqual([item["file"] for item in references],
                         [image["data"]["file"], image["data"]["end_file"]])
        self.assertTrue(all("role" not in item for item in references))

    def test_ark_payload_honors_explicit_roles_and_legacy_inference(self):
        model = MODEL_BY_ID["ark-video"]
        for roles in (["reference_image"], ["first_frame", "last_frame"], [None]):
            with self.subTest(roles=roles):
                items = [{"kind": "image", "url": f"https://img.test/{index}.png",
                          **({"role": role} if role else {})} for index, role in enumerate(roles)]
                normalized = normalize_references(self.fixture.app.tasks.reference_directory, items, model)
                self.assertEqual(normalized, items)
                params = reference_params(self.fixture.app.tasks.reference_directory, normalized, model)
                self.assertEqual(params, {"images": [item["url"] for item in items]})
                adapter = ArkProvider({}, self.fixture.directory)
                adapter.request = Mock(return_value={"id": "fixture-task"})
                adapter.submit({"node": {}, "endpoint": "seedance", "references": normalized,
                                "params": {"prompt": "Animate", **params}}, "fixture-id")
                payload = adapter.request.call_args.args[2]
                self.assertEqual([item["role"] for item in payload["content"][1:]],
                                 [role or "first_frame" for role in roles])
        with self.assertRaises(ValueError):
            normalize_references(self.fixture.app.tasks.reference_directory,
                                 [{"kind": "image", "url": "https://img.test/a.png", "role": "invalid"}], model)


class WorkflowImageModeTests(unittest.TestCase):
    def test_pair_schema_resolution_and_field_collision(self):
        fixture = workflow_tests.WorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        image = fixture.image_node("frames")
        image["data"]["image_mode"] = "first_last_frame"
        output = fixture.generate("Animate")
        canvas = fixture.canvas([image, output], [(image, output)])
        saved, workflow = fixture.save_workflow(canvas)
        graph = fixture.app.canvases.load(saved["id"])["graph"]
        self.assertEqual([item["name"] for item in workflow["inputs"]], ["frames", "frames_end"])
        self.assertTrue(all(item["kind"] == "image" for item in workflow["inputs"]))
        resolved = fixture.app.workflows._resolve_inputs(deepcopy(graph), {
            "frames": {"url": "https://img.test/first.png"},
            "frames_end": {"data_url": "data:image/png;base64," + b64encode(b"last image").decode()},
        })
        data = resolved["nodes"][0]["data"]
        self.assertEqual(data["url"], "https://img.test/first.png")
        self.assertEqual((fixture.app.tasks.reference_directory / data["end_file"]).read_bytes(), b"last image")
        refreshed = fixture.app.workflows._resolve_inputs(resolved, {
            "frames": {"url": "https://img.test/new-first.png"},
            "frames_end": {"url": "https://img.test/new-last.png"},
        })["nodes"][0]["data"]
        self.assertEqual(refreshed["end_url"], "https://img.test/new-last.png")
        self.assertNotIn("end_file", refreshed)
        collision = fixture.image_node("frames_end")
        canvas["graph"]["nodes"].append(collision)
        with self.assertRaises(ValueError):
            fixture.app.canvases.graph(canvas["graph"])


if __name__ == "__main__":
    unittest.main()
