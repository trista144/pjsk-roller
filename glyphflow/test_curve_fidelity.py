"""Visible curve fidelity, independent of layer names and whole-image MSE.

The scalloped skirt has a large flat body: flattening its hem still scores
about 0.95 global IoU. These checks measure the final alpha union locally,
including its tangent direction and worst protrusion, and retain real tips.
All references are analytic masks; final output must be editable primitives.
"""
from __future__ import annotations

from collections import deque
import copy
import json
import math
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

from glyphflow_export import export_bundle, render_scene_rgba, validate_scene
from test_glyphflow import FONT, LICENSE, NS
from test_structural import rgba_scene


INK = (238, 118, 40)
SIZE = 96


def curve_fixture(kind, angle=0, hole=False, black=False):
    yy, xx = np.indices((SIZE, SIZE), dtype=np.float64)
    theta = math.radians(angle)
    dx, dy = xx + .5 - 48, yy + .5 - 48
    u = 48 + math.cos(theta) * dx + math.sin(theta) * dy
    v = 48 - math.sin(theta) * dx + math.cos(theta) * dy
    if kind == "smooth":
        mask = ((u >= 16) & (u <= 80) & (v >= 16) & (v <= 48)) | ((u - 48) ** 2 + (v - 48) ** 2 <= 32 ** 2)
        roi = (24, 50, 72, 88)
    elif kind == "scalloped":
        mask = (u >= 12) & (u <= 84) & (v >= 16) & (v <= 60)
        for centre in (24, 48, 72):
            mask |= (u - centre) ** 2 + (v - 60) ** 2 <= 12 ** 2
        roi = (18, 55, 78, 82)
    elif kind == "mixed":
        mask = ((v >= 8) & (v <= 66) & (abs(u - 48) <= 32 * (v - 8) / 58)) | ((u - 48) ** 2 + (v - 58) ** 2 <= 26 ** 2)
        roi = (28, 58, 68, 90)
    elif kind == "wedge":
        mask = (v >= 10) & (v <= 82) & (abs(u - 48) <= 34 * (v - 10) / 72)
        roi = (0, 0, SIZE, SIZE)
    else:
        raise ValueError(kind)
    if hole:
        mask &= (u - 48) ** 2 + (v - 35) ** 2 >= 2.2 ** 2
    target = np.zeros((SIZE, SIZE, 3), dtype=np.float32)
    target[mask] = (0, 0, 0) if black else INK
    return target, mask, roi


def canonical_mask(alpha, angle):
    """Sample reference and final alpha through the same pixel-centre map."""
    if not angle:
        return np.asarray(alpha) > .5
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    matrix = (c, -s, 48 - c * 48 + s * 48, s, c, 48 - s * 48 - c * 48)
    image = Image.fromarray(np.asarray(alpha, dtype=np.float32))
    restored = image.transform((SIZE, SIZE), Image.Transform.AFFINE, matrix, Image.Resampling.BILINEAR)
    return np.asarray(restored) > .5


def boundary_points(mask, roi, angle=0):
    mask = np.asarray(mask, dtype=bool)
    padded = np.pad(mask, 1)
    interior = mask & padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
    yy, xx = np.nonzero(mask & ~interior)
    x, y = xx + .5, yy + .5
    if angle:
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        x, y = 48 + c * (x - 48) + s * (y - 48), 48 - s * (x - 48) + c * (y - 48)
    x0, y0, x1, y1 = roi
    chosen = (x >= x0) & (x < x1) & (y >= y0) & (y < y1)
    return np.column_stack((x[chosen], y[chosen]))


