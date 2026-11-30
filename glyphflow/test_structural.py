"""Behavior tests for vector IR → parametric templates → editable layers.

All references are small analytic raster fixtures. Intermediate curve paths
are allowed; final drawing layers must remain supported shapes or real text.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageDraw

from glyphflow_export import export_bundle, render_scene_rgba, validate_scene
from test_glyphflow import FONT, LICENSE, NS, measured_layer
from test_hybrid import hybrid_scene, shape_layer


INK = np.array([238, 118, 40], dtype=np.float32)


def geometry_fixture(kind, size=64):
    y, x = np.indices((size, size), dtype=np.float32)
    x += 0.5
    y += 0.5
    centre = size / 2
    radius = size * 0.30
    outer = (x - centre) ** 2 + (y - centre) ** 2 <= radius ** 2
    if kind == "circle":
        mask = outer
    elif kind == "ring":
        inner = (x - centre) ** 2 + (y - centre) ** 2 < (radius * 0.55) ** 2
        mask = outer & ~inner
    elif kind == "crescent":
        inner = (x - centre - radius * 0.45) ** 2 + (y - centre) ** 2 <= (radius * 0.90) ** 2
        mask = outer & ~inner
    elif kind == "wedge":
        raster = Image.new("L", (size, size))
        ImageDraw.Draw(raster).polygon([(size // 2, 6), (10, size - 8), (size - 10, size - 8)], fill=255)
        mask = np.asarray(raster) > 0
    else:
        raise ValueError(kind)
    rgb = np.zeros((size, size, 3), dtype=np.float32)
    rgb[mask] = INK
    return rgb, mask.astype(np.float32)


def rgba_scene(layers, width=64, height=64, budget=128):
    fixture = hybrid_scene(layers, totalLayerBudget=budget, backgroundLayers=0, reserveLayers=0)
    fixture["canvas"].update(width=width, height=height, transparentBackground=True)
    return fixture


class VectorIntermediateTests(unittest.TestCase):
    def test_actual_curve_replay_has_independently_measured_error(self):
        from glyphflow_vector import vectorize_image, render_vector

        target, mask = geometry_fixture("circle")
        ir = vectorize_image(target, [[0, 0, 0], INK.tolist()], foreground_mask=mask)
        replay = np.asarray(render_vector(ir), dtype=np.float32)
        measured = float(np.square(target - replay).mean())
        self.assertGreater(ir["statistics"]["segmentCounts"]["arc"], 0)
        self.assertEqual(replay.shape, target.shape)
        self.assertGreater(measured, 0)
        self.assertAlmostEqual(ir["statistics"]["originalToVectorMse"], measured, places=4)
        self.assertTrue(ir["statistics"]["topologyPreserved"])


class ParametricTemplateTests(unittest.TestCase):
    @staticmethod
    def match(kind):
        from glyphflow_vector import vectorize_image
        from glyphflow_templates import build_template_candidates

        target, mask = geometry_fixture(kind)
        ir = vectorize_image(target, [[0, 0, 0], INK.tolist()], foreground_mask=mask)
        info = dict(ir["regions"][0], origin=[0, 0])
        matches = build_template_candidates(mask, info, settings={"optimizationPasses": 2, "maxCandidates": 20, "glyphTrials": 0})
        expected = "isosceles_triangle" if kind == "wedge" else kind
        return next(match for match in matches if match["template"] == expected), mask

    def test_circle_and_sharp_wedge_compile_to_legal_low_cost_geometry(self):
        from glyphflow_templates import compile_template

        for kind, primitive in (("circle", "circle"), ("wedge", "triangle")):
            with self.subTest(kind=kind):
                match, _ = self.match(kind)
                layers, report = compile_template(match, FONT, (), minShapeSize=2, layerBudget=4)
                self.assertEqual(report["status"], "compiled")
                self.assertEqual(report["layerCost"], len(layers))
                self.assertLessEqual(len(layers), 4)
                self.assertEqual(layers[0]["kind"], "shape")
                self.assertEqual(layers[0]["shape"], primitive)
                self.assertTrue(validate_scene(rgba_scene(layers, budget=4))["valid"])

    def test_parameter_refinement_reduces_independently_replayed_region_error(self):
        from glyphflow_templates import optimize_template, render_template_mask

        match, target = self.match("circle")
        perturbed = copy.deepcopy(match)
        perturbed["primitives"][0]["x"] += 5
        perturbed["primitives"][0]["width"] *= 0.8
        perturbed["primitives"][0]["height"] *= 0.8
        before = render_template_mask(perturbed)
        refined = optimize_template(perturbed, target, settings={"optimizationPasses": 4})
        after = render_template_mask(refined)
        wanted = target > 0
        error_before = 1 - np.count_nonzero(before & wanted) / np.count_nonzero(before | wanted)
        error_after = 1 - np.count_nonzero(after & wanted) / np.count_nonzero(after | wanted)
        self.assertLess(error_after, error_before)
        self.assertAlmostEqual(refined["initialError"], error_before)
        self.assertAlmostEqual(refined["optimizedError"], error_after)

    def test_transparent_ring_and_crescent_use_positive_layers_and_keep_real_holes(self):
        from glyphflow_templates import compile_template

        for kind in ("ring", "crescent"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                match, mask = self.match(kind)
                layers, report = compile_template(match, FONT, (), minShapeSize=2, layerBudget=80)
                self.assertTrue(layers)
                self.assertLessEqual(len(layers), 80)
                self.assertEqual(report["route"], "subdivide")
                self.assertTrue(report["holesPreserved"])
                self.assertTrue(all(layer["color"] == "#ee7628" for layer in layers))
                fixture = rgba_scene(layers, budget=80)
                replay = np.asarray(render_scene_rgba(fixture, FONT))
                alpha = replay[:, :, 3].astype(float) / 255
                self.assertEqual(int(replay[32, 32, 3]), 0)
                self.assertGreater(float(alpha[mask > 0].mean()), 0.6)
                artifacts = export_bundle(fixture, FONT, Path(directory) / kind, LICENSE)
                svg = ET.parse(artifacts["character-art.svg"])
                for forbidden in ("path", "clipPath", "mask", "image"):
                    self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])

    def test_uncompilable_minimum_size_requests_refinement_instead_of_fake_paths(self):
        from glyphflow_templates import compile_template

        match, _ = self.match("ring")
        layers, report = compile_template(match, FONT, (), minShapeSize=1000, layerBudget=2)
        self.assertEqual(layers, [])
        self.assertEqual(report["status"], "unsupported")
        self.assertEqual(report["layerCost"], 0)
        self.assertIn("fallback", report)
        self.assertTrue(report["fallback"])

    def test_real_opaque_cover_exposes_partial_circle_and_counts_as_a_layer(self):
        from glyphflow_vector import vectorize_image
        from glyphflow_templates import build_composition_candidates, compile_template

        _, circle = geometry_fixture("circle")
        _, x = np.indices(circle.shape)
        visible = (circle > 0) & (x < 32)
        target = np.full((64, 64, 3), 255, dtype=np.float32)
        target[visible] = (91, 66, 41)
        foreground = np.ones((64, 64), dtype=np.float32)
        ir = vectorize_image(target, [[255, 255, 255], [91, 66, 41]], foreground_mask=foreground)
        region = next(region for region in ir["regions"] if region["color"] == "#5b4229")
        matches = build_composition_candidates(
            visible, dict(region, origin=[0, 0]), target_rgb=target, foreground_mask=foreground,
            settings={"optimizationPasses": 2, "maxCandidates": 20, "glyphTrials": 0},
        )
        match = next(match for match in matches if match["occlusionRequirements"])
        layers, report = compile_template(match, FONT, (), minShapeSize=2, layerBudget=3)
        self.assertEqual(report["status"], "compiled")
        self.assertEqual(report["route"], "composite")
        self.assertEqual(report["layerCost"], 2)
        self.assertEqual(len(layers), 2)
        self.assertEqual(layers[0]["shape"], "circle")
        self.assertEqual(layers[1]["shape"], "rectangle")
        self.assertEqual(layers[1]["color"], "#ffffff")
        too_small, rejected = compile_template(match, FONT, (), minShapeSize=2, layerBudget=1)
        self.assertEqual(too_small, [])
        self.assertEqual(rejected["status"], "unsupported")
        initial_circle = np.asarray(render_scene_rgba(rgba_scene(layers[:1]), FONT))
        self.assertGreater(int(initial_circle[32, 44, 3]), 128)
        face = shape_layer("square", 64, 64, color="#ffffff")
        face.update(x=32, y=32)
        fixture = rgba_scene([face, *layers], budget=3)
        self.assertTrue(validate_scene(fixture)["valid"])
        rendered = np.asarray(render_scene_rgba(fixture, FONT))
        np.testing.assert_array_equal(rendered[32, 44], [255, 255, 255, 255])
        self.assertLess(float(np.square(rendered[:, :, :3].astype(float) - target).mean()), 500)

    def test_free_combination_fits_an_l_shape_with_two_rectangles(self):
        from glyphflow_templates import build_composition_candidates, compile_template, render_template_mask

        target = np.zeros((64, 64), dtype=bool)
        target[10:54, 12:24] = True
        target[42:54, 12:52] = True
        matches = build_composition_candidates(
            target, {"origin": [0, 0], "color": "#ee7628"},
            settings={"maxCandidates": 20, "optimizationPasses": 2, "glyphTrials": 0},
        )
        matches = [match for match in matches if len(match["primitives"]) == 2 and all(primitive["shape"] == "rectangle" for primitive in match["primitives"])]
        self.assertTrue(matches)
        match = matches[0]
        replay = render_template_mask(match)
        iou = np.count_nonzero(replay & target) / np.count_nonzero(replay | target)
        self.assertGreater(iou, 0.95)
        layers, report = compile_template(match, FONT, (), minShapeSize=2, layerBudget=2)
        self.assertEqual(report["status"], "compiled")
        self.assertEqual(report["route"], "composite")
        self.assertEqual(len(layers), 2)
        self.assertTrue(all(layer["kind"] == "shape" and layer["shape"] == "rectangle" for layer in layers))
        self.assertTrue(validate_scene(rgba_scene(layers, budget=2))["valid"])

    def test_tiny_full_canvas_region_survives_analysis_without_fake_enlargement(self):
        from glyphflow_templates import build_composition_candidates, compile_template

        mask = np.zeros((192, 256), dtype=bool)
        mask[1, 1] = True
        matches = build_composition_candidates(
            mask, {"color": "#ffffff"},
            settings={"analysisMaxSide": 24, "optimizationPasses": 1, "maxCandidates": 3},
        )
        self.assertTrue(matches)
        self.assertTrue(all(np.isfinite(match["score"]) for match in matches))
        params = matches[0]["params"]
        self.assertAlmostEqual(params["x"], 1.5, delta=0.01)
        self.assertAlmostEqual(params["y"], 1.5, delta=0.01)
        self.assertLessEqual(params["width"], 1.01)
        self.assertLessEqual(params["height"], 1.01)
        layers, report = compile_template(matches[0], FONT, (), minShapeSize=52, layerBudget=4)
        self.assertEqual(layers, [])
        self.assertEqual(report["status"], "unsupported")
        self.assertEqual(report["layerCost"], 0)


class VectorTopologyTests(unittest.TestCase):
    def test_vector_replay_uses_paths_rather_than_the_original_pixel_rle(self):
        from glyphflow_vector import vectorize_image, render_vector, region_mask

        target, mask = geometry_fixture("ring")
        ir = vectorize_image(target, [[0, 0, 0], INK.tolist()], foreground_mask=mask)
        replay = np.asarray(render_vector(ir))
        analysis_erased = copy.deepcopy(ir)
        for region in analysis_erased["regions"]:
            region["maskRLE"]["runs"] = []
        analysis_erased["foregroundMaskRLE"]["runs"] = []
        np.testing.assert_array_equal(np.asarray(render_vector(analysis_erased)), replay)
        region = analysis_erased["regions"][0]
        self.assertEqual(int(region_mask(analysis_erased, region, source=True).sum()), 0)
        self.assertGreater(int(region_mask(analysis_erased, region).sum()), 0)

    def test_ring_hole_and_crescent_bite_survive_curve_geometry(self):
        from glyphflow_vector import vectorize_image, region_mask

        for kind in ("ring", "crescent"):
            with self.subTest(kind=kind):
                target, mask = geometry_fixture(kind)
                ir = vectorize_image(target, [[0, 0, 0], INK.tolist()], foreground_mask=mask)
                combined = np.zeros(mask.shape, dtype=bool)
                for region in ir["regions"]:
                    combined |= region_mask(ir, region, local=False)
                self.assertFalse(combined[32, 32])
                self.assertTrue(combined[32, 16])
                self.assertTrue(ir["statistics"]["topologyPreserved"])
                if kind == "ring":
                    self.assertGreaterEqual(ir["statistics"]["holeCount"], 1)

    def test_sharp_wedge_retains_line_edges_and_a_visible_tip(self):
        from glyphflow_vector import vectorize_image, render_vector

        target, mask = geometry_fixture("wedge")
        ir = vectorize_image(target, [[0, 0, 0], INK.tolist()], foreground_mask=mask)
        self.assertGreaterEqual(ir["statistics"]["segmentCounts"]["line"], 2)
        replay = np.asarray(render_vector(ir), dtype=np.float32)
        self.assertGreater(float(replay[8, 32].sum()), 100)
        self.assertLess(float(replay[8, 24].sum()), 10)
        self.assertTrue(ir["statistics"]["topologyPreserved"])


class StructuralPipelineTests(unittest.TestCase):
    @staticmethod
    def fit(target, mask=None, budget=4, background="#000000", solver_overrides=None):
        from glyphflow_structural import fit_structural

        settings = {
            "minShapeSize": 4, "minGlyphHeight": 8, "maxTextLayers": 0,
            "shapeWarmupLayers": 0, "refinementPasses": 0,
            "minRelativeGain": 0, "layerPenalty": 0, "pruneRelativeTolerance": 0,
        }
        settings.update(solver_overrides or {})
        snapshots = fit_structural(
            target, FONT, ["┃", "—", "(", ")"], [budget], candidates=20,
            max_glyph_height=174, canvas_width=target.shape[1] * 2,
            canvas_height=target.shape[0] * 2, foreground_mask=mask,
            background=background, palette=4, angles=list(range(0, 360, 15)),
            settings=settings, vector_settings={"minRegionArea": 1},
            composition_settings={
                "maxRegions": 4, "programsPerRegion": 2, "maxProgramLayers": 32,
                "seedLayerFraction": 1.0, "subdivisionDepth": 1, "minPieceArea": 4,
                "templateSettings": {"analysisMaxSide": 64, "optimizationPasses": 1,
                                     "maxCandidates": 8, "glyphTrials": 0},
            },
        )
        return (snapshots[budget], copy.deepcopy(fit_structural.last_stats[budget]),
                copy.deepcopy(fit_structural.last_report[budget]), copy.deepcopy(fit_structural.last_ir),
                copy.deepcopy(fit_structural.last_programs))

    def test_three_errors_are_independent_actual_replays_against_original(self):
        from glyphflow_hybrid import render_hybrid
        from glyphflow_vector import render_vector

        target, _ = geometry_fixture("circle")
        layers, stats, report, ir, _ = self.fit(target)
        final = np.asarray(render_hybrid(layers, FONT, 128, 128, "#000000", working_width=64), dtype=np.float32)
        vector = np.asarray(render_vector(ir), dtype=np.float32)
        measured = {
            "originalToVectorMse": float(np.square(target - vector).mean()),
            "vectorToLayersMse": float(np.square(vector - final).mean()),
            "finalToOriginalMse": float(np.square(target - final).mean()),
        }
        for key, value in measured.items():
            self.assertAlmostEqual(stats[key], value, places=4)
            self.assertAlmostEqual(report["errors"][key], value, places=4)
        self.assertTrue(layers)
        self.assertLessEqual(len(layers), 4)
        self.assertTrue(report["residualRefinement"]["invoked"])
        self.assertEqual(report["residualRefinement"]["target"], "original-raster-and-original-alpha")
        self.assertGreater(stats["structuralSeedPrograms"], 0)

    def test_warmstarted_ring_keeps_real_transparency_and_foreground_guards(self):
        target, mask = geometry_fixture("ring")
        layers, stats, report, _, _ = self.fit(target, mask, budget=32)
        self.assertTrue(layers)
        self.assertLessEqual(len(layers), 32)
        self.assertLessEqual(stats["outsideExcessCoverage"], 0.030001)
        self.assertLessEqual(stats["maxLayerSpillObserved"], 0.030001)
        fixture = rgba_scene(layers, width=128, height=128, budget=32)
        self.assertTrue(validate_scene(fixture)["valid"])
        rendered = np.asarray(render_scene_rgba(fixture, FONT))
        self.assertEqual(int(rendered[64, 64, 3]), 0)
        self.assertGreater(int(rendered[:, :, 3].sum()), 0)
        self.assertEqual(report["finalDrawableLayers"], len(layers))

    def test_unsupported_thin_detail_executes_subdivision_and_residual_text_fit(self):
        line = dict(measured_layer("┃", 45, "#ee7628", 37), kind="text", x=32, y=32)
        rgba = np.asarray(render_scene_rgba(rgba_scene([line]), FONT))
        target = rgba[:, :, :3].astype(np.float32)
        mask = rgba[:, :, 3].astype(np.float32) / 255
        layers, stats, report, _, _ = self.fit(
            target, mask, budget=2,
            solver_overrides={"minShapeSize": 24, "minGlyphHeight": 18,
                              "maxTextLayers": 2, "shapeWarmupLayers": 24},
        )
        self.assertTrue(layers)
        self.assertLessEqual(len(layers), 2)
        self.assertTrue(any(layer["kind"] == "text" for layer in layers))
        self.assertGreater(stats["subdivisionAttempts"], 0)
        self.assertGreater(report["routeCounts"]["fallback"], 0)
        self.assertTrue(report["residualRefinement"]["fallbackRegionIds"])
        self.assertGreater(report["residualRefinement"]["greedyAcceptedSteps"], 0)
        self.assertTrue(report["remainingLocalApproximation"]["executed"])
        self.assertTrue(all(layer.get("shape") in (None, "rectangle", "square", "circle", "triangle") for layer in layers))

    def test_partial_circle_uses_a_whole_opaque_cover_program_end_to_end(self):
        _, circle = geometry_fixture("circle")
        _, x = np.indices(circle.shape)
        target = np.full((64, 64, 3), 255, dtype=np.float32)
        target[(circle > 0) & (x < 32)] = (91, 66, 41)
        layers, stats, report, _, programs = self.fit(target, budget=4, background="#ffffff")
        selected = {item["programId"] for item in report["selectedPrograms"]}
        chosen = [program for program in programs if program["id"] in selected]
        self.assertTrue(any(program["occlusionRequirements"] for program in chosen))
        self.assertGreater(report["routeCounts"]["composite"], 0)
        self.assertGreaterEqual(len(report["initialLayers"]), 2)
        self.assertLessEqual(len(layers), 4)
        self.assertLess(stats["finalToOriginalMse"], 500)
        self.assertTrue(any(layer["color"] == "#ffffff" for layer in report["initialLayers"]))


class TinyTransparentHoleTests(unittest.TestCase):
    @staticmethod
    def fit(backend, color, initial_layers=None):
        from glyphflow_hybrid import fit_hybrid
        from glyphflow_structural import fit_structural

        yy, xx = np.indices((64, 64), dtype=np.float32)
        distance = np.square(xx + 0.5 - 32) + np.square(yy + 0.5 - 32)
        hole = distance < 2 ** 2
        mask = ((distance <= 20 ** 2) & ~hole).astype(np.float32)
        target = np.zeros((64, 64, 3), dtype=np.float32)
        target[mask > 0] = color
        kwargs = dict(
            seed=2, candidates=30, max_glyph_height=174,
            canvas_width=64, canvas_height=64, palette=4,
            background="#000000", angles=list(range(0, 360, 15)),
            foreground_mask=mask, initial_layers=initial_layers,
            settings={"minShapeSize": 8, "minGlyphHeight": 4,
                      "maxTextLayers": 0, "shapeWarmupLayers": 0,
                      "refinementPasses": 0},
        )
        function = fit_hybrid if backend == "hybrid" else fit_structural
        if backend == "structural":
            kwargs["composition_settings"] = {
                "maxRegions": 2, "programsPerRegion": 1, "maxProgramLayers": 4,
                "seedLayerFraction": 1, "subdivisionDepth": 0,
                "templateSettings": {"analysisMaxSide": 64, "optimizationPasses": 1,
                                     "maxCandidates": 3, "glyphTrials": 0},
            }
        return function(target, FONT, [], [1], **kwargs)[1], hole

    def test_small_hole_is_not_spent_as_part_of_the_global_spill_allowance(self):
        for backend in ("hybrid", "structural"):
            for color in ((0, 0, 0), tuple(int(c) for c in INK)):
                with self.subTest(backend=backend, color=color):
                    layers, hole = self.fit(backend, color)
                    self.assertEqual(int(hole.sum()), 12)
                    self.assertTrue(layers)
                    self.assertLessEqual(len(layers), 1)
                    rgba = np.asarray(render_scene_rgba(rgba_scene(layers, budget=1), FONT))
                    self.assertLessEqual(int(rgba[:, :, 3][hole].max()), 1)
                    self.assertGreater(int(rgba[:, :, 3].sum()), 0)

    def test_solid_disk_warmstart_that_fills_a_tiny_hole_is_rejected(self):
        disk = shape_layer("circle", 40, 40, color="#ee7628")
        disk.update(x=32, y=32)
        for backend in ("hybrid", "structural"):
            with self.subTest(backend=backend):
                with self.assertRaises(ValueError):
                    self.fit(backend, tuple(int(c) for c in INK), initial_layers=[disk])


if __name__ == "__main__":
    unittest.main()
