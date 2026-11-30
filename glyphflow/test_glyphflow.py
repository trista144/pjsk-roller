"""Behavior checks for the reusable glyph workflow.

Run: python3 -m unittest -v test_glyphflow.py
No browser, display server, external service or source image is required.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from fontTools.ttLib import TTFont

from glyphflow_core import fit_glyphs, load_target, render_scene
from glyphflow_export import export_bundle, validate_scene


ROOT = Path(__file__).resolve().parent
FONT = ROOT / "assets/DejaVuSans.ttf"
LICENSE = ROOT / "assets/LICENSE_DEJAVU"
NS = {"s": "http://www.w3.org/2000/svg"}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def measured_layer(glyph="◢", size=24, color="#010203", angle=0):
    """Produce a real-font layer for validator boundary cases, not fake metrics."""
    font = ImageFont.truetype(str(FONT), size)
    bounds = font.getbbox(glyph, anchor="ls")
    image = Image.new("L", (bounds[2] - bounds[0] + 8, bounds[3] - bounds[1] + 8))
    ax, ay = 4 - bounds[0], 4 - bounds[1]
    ImageDraw.Draw(image).text((ax, ay), glyph, font=font, fill=255, anchor="ls")
    ink = image.getbbox()
    if ink is None:
        raise AssertionError("test fixture has no visible ink")
    code = f"<{color}>{glyph}"
    return {
        "glyph": glyph, "x": 48.0, "y": 36.0, "size": size, "angle": angle,
        "color": color, "bx": ax - (ink[0] + ink[2]) / 2,
        "by": ay - (ink[1] + ink[3]) / 2,
        "inkWidth": ink[2] - ink[0], "inkHeight": ink[3] - ink[1],
        "code": code, "codeLength": len(code),
        "codeUtf16Units": len(code.encode("utf-16-le")) // 2,
        "previewOnly": True,
    }


def scene(layers=None, **limits):
    constraints = {
        "totalLayerBudget": 150, "backgroundLayers": 1,
        "reserveLayers": 10, "textLimit": 60, "maxGlyphHeight": 174,
    }
    constraints.update(limits)
    return {
        "schemaVersion": "1.0", "canvas": {"width": 96, "height": 72, "background": "#000000"},
        "target": {"sourceKind": "generated-test-fixture"},
        "font": {"family": "DejaVu Sans", "sourceSha256": sha(FONT), "license": LICENSE.name},
        "constraints": constraints,
        "layers": [measured_layer()] if layers is None else copy.deepcopy(layers),
        "gameCalibration": {"status": "unverified"},
    }


class InputNormalizationTests(unittest.TestCase):
    def test_transparent_png_contain_and_cover_use_centered_uniform_scale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alpha.png"
            image = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
            ImageDraw.Draw(image).rectangle((0, 0, 19, 19), fill=(240, 80, 10, 255))
            image.save(path)
            before = sha(path)
            contained, working, metadata = load_target(path, 64, 64, "#123456", "contain", 32)
            covered, _, cover_meta = load_target(path, 64, 64, "#123456", "cover", 32)
            self.assertEqual(contained.size, (64, 64))
            self.assertEqual(working.shape, (32, 32, 3))
            self.assertEqual(contained.getpixel((5, 5)), (18, 52, 86))
            self.assertEqual(contained.getpixel((8, 32)), (240, 80, 10))
            self.assertEqual(contained.getpixel((56, 32)), (18, 52, 86))
            self.assertEqual(covered.getpixel((5, 5)), (240, 80, 10))
            self.assertEqual(covered.getpixel((60, 5)), (18, 52, 86))
            self.assertEqual(metadata["sourceToCanvasOffset"], [0.0, 16.0])
            self.assertEqual(cover_meta["sourceToCanvasOffset"], [-32.0, 0.0])
            self.assertEqual(metadata["sourceSHA256"], before)
            self.assertEqual(sha(path), before)

    def test_jpeg_exif_rotation_is_applied_before_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oriented.jpg"
            image = Image.new("RGB", (40, 20), "red")
            ImageDraw.Draw(image).rectangle((20, 0, 39, 19), fill="blue")
            exif = image.getexif()
            exif[274] = 6  # Rotate 90 degrees clockwise when displayed.
            image.save(path, exif=exif, quality=100, subsampling=0)
            canvas, _, metadata = load_target(path, 64, 128, "#000000", "contain", 32)
            self.assertEqual(metadata["sourceOriginalSize"], [40, 20])
            self.assertEqual(metadata["sourceOrientedSize"], [20, 40])
            top, bottom = canvas.getpixel((32, 20)), canvas.getpixel((32, 110))
            self.assertGreater(top[0], top[2] + 100)
            self.assertGreater(bottom[2], bottom[0] + 100)

    def test_invisible_input_is_rejected_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invisible.png"
            Image.new("RGBA", (16, 16), (255, 0, 0, 0)).save(path)
            with self.assertRaisesRegex(ValueError, "transparent"):
                load_target(path, 64, 64, "#000000", working_width=32)


class BudgetAndSchemaTests(unittest.TestCase):
    def test_total_budget_includes_background_and_reserve(self):
        valid = scene([measured_layer() for _ in range(139)])
        report = validate_scene(valid)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["metrics"]["plannedLayers"], 150)
        valid["layers"].append(measured_layer())
        invalid = validate_scene(valid)
        self.assertFalse(invalid["valid"])
        self.assertTrue(any("budget exceeded" in error.lower() for error in invalid["errors"]))

    def test_color_tags_count_toward_60_character_limit(self):
        for count, expected in ((51, True), (52, False)):
            with self.subTest(code_characters=count + 9):
                layer = measured_layer("█" * count, size=4)
                self.assertEqual(len(layer["code"]), count + 9)
                report = validate_scene(scene([layer]))
                self.assertEqual(report["valid"], expected, report["errors"])

    def test_unicode_budget_uses_utf16_units_as_well_as_codepoints(self):
        with TTFont(FONT, lazy=True) as font:
            if 0x1F600 not in (font.getBestCmap() or {}):
                self.skipTest("bundled font has no non-BMP fixture")
        accepted = measured_layer("😀" * 25, size=4)
        rejected = measured_layer("😀" * 26, size=4)
        self.assertLess(len(rejected["code"]), 60)
        self.assertEqual(rejected["codeUtf16Units"], 61)
        self.assertTrue(validate_scene(scene([accepted]))["valid"])
        self.assertFalse(validate_scene(scene([rejected]))["valid"])

    def test_unknown_scene_schema_and_nonfinite_metadata_are_rejected(self):
        invalid = scene()
        invalid["schemaVersion"] = "2.0"
        self.assertFalse(validate_scene(invalid)["valid"])
        invalid = scene()
        invalid["target"]["bad"] = float("nan")
        self.assertFalse(validate_scene(invalid)["valid"])

    def test_actual_ink_height_cannot_exceed_configured_ceiling(self):
        layer = measured_layer("◢", size=84)
        invalid = scene([layer], maxGlyphHeight=layer["inkHeight"] - 1)
        report = validate_scene(invalid)
        self.assertFalse(report["valid"])
        self.assertTrue(any("maxGlyphHeight" in error for error in report["errors"]), report["errors"])
        allowed = scene([layer], maxGlyphHeight=layer["inkHeight"])
        self.assertTrue(validate_scene(allowed)["valid"])


class FittingAndExportTests(unittest.TestCase):
    @staticmethod
    def fit(glyphs=None, seed=923):
        target = np.zeros((18, 24, 3), dtype=np.float32)
        target[4:14, 5:19] = (245, 125, 35)
        return fit_glyphs(
            target, FONT, glyphs or ["◢", "█", "●", "██"], [3],
            seed=seed, candidates=20, max_glyph_height=36,
            canvas_width=96, canvas_height=72, background="#000000",
            palette=3, angles=[0, 90],
        )[3]

    def test_seed_reproduces_layers_and_full_raster_replay(self):
        first, second = self.fit(), self.fit()
        self.assertTrue(first)
        self.assertEqual(first, second)
        a = render_scene(first, FONT, 96, 72, "#000000")
        b = render_scene(second, FONT, 96, 72, "#000000")
        np.testing.assert_array_equal(np.asarray(a), np.asarray(b))

    def test_uniform_background_finishes_with_zero_text_layers(self):
        layers = fit_glyphs(
            np.zeros((18, 24, 3), dtype=np.float32), FONT, ["█"], [3],
            candidates=20, max_glyph_height=36, canvas_width=96,
            canvas_height=72, background="#000000", palette=2, angles=[0],
        )[3]
        self.assertEqual(layers, [])
        self.assertTrue(validate_scene(scene(layers))["valid"])

    def test_missing_font_glyph_fails_clearly(self):
        with self.assertRaisesRegex(ValueError, "U\\+10FFFF|support"):
            self.fit(["\U0010ffff"])

    def test_nonbmp_fitted_length_fields_can_be_export_validated(self):
        with TTFont(FONT, lazy=True) as font:
            if 0x1F600 not in (font.getBestCmap() or {}):
                self.skipTest("bundled font has no non-BMP fixture")
        layers = self.fit(["😀"])
        self.assertTrue(layers)
        for layer in layers:
            self.assertEqual(layer["codeLength"], len(layer["code"]))
            self.assertEqual(layer["codeUtf16Units"], len(layer["code"].encode("utf-16-le")) // 2)
        report = validate_scene(scene(layers))
        self.assertTrue(report["valid"], report["errors"])

    def test_export_contains_real_text_and_matching_font_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "export"
            layers = self.fit()
            artifacts = export_bundle(scene(layers), FONT, output, LICENSE)
            svg = ET.parse(artifacts["character-art.svg"])
            self.assertEqual(len(svg.findall(".//s:text", NS)), len(layers))
            self.assertEqual(len(svg.findall(".//s:rect", NS)), 1)
            for forbidden in ("path", "image", "clipPath"):
                self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])
            for node in svg.iter():
                self.assertNotIn("textLength", node.attrib)
                self.assertNotIn("scale", node.attrib.get("transform", ""))
            exported = json.loads((output / "scene.json").read_text())
            report = json.loads((output / "report.json").read_text())
            self.assertEqual(exported["font"]["sourceSha256"], sha(FONT))
            self.assertEqual(exported["font"]["embeddedSubsetSha256"], sha(output / "preview-font.ttf"))
            self.assertEqual(report["font"]["sourceSha256"], sha(FONT))
            self.assertEqual((output / "font-license.txt").read_bytes(), LICENSE.read_bytes())
            self.assertIn("preview.png", artifacts)
            with Image.open(output / "preview.png") as preview:
                self.assertEqual(preview.size, (96, 72))
            self.assertEqual(exported["gameCalibration"]["status"], "unverified")
            self.assertTrue(validate_scene(exported)["valid"])

    def test_export_refuses_collisions_and_wrong_font_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "export"
            valid = scene(self.fit())
            export_bundle(valid, FONT, output, LICENSE)
            before = {p.name: sha(p) for p in output.iterdir() if p.is_file()}
            with self.assertRaises(FileExistsError):
                export_bundle(valid, FONT, output, LICENSE)
            self.assertEqual(before, {p.name: sha(p) for p in output.iterdir() if p.is_file()})
            wrong = copy.deepcopy(valid)
            wrong["font"]["sourceSha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "does not match"):
                export_bundle(wrong, FONT, Path(directory) / "wrong", LICENSE)
            self.assertFalse((Path(directory) / "wrong").exists())


class CommandLineTests(unittest.TestCase):
    def test_cli_repeats_seed_preserves_input_and_refuses_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.png"
            image = Image.new("RGB", (64, 48), "black")
            ImageDraw.Draw(image).polygon([(12, 38), (26, 7), (51, 38)], fill=(240, 120, 30))
            image.save(source)
            before_source = sha(source)
            override = {
                "canvas": {"width": 96, "height": 72},
                "constraints": {"maxGlyphHeight": 30},
                "solver": {"workingWidth": 96, "candidates": 20, "paletteSize": 3, "checkpoints": [3]},
                "glyphs": ["◢", "█", "●"],
            }
            config = root / "config.json"
            config.write_text(json.dumps(override))
            results = []
            for name in ("one", "two"):
                output = root / name
                args = [sys.executable, str(ROOT / "glyphflow.py"), "generate", "--input", str(source),
                        "--output", str(output), "--config", str(config)]
                result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                data = json.loads((output / "scene.json").read_text())
                self.assertEqual(data["target"]["sourceSha256"], before_source)
                self.assertEqual(data["font"]["sourceSha256"], sha(FONT))
                results.append(data)
            self.assertEqual(results[0]["layers"], results[1]["layers"])
            self.assertEqual(results[0]["runId"], results[1]["runId"])
            output = root / "one"
            before = {p.relative_to(output).as_posix(): sha(p) for p in output.rglob("*") if p.is_file()}
            refused = subprocess.run(
                [sys.executable, str(ROOT / "glyphflow.py"), "generate", "--input", str(source),
                 "--output", str(output), "--config", str(config)],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(before, {p.relative_to(output).as_posix(): sha(p) for p in output.rglob("*") if p.is_file()})
            self.assertEqual(sha(source), before_source)

    def test_cli_unknown_config_version_fails_before_output_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.png"
            Image.new("RGB", (32, 24), "white").save(source)
            config = root / "bad.json"
            config.write_text(json.dumps({"schemaVersion": "999"}))
            output = root / "result"
            result = subprocess.run(
                [sys.executable, str(ROOT / "glyphflow.py"), "generate", "--input", str(source),
                 "--output", str(output), "--config", str(config)],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("schemaVersion", result.stderr)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
