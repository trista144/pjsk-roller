"""Behavior checks for schema 2.0 geometric/text compositions.

Run with the baseline suite: python3 -m unittest -v test_glyphflow.py test_hybrid.py
"""
from __future__ import annotations

import copy
import csv
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

from glyphflow_export import export_bundle, validate_scene
from test_glyphflow import FONT, LICENSE, ROOT, NS, measured_layer, scene as text_scene


def shape_layer(shape="rectangle", width=32, height=24, angle=0, color="#ee7722"):
    return {
        "kind": "shape", "shape": shape, "x": 48.0, "y": 36.0,
        "width": float(width), "height": float(height), "angle": angle,
        "color": color, "previewOnly": True,
    }


def hybrid_scene(layers=None, **limits):
    if layers is None:
        layers = [
            shape_layer("rectangle", 60, 38, 15),
            dict(measured_layer("██", 10, "#ffffff", 90), kind="text"),
            shape_layer("circle", 24, 24, 30, "#884411"),
            shape_layer("triangle", 32, 40, 45, "#ffffff"),
            shape_layer("square", 18, 18, 15, "#ffcc88"),
        ]
    result = text_scene(layers, **limits)
    result["schemaVersion"] = "2.0"
    result["requestedDrawableLayers"] = len(layers)
    return result


class HybridValidationTests(unittest.TestCase):
    def test_v2_requires_explicit_kinds_and_true_circle_square_aspect(self):
        fixture = hybrid_scene()
        self.assertTrue(validate_scene(fixture)["valid"])
        for index in range(len(fixture["layers"])):
            candidate = copy.deepcopy(fixture)
            candidate["layers"][index].pop("kind")
            report = validate_scene(candidate)
            self.assertFalse(report["valid"])
            self.assertTrue(any("kind" in error for error in report["errors"]))
        for name in ("circle", "square"):
            invalid = hybrid_scene([shape_layer(name, 32, 24)])
            self.assertFalse(validate_scene(invalid)["valid"])
        for name in ("rectangle", "triangle"):
            valid = hybrid_scene([shape_layer(name, 32, 24)])
            self.assertTrue(validate_scene(valid)["valid"])

    def test_mixed_budget_counts_geometry_text_background_and_reserve(self):
        fixture = hybrid_scene(totalLayerBudget=7, reserveLayers=1)
        report = validate_scene(fixture)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["metrics"]["shapeLayers"], 4)
        self.assertEqual(report["metrics"]["textLayers"], 1)
        self.assertEqual(report["metrics"]["drawableLayers"], 5)
        self.assertEqual(report["metrics"]["plannedLayers"], 7)
        fixture["constraints"]["totalLayerBudget"] = 6
        self.assertFalse(validate_scene(fixture)["valid"])

    def test_character_limits_do_not_masquerade_as_geometric_limits(self):
        large_shape = shape_layer("rectangle", 300, 400, 25)
        fixture = hybrid_scene([large_shape], maxGlyphHeight=4, textLimit=10)
        report = validate_scene(fixture)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["metrics"]["maxCodepoints"], 0)
        self.assertTrue(report["metrics"]["estimatedCroppedLayers"])

    def test_v2_minimum_shape_size_checks_values_and_both_dimensions(self):
        exact = hybrid_scene([shape_layer("rectangle", 32, 40)], minShapeSize=32)
        self.assertTrue(validate_scene(exact)["valid"])
        for width, height in ((31.99, 40), (40, 31.99)):
            fixture = hybrid_scene([shape_layer("rectangle", width, height)], minShapeSize=32)
            self.assertFalse(validate_scene(fixture)["valid"])
        tolerated = hybrid_scene([shape_layer("rectangle", 31.9999995, 40)], minShapeSize=32)
        self.assertTrue(validate_scene(tolerated)["valid"])
        for value in (None, True, 0, -1, float("inf")):
            with self.subTest(minShapeSize=value):
                self.assertFalse(validate_scene(hybrid_scene(minShapeSize=value))["valid"])

    def test_v2_text_cap_counts_only_text_and_requires_nonnegative_integer(self):
        fixture = hybrid_scene(maxTextLayers=1)
        report = validate_scene(fixture)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["metrics"]["shapeLayers"], 4)
        fixture["constraints"]["maxTextLayers"] = 0
        self.assertFalse(validate_scene(fixture)["valid"])
        shape_only = hybrid_scene([shape_layer("circle", 24, 24)], maxTextLayers=0)
        self.assertTrue(validate_scene(shape_only)["valid"])
        for value in (None, True, -1, 1.5):
            with self.subTest(maxTextLayers=value):
                self.assertFalse(validate_scene(hybrid_scene(maxTextLayers=value))["valid"])

    def test_legacy_text_schema_ignores_v2_only_limits(self):
        legacy = text_scene(minShapeSize=None, maxTextLayers=None)
        self.assertTrue(validate_scene(legacy)["valid"])