def hem_metrics(reference, actual, roi, native_reference=None, native_actual=None, angle=0):
    """Contour position and tangent errors of the visible union, in pixels."""
    # In rotated cases, measure the actual native boundaries and rotate only
    # their coordinates. Resampling alpha first can erase a one-pixel source
    # hole, unfairly treating a legal hole-preserving result as a protrusion.
    if native_reference is not None:
        a = boundary_points(native_reference, roi, angle)
        b = boundary_points(native_actual, roi, angle)
    else:
        a, b = boundary_points(reference, roi), boundary_points(actual, roi)
    if not len(a) or not len(b):
        return {"p95": math.inf, "maximum": math.inf, "tangent": math.inf, "tangentP90": math.inf}
    distances = np.linalg.norm(a[:, None] - b[None], axis=2)
    nearest = np.r_[distances.min(axis=0), distances.min(axis=1)]
    result = {"p95": float(np.percentile(nearest, 95)), "maximum": float(nearest.max())}
    profiles = []
    for mask in (reference, actual):
        values = []
        for x in range(roi[0], roi[2]):
            occupied = np.flatnonzero(mask[:, x])
            # Missing columns are errors; never discard them before averaging.
            values.append(float(occupied[-1]) + .5 if len(occupied) else math.nan)
        profiles.append(np.asarray(values))
    if not all(np.isfinite(values).all() for values in profiles):
        return {**result, "tangent": math.inf, "tangentP90": math.inf}
    # Fixed physical scales suppress raster stair steps while retaining each
    # of the three 24-pixel-wide scallops and local polygonal protrusions.
    smooth = [np.convolve(values, np.ones(5) / 5, mode="valid") for values in profiles]
    angles = [np.arctan((values[4:] - values[:-4]) / 4) for values in smooth]
    angular_error = np.rad2deg(abs(angles[0] - angles[1]))
    return {**result, "tangent": float(angular_error.mean()), "tangentP90": float(np.percentile(angular_error, 90))}


def largest_component(mask):
    mask = np.asarray(mask, dtype=bool)
    seen = np.zeros_like(mask)
    largest = []
    for yy, xx in zip(*np.nonzero(mask)):
        if seen[yy, xx]:
            continue
        queue, points = deque([(int(xx), int(yy))]), []
        seen[yy, xx] = True
        while queue:
            x, y = queue.popleft()
            points.append((x, y))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < mask.shape[1] and 0 <= ny < mask.shape[0] and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        queue.append((nx, ny))
        if len(points) > len(largest):
            largest = points
    result = np.zeros_like(mask)
    for x, y in largest:
        result[y, x] = True
    return result


class ContourObjectiveTests(unittest.TestCase):
    def test_patch_gain_matches_independent_full_scene_loss_change(self):
        from glyphflow_contours import ContourObjective

        rng = np.random.default_rng(7301)
        target = rng.uniform(0, 255, (21, 24, 3)).astype(np.float32)
        source = rng.uniform(0, 255, target.shape).astype(np.float32)
        weights = rng.uniform(.1, 3, target.shape[:2]).astype(np.float32)
        for transparent in (False, True):
            alpha = rng.uniform(0, 1, target.shape[:2]).astype(np.float32) if transparent else None
            actual_alpha = rng.uniform(0, 1, target.shape[:2]).astype(np.float32) if transparent else None
            objective = ContourObjective(target, alpha, weights)
            before = objective.loss(source, actual_alpha)
            context = objective.context(source, actual_alpha)
            for x, y, width, height in ((0, 0, 6, 5), (19, 0, 5, 6), (0, 16, 7, 5), (18, 17, 6, 4), (8, 6, 7, 8)):
                with self.subTest(transparent=transparent, position=(x, y)):
                    changed = source.copy()
                    changed[y:y + height, x:x + width] = rng.uniform(0, 255, (height, width, 3))
                    delta = changed[y:y + height, x:x + width] - source[y:y + height, x:x + width]
                    next_alpha = None if actual_alpha is None else actual_alpha.copy()
                    if transparent:
                        next_alpha[y:y + height, x:x + width] = rng.uniform(0, 1, (height, width))
                        delta_alpha = next_alpha[y:y + height, x:x + width] - actual_alpha[y:y + height, x:x + width]
                    else:
                        delta_alpha = None
                    expected = before - objective.loss(changed, next_alpha)
                    np.testing.assert_allclose(context.patch_gain(delta, delta_alpha, x, y), expected, rtol=3e-5, atol=4)

    def test_black_ink_has_contour_cost_even_with_zero_rgb_contrast(self):
        from glyphflow_contours import ContourObjective

        target, mask, _ = curve_fixture("scalloped", black=True)
        flattened = mask.copy()
        flattened[65:] = False
        objective = ContourObjective(target, mask.astype(np.float32))
        self.assertEqual(objective.loss(target, mask.astype(np.float32)), 0)
        self.assertGreater(objective.loss(target, flattened.astype(np.float32)), 1000)


