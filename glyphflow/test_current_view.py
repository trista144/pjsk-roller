"""Current-canvas PNG input: exact pixels/alpha and no repeated processing.

Server contract checks use real image preparation and a noop task executor.
The final test runs the real server job/CLI path with one fitting layer.
"""
from __future__ import annotations

import base64
import copy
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
from test_budget import NoopExecutor
from test_glyphflow import sha


IDENTITY = {"fit": "contain", "zoom": 1, "panX": 0, "panY": 0, "rotate": 0, "flip": False}


def png_bytes(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def data_uri(raw, mime="image/png"):
    return "data:" + mime + ";base64," + base64.b64encode(raw).decode()


def baked_fixture(transparent=True):
    image = Image.new("RGBA", (1803, 800), (0, 0, 0, 0) if transparent else (255, 255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((200, 180, 1300, 620), fill=(238, 118, 40, 255))
    draw.rectangle((1301, 180, 1400, 620), fill=(17, 34, 51, 128 if transparent else 255))
    if transparent:
        image.putpixel((1600, 300), (238, 118, 40, 1))
        image.putpixel((1601, 300), (238, 118, 40, 254))
    return image


class CurrentViewContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = {transparent: baked_fixture(transparent) for transparent in (False, True)}
        cls.encoded = {transparent: data_uri(png_bytes(image)) for transparent, image in cls.images.items()}

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name) / "work")
        self.workbench.executor.shutdown(wait=True, cancel_futures=True)
        self.workbench.executor = NoopExecutor()

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def payload(self, transparent=True, view="mapped", revision=7):
        return {
            "captureMode": "current-view", "imageData": self.encoded[transparent],
            "filename": "current-view.png", "viewMode": view, "revision": revision,
            # These legacy settings must never be applied to baked pixels.
            "removeBackground": True, "cropForeground": True,
            "seedMode": "color", "seedColor": "#ffffff", "tolerance": 255,
            "transform": {"fit": "cover", "zoom": 3, "panX": 400, "panY": -160, "rotate": 67, "flip": True},
            "sourceState": {"fit": "cover", "zoom": 3, "panX": 400, "panY": -160,
                            "rotate": 67, "flip": True, "bgSimplify": True,
                            "pixelCols": 54, "pixelColors": 33, "pixelMode": "half"},
        }

    def prepare(self, transparent=True, **values):
        payload = self.payload(transparent)
        payload.update(values)
        response = self.workbench.prepare(payload)
        return payload, response, self.workbench.inputs[response["token"]]

    def test_all_current_modes_preserve_exact_rgba_and_ignore_legacy_processing(self):
        for view, transparent in (("original", False), ("mapped", True), ("split", True), ("pixel", True)):
            with self.subTest(view=view, transparent=transparent):
                payload, response, record = self.prepare(transparent, viewMode=view)
                folder = Path(record["folder"])
                with Image.open(folder / "foreground.png") as prepared:
                    np.testing.assert_array_equal(np.asarray(prepared.convert("RGBA")), np.asarray(self.images[transparent]))
                with Image.open(folder / "mask.png") as mask:
                    np.testing.assert_array_equal(np.asarray(mask), np.asarray(self.images[transparent])[:, :, 3])
                self.assertEqual(response["captureMode"], "current-view")
                self.assertEqual(response["transparent"], transparent)
                self.assertEqual(record["args"]["transform"], IDENTITY)
                self.assertFalse(record["args"]["crop_foreground"])
                self.assertEqual(record["args"]["mode"], "alpha" if transparent else "none")
                self.assertEqual(Path(record["source"]), folder / "foreground.png")
                capture = json.loads((folder / "view-capture.json").read_text())
                self.assertEqual(capture["sourceState"], payload["sourceState"])
                self.assertEqual(capture["viewMode"], view)
                self.assertFalse(capture["referenceOverlaysIncluded"])

    def test_current_capture_rejects_wrong_size_and_non_png_without_preparing_a_token(self):
        invalid = [png_bytes(Image.new("RGBA", size, (1, 2, 3, 255))) for size in ((1800, 800), (1803, 799), (100, 100))]
        jpeg = io.BytesIO()
        self.images[False].convert("RGB").save(jpeg, format="JPEG")
        invalid.append(jpeg.getvalue())
        for raw in invalid:
            with self.subTest(byte_count=len(raw)):
                payload = self.payload()
                payload["imageData"] = data_uri(raw)
                with self.assertRaises(ValueError):
                    self.workbench.prepare(payload)
                self.assertFalse(self.workbench.inputs)
        self.assertEqual(list((self.workbench.storage / "inputs").iterdir()), [])

    def test_capture_state_is_bounded_metadata_with_explicit_valid_modes(self):
        cases = [
            {"captureMode": "unexpected"}, {"viewMode": "future-mode"},
            {"revision": -1}, {"revision": True}, {"revision": 1.5},
            {"sourceState": []}, {"sourceState": {"large": "x" * 65000}},
            {"sourceState": {"bad": float("nan")}},
        ]
        for invalid in cases:
            with self.subTest(invalid=list(invalid)):
                payload = self.payload()
                payload.update(invalid)
                with self.assertRaises(ValueError):
                    self.workbench.prepare(payload)
                self.assertFalse(self.workbench.inputs)

    def test_fitting_changes_reuse_the_snapshot_and_new_visuals_get_a_new_snapshot(self):
        payload, prepared, record = self.prepare()
        token = prepared["token"]
        original_source = sha(Path(record["source"]))
        for total, engine, quality in ((37, "hybrid", "compact"), (73, "structural", "detail")):
            response = self.workbench.generate({
                "token": token, "totalLayerBudget": total, "reserveLayers": 4,
                "maxDrawableElements": 5, "maxCombinationPrimitives": 4,
                "engine": engine, "quality": quality,
            })
            job = self.workbench.jobs[response["jobId"]]
            config = json.loads((job["folder"] / "config.json").read_text())
            _, arguments = self.workbench.executor.calls[-1]
            self.assertEqual(Path(arguments[1]), Path(record["source"]))
            self.assertEqual(config["preprocessing"]["transform"], IDENTITY)
            self.assertFalse(config["preprocessing"]["cropForeground"])
            self.assertEqual(config["preprocessing"]["backgroundMode"], "alpha")
            self.assertEqual(job["sourceKind"], "current-view")
            self.assertEqual(json.loads((job["folder"] / "view-capture.json").read_text())["sourceState"], payload["sourceState"])
        self.assertEqual(len(self.workbench.inputs), 1)
        self.assertEqual(sha(Path(record["source"])), original_source)
        changed = self.images[True].copy()
        changed.putpixel((900, 400), (0, 0, 0, 255))
        new_payload = copy.deepcopy(payload)
        new_payload.update(revision=8, imageData=data_uri(png_bytes(changed)))
        new_prepared = self.workbench.prepare(new_payload)
        self.assertNotEqual(new_prepared["token"], token)
        self.assertEqual(sha(Path(record["source"])), original_source)

    def test_legacy_raw_source_still_accepts_original_dimensions_and_transform(self):
        image = Image.new("RGB", (32, 24), "white")
        transform = {"fit": "contain", "zoom": 1.25, "panX": 23, "panY": -7, "rotate": 15, "flip": True}
        response = self.workbench.prepare({
            "imageData": data_uri(png_bytes(image)), "filename": "original.png",
            "removeBackground": False, "cropForeground": False, "transform": transform,
        })
        record = self.workbench.inputs[response["token"]]
        self.assertEqual(response["captureMode"], "source")
        self.assertEqual(Path(record["source"]).name, "source.png")
        self.assertEqual(record["args"]["transform"], transform)
        self.assertNotIn("capture", record)

    def test_real_cli_keeps_prepared_pixels_alpha_and_current_view_provenance(self):
        payload, prepared, record = self.prepare()
        response = self.workbench.generate({
            "token": prepared["token"], "totalLayerBudget": 3, "reserveLayers": 0,
            "maxDrawableElements": 1, "maxCombinationPrimitives": 1,
            "engine": "hybrid", "quality": "compact",
        })
        job = self.workbench.jobs[response["jobId"]]
        config_path = job["folder"] / "config.json"
        config = json.loads(config_path.read_text())
        config["solver"].update(workingWidth=96, candidates=20, paletteSize=4)
        config["hybridSettings"].update(maxTextLayers=0, refinementPasses=0)
        config_path.write_text(json.dumps(config))
        _, arguments = self.workbench.executor.calls[-1]
        real_popen, processes = subprocess.Popen, []
        def track(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        try:
            with patch("serve_glyphflow.subprocess.Popen", side_effect=track):
                self.workbench._run(*arguments)
        finally:
            for process in processes:
                if process.stdout is not None:
                    process.stdout.close()
        status = self.workbench.status(response["jobId"])
        self.assertEqual(status["status"], "complete", status.get("error"))
        output = job["output"]
        with Image.open(output / "foreground.png") as foreground:
            np.testing.assert_array_equal(np.asarray(foreground.convert("RGBA")), np.asarray(self.images[True]))
        expected = Image.new("RGBA", (1803, 800), "white")
        expected.alpha_composite(self.images[True])
        with Image.open(output / "target.png") as target:
            np.testing.assert_array_equal(np.asarray(target.convert("RGB")), np.asarray(expected.convert("RGB")))
        scene = json.loads((output / "scene.json").read_text())
        self.assertEqual(scene["target"]["sourceKind"], "current-view")
        self.assertEqual(scene["target"]["sourceSha256"], sha(Path(record["source"])))
        self.assertEqual(scene["target"]["transform"], IDENTITY)
        self.assertFalse(scene["preprocessing"]["cropForeground"])
        capture = json.loads((output / "view-capture.json").read_text())
        self.assertEqual(capture["sourceState"], payload["sourceState"])
        self.assertEqual(capture["viewMode"], "mapped")
        self.assertLessEqual(len(scene["layers"]), 1)


if __name__ == "__main__":
    unittest.main()