class HybridExportTests(unittest.TestCase):
    def test_mixed_svg_primitives_preserve_stack_order_and_triangle_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = hybrid_scene()
            output = Path(directory) / "mixed"
            artifacts = export_bundle(fixture, FONT, output, LICENSE)
            svg = ET.parse(artifacts["character-art.svg"])
            groups = svg.findall("./s:g", NS)
            self.assertEqual(len(groups), 5)
            self.assertEqual([group.attrib["data-kind"] for group in groups], ["shape", "text", "shape", "shape", "shape"])
            self.assertEqual([list(group)[0].tag.rsplit("}", 1)[-1] for group in groups], ["rect", "text", "circle", "polygon", "rect"])
            self.assertEqual(list(groups[3])[0].attrib["points"], "0,-20 -16,20 16,20")
            self.assertEqual(groups[3].attrib["transform"], "translate(48 36) rotate(45)")
            self.assertEqual(len(svg.findall(".//s:text", NS)), 1)
            for forbidden in ("path", "image", "clipPath", "ellipse"):
                self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])
            for node in svg.iter():
                self.assertNotIn("textLength", node.attrib)
                self.assertNotIn("scale", node.attrib.get("transform", ""))

    def test_placement_csv_has_no_fake_text_code_for_shapes(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "mixed"
            fixture = hybrid_scene()
            export_bundle(fixture, FONT, output, LICENSE)
            with (output / "placement.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 5)
            for row, layer in zip(rows, fixture["layers"]):
                self.assertEqual(row["图层类型"], layer["kind"])
                if layer["kind"] == "shape":
                    self.assertEqual(row["复制代码"], "")
                    self.assertEqual(row["字符"], "")
                    self.assertEqual(row["预览font-size非墨迹字高"], "")
                    self.assertEqual(row["图形"], layer["shape"])
                    self.assertEqual(float(row["图形宽px"]), layer["width"])
                else:
                    self.assertEqual(row["复制代码"], layer["code"])
                    self.assertEqual(row["图形"], "")
            exported = json.loads((output / "scene.json").read_text())
            self.assertEqual(exported["schemaVersion"], "2.0")
            self.assertEqual(exported["metrics"]["shapeLayers"], 4)
            self.assertTrue(all("code" not in layer for layer in exported["layers"] if layer["kind"] == "shape"))

    def test_hybrid_preview_replays_the_same_mixed_sequence(self):
        from glyphflow_hybrid import render_hybrid

        with tempfile.TemporaryDirectory() as directory:
            fixture = hybrid_scene()
            output = Path(directory) / "mixed"
            artifacts = export_bundle(fixture, FONT, output, LICENSE)
            self.assertIn("preview.png", artifacts)
            expected = render_hybrid(fixture["layers"], FONT, 96, 72, "#000000")
            with Image.open(output / "preview.png") as rendered:
                np.testing.assert_array_equal(np.asarray(rendered.convert("RGB")), np.asarray(expected))

    def test_geometry_only_export_needs_no_text_layers_or_copy_code(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = hybrid_scene([shape_layer("circle", 32, 32, 45)])
            output = Path(directory) / "shapes"
            artifacts = export_bundle(fixture, FONT, output, LICENSE)
            self.assertIn("preview.png", artifacts)
            svg = ET.parse(artifacts["character-art.svg"])
            self.assertEqual(svg.findall(".//s:text", NS), [])
            self.assertEqual(len(svg.findall(".//s:circle", NS)), 1)
            report = json.loads((output / "report.json").read_text())
            self.assertEqual(report["metrics"]["textLayers"], 0)
            self.assertEqual(report["metrics"]["shapeLayers"], 1)


class HybridFittingTests(unittest.TestCase):
    def test_rotated_thin_strokes_gain_quality_with_a_bounded_text_budget(self):
        from glyphflow_hybrid import fit_hybrid, render_hybrid

        lines = [
            dict(measured_layer("┃", 90, "#533d29", 37), kind="text", x=65, y=70),
            dict(measured_layer(")", 75, "#533d29", 56), kind="text", x=167, y=72),
        ]
        target = np.asarray(render_hybrid(lines, FONT, 240, 140, "#ffffff"), dtype=np.float32)
        arguments = dict(
            seed=20261129, candidates=120, max_glyph_height=174,
            canvas_width=240, canvas_height=140, background="#ffffff",
            palette=[[255, 255, 255], [83, 61, 41]],
            angles=list(range(0, 360, 15)),
        )
        settings = {
            "minShapeSize": 100, "minGlyphHeight": 18,
            "shapeWarmupLayers": 0, "refinementPasses": 1,
        }
        outputs = {}
        for cap in (0, 2):
            layers = fit_hybrid(
                target, FONT, ["┃", "╱", "╲", "(", ")", "—", "●"], [2],
                settings={**settings, "maxTextLayers": cap}, **arguments,
            )[2]
            text = [layer for layer in layers if layer["kind"] == "text"]
            self.assertLessEqual(len(text), cap)
            self.assertLessEqual(len(layers), 2)
            preview = np.asarray(render_hybrid(layers, FONT, 240, 140, "#ffffff"), dtype=np.float32)
            outputs[cap] = (layers, float(np.square(target - preview).mean()))
        self.assertTrue(any(layer["kind"] == "text" and abs(layer["angle"] % 90) > 1 for layer in outputs[2][0]))
        self.assertLess(outputs[2][1], outputs[0][1])

    def test_palette_preserves_sparse_eye_and_highlight_colors_amid_orange_variants(self):
        from glyphflow_hybrid import extract_hybrid_palette

        target = np.zeros((96, 128, 3), dtype=np.float32)
        for x in range(128):
            target[:, x] = (232 + x % 24, 100 + (x // 4) % 24, 24 + x % 15)
        target[:24, :] = (0, 0, 0)
        target[36:84, 40:100] = (255, 255, 255)
        target[72:, 0:24] = (202, 170, 134)
        eye_color, highlight_color = (83, 61, 41), (248, 216, 138)
        target[30, 40:64] = eye_color
        target[31, 40:64] = highlight_color
        selected = extract_hybrid_palette(target, 12)
        colors = {tuple(int(channel) for channel in color) for color in selected}
        input_colors = {tuple(int(channel) for channel in color) for color in target.reshape(-1, 3)}
        self.assertLessEqual(len(selected), 12)
        self.assertIn(eye_color, colors)
        self.assertIn(highlight_color, colors)
        self.assertTrue(colors <= input_colors)
        np.testing.assert_array_equal(selected, extract_hybrid_palette(target, 12))

    def test_geometry_first_fit_is_deterministic_and_improves_measured_loss(self):
        from glyphflow_hybrid import fit_hybrid, render_hybrid

        target = np.zeros((18, 24, 3), dtype=np.float32)
        target[4:14, 5:19] = (240, 120, 30)
        settings = {
            "minShapeSize": 8, "minGlyphHeight": 4, "maxTextLayers": 0,
            "shapeWarmupLayers": 0, "minRelativeGain": 0, "layerPenalty": 0,
            "pruneRelativeTolerance": 0, "refinementPasses": 1,
        }
        arguments = dict(
            seed=322, candidates=20, max_glyph_height=36,
            canvas_width=96, canvas_height=72, palette=2,
            background="#000000", angles=[0, 90], settings=settings,
        )
        first = fit_hybrid(target, FONT, ["█"], [4], **arguments)[4]
        first_stats = copy.deepcopy(fit_hybrid.last_stats[4])
        second = fit_hybrid(target, FONT, ["█"], [4], **arguments)[4]
        self.assertTrue(first)
        self.assertLessEqual(len(first), 4)
        self.assertEqual(first, second)
        self.assertEqual(first_stats, fit_hybrid.last_stats[4])
        self.assertTrue(all(layer["kind"] == "shape" for layer in first))
        self.assertEqual(first_stats["textLayers"], 0)
        preview = render_hybrid(first, FONT, 96, 72, "#000000", working_width=24)
        mse = float(np.square(target - np.asarray(preview, dtype=np.float32)).mean())
        self.assertLess(mse, float(np.square(target).mean()))
        self.assertTrue(validate_scene(hybrid_scene(first))["valid"])

    def test_fractional_minimum_shape_size_survives_raster_quantization(self):
        from glyphflow_hybrid import fit_hybrid

        target = np.zeros((18, 24, 3), dtype=np.float32)
        target[4:14, 5:19] = (240, 120, 30)
        layers = fit_hybrid(
            target, FONT, ["█"], [3], candidates=20,
            max_glyph_height=36, canvas_width=96, canvas_height=72,
            palette=2, background="#000000", angles=[0, 90],
            settings={"minShapeSize": 14.1, "minGlyphHeight": 4,
                      "maxTextLayers": 0, "shapeWarmupLayers": 0,
                      "refinementPasses": 0},
        )[3]
        self.assertTrue(layers)
        for layer in layers:
            self.assertEqual(layer["kind"], "shape")
            self.assertGreaterEqual(layer["width"], 14.1 - 1e-6)
            self.assertGreaterEqual(layer["height"], 14.1 - 1e-6)
            self.assertIn(layer["angle"], (0, 90))
            if layer["shape"] in {"circle", "square"}:
                self.assertAlmostEqual(layer["width"], layer["height"])

    def test_background_only_hybrid_fit_does_not_invent_drawable_layers(self):
        from glyphflow_hybrid import fit_hybrid

        snapshots = fit_hybrid(
            np.zeros((18, 24, 3), dtype=np.float32), FONT, ["█"], [3],
            candidates=20, max_glyph_height=36, canvas_width=96, canvas_height=72,
            palette=2, background="#000000", angles=[0],
            settings={"minShapeSize": 8, "minGlyphHeight": 4,
                      "maxTextLayers": 0, "refinementPasses": 0},
        )
        self.assertEqual(snapshots[3], [])
        self.assertEqual(fit_hybrid.last_stats[3]["keptLayers"], 0)
        self.assertEqual(fit_hybrid.last_stats[3]["textLayers"], 0)
        self.assertEqual(fit_hybrid.last_stats[3]["weightedMse"], 0)


if __name__ == "__main__":
    unittest.main()
