"""Behavior checks for foreground fitting and editable transparent exports.

Run with the existing suites using python3 -m unittest -v test_foreground.py.
Fixtures are generated locally; no model download or remote provider is used.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

from glyphflow_export import export_bundle, validate_scene
from test_glyphflow import FONT, LICENSE, ROOT, NS, measured_layer, sha
from test_hybrid import hybrid_scene, shape_layer


def transparent_scene(layers=None):
    if layers is None:
        black = shape_layer("rectangle", 32, 24, color="#000000")
        text = dict(measured_layer("┃", 14, "#000000", 25), kind="text", x=76, y=54)
        layers = [black, text]
    fixture = hybrid_scene(layers, backgroundLayers=0)
    fixture["canvas"]["transparentBackground"] = True
    return fixture


class TransparentExportTests(unittest.TestCase):
    def test_black_ink_has_real_alpha_and_svg_has_no_background_or_mask(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "transparent"
            fixture = transparent_scene()
            report = validate_scene(fixture)
            self.assertTrue(report["valid"], report["errors"])
            artifacts = export_bundle(fixture, FONT, output, LICENSE)
            self.assertIn("preview.png", artifacts)
            with Image.open(output / "preview.png") as preview:
                self.assertEqual(preview.mode, "RGBA")
                self.assertEqual(preview.getpixel((0, 0))[3], 0)
                self.assertEqual(preview.getpixel((48, 36)), (0, 0, 0, 255))
                self.assertGreater(int(np.asarray(preview)[:, :, 3].sum()), 0)
            svg = ET.parse(output / "character-art.svg")
            backgrounds = [node for node in svg.findall(".//s:rect", NS) if node.attrib.get("data-role") == "background"]
            self.assertEqual(backgrounds, [])
            self.assertEqual(len(svg.findall(".//s:rect", NS)), 1)
            self.assertEqual(len(svg.findall(".//s:text", NS)), 1)
            for forbidden in ("clipPath", "mask", "image", "path"):
                self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])
            scene = json.loads((output / "scene.json").read_text())
            self.assertTrue(scene["canvas"]["transparentBackground"])
            self.assertEqual(scene["constraints"]["backgroundLayers"], 0)

    def test_empty_transparent_export_is_rgba_without_a_baked_backdrop(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "empty"
            export_bundle(transparent_scene([]), FONT, output, LICENSE)
            with Image.open(output / "preview.png") as preview:
                self.assertEqual(preview.mode, "RGBA")
                self.assertEqual(preview.getchannel("A").getextrema(), (0, 0))

    def test_transparency_is_an_explicit_boolean_and_has_zero_background_layers(self):
        fixture = transparent_scene()
        fixture["constraints"]["backgroundLayers"] = 1
        self.assertFalse(validate_scene(fixture)["valid"])
        for value in (None, 0, 1, "true"):
            with self.subTest(transparentBackground=value):
                fixture = transparent_scene()
                fixture["canvas"]["transparentBackground"] = value
                self.assertFalse(validate_scene(fixture)["valid"])

    def test_opaque_mode_keeps_v2_background_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = hybrid_scene([shape_layer("circle", 24, 24, color="#000000")])
            fixture["canvas"]["background"] = "#ffffff"
            output = Path(directory) / "opaque"
            export_bundle(fixture, FONT, output, LICENSE)
            with Image.open(output / "preview.png") as preview:
                self.assertEqual(preview.mode, "RGB")
                self.assertEqual(preview.getpixel((0, 0)), (255, 255, 255))
            svg = ET.parse(output / "character-art.svg")
            backgrounds = [node for node in svg.findall(".//s:rect", NS) if node.attrib.get("data-role") == "background"]
            self.assertEqual(len(backgrounds), 1)


class ForegroundFittingTests(unittest.TestCase):
    @staticmethod
    def fit_foreground(hidden_rgb=(0, 0, 0), checkpoints=(3, 139, 300)):
        from glyphflow_hybrid import fit_hybrid

        mask = np.zeros((64, 96), dtype=np.float32)
        mask[18:48, 31:65] = 1
        target = np.empty((64, 96, 3), dtype=np.float32)
        target[:] = hidden_rgb
        target[mask > 0] = 0  # Visible ink is black, not an absent background.
        snapshots = fit_hybrid(
            target, FONT, ["┃"], list(checkpoints), seed=20261129,
            candidates=80, max_glyph_height=174, canvas_width=192,
            canvas_height=128, palette=4, background="#000000",
            angles=[0, 90, 180, 270], foreground_mask=mask,
            settings={"minShapeSize": 12, "minGlyphHeight": 18,
                      "maxTextLayers": 0, "refinementPasses": 1},
        )
        return snapshots, copy.deepcopy(fit_hybrid.last_stats), mask

    def test_black_foreground_is_visible_with_bounded_spill_and_multiple_layer_ceilings(self):
        from glyphflow_export import render_scene_rgba

        snapshots, _, mask = self.fit_foreground()
        self.assertEqual(set(snapshots), {3, 139, 300})
        for requested, layers in snapshots.items():
            self.assertTrue(layers)
            self.assertLessEqual(len(layers), requested)
        fixture = transparent_scene(snapshots[300])
        fixture["canvas"].update(width=192, height=128)
        fixture["constraints"]["totalLayerBudget"] = 320
        preview = np.asarray(render_scene_rgba(fixture, FONT))
        expected_mask = np.asarray(Image.fromarray(np.uint8(mask * 255)).resize((192, 128), Image.Resampling.NEAREST)) > 0
        alpha = preview[:, :, 3].astype(float) / 255
        self.assertGreater(float(alpha[expected_mask].mean()), 0.8)
        self.assertLess(float(alpha[~expected_mask].mean()), 0.05)
        self.assertTrue(np.all(preview[alpha > 0.5, :3] == 0))

    def test_hidden_rgb_cannot_change_foreground_layers_or_reported_loss(self):
        first, first_stats, _ = self.fit_foreground((0, 0, 0))
        second, second_stats, _ = self.fit_foreground((255, 0, 255))
        self.assertEqual(first, second)
        self.assertEqual(first_stats, second_stats)

    def test_empty_and_invalid_foreground_masks_are_rejected(self):
        from glyphflow_hybrid import fit_hybrid

        target = np.zeros((18, 24, 3), dtype=np.float32)
        masks = [
            np.zeros((18, 24), dtype=np.float32),
            np.ones((17, 24), dtype=np.float32),
            np.full((18, 24), float("nan"), dtype=np.float32),
            np.full((18, 24), -0.1, dtype=np.float32),
            np.full((18, 24), 1.1, dtype=np.float32),
        ]
        for mask in masks:
            with self.subTest(shape=mask.shape, value=float(mask.flat[0])):
                with self.assertRaises(ValueError):
                    fit_hybrid(
                        target, FONT, ["┃"], [2], candidates=20,
                        max_glyph_height=36, canvas_width=96, canvas_height=72,
                        background="#000000", foreground_mask=mask,
                        settings={"minShapeSize": 8, "minGlyphHeight": 4,
                                  "maxTextLayers": 0, "refinementPasses": 0},
                    )


class ForegroundPreparationTests(unittest.TestCase):
    @staticmethod
    def portrait_fixture():
        image = Image.new("RGBA", (96, 72), (0, 0, 0, 255))
        pixels = np.asarray(image).copy()
        pixels[12:60, 24:72] = (255, 255, 255, 255)
        pixels[30:33, 36:56] = (0, 0, 0, 255)
        return Image.fromarray(pixels)

    def test_border_flood_removes_black_backdrop_but_keeps_enclosed_black_eye(self):
        from glyphflow_foreground import remove_edge_background

        original = self.portrait_fixture()
        original_bytes = original.tobytes()
        for mode in ("edge", "color"):
            with self.subTest(seed_mode=mode):
                foreground, metadata = remove_edge_background(
                    original, tolerance=0, seed_mode=mode,
                    seed_color="#000000" if mode == "color" else None,
                )
                self.assertEqual(foreground.mode, "RGBA")
                self.assertEqual(foreground.getpixel((0, 0))[3], 0)
                self.assertEqual(foreground.getpixel((48, 24)), (255, 255, 255, 255))
                self.assertEqual(foreground.getpixel((44, 31)), (0, 0, 0, 255))
                self.assertGreater(metadata["removedPixels"], 0)
                self.assertEqual(original.tobytes(), original_bytes)

    def test_all_removed_foreground_is_a_failure_not_an_empty_success(self):
        from glyphflow_foreground import remove_edge_background

        original = Image.new("RGBA", (32, 24), (0, 0, 0, 255))
        original_bytes = original.tobytes()
        with self.assertRaises(ValueError):
            remove_edge_background(original, tolerance=0)
        self.assertEqual(original.tobytes(), original_bytes)

    def test_border_flood_uses_four_connectivity_and_chebyshev_tolerance(self):
        from glyphflow_foreground import remove_edge_background

        diagonal = Image.new("RGBA", (8, 8), (255, 255, 255, 255))
        diagonal.putpixel((0, 0), (0, 0, 0, 255))
        diagonal.putpixel((1, 1), (0, 0, 0, 255))
        result, _ = remove_edge_background(diagonal, tolerance=0, seed_mode="color", seed_color="#000000")
        self.assertEqual(result.getpixel((0, 0))[3], 0)
        self.assertEqual(result.getpixel((1, 1))[3], 255)
        threshold = Image.new("RGBA", (8, 8), (255, 255, 255, 255))
        threshold.putpixel((0, 0), (0, 0, 0, 255))
        threshold.putpixel((1, 0), (10, 10, 10, 255))
        threshold.putpixel((3, 0), (11, 0, 0, 255))
        result, _ = remove_edge_background(threshold, tolerance=10, seed_mode="color", seed_color="#000000")
        self.assertEqual(result.getpixel((1, 0))[3], 0)
        self.assertEqual(result.getpixel((3, 0))[3], 255)

    def test_alpha_mode_supplies_a_mask_while_none_preserves_previous_rgb_loader(self):
        from glyphflow_foreground import prepare_foreground
        from glyphflow_core import load_target

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "portrait.png"
            rgba = np.asarray(self.portrait_fixture()).copy()
            rgba[:12, :, 3] = 0
            Image.fromarray(rgba).save(path)
            rgb, target, metadata, canvas_rgba, mask = prepare_foreground(
                path, 96, 72, "#ffffff", mode="alpha", working_width=96,
            )
            self.assertEqual(canvas_rgba.mode, "RGBA")
            self.assertEqual(canvas_rgba.getpixel((44, 31)), (0, 0, 0, 255))
            self.assertEqual(canvas_rgba.getpixel((0, 0))[3], 0)
            self.assertEqual(mask.shape, target.shape[:2])
            self.assertGreater(float(mask.max()), 0)
            self.assertGreaterEqual(float(mask.min()), 0)
            self.assertLessEqual(float(mask.max()), 1)
            self.assertIsInstance(metadata, dict)
            opaque_rgb, opaque_target, _, opaque_rgba, no_mask = prepare_foreground(
                path, 96, 72, "#ffffff", mode="none", working_width=96,
            )
            previous_rgb, previous_target, _ = load_target(
                path, 96, 72, "#ffffff", working_width=96,
            )
            self.assertIsNone(no_mask)
            np.testing.assert_array_equal(np.asarray(opaque_rgb), np.asarray(previous_rgb))
            np.testing.assert_array_equal(opaque_target, previous_target)
            self.assertEqual(opaque_rgba.getchannel("A").getextrema(), (255, 255))

    def test_user_mask_multiplies_existing_alpha_and_rejects_wrong_dimensions(self):
        from glyphflow_foreground import prepare_foreground

        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source = directory / "source.png"
            rgba = Image.new("RGBA", (24, 16), (255, 255, 255, 128))
            pixels = np.asarray(rgba).copy()
            pixels[:2, :, 3] = 0
            Image.fromarray(pixels).save(source)
            mask_path = directory / "mask.png"
            Image.new("L", (24, 16), 128).save(mask_path)
            _, _, _, prepared, mask = prepare_foreground(
                source, 96, 64, "#000000", mode="alpha", mask_path=mask_path,
                working_width=96,
            )
            self.assertAlmostEqual(prepared.getpixel((48, 32))[3], 64, delta=1)
            self.assertEqual(prepared.getpixel((48, 0))[3], 0)
            self.assertAlmostEqual(float(mask[32, 48]), 64 / 255, delta=0.01)
            Image.new("L", (23, 16), 255).save(mask_path)
            with self.assertRaises(ValueError):
                prepare_foreground(source, 96, 64, "#000000", mode="alpha", mask_path=mask_path, working_width=96)

    def test_hidden_rgb_cannot_bleed_into_visible_prepared_pixels(self):
        from glyphflow_foreground import prepare_foreground

        with tempfile.TemporaryDirectory() as directory:
            outputs = []
            for name, hidden in (("black", (0, 0, 0)), ("pink", (255, 0, 255))):
                image = np.empty((24, 32, 4), dtype=np.uint8)
                image[:, :, :3] = hidden
                image[:, :, 3] = 0
                image[6:18, 8:24] = (255, 255, 255, 255)
                image[11:13, 12:20] = (0, 0, 0, 255)
                path = Path(directory) / f"{name}.png"
                Image.fromarray(image).save(path)
                outputs.append(prepare_foreground(path, 96, 72, "#000000", mode="alpha", working_width=96))
            _, first, _, _, first_mask = outputs[0]
            _, second, _, _, second_mask = outputs[1]
            np.testing.assert_array_equal(first_mask, second_mask)
            np.testing.assert_allclose(first * first_mask[:, :, None], second * second_mask[:, :, None], atol=1e-5)


class ForegroundCommandLineTests(unittest.TestCase):
    @staticmethod
    def config(directory):
        config = Path(directory) / "config.json"
        config.write_text(json.dumps({
            "canvas": {"width": 96, "height": 72},
            "constraints": {"maxGlyphHeight": 30},
            "solver": {"workingWidth": 96, "candidates": 20, "paletteSize": 4, "checkpoints": [3]},
            "glyphs": ["┃", "—", ")"],
            "hybridSettings": {"minShapeSize": 8, "minGlyphHeight": 4,
                               "maxTextLayers": 1, "shapeWarmupLayers": 0,
                               "refinementPasses": 0},
        }))
        return config

    def test_all_removed_cli_failure_does_not_publish_an_output_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source, output = directory / "solid.png", directory / "result"
            Image.new("RGBA", (96, 72), (0, 0, 0, 255)).save(source)
            original_sha = sha(source)
            result = subprocess.run(
                [sys.executable, str(ROOT / "glyphflow.py"), "generate", "--input", str(source),
                 "--output", str(output), "--config", str(self.config(directory)),
                 "--remove-background", "--bg-seed-color", "#000000", "--bg-tolerance", "0"],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())
            self.assertNotIn("完成：", result.stdout)
            self.assertEqual(sha(source), original_sha)
            self.assertEqual(list(directory.glob(".result-staging-*")), [])

    def test_cli_removes_black_border_fits_foreground_and_exports_editable_transparency(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source, output = directory / "portrait.png", directory / "result"
            ForegroundPreparationTests.portrait_fixture().save(source)
            original_sha = sha(source)
            result = subprocess.run(
                [sys.executable, str(ROOT / "glyphflow.py"), "generate", "--input", str(source),
                 "--output", str(output), "--config", str(self.config(directory)),
                 "--remove-background", "--bg-seed-color", "#000000", "--bg-tolerance", "0"],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(sha(source), original_sha)
            scene = json.loads((output / "scene.json").read_text())
            self.assertTrue(scene["canvas"]["transparentBackground"])
            self.assertEqual(scene["constraints"]["backgroundLayers"], 0)
            self.assertEqual(scene["target"]["sourceSha256"], original_sha)
            self.assertEqual(scene["preprocessing"]["provider"], "pjsk-roller-border-flood")
            self.assertFalse(scene["preprocessing"]["modelInference"])
            self.assertGreater(scene["preprocessing"]["removedPixels"], 0)
            self.assertTrue(scene["layers"])
            self.assertLessEqual(len(scene["layers"]), 3)
            with Image.open(output / "foreground.png") as foreground:
                self.assertEqual(foreground.mode, "RGBA")
                self.assertEqual(foreground.getpixel((44, 31)), (0, 0, 0, 255))
                self.assertEqual(foreground.getpixel((0, 0))[3], 0)
            with Image.open(output / "preview.png") as preview:
                self.assertEqual(preview.mode, "RGBA")
                self.assertEqual(preview.getpixel((0, 0))[3], 0)
                self.assertGreater(preview.getchannel("A").getextrema()[1], 0)
            svg = ET.parse(output / "character-art.svg")
            self.assertEqual([node for node in svg.findall(".//s:rect", NS) if node.attrib.get("data-role") == "background"], [])
            for forbidden in ("clipPath", "mask", "image", "path"):
                self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])


if __name__ == "__main__":
    unittest.main()
