"""Raster -> real vector regions -> editable programs -> source residual fit.

The first two stages propose initial *whole programs*, never truncated Boolean
expressions or clipped images. Programs are accepted by original-image RGB
and actual union-alpha replay, including foreground spill guards and true layer
cost. The final hybrid refinement still sees the original raster. The three
reported MSE measurements are independent replays and must not be added.
"""
from __future__ import annotations

from collections import deque
import copy
import math

import numpy as np

import glyphflow_core as core
import glyphflow_hybrid as hybrid
import glyphflow_templates as templates
import glyphflow_vector as vector
from glyphflow_contours import ContourObjective


COMPOSITION_DEFAULTS = {
    "maxRegions": 16, "programsPerRegion": 3, "maxProgramLayers": 12,
    "seedLayerFraction": 0.65, "subdivisionDepth": 2, "minPieceArea": 6,
    "templateSettings": {**templates.DEFAULTS, "analysisMaxSide": 64,
                         "optimizationPasses": 2, "maxCandidates": 6,
                         "glyphTrials": 32},
}


def _configuration(settings):
    cfg = copy.deepcopy(COMPOSITION_DEFAULTS)
    if settings:
        unknown = set(settings) - set(cfg)
        if unknown:
            raise ValueError("Unknown composition settings: " + ", ".join(sorted(unknown)))
        for key, value in settings.items():
            if key == "templateSettings":
                cfg[key].update(value)
            else:
                cfg[key] = value
    for key, lower, upper in (("maxRegions", 1, 64), ("programsPerRegion", 1, 10), ("maxProgramLayers", 1, 64), ("subdivisionDepth", 0, 3), ("minPieceArea", 1, 10000)):
        cfg[key] = core._integer(cfg[key], key, lower, upper)
    cfg["seedLayerFraction"] = core._number(cfg["seedLayerFraction"], "seedLayerFraction", 0, 1)
    cfg["templateSettings"] = templates._settings(cfg["templateSettings"])
    return cfg


