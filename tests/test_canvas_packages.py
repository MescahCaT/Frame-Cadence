from base64 import b64decode, b64encode
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from frame_cadence.app import Application
from frame_cadence.canvas_packages import CanvasPackages
import test_canvas_generation as fixtures


class CanvasPackageTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app
        self.packages = CanvasPackages(self.app.store, self.app.canvases, self.app.tasks)

    def bundle(self, assets=True):
        image = self.fixture.imported("image", "reference.png")
        image["data"].update(image_mode="reference", title="Person", group="Input")
        target = self.fixture.generate("video", "h3-reference", "Animate", task_id="a" * 32,
                                       result_revision="b" * 64)
        canvas = self.fixture.canvas([image, target], [(image, target)])
        self.app.canvases.save(canvas)
        return canvas, target, self.packages.export({"id": canvas["id"], "include_assets": assets})

    def rewrite(self, bundle, mutate=None, additional=None):
        raw = b64decode(bundle["package"])
        with ZipFile(BytesIO(raw)) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        if mutate:
            document = json.loads(entries["workflow.json"])
            mutate(document)
            entries["workflow.json"] = json.dumps(document).encode()
        entries.update(additional or {})
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            for name, content in entries.items():
                archive.writestr(name, content)
        return {"package": b64encode(output.getvalue()).decode()}

    def test_portable_roundtrip_keeps_assets_roles_and_order_but_no_machine_state(self):
        original, target, bundle = self.bundle()
        before = self.app.canvases.load(original["id"])
        preview = self.packages.inspect(bundle)
        self.assertEqual(preview["node_count"], 2)
        self.assertEqual(preview["requirements"][0]["candidates"][0]["node"], self.fixture.media_node)
        with ZipFile(BytesIO(b64decode(bundle["package"]))) as archive:
            manifest = archive.read("workflow.json").decode()
        for secret in (self.fixture.media_node, "fixture-media-key", str(self.fixture.directory), "task_id", "result_revision"):
            self.assertNotIn(secret, manifest)
        imported = self.packages.import_package(bundle | {"mappings": {target["id"]: self.fixture.media_node}})
        self.assertNotEqual(imported["id"], original["id"])
        source, result = imported["graph"]["nodes"]
        self.assertNotEqual(source["id"], original["graph"]["nodes"][0]["id"])
        self.assertEqual(source["data"]["image_mode"], "reference")
        self.assertEqual(source["data"]["group"], "Input")
        self.assertTrue((self.app.tasks.reference_directory / source["data"]["file"]).is_file())
        self.assertEqual(result["data"]["input_order"], [source["id"]])
        self.assertFalse(result["data"].get("task_id"))
        self.assertEqual(result["data"]["node"], self.fixture.media_node)
        self.assertEqual(self.app.canvases.load(original["id"]), before)

    def test_template_export_without_assets_requires_upload_and_connection_mapping(self):
        original, _, bundle = self.bundle(False)
        preview = self.packages.inspect(bundle)
        self.assertEqual(preview["assets"], [])
        self.assertIn("补充参考素材", " ".join(preview["warnings"]))
        imported = self.packages.import_package(bundle)
        source, target = imported["graph"]["nodes"]
        self.assertNotIn("file", source["data"])
        self.assertEqual(target["data"]["node"], "")
        self.assertEqual(len(self.app.tasks.history()), 0)

    def test_bad_paths_duplicate_paths_versions_and_hashes_reject_without_writes(self):
        _, _, bundle = self.bundle()
        before = len(self.app.canvases.list())
        cases = [self.rewrite(bundle, additional={"../outside.txt": b"bad"}),
                 self.rewrite(bundle, lambda doc: doc.update(format_version=2)),
                 self.rewrite(bundle, lambda doc: doc["assets"][0].update(sha256="0" * 64)),
                 self.rewrite(bundle, lambda doc: doc["graph"]["nodes"][0]["data"].update(url="file:///secret"))]
        duplicate = BytesIO()
        with ZipFile(duplicate, "w") as archive:
            archive.writestr("workflow.json", b"{}")
            with self.assertWarns(UserWarning):
                archive.writestr("workflow.json", b"{}")
        cases.append({"package": b64encode(duplicate.getvalue()).decode()})
        for value in cases:
            with self.subTest(value=value["package"][:20]), self.assertRaises(ValueError):
                self.packages.import_package(value)
        self.assertEqual(len(self.app.canvases.list()), before)

    def test_missing_asset_or_invalid_mapping_leaves_no_new_canvas(self):
        _, target, bundle = self.bundle()
        count = len(self.app.canvases.list())
        with self.assertRaises(ValueError):
            self.packages.import_package(bundle | {"mappings": {target["id"]: self.fixture.text_node}})
        bad = self.rewrite(bundle, lambda doc: doc["graph"]["nodes"][0]["data"].update(file="0" * 64 + ".png"))
        with self.assertRaises(ValueError):
            self.packages.inspect(bad)
        self.assertEqual(len(self.app.canvases.list()), count)

    def test_decompression_total_limit_and_unknown_parameter_are_rejected(self):
        _, _, bundle = self.bundle()
        with patch("frame_cadence.canvas_packages.MAX_PACKAGE", 100):
            with self.assertRaises(ValueError):
                self.packages._decode(b64decode(bundle["package"]))
        bad = self.rewrite(bundle, lambda doc: doc["graph"]["nodes"][1]["data"]["params"].update(api_key="bad"))
        with self.assertRaises(ValueError):
            self.packages.inspect(bad)

    def test_all_builtin_templates_and_user_template_create_independent_instances(self):
        listing = self.packages.templates()["items"]
        self.assertEqual(len(listing), 4)
        for template in listing:
            with self.subTest(template=template["id"]):
                first = self.packages.create_template({"template_id": template["id"]})
                second = self.packages.create_template({"template_id": template["id"]})
                self.assertNotEqual(first["id"], second["id"])
                self.assertTrue(all(not node["data"].get("task_id") for node in first["graph"]["nodes"]))
        topic = self.packages.create_template({"template_id": "topic-image"})
        self.assertEqual([node["type"] for node in topic["graph"]["nodes"]], ["text", "text", "image"])
        saved = self.packages.save_template({"id": topic["id"], "description": "Team example"})
        self.assertEqual(saved["source"], "user")
        created = self.packages.create_template({"template_id": saved["id"]})
        self.assertEqual(len(created["graph"]["nodes"]), 3)
        self.assertEqual(len(self.app.tasks.history()), 0)

    def test_explicit_versions_autosave_and_restore_preserve_current_before_reverting(self):
        card = self.fixture.card("text", "First", mode="input")
        canvas = self.fixture.canvas([card])
        saved = self.app.canvases.save(canvas)
        initial = self.packages.versions({"id": saved["id"]})["items"][0]["version"]
        current = self.app.canvases.load(saved["id"])
        current["graph"]["nodes"][0]["data"]["text"] = "Autosaved"
        self.app.canvases.save(current | {"checkpoint": False})
        self.assertEqual(len(self.packages.versions({"id": saved["id"]})["items"]), 1)
        latest = self.app.canvases.load(saved["id"])
        detail = self.packages.versions({"id": saved["id"], "version": initial})
        self.assertEqual(detail["diff"]["changed_nodes"], 1)
        restored = self.packages.restore({"id": saved["id"], "revision": latest["revision"], "version": initial})
        self.assertEqual(restored["graph"]["nodes"][0]["data"]["text"], "First")
        versions = self.packages.versions({"id": saved["id"]})["items"]
        self.assertEqual(len(versions), 3)
        self.assertEqual(self.packages.versions({"id": saved["id"], "version": versions[1]["version"]})
                         ["graph"]["nodes"][0]["data"]["text"], "Autosaved")

    def test_restore_conflicts_active_tasks_and_foreign_versions_are_rejected(self):
        card = self.fixture.generate("text", "openai-chat")
        canvas = self.fixture.canvas([card])
        self.app.canvases.save(canvas)
        first = self.packages.versions({"id": canvas["id"]})["items"][0]["version"]
        current = self.app.canvases.load(canvas["id"])
        with self.assertRaises(ValueError):
            self.packages.restore({"id": canvas["id"], "revision": 0, "version": first})
        run = self.fixture.run_card(current, card)
        active = self.app.canvases.load(canvas["id"])
        with self.assertRaises(ValueError):
            self.packages.restore({"id": canvas["id"], "revision": active["revision"], "version": first})
        self.app.tasks.update(run["task_id"], "done")
        restored = self.packages.restore({"id": canvas["id"], "revision": active["revision"], "version": first})
        self.assertFalse(restored["graph"]["nodes"][0]["data"].get("task_id"))
        with self.assertRaises(ValueError):
            self.packages.restore({"id": canvas["id"], "revision": restored["revision"], "version": 999999})

    def test_retention_is_bounded_and_checkpoint_flag_validated(self):
        card = self.fixture.card("text", "0", mode="input")
        canvas = self.fixture.canvas([card])
        self.app.canvases.save(canvas)
        for index in range(35):
            current = self.app.canvases.load(canvas["id"])
            current["graph"]["nodes"][0]["data"]["text"] = str(index + 1)
            self.app.canvases.save(current)
        self.assertEqual(len(self.packages.versions({"id": canvas["id"]})["items"]), 30)
        with self.assertRaises(ValueError):
            self.app.canvases.save(self.app.canvases.load(canvas["id"]) | {"checkpoint": "false"})

    def test_version_migration_preserves_history_and_backfills_each_missing_canvas(self):
        first = self.fixture.canvas([self.fixture.card("text", "First", mode="input")])
        second = self.fixture.canvas([self.fixture.card("text", "Second", mode="input")])
        self.app.canvases.save(first)
        self.app.canvases.save(second)
        updated = self.app.canvases.load(first["id"])
        updated["graph"]["nodes"][0]["data"]["text"] = "Updated"
        self.app.canvases.save(updated)
        with self.app.store.session() as db:
            db.execute("DELETE FROM canvas_versions WHERE canvas_id=?", (second["id"],))
            db.execute("PRAGMA user_version=6")
        reopened = Application(self.fixture.directory, credentials=self.fixture.credentials)
        with reopened.store.session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM canvas_versions WHERE canvas_id=?",
                                        (first["id"],)).fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM canvas_versions WHERE canvas_id=?",
                                        (second["id"],)).fetchone()[0], 1)

    def test_version_limit_preserves_settings_trims_and_applies_to_new_checkpoints(self):
        card = self.fixture.card("text", "First", mode="input")
        canvas = self.fixture.canvas([card])
        self.app.canvases.save(canvas)
        for index in range(4):
            current = self.app.canvases.load(canvas["id"])
            current["graph"]["nodes"][0]["data"]["text"] = str(index)
            self.app.canvases.save(current)
        settings = self.app.catalog.get_settings()
        self.assertEqual(self.packages.set_version_limit({"limit": 2}), {"limit": 2})
        actual = self.app.catalog.get_settings()
        for key, value in settings.items():
            if key != "canvas_version_limit":
                self.assertEqual(actual[key], value)
        self.assertEqual(self.packages.versions({"id": canvas["id"]})["limit"], 2)
        self.assertEqual(len(self.packages.versions({"id": canvas["id"]})["items"]), 2)
        current = self.app.canvases.load(canvas["id"])
        current["graph"]["nodes"][0]["data"]["text"] = "More"
        self.app.canvases.save(current)
        self.assertEqual(len(self.packages.versions({"id": canvas["id"]})["items"]), 2)
        for invalid in (0, 101, True, "2"):
            with self.assertRaises(ValueError):
                self.packages.set_version_limit({"limit": invalid})
