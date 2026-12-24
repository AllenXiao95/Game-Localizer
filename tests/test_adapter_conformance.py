"""Shared offline adapter contract, Refs #35. All fixtures here are synthetic."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import polib

from localizer.adapters.resources import build_adapter


def adapter(kind, root, **options):
    return build_adapter(kind, project_id="harbor", source_root=root, source_locale="en-US",
                         target_locale="zh-Hans", options=options)


def fixture(directory, fmt, *, duplicate=False, revised=False):
    path = directory / ("menu." + fmt)
    first = "Restart" if revised else "Play"
    if fmt in ("po", "mo"):
        entries = polib.POFile()
        entries.metadata = {"Content-Type": "text/plain; charset=UTF-8"}
        for context, source, target in (("menu", first, "开始"), ("dialog", "Play", "播放"),
                                         ("debug", "Exit", "退出")):
            entries.append(polib.POEntry(msgctxt=context, msgid=source, msgstr=target))
        if duplicate:
            entries.append(polib.POEntry(msgctxt="menu", msgid=first, msgstr="冲突"))
        if fmt == "mo":
            entries.save_as_mofile(str(path))
        else:
            entries.save(str(path))
        return "gettext", path
    if fmt == "json":
        rows = [
            {"key": "start", "original": first, "translation": "开始", "stage": 3, "score": 17},
            {"key": "exit", "original": "Exit", "translation": None, "id": 54},
            {"key": "debug", "original": "Debug", "context": "leave unchanged"},
        ]
        if duplicate:
            rows.append(dict(rows[0]))
        path.write_text(json.dumps(rows), encoding="utf-8")
        return "paratranz_json", path
    text = (f'l_english:\r\n # preserve this\r\n START:0\t"{first}" # tail\r\n\r\n'
            ' EXIT: "Exit"\r\n DEBUG:1 "Debug"\r\n')
    if duplicate:
        text += ' START:1 "Collision"\r\n'
    path.write_bytes(text.encode("utf-8-sig"))
    return "paradox_yml", path


class ResourceContract(unittest.TestCase):
    formats = ("po", "mo", "json", "yml")

    def verify(self, root, fmt):
        kind, path = fixture(root, fmt)
        original = path.read_bytes()
        reader = adapter(kind, root)
        self.assertGreater(reader.probe(path), 0)
        self.assertEqual(path.name, reader.scan(path).relative_path)
        units = reader.extract(path)
        self.assertEqual(3, len({u.stable_identity for u in units}))
        self.assertEqual(units, reader.extract(path))
        chosen = next(u for u in units if u.source_text == "Play" and u.context != "dialog")
        skip = next(u for u in units if u.logical_key.lower().startswith("debug"))
        before = {u.logical_key: u for u in units}
        self.assertNotEqual(skip.logical_key, chosen.logical_key)

        for mutation in (False, True):
            dest = root / ("partial" if mutation else "noop") / path.name
            # Production filtering removes the skipped unit from the render set.
            batch = tuple(replace(u, translation="启动") if mutation and u == chosen else u
                          for u in units if not (mutation and u == skip))
            output = reader.render(batch, path, dest)
            self.assertTrue(output.validation.valid, output.validation.errors)
            self.assertTrue(reader.validate(dest).valid)
            self.assertEqual(original, path.read_bytes())
            localized = adapter(kind, dest.parent)
            after = {u.logical_key: u for u in localized.extract(dest)}
            self.assertEqual(before.keys(), after.keys())
            for key, source in before.items():
                result = after[key]
                self.assertEqual(source.stable_identity, result.stable_identity)
                self.assertEqual(source.context, result.context)
                changed = mutation and source == chosen
                if fmt == "yml":
                    self.assertEqual("启动" if changed else source.source_text, result.source_text)
                else:
                    self.assertEqual(source.source_text, result.source_text)
                    self.assertEqual("启动" if changed else source.translation, result.translation)
            if fmt == "json":
                expected = json.loads(original)
                if mutation:
                    expected[0]["translation"] = "启动"
                self.assertEqual(expected, json.loads(dest.read_bytes()))
            elif fmt == "yml":
                expected = original.replace(b"l_english:", b"l_simp_chinese:")
                if mutation:
                    expected = expected.replace(b"Play", "启动".encode())
                self.assertEqual(expected, dest.read_bytes())
        with self.assertRaisesRegex(ValueError, "duplicate"):
            reader.render((chosen, chosen), path, root / "bad" / path.name)
        self.assertFalse((root / "bad" / path.name).exists())

    def test_semantic_roundtrip_and_one_mutation_preserve_filtered_payloads(self):
        for fmt in self.formats:
            with self.subTest(fmt=fmt), TemporaryDirectory() as folder:
                self.verify(Path(folder), fmt)

    def test_keyed_gettext_full_and_sparse_updates_preserve_unset_forms(self):
        for fmt in ("po", "mo"):
            with self.subTest(fmt=fmt), TemporaryDirectory() as folder:
                root = Path(folder)
                path = root / ("catalog." + fmt)
                catalog = polib.POFile()
                catalog.metadata = {"Content-Type": "text/plain; charset=UTF-8",
                                    "Plural-Forms": "nplurals=2; plural=(n != 1);"}
                catalog.append(polib.POEntry(msgctxt="verb", msgid="open", msgstr="Launch"))
                catalog.append(polib.POEntry(msgctxt="state", msgid="open", msgstr="Available"))
                catalog.append(polib.POEntry(msgid="slot", msgid_plural="slots",
                                             msgstr_plural={0: "One slot", 1: "Several slots"}))
                (catalog.save if fmt == "po" else catalog.save_as_mofile)(str(path))
                original = path.read_bytes()
                reader = adapter("gettext", root, layout="keyed_source")
                units = reader.extract(path)
                self.assertEqual(4, len(units))
                expected = {u.stable_identity: u.source_text for u in units}
                self.assertEqual({"Launch", "Available", "One slot", "Several slots"}, set(expected.values()))
                for change in (None, "Launch", "Several slots"):
                    for sparse in (False, True):
                        with self.subTest(change=change, sparse=sparse):
                            batch = [replace(u, translation="更新") if u.source_text == change else u
                                     for u in units if not sparse or u.source_text == change]
                            target = root / "out" / path.name
                            self.assertTrue(reader.render(batch, path, target).validation.valid)
                            after = adapter("gettext", target.parent, layout="keyed_source").extract(target)
                            self.assertEqual({k: "更新" if v == change else v for k, v in expected.items()},
                                             {u.stable_identity: u.source_text for u in after})
                            self.assertEqual(original, path.read_bytes())

                # A caller can still explicitly clear a field, independently of the unset state.
                for layout in ("standard", "keyed_source"):
                    writer = adapter("gettext", root, layout=layout)
                    batch = [replace(u, translation="") if u.context == "verb" or u.plural_index == 1 else u
                             for u in writer.extract(path)]
                    dest = root / layout / path.name
                    writer.render(batch, path, dest)
                    saved = (polib.pofile if fmt == "po" else polib.mofile)(str(dest))
                    self.assertEqual({"verb": "", "state": "Available"},
                                     {e.msgctxt: e.msgstr for e in saved if e.msgctxt})
                    plural = next(e for e in saved if e.msgid_plural)
                    self.assertEqual({0: "One slot", 1: ""}, {int(k): v for k, v in plural.msgstr_plural.items()})

    def test_duplicate_coordinate_rejected_before_it_can_overwrite_another_unit(self):
        for fmt in self.formats:
            with self.subTest(fmt=fmt), TemporaryDirectory() as folder:
                kind, path = fixture(Path(folder), fmt, duplicate=True)
                with self.assertRaisesRegex(ValueError, "duplicate"):
                    adapter(kind, Path(folder)).extract(path)

    def test_coordinate_and_source_revisions_are_distinct_for_stable_keys(self):
        for fmt in ("json", "yml", "po", "mo"):
            with self.subTest(fmt=fmt), TemporaryDirectory() as folder:
                root = Path(folder)
                kind, path = fixture(root, fmt)
                reader = adapter(kind, root, **({"layout": "keyed_source"} if kind == "gettext" else {}))
                original = reader.extract(path)
                if kind == "gettext":
                    updated = tuple(replace(u, translation="更改") for u in original)
                    target = root / "new" / path.name
                    reader.render(updated, path, target)
                    changed = adapter(kind, target.parent, layout="keyed_source").extract(target)
                else:
                    fixture(root, fmt, revised=True)
                    changed = reader.extract(path)
                self.assertEqual([u.stable_identity for u in original], [u.stable_identity for u in changed])
                self.assertNotEqual([u.source_fingerprint for u in original], [u.source_fingerprint for u in changed])