class _Replay:
    """Exact working-resolution renderer and original-image objective."""
    def __init__(self, target, font_path, glyphs, canvas_width, canvas_height,
                 background, settings, importance, mask, background_weight,
                 spill_penalty, max_layer_spill, max_outside_excess,
                 max_glyph_height, angles):
        self.target = target.copy()
        self.height, self.width = target.shape[:2]
        self.scale = canvas_width / self.width
        self.bg = np.asarray(core._rgb(background), dtype=np.float32)
        self.settings = settings
        self.mask = mask
        self.weights = core._weights((self.height, self.width), importance)
        self.alpha_weights = None
        self.guard = None
        self.max_height = max_glyph_height
        self.allowed = set(glyphs)
        self.fonts = core._MaskFactory(str(font_path)) if glyphs else None
        self.shapes = hybrid._Shapes()
        self.angles = angles
        if mask is not None:
            self.target[mask == 0] = self.bg
            self.weights *= mask + (1 - mask) * max(background_weight, spill_penalty)
            self.alpha_weights = self.weights * (3 * 255.0 ** 2)
            self.guard = hybrid._make_foreground_guard(mask, max_layer_spill, max_outside_excess, settings["contourStrength"] > 0)
        self.contours = ContourObjective(self.target, mask, self.weights, settings["contourStrength"]) if settings["contourStrength"] else None

    def descriptor(self, layer):
        kind = layer.get("kind")
        item = {"kind": kind,
                "x": core._number(layer["x"], "program x", -100000, 100000) / self.scale,
                "y": core._number(layer["y"], "program y", -100000, 100000) / self.scale,
                "angle": core._number(layer.get("angle", 0), "program angle", -36000, 36000) % 360,
                "rgb": np.asarray(core._rgb(layer["color"]), dtype=np.float32)}
        if kind == "shape":
            if layer.get("shape") not in {"circle", "square", "rectangle", "triangle"}:
                raise ValueError("Compiled programs may contain only legal basic shapes.")
            item.update(shape=layer["shape"],
                        width=core._number(layer["width"], "program width", self.settings["minShapeSize"] - 1e-6, 32000) / self.scale,
                        height=core._number(layer["height"], "program height", self.settings["minShapeSize"] - 1e-6, 32000) / self.scale)
            if item["shape"] in {"circle", "square"} and abs(item["width"] - item["height"]) > 1e-5:
                raise ValueError("Program circle/square dimensions must be equal.")
        elif kind == "text":
            if layer.get("glyph") not in self.allowed or self.fonts is None:
                raise ValueError("Compiled text must use an available configured glyph group.")
            item.update(glyph=layer["glyph"],
                        pixels=max(3, round(core._number(layer["size"], "program size", 0.001, 32000) / self.scale * core._SS)),
                        baseline=(float(layer["bx"]) / self.scale, float(layer["by"]) / self.scale))
            template = hybrid._template(item, self.shapes, self.fonts)
            ink_height = template["inkHeight"] * self.scale
            if not self.settings["minGlyphHeight"] - 1e-5 <= ink_height <= self.max_height + 1e-5:
                raise ValueError("Compiled text violates real unrotated ink-height limits.")
            code, length = core._color_code(item["rgb"], item["glyph"])
            if length > 60 or layer.get("code", code) != code and max(len(layer["code"]), len(layer["code"].encode("utf-16-le")) // 2) > 60:
                raise ValueError("Compiled text exceeds its 60-character budget.")
        else:
            raise ValueError("Compiled layers require kind shape or text.")
        if self.angles is not None and len(self.angles) < 24 and not (kind == "shape" and item["shape"] == "circle"):
            if min(abs((item["angle"] - angle + 180) % 360 - 180) for angle in self.angles) > 1e-5:
                raise ValueError("Program angle is outside the restricted profile.")
        return item

    def blank(self):
        image = np.empty_like(self.target); image[:] = self.bg
        return image, np.zeros((self.height, self.width), dtype=np.float32)

    def append(self, image, alpha, layers):
        image, alpha = image.copy(), alpha.copy()
        for layer in layers:
            item = self.descriptor(layer)
            template = hybrid._template(item, self.shapes, self.fonts)
            visible = core._visible(template, item["x"], item["y"], self.width, self.height)
            if self.guard is not None and visible is not None:
                _, _, x0, y0, x1, y1, ink = visible
                if hybrid._far_alpha_max(ink, self.guard, x0, y0) > self.guard["maxFarOutsideAlpha"] + 1e-7:
                    raise ValueError("Compiled primitive protrudes beyond the local contour tolerance.")
                if hybrid._hole_alpha_max(ink, self.guard, x0, y0) > self.guard["maxProtectedHoleAlpha"] + 1e-7:
                    raise ValueError("Compiled primitive paints an enclosed transparent-hole interior.")
                ratio = float((ink * self.guard["strictOutside"][y0:y1, x0:x1]).sum()) / max(float(ink.sum()), 1e-9)
                if ratio > self.guard["maxLayerSpill"] + 1e-7:
                    raise ValueError("Compiled primitive spills outside the global foreground.")
            hybrid._paint(image, item, self.shapes, self.fonts, alpha)
            if self.guard is not None:
                if hybrid._far_alpha_max(alpha, self.guard) > self.guard["maxFarOutsideAlpha"] + 1e-7:
                    raise ValueError("Compiled program protrudes beyond the local contour tolerance.")
                if hybrid._hole_alpha_max(alpha, self.guard) > self.guard["maxProtectedHoleAlpha"] + 1e-7:
                    raise ValueError("Compiled program paints an enclosed transparent-hole interior.")
                extra = float((self.guard["outside"] * np.maximum(alpha - self.mask, 0)).sum())
                if extra > self.guard["maxOutsideExcessMass"] + 1e-5:
                    raise ValueError("Compiled program violates global foreground union coverage.")
        return image, alpha

    def render(self, layers):
        return self.append(*self.blank(), layers)

    def loss(self, image, alpha):
        loss = float((np.square(self.target - image).sum(axis=2) * self.weights).sum())
        if self.mask is not None:
            loss += float((np.square(self.mask - alpha) * self.alpha_weights).sum())
        if self.contours is not None:
            loss += self.contours.loss(image, alpha)
        return loss


def _split_region(ir, region, mask, vector_settings, minimum):
    yy, xx = np.nonzero(mask)
    if len(xx) < minimum * 2:
        return []
    x0, y0, x1, y1 = int(xx.min()), int(yy.min()), int(xx.max() + 1), int(yy.max() + 1)
    horizontal = x1 - x0 >= y1 - y0
    split = (x0 + x1) // 2 if horizontal else (y0 + y1) // 2
    children = []
    for index in range(2):
        child = mask.copy()
        if horizontal:
            if index == 0: child[:, split:] = False
            else: child[:, :split] = False
        else:
            if index == 0: child[split:] = False
            else: child[:split] = False
        cy, cx = np.nonzero(child)
        if len(cx) < minimum:
            continue
        bx0, by0, bx1, by1 = int(cx.min()), int(cy.min()), int(cx.max() + 1), int(cy.max() + 1)
        loops = vector._trace(child[by0:by1, bx0:bx1], (bx0, by0))
        paths = [vector._fit_path(loop, vector_settings) for loop in loops]
        info = {**region, "id": region["id"] + f"/{index}", "bbox": [bx0, by0, bx1, by1],
                "origin": [0, 0], "area": len(cx), "paths": paths,
                "centroid": [float(cx.mean() + 0.5), float(cy.mean() + 0.5)]}
        children.append((info, child))
    return children


def _shape_signature(layer):
    if layer.get("kind") != "shape":
        return None
    return (layer["shape"], layer["color"].lower(), *(round(float(layer[key]), 5) for key in ("x", "y", "width", "height")),
            0.0 if layer["shape"] == "circle" else round(float(layer.get("angle", 0)) % 360, 5))


def _reuse_covers(layers, first_new, replay):
    combined = copy.deepcopy(layers)
    records = []
    for later in range(len(combined) - 1, first_new - 1, -1):
        signature = _shape_signature(combined[later])
        if signature is None:
            continue
        for earlier in range(min(first_new, later) - 1, -1, -1):
            if _shape_signature(combined[earlier]) != signature:
                continue
            before_image, before_alpha = replay.render(combined)
            before = replay.loss(before_image, before_alpha)
            proposed = combined[:earlier] + combined[earlier + 1:]
            image, alpha = replay.render(proposed)
            after = replay.loss(image, alpha)
            if after <= before * 1.0005 + 0.01:
                records.append({"removedEarlierLayer": earlier, "retainedLaterLayer": later,
                                "lossBefore": before, "lossAfter": after,
                                "rule": "same geometry and color; whole-scene replay within 0.05%"})
                combined = proposed
                first_new -= 1
                break
    return combined, records


def fit_structural(target, font_path, glyphs, layer_checkpoints, seed=20261129,
                   candidates=600, max_glyph_height=174, canvas_width=1803,
                   canvas_height=800, importance_regions=(), palette=12,
                   background="#000000", angles=None, progress=None,
                   settings=None, foreground_mask=None, background_weight=0.0,
                   spill_penalty=0.35, max_layer_spill=0.03,
                   max_outside_excess=0.03, initial_layers=None,
                   vector_settings=None, composition_settings=None):
    """Fit independent budgeted program seeds, then original-raster residuals.

    last_ir is the actual first-stage IR. last_programs contains compiled legal
    candidate programs. last_report[budget] records routing and initialLayers;
    last_stats[budget] reports final-replay MSE to both IR and original image.
    """
    fit_structural.last_stats = {}; fit_structural.last_report = {}
    fit_structural.last_programs = []; fit_structural.last_ir = None
    fit_structural.last_geometry_guides = None
    target = core._validate_target(target)
    candidates = core._integer(candidates, "candidates", 8, 5000)
    seed = core._integer(seed, "seed", 0, 2**63 - 1)
    if progress is not None and not callable(progress):
        raise ValueError("progress must be callable or None.")
    canvas_width, canvas_height = core._dimensions(canvas_width, canvas_height)
    height, width = target.shape[:2]
    scale = canvas_width / width
    if abs(height * scale - canvas_height) > scale * 1.01:
        raise ValueError("Structural target aspect does not match the reference canvas.")
    checkpoints = sorted(set(core._integer(value, "checkpoint", 1, 1000) for value in layer_checkpoints))
    if not checkpoints or len(checkpoints) > 32:
        raise ValueError("Supply 1–32 structural layer ceilings.")
    cfg = _configuration(composition_settings)
    solver_settings = hybrid._settings(settings)
    if settings is None or "contourStrength" not in settings:
        solver_settings["contourStrength"] = 1.5
    vector_cfg = vector._settings(vector_settings)
    max_glyph_height = core._number(max_glyph_height, "max_glyph_height", 2, 4096)
    if solver_settings["minGlyphHeight"] > max_glyph_height:
        raise ValueError("minGlyphHeight must not exceed max_glyph_height.")
    background_weight = core._number(background_weight, "background_weight", 0, 1)
    spill_penalty = core._number(spill_penalty, "spill_penalty", 0.2, 1)
    max_layer_spill = core._number(max_layer_spill, "max_layer_spill", 0, 0.25)
    max_outside_excess = core._number(max_outside_excess, "max_outside_excess", 0, 0.25)
    mask = None
    if foreground_mask is not None:
        mask = np.asarray(foreground_mask, dtype=np.float32)
        if mask.shape != (height, width) or not np.isfinite(mask).all() or mask.min() < 0 or mask.max() > 1 or mask.sum() <= 1e-6:
            raise ValueError("foreground_mask must contain visible finite H×W alpha in [0,1].")
        target = target.copy(); target[mask == 0] = core._rgb(background)
    allowed = list(glyphs) if glyphs else []
    if solver_settings["maxTextLayers"] and allowed:
        font_path, allowed = core._validate_glyphs(font_path, allowed)
    else:
        allowed = []
    angle_values = None if angles is None else list(angles)
    if angle_values is not None:
        if not 1 <= len(angle_values) <= 72:
            raise ValueError("Supply 1–72 finite allowed angles.")
        angle_values = sorted(set(core._number(angle, "angle", -36000, 36000) % 360 for angle in angle_values))
    provided_initial = list(initial_layers or [])
    def stage(name, message, layer=0, **details):
        if progress is not None:
            progress({"stage": name, "message": message, "layer": layer,
                      "total": checkpoints[-1], **details})
    stage("vectorize", "正在提取有色闭合轮廓、圆弧与孔洞关系…")
    support = target if mask is None else target[mask >= 0.5 if (mask >= 0.5).any() else mask > 0].reshape(1, -1, 3)
    colors = hybrid.extract_hybrid_palette(support, palette)
    ir = vector.vectorize_image(target, colors, mask, vector_cfg)
    ir["background"] = "#" + "".join(f"{channel:02x}" for channel in core._rgb(background))
    vector_rgb = np.asarray(vector.render_vector(ir), dtype=np.float32)
    ir["statistics"]["originalToVectorMse"] = float(np.square(target - vector_rgb).mean())
    fit_structural.last_ir = ir
    stage("vectorize", f"曲线提取完成：{len(ir['regions'])} 个色块，开始比较可编辑图形组合。", regions=len(ir["regions"]))
    replay = _Replay(target, font_path, allowed, canvas_width, canvas_height,
                     background, solver_settings, importance_regions, mask,
                     background_weight, spill_penalty, max_layer_spill,
                     max_outside_excess, max_glyph_height, angle_values)
    foreground_context = np.ones((height, width), dtype=np.float32) if mask is None else mask
    packed_foreground = templates._pack(foreground_context > 0)
    bg_hex = ir["background"]
    eligible_regions = [region for region in ir["regions"] if not (mask is None and region["color"].lower() == bg_hex and region["touchesCanvasBoundary"])]
    regions = eligible_regions[:cfg["maxRegions"]]
    from glyphflow_curve_proposals import geometry_candidates
    geometry_guides = []
    for guide_region in eligible_regions[:max(cfg["maxRegions"], 32)]:
        geometry_guides.extend(geometry_candidates(vector.region_mask(ir, guide_region, local=False, source=True),
            {**guide_region, "origin": [0, 0]}, foreground_mask=foreground_context,
            min_size=solver_settings["minShapeSize"] / scale, max_candidates=24))
    if mask is not None:
        geometry_guides.extend(geometry_candidates(mask >= .5, {"id": "foreground", "origin": [0, 0]},
            foreground_mask=mask, min_size=solver_settings["minShapeSize"] / scale, max_candidates=64))
    fit_structural.last_geometry_guides = {"coordinateSpace": "working", "width": width, "height": height,
        "canvasUnitsPerPixel": scale, "guides": copy.deepcopy(geometry_guides)}
    routes = []
    programs = []
    cache = {}
    attempts_limit = cfg["maxRegions"] + min(8, cfg["maxRegions"]) * 2
    pending = deque((region, vector.region_mask(ir, region, local=False), 0, region["id"]) for region in regions)
    attempts = 0
    roots = {region["id"]: {"regionId": region["id"], "color": region["color"], "bbox": region["bbox"], "area": region["area"], "attempts": [], "programIds": [], "route": "fallback", "status": "unmatched"} for region in regions}
    while pending and attempts < attempts_limit:
        region, region_target, depth, root_id = pending.popleft()
        attempts += 1
        stage("composition", f"正在比较第 {attempts} 个轮廓的图形与字符组合…", regionsAnalyzed=attempts, analysisLimit=attempts_limit)
        info = {**region, "origin": [0, 0]}
        matches = templates.build_composition_candidates(region_target, info, target_rgb=target, foreground_mask=foreground_context, settings=cfg["templateSettings"])
        attempt = {"regionId": region["id"], "depth": depth, "bbox": region["bbox"], "route": "subdivide" if depth else "match", "matches": []}
        has_compiled = False
        for index, source_match in enumerate(matches[:cfg["programsPerRegion"]]):
            match = copy.deepcopy(source_match)
            # Holes protected by the compiler are holes in the entire actual
            # foreground, not different-colored regions that may occlude.
            match["foregroundMask"] = packed_foreground
            match["color"] = region["color"]
            key = region["id"], index
            if key not in cache:
                cache[key] = templates.compile_template(match, font_path=font_path,
                    allowedGlyphs=allowed, canvas_scale=scale,
                    minShapeSize=solver_settings["minShapeSize"],
                    maxGlyphHeight=max_glyph_height, textLimit=60,
                    layerBudget=cfg["maxProgramLayers"])
            layers, report = cache[key]
            record = {"template": match["template"], "analysisOperation": match["operation"],
                      "route": "subdivide" if depth else report["route"],
                      "compilationRoute": report["route"], "status": report["status"],
                      "errors": report.get("errors", {}), "layerCost": len(layers),
                      "finalIoU": report.get("finalIoU"), "hintUsage": match.get("hintUsage", {}),
                      "occlusionRequirements": report.get("occlusionRequirements", []),
                      "reason": report.get("reason")}
            attempt["matches"].append(record)
            if not layers or report["status"] != "compiled":
                continue
            try:
                replay.render(layers)
            except (ValueError, OSError) as error:
                record["status"] = "rejected-global-constraints"; record["reason"] = str(error)
                continue
            if sum(layer["kind"] == "text" for layer in layers) > solver_settings["maxTextLayers"]:
                record["status"] = "rejected-text-budget"; continue
            identifier = f"program-{len(programs):04d}"
            program = {"id": identifier, "regionId": root_id, "pieceRegionId": region["id"],
                       "template": match["template"], "route": "subdivide" if depth else report["route"],
                       "compilationRoute": report["route"], "layers": copy.deepcopy(layers),
                       "layerCost": len(layers), "errors": report["errors"],
                       "finalIoU": report.get("finalIoU"), "params": match.get("params", {}),
                       "analysisPrimitives": match.get("primitives", []),
                       "occlusionRequirements": match.get("occlusionRequirements", [])}
            programs.append(program); roots[root_id]["programIds"].append(identifier)
            roots[root_id].update(route=program["route"], status="compiled")
            record["programId"] = identifier; has_compiled = True
        roots[root_id]["attempts"].append(attempt)
        if not has_compiled and depth < cfg["subdivisionDepth"]:
            children = _split_region(ir, region, region_target, vector_cfg, cfg["minPieceArea"])
            if children:
                roots[root_id]["route"] = "subdivide"
                attempt["subdivisionChildren"] = [child[0]["id"] for child in children]
                pending.extend((child_info, child_mask, depth + 1, root_id) for child_info, child_mask in children)
    routes = list(roots.values())
    fallback_regions = [route for route in routes if not route["programIds"]]
    extra_importance = []
    for route in fallback_regions:
        x0, y0, x1, y1 = route["bbox"]
        if x1 > x0 and y1 > y0:
            extra_importance.append({"x": x0 / width, "y": y0 / height, "w": (x1 - x0) / width, "h": (y1 - y0) / height, "weight": 3})
    for stroke in ir.get("strokes", []):
        region = next((item for item in ir["regions"] if item["id"] == stroke["regionId"]), None)
        if region is not None:
            x0, y0, x1, y1 = region["bbox"]
            if x1 > x0 and y1 > y0:
                extra_importance.append({"x": x0 / width, "y": y0 / height, "w": (x1 - x0) / width, "h": (y1 - y0) / height, "weight": 3})
    importance = list(importance_regions)
    importance += extra_importance[:max(0, 64 - len(importance))]
    snapshots, statistics, reports = {}, {}, {}
    for checkpoint in checkpoints:
        stage("program-selection", f"正在为 {checkpoint} 层上限选择完整图形组合…", checkpoint=checkpoint)
        selected = copy.deepcopy(provided_initial)
        if len(selected) > checkpoint:
            raise ValueError("Initial layers exceed a requested structural checkpoint.")
        current_image, current_alpha = replay.render(selected)
        current_loss = replay.loss(current_image, current_alpha)
        blank_loss = replay.loss(*replay.blank())
        seed_budget = max(len(selected), min(checkpoint, max(1, int(checkpoint * cfg["seedLayerFraction"])))) if cfg["seedLayerFraction"] > 0 else len(selected)
        selected_programs, reused = [], []
        unused = list(programs)
        while unused and len(selected) < seed_budget:
            best = None
            for program in unused:
                combined = selected + program["layers"]
                reuse = []
                try:
                    if selected:
                        combined, reuse = _reuse_covers(combined, len(selected), replay)
                    if len(combined) > seed_budget or sum(layer["kind"] == "text" for layer in combined) > solver_settings["maxTextLayers"]:
                        continue
                    image, alpha = replay.render(combined)
                except (ValueError, OSError):
                    continue
                loss = replay.loss(image, alpha)
                gain = current_loss - loss
                added = max(1, len(combined) - len(selected))
                threshold = max(1e-5, blank_loss * solver_settings["layerPenalty"] * added)
                if gain <= threshold:
                    continue
                score = gain / added
                if best is None or score > best[0]:
                    best = score, program, combined, image, alpha, loss, reuse, gain
            if best is None:
                break
            previous_layer_count = len(selected)
            _, program, selected, current_image, current_alpha, current_loss, reuse, gain = best
            selected_programs.append({"programId": program["id"], "regionId": program["regionId"], "route": program["route"], "layerCost": program["layerCost"], "additionalLayerCost": len(selected) - previous_layer_count, "sourceObjectiveGain": gain})
            reused.extend(reuse)
            unused.remove(program)
        initial_stack = copy.deepcopy(selected)
        stage("residual-fit", f"已选 {len(selected_programs)} 个完整组合、{len(initial_stack)} 层；开始按原图补充细节。", layer=len(initial_stack), checkpoint=checkpoint)
        budget_routes = copy.deepcopy(routes)
        selected_by_region = {}
        for chosen in selected_programs:
            selected_by_region.setdefault(chosen["regionId"], []).append(chosen)
        for route in budget_routes:
            chosen = selected_by_region.get(route["regionId"], [])
            route["candidateRoute"] = route["route"]
            route["selectedProgramIds"] = [item["programId"] for item in chosen]
            if chosen:
                used_routes = [item["route"] for item in chosen]
                route["route"] = "subdivide" if "subdivide" in used_routes else "composite" if "composite" in used_routes else used_routes[0]
                route["status"] = "seeded"
            else:
                route["route"] = "fallback"
                route["status"] = "residual-only"
        for region in eligible_regions[cfg["maxRegions"]:]:
            budget_routes.append({"regionId": region["id"], "color": region["color"], "bbox": region["bbox"], "area": region["area"], "route": "fallback", "status": "residual-only", "reason": "composition-region-analysis-budget", "attempts": [], "programIds": [], "selectedProgramIds": []})
        budget_fallbacks = [route for route in budget_routes if route["route"] == "fallback"]
        budget_importance = list(importance)
        existing_boxes = {(item["x"], item["y"], item["w"], item["h"]) for item in budget_importance}
        for route in budget_fallbacks:
            x0, y0, x1, y1 = route["bbox"]
            box = (x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height)
            if len(budget_importance) >= 64:
                break
            if box[2] > 0 and box[3] > 0 and box not in existing_boxes:
                budget_importance.append(dict(zip(("x", "y", "w", "h"), box), weight=3))
                existing_boxes.add(box)
        route_counts = {key: 0 for key in ("direct", "composite", "glyph", "subdivide", "fallback")}
        for route in budget_routes:
            route_counts[route["route"]] += 1
        # The structured stages have already considered coarse fills. Waiting
        # another 24 shape-only steps can strand an unsupported thin stroke at
        # zero layers, so allow real text immediately in the residual stage.
        residual_settings = {**solver_settings, "shapeWarmupLayers": min(solver_settings["shapeWarmupLayers"], len(initial_stack))}
        emissions = []
        def on_progress(event):
            emissions.append(dict(event))
            if progress is not None:
                progress({**event, "message": "结构程序已初始化，按原图细化剩余轮廓与细节"})
        result = hybrid.fit_hybrid(target, font_path, allowed, [checkpoint], seed=seed,
            candidates=candidates, max_glyph_height=max_glyph_height,
            canvas_width=canvas_width, canvas_height=canvas_height,
            importance_regions=budget_importance, palette=colors, background=background,
            angles=angle_values, progress=on_progress, settings=residual_settings,
            foreground_mask=mask, background_weight=background_weight,
            spill_penalty=spill_penalty, max_layer_spill=max_layer_spill,
            max_outside_excess=max_outside_excess, initial_layers=initial_stack, geometry_proposals=geometry_guides)
        layers = result[checkpoint]
        final_rgb = np.asarray(hybrid.render_hybrid(layers, font_path, canvas_width, canvas_height, background, working_width=width), dtype=np.float32)
        initial_rgb = np.asarray(hybrid.render_hybrid(initial_stack, font_path, canvas_width, canvas_height, background, working_width=width), dtype=np.float32)
        errors = {"originalToVectorMse": float(np.square(target - vector_rgb).mean()),
                  "vectorToLayersMse": float(np.square(vector_rgb - final_rgb).mean()),
                  "finalToOriginalMse": float(np.square(target - final_rgb).mean()),
                  "initialVectorToLayersMse": float(np.square(vector_rgb - initial_rgb).mean()),
                  "measurement": "independent actual RGB replays; vectorToLayers uses final refined layers; MSE values are not additive"}
        statistics[checkpoint] = {**copy.deepcopy(hybrid.fit_hybrid.last_stats[checkpoint]), **{key: value for key, value in errors.items() if key != "measurement"},
                                  "engine": "structural", "structuralSeedPrograms": len(selected_programs),
                                  "structuralSeedLayers": len(initial_stack), "reusedOccluders": len(reused),
                                  "vectorRegionCount": len(ir["regions"]), "compositionAttempts": attempts,
                                  "subdivisionAttempts": sum(attempt["depth"] > 0 for route in routes for attempt in route["attempts"]),
                                  "fallbackRegionCount": len(budget_fallbacks)}
        statistics[checkpoint]["visibleContourGeometryCandidates"] = len(geometry_guides)
        reports[checkpoint] = {"engine": "structural", "coordinateSpace": "working-analysis/canvas-layers", "errors": errors,
                               "regions": budget_routes, "routeCounts": route_counts, "selectedPrograms": selected_programs,
                               "initialLayers": initial_stack, "initialLayerCount": len(initial_stack),
                               "seedLayerBudget": seed_budget, "compiledProgramCount": len(programs),
                               "reusedOccluders": reused,
                               "residualRefinement": {"invoked": True, "target": "original-raster-and-original-alpha", "availableLayers": checkpoint - len(initial_stack), "greedyAcceptedSteps": len(emissions), "importanceRegions": budget_importance, "fallbackRegionIds": [route["regionId"] for route in budget_fallbacks], "settings": residual_settings},
                               "remainingLocalApproximation": {"regionIds": [route["regionId"] for route in budget_fallbacks], "solver": "constrained-hybrid-on-original", "executed": True},
                               "finalDrawableLayers": len(layers)}
        reports[checkpoint]["contourMatching"] = {"source": "continuous local boundary arcs/corners, including precise-topology fallback polylines",
            "geometryCandidates": len(geometry_guides), "strength": solver_settings["contourStrength"],
            "objective": "actual visible RGB/alpha multiscale oriented differences and turns; same loss for seed selection, residual search, refinement and pruning",
            "shapeFamilyReplacement": solver_settings["contourStrength"] > 0}
        snapshots[checkpoint] = layers
    fit_structural.last_stats = statistics; fit_structural.last_report = reports
    fit_structural.last_programs = programs
    return snapshots


fit_structural.last_stats = {}
fit_structural.last_report = {}
fit_structural.last_programs = []
fit_structural.last_ir = None
fit_structural.last_geometry_guides = None

__all__ = ["fit_structural", "COMPOSITION_DEFAULTS"]