class CurveFeatureTests(unittest.TestCase):
    def test_tight_rectangle_has_boundary_normals_and_a_real_rectangular_guide(self):
        from glyphflow_curve_proposals import geometry_candidates, boundary_signature, visible_boundary_error

        tight = np.ones((20, 20), dtype=bool)
        info = {"origin": [10, 10]}
        signature = boundary_signature(tight, info)
        self.assertTrue(signature["samples"])
        self.assertLess(visible_boundary_error(tight, signature, origin=(10, 10))["error"], 1e-6)
        foreground = np.zeros((40, 40), dtype=bool)
        foreground[10:30, 10:30] = True
        guides = geometry_candidates(tight, info, foreground, min_size=2, max_candidates=12)
        actual_ious = []
        for guide in guides:
            if guide["shape"] != "rectangle":
                continue
            layer = {key: guide[key] for key in ("kind", "shape", "x", "y", "width", "height", "angle")}
            layer.update(color="#ee7628", previewOnly=True)
            alpha = np.asarray(render_scene_rgba(rgba_scene([layer], width=40, height=40, budget=1), FONT))[:, :, 3] > 127
            actual_ious.append(float((alpha & foreground).sum() / (alpha | foreground).sum()))
        self.assertTrue(actual_ious)
        self.assertGreater(max(actual_ious), .9)

    def test_same_colour_opaque_paint_cannot_pretend_to_subtract_its_base(self):
        from glyphflow_templates import build_composition_candidates

        yy, xx = np.indices((64, 64), dtype=float)
        visible = ((xx + .5 - 32) ** 2 + (yy + .5 - 32) ** 2 <= 20 ** 2) & (xx < 32)
        rgb = np.empty((64, 64, 3), dtype=np.uint8)
        rgb[:] = INK
        for target in (rgb, rgb.astype(np.float32) / 255):
            matches = build_composition_candidates(
                visible, {"origin": [0, 0], "color": "#EE7628"},
                target_rgb=target, foreground_mask=np.ones((64, 64), dtype=np.float32),
                settings={"analysisMaxSide": 64, "optimizationPasses": 1, "maxCandidates": 12, "glyphTrials": 0},
            )
            self.assertTrue(matches)
            self.assertTrue(any(match["operation"] == "union" for match in matches))
            for match in matches:
                self.assertFalse(any(cover["color"].lower() == "#ee7628" for cover in match["occlusionRequirements"]))

    def test_line_fallback_recovers_local_arc_and_keeps_a_real_tip(self):
        from glyphflow_curve_proposals import analyze_features, geometry_candidates, boundary_signature, visible_boundary_error
        from glyphflow_vector import _trace

        _, mask, _ = curve_fixture("mixed")
        paths = [{"closed": True, "isHole": False, "segments": [
            {"kind": "line", "start": start.tolist(), "end": end.tolist()}
            for start, end in zip(loop, np.roll(loop, -1, axis=0))
        ]} for loop in _trace(mask, (0, 0))]
        info = {"origin": [0, 0], "paths": paths}
        features = analyze_features(mask, info)
        self.assertTrue(any(np.linalg.norm(np.asarray(corner["point"]) - [48, 8]) < 3 for corner in features["corners"]))
        self.assertTrue(any(np.mean(np.asarray(arc["points"])[:, 1]) > 65 and abs(arc["radius"] - 26) < 4 for arc in features["arcs"]))
        proposals = geometry_candidates(mask, info, mask, min_size=4, max_candidates=12)
        self.assertTrue(any(item["analysis"]["featureKind"] == "corner" for item in proposals))
        self.assertTrue(any(item["analysis"]["featureKind"] == "arc-tangent" for item in proposals))
        signature = boundary_signature(mask, info, features)
        exact = visible_boundary_error(mask, signature)
        clipped_hem = mask.copy()
        clipped_hem[76:] = False
        clipped_tip = mask.copy()
        clipped_tip[:17] = False
        self.assertLess(exact["error"], 1e-6)
        self.assertGreater(visible_boundary_error(clipped_hem, signature)["curveError"], exact["curveError"] + .05)
        self.assertGreater(visible_boundary_error(clipped_tip, signature)["cornerError"], exact["cornerError"] + .05)
        json.dumps(features, allow_nan=False)
        json.dumps(proposals, allow_nan=False)

    def test_late_outer_arc_is_not_lost_behind_seven_hole_hints(self):
        from glyphflow_curve_proposals import analyze_features, geometry_candidates

        _, mask, _ = curve_fixture("smooth")
        yy, xx = np.indices(mask.shape, dtype=float)
        paths = []
        for x in (21, 30, 39, 48, 57, 66, 75):
            mask &= (xx + .5 - x) ** 2 + (yy + .5 - 30) ** 2 >= 2 ** 2
            paths.append({"closed": True, "isHole": True, "segments": [
                {"kind": "arc", "center": [x, 30], "radius": 2, "start": [x + 2, 30], "end": [x + 2, 30], "startAngle": 0, "sweepAngle": 360}
            ]})
        paths.append({"closed": True, "isHole": False, "segments": [
            {"kind": "line", "start": [16, 16], "end": [80, 16]},
            {"kind": "line", "start": [80, 16], "end": [80, 48]},
            {"kind": "arc", "center": [48, 48], "radius": 32, "start": [80, 48], "end": [16, 48], "startAngle": 0, "sweepAngle": 180},
            {"kind": "line", "start": [16, 48], "end": [16, 16]},
        ]})
        info = {"origin": [0, 0], "paths": paths}
        features = analyze_features(mask, info)
        self.assertTrue(any(arc["source"] == "ir-arc" and arc["pathIndex"] == 7 and abs(arc["radius"] - 32) < 1e-6 for arc in features["arcs"]))
        proposals = geometry_candidates(mask, info, mask, min_size=4, max_candidates=12)
        # A real guide must reach the late visible hem, rather than merely
        # retaining a metadata label for a hint discarded during selection.
        self.assertTrue(any(item["shape"] == "circle" and (48 - item["x"]) ** 2 + (78 - item["y"]) ** 2 <= (item["width"] / 2) ** 2 for item in proposals))

    def test_one_pixel_analysis_and_clipped_circle_are_not_fake_geometry(self):
        from glyphflow_curve_proposals import analyze_features, geometry_candidates, boundary_signature, visible_boundary_error
        from glyphflow_templates import build_composition_candidates

        tiny = np.ones((1, 1), dtype=bool)
        for result in (analyze_features(tiny), geometry_candidates(tiny), boundary_signature(tiny)):
            json.dumps(result, allow_nan=False)
        json.dumps(visible_boundary_error(tiny, boundary_signature(tiny)), allow_nan=False)
        canvas = np.zeros((192, 256), dtype=bool)
        canvas[1, 1] = True
        matches = build_composition_candidates(canvas, {"color": "#ffffff"}, settings={"analysisMaxSide": 24, "optimizationPasses": 1, "maxCandidates": 3})
        self.assertTrue(matches)
        for match in matches:
            self.assertLessEqual(match["params"]["width"], 1.01)
            self.assertLessEqual(match["params"]["height"], 1.01)
        yy, xx = np.indices((32, 32), dtype=float)
        clipped = (xx + .5 - 39) ** 2 + (yy + .5 - 16) ** 2 <= 14 ** 2
        for origin in ([0, 0], [100, 200]):
            proposals = geometry_candidates(clipped, {"origin": origin}, clipped, min_size=2)
            self.assertTrue(proposals)
            for item in proposals:
                if item["shape"] == "circle":
                    radius = item["width"] / 2
                    self.assertGreaterEqual(item["x"] - radius, origin[0] - 1e-6)
                    self.assertLessEqual(item["x"] + radius, origin[0] + 32 + 1e-6)
                    self.assertGreaterEqual(item["y"] - radius, origin[1] - 1e-6)
                    self.assertLessEqual(item["y"] + radius, origin[1] + 32 + 1e-6)


