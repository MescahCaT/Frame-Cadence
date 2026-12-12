from copy import deepcopy
import csv
from http.client import IncompleteRead
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from frame_cadence import workflow_import as importer


SCHEMA = [{"name": "prompt", "kind": "text", "required": True},
          {"name": "image", "kind": "image", "required": False}]


def xlsx(rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class WorkflowImportTests(unittest.TestCase):
    def template_headers(self, schema, format):
        _, content = importer.make_template(schema, format)
        if format == "txt":
            return next(csv.reader(StringIO(content.decode("utf-8-sig")), delimiter="|"))
        workbook = load_workbook(BytesIO(content), read_only=True)
        try:
            return list(next(workbook.active.values))
        finally:
            workbook.close()

    def parse_values(self, schema, headers, format):
        rows = [headers, [*[str(index) for index in range(len(schema))], r"D:\out"]]
        if format == "xlsx":
            content = xlsx(rows)
        else:
            stream = StringIO(newline="")
            csv.writer(stream, delimiter="|").writerows(rows)
            content = stream.getvalue().encode("utf-8-sig")
        return importer.parse_table(content, "rows." + format, schema)[0]["inputs"]

    def test_display_headers_and_legacy_headers_map_to_stable_names(self):
        schema = [{"name": "input_ab12", "label": " 创作灵感 ", "kind": "text"},
                  {"name": "reference", "label": "参考图片", "kind": "image"}]
        for format in ("txt", "xlsx"):
            with self.subTest(format=format):
                headers = self.template_headers(schema, format)
                self.assertEqual(headers, ["创作灵感", "参考图片", "output-install"])
                self.assertEqual(self.parse_values(schema, headers, format), {"input_ab12": "0", "reference": "1"})
                self.assertEqual(self.parse_values(schema, ["reference", "input_ab12", "output-install"], format),
                                 {"reference": "0", "input_ab12": "1"})

    def test_duplicate_reserved_and_field_id_labels_are_disambiguated(self):
        schema = [{"name": "a", "label": "同名"}, {"name": "b", "label": "同名"},
                  {"name": "c", "label": "output-install"}, {"name": "d", "label": "a"}]
        expected = ["同名 [a]", "同名 [b]", "output-install [c]", "a [d]", "output-install"]
        for format in ("txt", "xlsx"):
            with self.subTest(format=format):
                self.assertEqual(self.template_headers(schema, format), expected)
                self.assertEqual(self.parse_values(schema, expected, format), dict(zip("abcd", map(str, range(4)))))
                self.assertEqual(self.parse_values(schema, [*"abcd", "output-install"], format),
                                 dict(zip("abcd", map(str, range(4)))))

    def test_generated_header_collision_falls_back_without_stealing_raw_name(self):
        schema = [{"name": "a", "label": "同名"}, {"name": "b", "label": "同名"},
                  {"name": "c", "label": "同名 [a]"}]
        for format in ("txt", "xlsx"):
            headers = self.template_headers(schema, format)
            self.assertEqual(headers, ["a", "同名 [b]", "c", "output-install"])
            self.assertEqual(self.parse_values(schema, headers, format), {"a": "0", "b": "1", "c": "2"})

    def test_alias_and_raw_duplicate_columns_are_rejected(self):
        schema = [{"name": "a", "label": "甲"}, {"name": "b", "label": "乙"}]
        for format in ("txt", "xlsx"):
            with self.subTest(format=format), self.assertRaises(importer.ImportError):
                self.parse_values(schema, ["甲", "a", "output-install"], format)

    def test_blank_label_fallback_and_raw_headers_survive_label_changes(self):
        schema = [{"name": " a ", "label": "  "}, {"name": "b", "label": "旧名"}]
        for format in ("txt", "xlsx"):
            self.assertEqual(self.template_headers(schema, format), ["a", "旧名", "output-install"])
            schema[1]["label"] = "新名"
            self.assertEqual(self.parse_values(schema, ["a", "b", "output-install"], format), {"a": "0", "b": "1"})
            schema[1]["label"] = "旧名"

    def test_pipe_bom_quotes_multiline_and_only_output_inheritance(self):
        text = '\ufeffprompt|image|output-install\r\n"one|two\nthree"|pic.png|D:\\output\r\nnext||\r\n'
        rows = importer.parse_table(text.encode("utf-8"), "rows.txt", SCHEMA)
        self.assertEqual(rows[0]["inputs"]["prompt"], "one|two\nthree")
        self.assertEqual(rows[1]["inputs"]["image"], "")
        self.assertEqual([row["output_directory"] for row in rows], [r"D:\output"] * 2)
        self.assertEqual(rows[1]["line"], 4)

    def test_required_inputs_headers_and_first_output_are_validated(self):
        for text in ("prompt|image|output-install\nx||\ny||D:\\out",
                     "prompt|image|output-install\nx||D:\\out\n|pic.png|",
                     "prompt|prompt|output-install\nx||D:\\out",
                     "image|prompt|extra|output-install\nx|y||D:\\out"):
            with self.subTest(text=text), self.assertRaises(importer.ImportError):
                importer.parse_table(text, "input.txt", SCHEMA)
        row = importer.parse_table("image|prompt|output-install\n|0|D:\\out", "input.txt", SCHEMA)[0]
        self.assertEqual(row["inputs"], {"image": "", "prompt": "0"})
        for path in ("relative", r"D:\out\..\other", r"D:\out:stream", r"D:\NUL", "D:\\end.", "D:\\a\x00b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                importer.output_path(path)

    def test_optional_inputs_do_not_inherit(self):
        schema = [{"name": "prompt", "kind": "text"}]
        values = [["prompt", "output-install"], ["first", r"D:\out"], ["", r"D:\second"]]
        for format in ("txt", "xlsx"):
            content = xlsx(values) if format == "xlsx" else "\n".join("|".join(row) for row in values)
            with self.subTest(format=format):
                rows = importer.parse_table(content, "rows." + format, schema)
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[1]["inputs"]["prompt"], "")
                self.assertEqual(rows[1]["output_directory"], r"D:\second")

    def test_blank_rows_preserve_line_numbers_and_output_inheritance(self):
        values = [["prompt", "image", "output-install"], [" ", "\t", " "],
                  ["first", "", r"D:\out"], ["", "", ""], [" \t", " ", "\t"],
                  ["second", "", ""], ["", "", ""]]
        for format in ("txt", "xlsx"):
            content = xlsx(values) if format == "xlsx" else "\n".join("|".join(row) for row in values)
            with self.subTest(format=format):
                rows = importer.parse_table(content, "rows." + format, SCHEMA)
                self.assertEqual([row["line"] for row in rows], [3, 6])
                self.assertEqual([row["inputs"]["prompt"] for row in rows], ["first", "second"])
                self.assertEqual([row["output_directory"] for row in rows], [r"D:\out"] * 2)

    def test_xlsx_styled_empty_rows_do_not_create_tasks(self):
        workbook = Workbook()
        workbook.active.append(["prompt", "image", "output-install"])
        for index in range(5):
            workbook.active.append([str(index), None, r"D:\out" if index == 0 else None])
        workbook.active["A24"].fill = PatternFill(fill_type="solid", fgColor="FFFF00")
        content = BytesIO()
        workbook.save(content)
        workbook.close()
        rows = importer.parse_table(content.getvalue(), "rows.xlsx", SCHEMA)
        self.assertEqual(len(rows), 5)
        self.assertEqual([row["line"] for row in rows], list(range(2, 7)))

    def test_xlsx_first_sheet_numeric_values_and_formula_coordinates(self):
        content = xlsx([["prompt", "image", "output-install"], [0, None, r"D:\out"], [False, None, None]])
        rows = importer.parse_table(content, "rows.xlsx", SCHEMA)
        self.assertEqual(rows[0]["inputs"]["prompt"], "0")
        self.assertEqual(rows[1]["inputs"]["prompt"], "False")
        content = xlsx([["prompt", "image", "output-install"], ["=1+1", None, r"D:\out"]])
        with self.assertRaises(importer.ImportError) as error:
            importer.parse_table(content, "rows.xlsx", SCHEMA)
        self.assertEqual((error.exception.issues[0]["line"], error.exception.issues[0]["column"]), (2, "1"))

    def test_templates_and_limits(self):
        for extension in ("txt", "xlsx"):
            name, content = importer.make_template(SCHEMA, extension)
            self.assertTrue(name.endswith("." + extension))
            if extension == "txt":
                self.assertEqual(content.decode("utf-8-sig").strip(), "prompt|image|output-install")
            else:
                workbook = load_workbook(BytesIO(content), read_only=True)
                self.assertEqual(next(workbook.active.values), ("prompt", "image", "output-install"))
                workbook.close()
        with patch.object(importer, "MAX_ROWS", 1), self.assertRaisesRegex(ValueError, "1000"):
            importer.parse_table("prompt|image|output-install\na||D:\\out\nb||", "rows.txt", SCHEMA)
        with patch.object(importer, "MAX_TABLE_BYTES", 2), self.assertRaisesRegex(ValueError, "18 MiB"):
            importer.parse_table(b"large", "rows.txt", SCHEMA)
        with self.assertRaises(ValueError):
            importer.parse_table(b"x", "rows.xls", SCHEMA)

    def test_local_media_frozen_once_and_original_rows_unchanged(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            (root / "a.png").write_bytes(b"image fixture")
            rows = importer.parse_table("prompt|image|output-install\nx|a.png|D:\\out\ny|a.png|", "rows.txt", SCHEMA, str(root))
            previous = deepcopy(rows)
            frozen = importer.freeze_inputs(rows, SCHEMA, root / "refs")
            self.assertEqual(rows, previous)
            self.assertEqual(frozen[0]["inputs"]["image"], frozen[1]["inputs"]["image"])
            self.assertNotIn("media_root", frozen[0])
            media = frozen[0]["inputs"]["image"]
            self.assertEqual((root / "refs" / media["file"]).read_bytes(), b"image fixture")
            self.assertEqual(len(list((root / "refs").iterdir())), 1)
            rows[0]["inputs"]["image"] = "../outside.png"
            with self.assertRaises(importer.ImportError):
                importer.freeze_inputs(rows, SCHEMA, root / "refs")

    def test_private_url_rejected_before_connect(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"):
            with self.subTest(address=address), patch.object(importer.socket, "getaddrinfo", return_value=[(2, 1, 6, "", (address, 80))]), \
                 patch.object(importer, "HTTPConnection") as connection, self.assertRaisesRegex(ValueError, "内网"):
                importer._download("http://media.test/a.png", "image")
            connection.assert_not_called()

    def test_public_download_pins_address_and_rejects_redirect_and_wrong_kind(self):
        response = Mock(status=200)
        response.getheader.side_effect = lambda key, default=None: {"Content-Length": "3", "Content-Type": "image/png"}.get(key, default)
        response.read.return_value = b"png"
        connection = Mock()
        connection.getresponse.return_value = response
        with patch.object(importer.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 80))]), \
             patch.object(importer, "HTTPConnection", return_value=connection) as factory:
            self.assertEqual(importer._download("http://media.test/a.png", "image"), (b"png", "png", "a.png"))
            factory.assert_called_with("8.8.8.8", 80, timeout=30)
            self.assertEqual(connection.request.call_args.kwargs["headers"]["Host"], "media.test:80")
            with self.assertRaises(ValueError):
                importer._download("http://media.test/a.png", "video")
            response.status = 302
            with self.assertRaisesRegex(ValueError, "重定向"):
                importer._download("http://media.test/a.png", "image")
            response.status = 200
            response.read.side_effect = IncompleteRead(b"p", 2)
            with self.assertRaisesRegex(ValueError, "响应不完整"):
                importer._download("http://media.test/a.png", "image")

    def test_xlsx_archive_and_entity_limits(self):
        content = xlsx([["prompt", "image", "output-install"], ["x", None, r"D:\out"]])
        with patch.object(importer, "MAX_UNPACKED_BYTES", 1), self.assertRaisesRegex(ValueError, "解压"):
            importer.parse_table(content, "rows.xlsx", SCHEMA)
        source, target = BytesIO(content), BytesIO()
        with ZipFile(source) as original, ZipFile(target, "w") as changed:
            for item in original.infolist():
                data = original.read(item)
                if item.filename == "xl/worksheets/sheet1.xml":
                    data = b'<!DOCTYPE x [<!ENTITY y "bad">]>' + data
                changed.writestr(item, data)
        with self.assertRaisesRegex(ValueError, "实体"):
            importer.parse_table(target.getvalue(), "rows.xlsx", SCHEMA)

    def test_shared_freeze_cache_reuses_original_bytes_across_rows(self):
        with TemporaryDirectory() as area:
            root = Path(area)
            media = root / "image.png"
            media.write_bytes(b"first")
            rows = importer.parse_table("prompt|image|output-install\nx|image.png|D:\\out\ny|image.png|", "rows.txt", SCHEMA, str(root))
            cache = {}
            first = importer.freeze_inputs(rows[:1], SCHEMA, root / "refs", cache=cache)
            media.write_bytes(b"second")
            second = importer.freeze_inputs(rows[1:], SCHEMA, root / "refs", cache=cache)
            self.assertEqual(first[0]["inputs"]["image"], second[0]["inputs"]["image"])


if __name__ == "__main__":
    unittest.main()
