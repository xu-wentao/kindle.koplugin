import contextlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock
from xml.etree import ElementTree
import zipfile


PYTHON_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PYTHON_DIR))

import kindle_helper  # Sets up kfxlib's vendored dependencies.
from kfxlib import YJ_Book
from kfxlib.ion import IS, IonStruct
from kfxlib.kfx_container import KfxContainer
from kfxlib.yj_container import YJFragment, YJFragmentList
from kfx_stream import StreamError
from kfx_stream.index import open_index
from kfx_stream.jxr import convert_jxr, native_decoder
from position_map import build_position_map


def struct(fields):
    return IonStruct((IS(key), value) for key, value in fields.items())


def make_reflow_kfx(path, *, second_layout="$323"):
    book = YJ_Book(str(path))
    names = {name: book.symtab.create_local_symbol(name) for name in (
        "c0", "c1", "s0", "s1", "l0", "l1", "a0",
    )}
    fragments = [
        YJFragment(book.symtab.create_import()),
        YJFragment(ftype="$270", value=struct({"$409": "fixture"})),
        YJFragment(ftype="$419", value=struct({})),
        YJFragment(ftype="$538", value=struct({
            "$169": [struct({"$170": [names["c0"], names["c1"]]})],
            "max_id": len(book.symtab.symbols),
        })),
        YJFragment(ftype="$266", fid=names["a0"], value=struct({
            "$180": names["a0"], "$183": struct({"$155": 202}),
        })),
    ]
    for i, (layout, text) in enumerate((("$323", "Next chapter"), (second_layout, "第二章"))):
        section, story, content = (names[f"{prefix}{i}"] for prefix in "csl")
        paragraph = struct({
            "$159": IS("$269"), "$155": 201 + i,
            "$145": struct({"name": content, "$403": 0}),
        })
        if i == 0:
            paragraph[IS("$179")] = names["a0"]
        fragments.extend([
            YJFragment(ftype="$260", fid=section, value=struct({
                "$174": section, "$141": [struct({
                    "$159": IS("$270"), "$156": IS(layout), "$176": story,
                })],
            })),
            YJFragment(ftype="$259", fid=story, value=struct({"$176": story, "$146": [paragraph]})),
            YJFragment(ftype="$145", fid=content, value=struct({"$146": [text]})),
        ])
    path.write_bytes(KfxContainer(book.symtab, fragments=YJFragmentList(fragments)).serialize())


class IndexedConversionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / "book.kfx"
        self.output = self.directory / "book.epub"
        self.db_path = self.directory / "book.positions.sqlite"

    def run_helper(self, source):
        args = types.SimpleNamespace(input=str(source), output=str(self.output), cache_dir="")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            kindle_helper.cmd_convert(args)
        self.assertEqual(0, exited.exception.code)
        result = json.loads(stdout.getvalue())
        result["_stderr"] = stderr.getvalue()
        return result

    def test_converts_sections_and_resolves_cross_chapter_link(self):
        make_reflow_kfx(self.source)
        with mock.patch.object(YJ_Book, "decode_book", side_effect=AssertionError("whole-book decode")):
            result = self.run_helper(self.source)
        self.assertTrue(result["ok"], result)
        self.assertIn("PROGRESS 1 2\n", result["_stderr"])
        self.assertIn("PROGRESS 2 2\n", result["_stderr"])

        position_map = build_position_map(self.output)
        first, second = position_map["fragments"]
        with zipfile.ZipFile(self.output) as epub:
            namespaces = {"x": "http://www.w3.org/1999/xhtml"}
            chapter1, chapter2 = (ElementTree.fromstring(epub.read(f["path"])) for f in (first, second))
            link = chapter1.find(".//x:a", namespaces)
            self.assertEqual("Next chapter", "".join(link.itertext()))
            href, _, target_id = link.get("href").partition("#")
            self.assertEqual(Path(second["path"]).name, href)
            if target_id:
                self.assertTrue(any(node.get("id") == target_id for node in chapter2.iter()))
            self.assertIn("第二章", "".join(chapter2.itertext()))

        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            positions = db.execute("SELECT fragment, eid, pid, text_length FROM anchors ORDER BY fragment").fetchall()
            self.assertEqual([(1, 201, 0, 12), (2, 202, 12, 3)], positions)
            self.assertEqual((1, 15, 2), db.execute("SELECT * FROM metadata").fetchone())

    def test_reads_compressed_cont_archive(self):
        make_reflow_kfx(self.source)
        archive_path = self.directory / "book.kfx-zip"
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(self.source, "nested/main.kfx")
        self.assertTrue(self.run_helper(archive_path)["ok"])
        self.assertTrue(self.db_path.is_file())

    def test_rejects_fixed_layout_without_publishing(self):
        make_reflow_kfx(self.source, second_layout="$325")
        result = self.run_helper(self.source)
        self.assertFalse(result["ok"])
        self.assertIn("fixed-layout", result["message"])
        self.assertFalse(self.output.exists())
        self.assertFalse(self.db_path.exists())

    def test_rejects_truncated_container_before_decoding(self):
        make_reflow_kfx(self.source)
        data = self.source.read_bytes()
        self.source.write_bytes(data[:-1])
        with self.assertRaisesRegex(StreamError, "entity outside container"):
            with open_index(YJ_Book(str(self.source)), self.directory):
                self.fail("truncated container passed indexing")

    def test_native_jpeg_xr_matches_kfxlib_or_falls_back(self):
        from kfxlib.resources import convert_jxr_to_jpeg_or_png

        if native_decoder() is None:
            self.skipTest("native JPEG XR decoder is unavailable")
        samples = sorted(Path("/tmp/kindle-jxr-samples").glob("*.jxr"))
        if not samples:
            self.skipTest("device JPEG XR samples are unavailable")

        def fail_native(data, resource_name, return_mime):
            raise AssertionError("supported JPEG XR did not use the native decoder")

        for sample in samples:
            data = sample.read_bytes()
            expected, expected_format = convert_jxr_to_jpeg_or_png(data, sample.name)
            encoded, image_format = convert_jxr(data, sample.name, False, fail_native)
            self.assertEqual(expected, encoded, sample.name)
            self.assertEqual(expected_format, image_format, sample.name)

        def fallback(data, resource_name, return_mime):
            return None, "fallback"

        with mock.patch.object(native_decoder(), "decode", side_effect=ValueError("unsupported")):
            encoded, image_format = convert_jxr(b"not-jxr", "bad.jxr", False, fallback)
        self.assertIsNone(encoded)
        self.assertEqual("fallback", image_format)

    def test_keeps_previous_outputs_when_map_generation_fails(self):
        make_reflow_kfx(self.source)
        self.output.write_bytes(b"old-epub")
        self.db_path.write_bytes(b"old-map")
        with mock.patch.object(kindle_helper, "write_position_db", side_effect=MemoryError):
            result = self.run_helper(self.source)
        self.assertFalse(result["ok"])
        self.assertEqual("MemoryError()", result["message"])
        self.assertEqual(b"old-epub", self.output.read_bytes())
        self.assertEqual(b"old-map", self.db_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