class VisibleCurvePipelineTests(unittest.TestCase):
    @staticmethod
    def fit(kind, angle=0, hole=False, black=False, budget=12):
        from glyphflow_structural import fit_structural

        target, mask, roi = curve_fixture(kind, angle, hole, black)
        source_target, source_mask = target.copy(), mask.copy()
        layers = fit_structural(
            target, FONT, [], [budget], seed=20261129, candidates=32,
            canvas_width=SIZE, canvas_height=SIZE, background="#000000",
            foreground_mask=mask.astype(np.float32), palette=[INK, [0, 0, 0]],
            angles=list(range(0, 360, 15)),
            settings={"minShapeSize": 4, "minGlyphHeight": 8, "maxTextLayers": 0,
                      "shapeWarmupLayers": 0, "refinementPasses": 1,
                      "minRelativeGain": 0, "layerPenalty": 0, "pruneRelativeTolerance": 0},
            vector_settings={"minRegionArea": 1},
            composition_settings={
                "maxRegions": 4, "programsPerRegion": 2, "maxProgramLayers": 4,
                "seedLayerFraction": .65, "subdivisionDepth": 1, "minPieceArea": 4,
                "templateSettings": {"analysisMaxSide": SIZE, "optimizationPasses": 1,
                                     "maxCandidates": 8, "maxPrimitives": 4, "glyphTrials": 0},
            },
        )[budget]
        np.testing.assert_array_equal(target, source_target)
        np.testing.assert_array_equal(mask, source_mask)
        scene = rgba_scene(layers, width=SIZE, height=SIZE, budget=budget)
        scene["constraints"].update(minShapeSize=4, maxTextLayers=0)
        rgba = np.asarray(render_scene_rgba(scene, FONT))
        canonical_reference = canonical_mask(mask, angle)
        canonical_actual = canonical_mask(rgba[:, :, 3] / 255, angle)
        return scene, rgba, canonical_reference, canonical_actual, roi, copy.deepcopy(fit_structural.last_stats[budget])

    def assert_legal(self, scene, stats, budget):
        self.assertTrue(scene["layers"])
        self.assertLessEqual(len(scene["layers"]), budget)
        validation = validate_scene(scene)
        self.assertTrue(validation["valid"], validation["errors"])
        self.assertLessEqual(stats["outsideExcessCoverage"], .030001)
        self.assertLessEqual(stats["maxLayerSpillObserved"], .030001)
        for layer in scene["layers"]:
            self.assertEqual(layer["kind"], "shape")
            self.assertIn(layer["shape"], ("circle", "rectangle", "square", "triangle"))
            self.assertTrue(all(key not in layer for key in ("path", "mask", "clipPath", "image", "erase")))

    def assert_hem(self, reference, actual, roi, native_reference=None, native_actual=None, angle=0):
        metrics = hem_metrics(reference, actual, roi, native_reference, native_actual, angle)
        self.assertLessEqual(metrics["p95"], 2.0 + 1e-6, metrics)
        self.assertLessEqual(metrics["maximum"], 3.0 + 1e-6, metrics)
        self.assertLessEqual(metrics["tangent"], 10.0, metrics)
        self.assertLessEqual(metrics["tangentP90"], 22.0, metrics)

    def assert_tip(self, reference, actual):
        a, b = largest_component(reference), largest_component(actual)
        reference_y, actual_y = np.flatnonzero(a.any(axis=1))[0], np.flatnonzero(b.any(axis=1))[0]
        self.assertLessEqual(abs(int(reference_y) - int(actual_y)), 2)
        for depth in (4, 8):
            reference_x = np.flatnonzero(a[reference_y + depth])
            actual_x = np.flatnonzero(b[reference_y + depth])
            self.assertTrue(len(actual_x))
            self.assertLessEqual(abs(float(actual_x.mean()) - float(reference_x.mean())), 1.5)
            self.assertLessEqual(abs(len(actual_x) - len(reference_x)), 3)

    def test_smooth_hem_remains_curved_after_rotation(self):
        for angle in (0, 27, 63):
            with self.subTest(angle=angle):
                scene, rgba, reference, actual, roi, stats = self.fit("smooth", angle)
                self.assert_legal(scene, stats, 12)
                self.assert_hem(reference, actual, roi, curve_fixture("smooth", angle)[1], rgba[:, :, 3] > 127, angle)

    def test_each_scallop_has_the_right_visible_tangent(self):
        for angle in (0, 27, 63):
            with self.subTest(angle=angle):
                scene, rgba, reference, actual, roi, stats = self.fit("scalloped", angle)
                self.assert_legal(scene, stats, 12)
                # Centre-sampling a rotated narrow concavity creates a true
                # one-pixel alpha hole. It must survive even though the
                # underlying continuous four-shape union has no such hole.
                if angle in (27, 63):
                    y, x = {27: (65, 52), 63: (43, 30)}[angle]
                    self.assertFalse(curve_fixture("scalloped", angle)[1][y, x])
                    self.assertLessEqual(int(rgba[y, x, 3]), 1)
                self.assert_hem(reference, actual, roi, curve_fixture("scalloped", angle)[1], rgba[:, :, 3] > 127, angle)

    def test_one_outline_can_have_both_a_round_hem_and_a_sharp_tip(self):
        for angle in (0, 27):
            with self.subTest(angle=angle):
                scene, rgba, reference, actual, roi, stats = self.fit("mixed", angle)
                self.assert_legal(scene, stats, 12)
                self.assert_hem(reference, actual, roi, curve_fixture("mixed", angle)[1], rgba[:, :, 3] > 127, angle)
                self.assert_tip(reference, actual)

    def test_triangle_control_keeps_its_apex_and_two_straight_arms(self):
        for angle in (0, 27):
            with self.subTest(angle=angle):
                scene, _, reference, actual, _, stats = self.fit("wedge", angle, budget=4)
                self.assert_legal(scene, stats, 4)
                self.assert_tip(reference, actual)
                distances = hem_metrics(reference, actual, (0, 0, SIZE, SIZE))
                self.assertLessEqual(distances["p95"], 2.0, distances)
                self.assertLessEqual(distances["maximum"], 3.0, distances)

    def test_black_perforated_hem_keeps_hole_guards_budget_and_legal_export(self):
        scene, rgba, reference, actual, roi, stats = self.fit("scalloped", hole=True, black=True, budget=24)
        self.assert_legal(scene, stats, 24)
        self.assert_hem(reference, actual, roi)
        self.assertTrue(all(layer["color"].lower() == "#000000" for layer in scene["layers"]))
        self.assertLessEqual(int(rgba[34:36, 47:49, 3].max()), 1)
        with tempfile.TemporaryDirectory() as directory:
            artifacts = export_bundle(scene, FONT, Path(directory) / "perforated-hem", LICENSE)
            svg = ET.parse(artifacts["character-art.svg"])
            for forbidden in ("path", "clipPath", "mask", "image", "ellipse"):
                self.assertEqual(svg.findall(f".//s:{forbidden}", NS), [])


if __name__ == "__main__":
    unittest.main()
