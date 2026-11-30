"""User-selected total/global/per-composition budgets through the workbench.

Most server checks replace only task execution, retaining real image prepare
and real config generation. One tiny job executes the actual server/CLI path.
"""
from __future__ import annotations

import base64
from concurrent.futures import Future
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

from serve_glyphflow import Workbench
from glyphflow_templates import build_composition_candidates, build_template_candidates, compile_template, render_template_mask
from test_glyphflow import FONT
from test_structural import geometry_fixture


class NoopExecutor:
    def __init__(self):
        self.calls = []

    def submit(self, function, *args):
        self.calls.append((function, args))
        return Future()

    def shutdown(self, **_kwargs):
        pass


class WorkbenchBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name) / "work")
        self.workbench.executor.shutdown(wait=True, cancel_futures=True)
        self.workbench.executor = NoopExecutor()
        self.tokens = {}
        for transparent in (False, True):
            image = Image.new("RGBA", (32, 24), (255, 255, 255, 0 if transparent else 255))
            ImageDraw.Draw(image).rectangle((8, 6, 23, 17), fill=(238, 118, 40, 255))
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            response = self.workbench.prepare({
                "imageData": "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode(),
                "filename": "fixture.png", "cropForeground": False,
            })
            self.tokens[transparent] = response["token"]

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def generated_config(self, transparent=False, **values):
        response = self.workbench.generate({"token": self.tokens[transparent], **values})
        job = self.workbench.jobs[response["jobId"]]
        config_path = job["folder"] / "config.json"
        return response, job, json.loads(config_path.read_text()), config_path

    def test_default_limits_are_saved_and_match_public_status(self):
        response, job, config, _ = self.generated_config()
        expected = {
            "totalLayerBudget": 150, "backgroundLayers": 1, "reserveLayers": 10,
            "requestedMaxDrawableElements": None, "maxDrawableElements": 139,
            "maxCombinationPrimitives": 3,
        }
        self.assertEqual(response["limits"], expected)
        self.assertEqual(self.workbench.status(response["jobId"])["limits"], expected)
        self.assertEqual(json.loads((job["folder"] / "requested-limits.json").read_text()), expected)
        self.assertEqual(config["compositionSettings"]["maxProgramLayers"], 3)
        self.assertEqual(config["compositionSettings"]["templateSettings"]["maxPrimitives"], 3)
        self.assertEqual(config["constraints"]["reserveLayers"], 10)
        self.assertEqual(max(config["solver"]["checkpoints"]), 139)
        self.assertEqual(job["progress"]["total"], 139)
        self.assertEqual(len(self.workbench.executor.calls), 1)

    def test_global_ceiling_combines_background_reserve_and_solver_limit(self):
        cases = [
            (False, 77, 2, 60, 60),
            (False, 17, 3, 9, 9),
            (True, 17, 3, None, 14),
            (True, 150, 10, None, 140),
            (True, 2000, 0, None, 1000),
            (True, 1, 0, 1, 1),
            (False, 2, 0, 1, 1),
            (True, 2000, 1999, None, 1),
        ]
        for transparent, total, reserve, global_limit, expected in cases:
            for quality in ("compact", "detail"):
                with self.subTest(transparent=transparent, total=total, reserve=reserve, cap=global_limit, quality=quality):
                    response, _, config, _ = self.generated_config(
                        transparent, totalLayerBudget=total, reserveLayers=reserve,
                        maxDrawableElements=global_limit, maxCombinationPrimitives=4, quality=quality,
                    )
                    limits = response["limits"]
                    self.assertEqual(limits["maxDrawableElements"], expected)
                    self.assertEqual(limits["requestedMaxDrawableElements"], global_limit)
                    self.assertEqual(config["constraints"]["backgroundLayers"], 0 if transparent else 1)
                    self.assertEqual(config["constraints"]["reserveLayers"], reserve)
                    self.assertEqual(config["constraints"]["totalLayerBudget"], total)
                    checkpoints = config["solver"]["checkpoints"]
                    self.assertEqual(max(checkpoints), expected)
                    self.assertTrue(all(1 <= value <= expected for value in checkpoints))
                    self.assertLessEqual(config["hybridSettings"]["maxTextLayers"], expected)
                    self.assertEqual(config["compositionSettings"]["maxProgramLayers"], 4)
                    self.assertEqual(config["compositionSettings"]["templateSettings"]["maxPrimitives"], 4)

    def test_integer_fields_reject_invalid_values_before_scheduling(self):
        fields = {
            "totalLayerBudget": [None, True, False, 0, 2001, 2.5, "150", float("nan"), float("inf")],
            "reserveLayers": [None, True, -1, 2000, 1.5, "10", float("nan")],
            "maxDrawableElements": [True, False, 0, 1001, 2.5, "100", float("inf")],
            "maxCombinationPrimitives": [None, True, 0, 9, 1.5, "3", float("nan")],
        }
        for field, values in fields.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    before_jobs = len(self.workbench.jobs)
                    before_calls = len(self.workbench.executor.calls)
                    with self.assertRaises(ValueError):
                        self.workbench.generate({"token": self.tokens[False], field: value})
                    self.assertEqual(len(self.workbench.jobs), before_jobs)
                    self.assertEqual(len(self.workbench.executor.calls), before_calls)

    def test_no_drawable_budget_is_rejected_after_counting_background_and_reserve(self):
        for transparent, total, reserve in ((False, 1, 0), (False, 11, 10), (True, 10, 10), (False, 2000, 1999)):
            with self.subTest(transparent=transparent, total=total, reserve=reserve):
                with self.assertRaises(ValueError):
                    self.generated_config(transparent, totalLayerBudget=total, reserveLayers=reserve)
        self.assertFalse(self.workbench.jobs)

    def test_custom_combination_limits_are_forwarded_at_both_stages(self):
        for maximum in (1, 2, 4, 8):
            with self.subTest(maximum=maximum):
                response, _, config, _ = self.generated_config(
                    totalLayerBudget=23, reserveLayers=2, maxDrawableElements=7,
                    maxCombinationPrimitives=maximum,
                )
                self.assertEqual(response["limits"]["maxCombinationPrimitives"], maximum)
                self.assertEqual(config["compositionSettings"]["maxProgramLayers"], maximum)
                self.assertEqual(config["compositionSettings"]["templateSettings"]["maxPrimitives"], maximum)
                self.assertEqual(max(config["solver"]["checkpoints"]), 7)

    def test_small_real_server_job_obeys_custom_global_and_program_caps(self):
        response, job, config, config_path = self.generated_config(
            totalLayerBudget=6, reserveLayers=2, maxDrawableElements=2,
            maxCombinationPrimitives=2, engine="structural", quality="compact",
        )
        # Keep the real queued configuration and limits, reducing only image
        # resolution/search cost for a small deterministic end-to-end job.
        config["canvas"].update(width=96, height=72)
        config["solver"].update(workingWidth=96, candidates=20, paletteSize=3)
        config["hybridSettings"].update(minShapeSize=8, minGlyphHeight=4,
                                       maxTextLayers=0, refinementPasses=0)
        config["compositionSettings"].update(maxRegions=2, programsPerRegion=1,
                                             subdivisionDepth=0, seedLayerFraction=1)
        config["compositionSettings"]["templateSettings"].update(
            analysisMaxSide=24, optimizationPasses=0, maxCandidates=3,
            beamWidth=1, glyphTrials=0,
        )
        config_path.write_text(json.dumps(config))
        _, arguments = self.workbench.executor.calls[-1]
        real_popen, processes = subprocess.Popen, []
        def track_process(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        try:
            with patch("serve_glyphflow.subprocess.Popen", side_effect=track_process):
                self.workbench._run(*arguments)
        finally:
            for process in processes:
                if process.stdout is not None:
                    process.stdout.close()
        status = self.workbench.status(response["jobId"])
        self.assertEqual(status["status"], "complete", status.get("error"))
        self.assertEqual(status["limits"]["maxDrawableElements"], 2)
        scene = json.loads((job["output"] / "scene.json").read_text())
        self.assertTrue(scene["layers"])
        self.assertLessEqual(len(scene["layers"]), 2)
        self.assertEqual(scene["requestedDrawableLayers"], 2)
        self.assertLessEqual(len(scene["layers"]) + 1 + 2, 6)
        programs = json.loads((job["output"] / "composition-programs.json").read_text())
        self.assertTrue(all(len(program["layers"]) <= 2 for program in programs))
        self.assertTrue((job["output"] / "preview.png").is_file())


class CompositionBudgetTests(unittest.TestCase):
    def test_limit_one_does_not_leak_boolean_pair_or_opaque_cover_seeds(self):
        _, ring = geometry_fixture("ring")
        candidates = build_composition_candidates(
            ring, {"origin": [0, 0], "color": "#ee7628"},
            target_rgb=np.full((64, 64, 3), 255, dtype=np.float32),
            foreground_mask=np.ones((64, 64), dtype=np.float32),
            settings={"maxPrimitives": 1, "optimizationPasses": 1, "maxCandidates": 20},
        )
        self.assertTrue(candidates)
        self.assertTrue(all(len(match["primitives"]) == 1 for match in candidates))
        self.assertTrue(all(not match["occlusionRequirements"] for match in candidates))
        self.assertTrue(all(match["operation"] == "union" for match in candidates))

    def test_depth_four_explores_and_compiles_a_four_rectangle_program(self):
        mask = np.zeros((64, 96), dtype=bool)
        mask[42:50, 6:90] = True
        for x in (6, 30, 54):
            mask[26:42, x:x + 8] = True
        candidates = build_template_candidates(
            mask, {"color": "#ff8800"},
            settings={"analysisMaxSide": 96, "maxPrimitives": 4,
                      "optimizationPasses": 0, "maxCandidates": 40},
        )
        self.assertTrue(all(1 <= len(match["primitives"]) <= 4 for match in candidates))
        four = [match for match in candidates if len(match["primitives"]) == 4]
        self.assertTrue(four)
        match = min(four, key=lambda item: item["score"])
        replay = render_template_mask(match)
        iou = np.count_nonzero(mask & replay) / np.count_nonzero(mask | replay)
        self.assertGreater(iou, 0.95)
        layers, report = compile_template(match, FONT, (), canvas_scale=8, minShapeSize=52, layerBudget=4)
        self.assertEqual(report["status"], "compiled")
        self.assertEqual(len(layers), 4)
        self.assertEqual(report["layerCost"], 4)

    def test_cover_and_positive_decomposition_cost_real_layers(self):
        _, circle = geometry_fixture("circle")
        _, x = np.indices(circle.shape)
        visible = (circle > 0) & (x < 32)
        target = np.full((64, 64, 3), 255, dtype=np.float32)
        target[visible] = (91, 66, 41)
        matches = build_composition_candidates(
            visible, {"origin": [0, 0], "color": "#5b4229"}, target_rgb=target,
            foreground_mask=np.ones((64, 64), dtype=np.float32),
            settings={"maxPrimitives": 2, "optimizationPasses": 2,
                      "maxCandidates": 20, "glyphTrials": 0},
        )
        cover = next(match for match in matches if match["occlusionRequirements"])
        blocked, report = compile_template(cover, FONT, (), minShapeSize=2, layerBudget=1)
        self.assertEqual(blocked, [])
        self.assertEqual(report["status"], "unsupported")
        legal, report = compile_template(cover, FONT, (), minShapeSize=2, layerBudget=2)
        self.assertEqual(len(legal), 2)
        self.assertEqual(report["layerCost"], 2)
        self.assertEqual(legal[-1]["color"], "#ffffff")
        _, ring = geometry_fixture("ring")
        matches = build_template_candidates(
            ring, {"color": "#ee7628"},
            settings={"maxPrimitives": 2, "maxCandidates": 20, "glyphTrials": 0},
        )
        ring_match = next(match for match in matches if match["template"] == "ring")
        layers, report = compile_template(ring_match, FONT, (), minShapeSize=2, layerBudget=2)
        self.assertLessEqual(len(layers), 2)
        self.assertEqual(report["layerCost"], len(layers))


if __name__ == "__main__":
    unittest.main()
