from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from frame_cadence.app import Application
from frame_cadence.config import DEFAULT_THEME
from frame_cadence.store import encode
from test_workflow import Credentials


class ThemeTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.app = Application(self.directory, credentials=Credentials())

    def test_default_and_saved_theme_survive_reopen(self):
        settings = self.app.catalog.get_settings()
        self.assertEqual(settings["theme"], DEFAULT_THEME)
        theme = {**DEFAULT_THEME, "canvas": "#ABCDEF", "accent": "#123456"}
        saved = self.app.catalog.save_settings({**settings, "theme": theme})
        self.assertEqual(saved["theme"], {key: value.lower() for key, value in theme.items()})
        reopened = Application(self.directory, credentials=Credentials())
        self.assertEqual(reopened.catalog.get_settings(), saved)

    def test_invalid_themes_leave_saved_settings_unchanged(self):
        settings = self.app.catalog.get_settings()
        self.app.catalog.save_settings(settings)
        invalid = [None, "dark", {}, {**DEFAULT_THEME, "extra": "#123456"}]
        for value in ("#fff", "red", "#12345g", "#12345678", 123, "#123456; color:red"):
            invalid.append({**DEFAULT_THEME, "canvas": value})
        for theme in invalid:
            with self.subTest(theme=theme), self.assertRaises(ValueError):
                self.app.catalog.save_settings({**settings, "theme": theme})
            self.assertEqual(self.app.catalog.get_settings(), settings)

    def test_old_client_save_preserves_theme(self):
        settings = deepcopy(self.app.catalog.get_settings())
        settings["theme"]["surface"] = "#334455"
        self.app.catalog.save_settings(settings)
        legacy = {key: value for key, value in settings.items() if key != "theme"}
        legacy["text_concurrency"] = 3
        saved = self.app.catalog.save_settings(legacy)
        self.assertEqual(saved["theme"], settings["theme"])
        self.assertEqual(saved["text_concurrency"], 3)

    def test_saved_five_color_theme_keeps_values_and_adds_node_defaults(self):
        original = {key: "#123456" for key in ("canvas", "surface", "accent", "user_bubble", "assistant_text")}
        with self.app.store.session() as db:
            db.execute("INSERT INTO settings VALUES (1,?)", (encode({"theme": original}),))
        theme = self.app.catalog.get_settings()["theme"]
        self.assertEqual(theme, DEFAULT_THEME | original)
        self.assertEqual(len(theme), 8)


if __name__ == "__main__":
    unittest.main()
