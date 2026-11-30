"""Vector-informed parameter templates, compiled to editable game primitives.

Analysis may contain circle union/intersection/difference. Final layers never
contain Boolean operations, paths, clipping masks, images or erased colours.
All input/output parameters are in global working-image coordinates until
compile_template(), which returns canvas-coordinate layers using canvas_scale.
region_info.origin (or bbox[:2]) locates a local mask; vector path segments use
global working coordinates. Matches are JSON-safe and retain packed support
masks only as analysis data, never as final drawing instructions.
"""
from __future__ import annotations

import base64
import copy
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from glyphflow_curve_proposals import (analyze_features, boundary_signature,
                                      geometry_candidates, visible_boundary_error)


MAX_PRIMITIVES = 8
DEFAULTS = {
    "analysisMaxSide": 96, "optimizationPasses": 3, "maxCandidates": 10,
    "boundaryWeight": 0.12, "complexityWeight": 0.008,
    "compileMinIoU": 0.72, "beamWidth": 4, "maxPrimitives": 3,
    "glyphTrials": 48,
}
SHAPES = ("circle", "square", "rectangle", "triangle")


def _settings(settings):
    result = dict(DEFAULTS)
    if settings:
        result.update({key: value for key, value in settings.items() if key in result})
    for key in ("analysisMaxSide", "optimizationPasses", "maxCandidates", "beamWidth", "maxPrimitives", "glyphTrials"):
        if isinstance(result[key], bool) or not isinstance(result[key], int) or result[key] < 0:
            raise ValueError(f"{key} must be a nonnegative integer")
    result["analysisMaxSide"] = max(24, min(192, result["analysisMaxSide"]))
    result["optimizationPasses"] = min(8, result["optimizationPasses"])
    if not 1 <= result["maxPrimitives"] <= MAX_PRIMITIVES:
        raise ValueError(f"maxPrimitives must be an integer from 1 to {MAX_PRIMITIVES}")
    result["beamWidth"] = max(1, min(8, result["beamWidth"]))
    result["maxCandidates"] = max(1, min(40, result["maxCandidates"]))
    for key in ("boundaryWeight", "complexityWeight", "compileMinIoU"):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{key} must be finite and nonnegative")
    return result


def _mask(value):
    array = np.asarray(value)
    if array.ndim != 2 or min(array.shape) < 2 or array.size > 8_500_000:
        raise ValueError("region_mask must be a bounded, nonempty 2-D mask")
    if not np.isfinite(array).all():
        raise ValueError("region_mask must be finite")
    return array > 0


def _pack(mask):
    return {"encoding": "packbits-base64", "shape": list(mask.shape),
            "data": base64.b64encode(np.packbits(mask.ravel()).tobytes()).decode("ascii")}


def _unpack(record):
    height, width = map(int, record["shape"])
    if height < 1 or width < 1 or height * width > 8_500_000:
        raise ValueError("Invalid packed analysis-mask dimensions")
    raw = np.frombuffer(base64.b64decode(record["data"], validate=True), dtype=np.uint8)
    if len(raw) * 8 < height * width:
        raise ValueError("Truncated analysis mask")
    return np.unpackbits(raw)[:height * width].reshape(height, width).astype(bool)


def _origin(info):
    value = info.get("origin")
    if value is None:
        bbox = info.get("bbox")
        value = bbox[:2] if isinstance(bbox, (list, tuple)) and len(bbox) >= 2 else [0, 0]
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not all(math.isfinite(float(v)) for v in value):
        raise ValueError("region_info.origin must be [workingX, workingY]")
    return float(value[0]), float(value[1])


def _boundary(mask):
    padded = np.pad(mask, 1)
    interior = padded[1:-1, 1:-1] & padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
    yy, xx = np.nonzero(mask & ~interior)
    points = np.column_stack((xx + 0.5, yy + 0.5))
    if len(points) > 80:
        points = points[np.linspace(0, len(points) - 1, 80).astype(int)]
    return points


def _holes(mask):
    empty = ~mask
    seen = np.zeros_like(mask)
    height, width = mask.shape
    stack = [(x, y) for x in range(width) for y in (0, height - 1)]
    stack.extend((x, y) for y in range(height) for x in (0, width - 1))
    while stack:
        x, y = stack.pop()
        if not (0 <= x < width and 0 <= y < height) or seen[y, x] or not empty[y, x]:
            continue
        seen[y, x] = True
        stack.extend(((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)))
    return empty & ~seen


def _circle_fit(points):
    if len(points) < 3:
        return None
    x, y = np.asarray(points).T
    try:
        cx, cy, constant = np.linalg.lstsq(np.column_stack((2 * x, 2 * y, np.ones(len(x)))), x * x + y * y, rcond=None)[0]
        radius = math.sqrt(max(0, constant + cx * cx + cy * cy))
    except (ValueError, np.linalg.LinAlgError):
        return None
    return (float(cx), float(cy), float(radius)) if radius > 0 else None


def _primitive(shape, x, y, width, height=None, angle=0):
    return {"shape": shape, "x": float(x), "y": float(y), "width": max(0.5, float(width)),
            "height": max(0.5, float(width if height is None else height)), "angle": float(angle) % 360}


def _primitive_mask(primitive, shape):
    yy, xx = np.indices(shape, dtype=np.float32)
    dx, dy = xx + 0.5 - primitive["x"], yy + 0.5 - primitive["y"]
    if primitive["shape"] == "circle":
        return dx * dx + dy * dy <= (primitive["width"] / 2) ** 2
    theta = math.radians(primitive.get("angle", 0))
    u, v = math.cos(theta) * dx + math.sin(theta) * dy, -math.sin(theta) * dx + math.cos(theta) * dy
    width, height = primitive["width"], primitive["height"]
    if primitive["shape"] in ("rectangle", "square"):
        return (abs(u) <= width / 2) & (abs(v) <= height / 2)
    if primitive["shape"] == "triangle":
        return (v >= -height / 2) & (v <= height / 2) & (abs(u) <= width / 2 * (v + height / 2) / height)
    raise ValueError("Unsupported analysis primitive")


def _render(primitives, operation, shape):
    if not primitives:
        return np.zeros(shape, dtype=bool)
    masks = [_primitive_mask(item, shape) for item in primitives]
    if operation == "occlusion":
        return np.logical_or.reduce(masks[:-1]) & ~masks[-1]
    if operation == "difference":
        return masks[0] & ~np.logical_or.reduce(masks[1:])
    if operation == "intersection":
        return np.logical_and.reduce(masks)
    return np.logical_or.reduce(masks)


def _errors(target, rendered):
    intersection = int((target & rendered).sum())
    union = int((target | rendered).sum())
    iou = intersection / max(1, union)
    a, b = _boundary(target), _boundary(rendered)
    if len(a) and len(b):
        distances = np.sqrt(np.square(a[:, None] - b[None, :]).sum(axis=2))
        boundary = float((distances.min(axis=1).mean() + distances.min(axis=0).mean()) / 2)
    else:
        boundary = float(math.hypot(*target.shape))
    return {"iou": iou, "regionError": 1 - iou, "boundaryError": boundary,
            "normalizedBoundaryError": boundary / max(1, math.hypot(*target.shape))}


def _feature_errors(rendered, contour):
    if not contour:
        return {}
    error = visible_boundary_error(rendered, contour["signature"], origin=contour["origin"], scale=contour.get("scale", 1))
    return {"visibleBoundaryError": error["error"], "curveBoundaryError": error["curveError"],
            "cornerBoundaryError": error["cornerError"], "featureBoundaryCoverage": error["coverage"]}


def _score(target, primitives, operation, settings, contour=None):
    rendered = _render(primitives, operation, target.shape)
    error = {**_errors(target, rendered), **_feature_errors(rendered, contour)}
    boundary = error["normalizedBoundaryError"] + error.get("visibleBoundaryError", 0)
    return error["regionError"] + settings["boundaryWeight"] * boundary + settings["complexityWeight"] * len(primitives), error


def _cheap_score(target, primitives, operation, settings, contour=None):
    rendered = _render(primitives, operation, target.shape)
    iou = int((target & rendered).sum()) / max(1, int((target | rendered).sum()))
    feature_error = _feature_errors(rendered, contour).get("visibleBoundaryError", 0)
    return 1 - iou + settings["boundaryWeight"] * feature_error + settings["complexityWeight"] * len(primitives)


def _program_frontier(candidates, target, settings, contour):
    """Keep the fixed beam diverse in actual visible curves and corners."""
    candidates = sorted(candidates, key=lambda item: item[0])
    count = settings["beamWidth"]
    if not contour or count < 2:
        return [program for _, program in candidates[:count]]
    selected = candidates[:max(1, count - 2)]
    kinds = {sample["kind"] for sample in contour["signature"].get("samples", [])}
    remaining = candidates[len(selected):]
    metrics = []
    for score, program in remaining:
        rendered = _render(program, "union", target.shape)
        metrics.append((score, program, _feature_errors(rendered, contour),
                        1 - int((rendered & target).sum()) / max(1, int((rendered | target).sum()))))
    for kind in ("curve", "corner"):
        if kind not in kinds or len(selected) >= count or not metrics:
            continue
        best = min(range(len(metrics)), key=lambda i: metrics[i][2][kind + "BoundaryError"] + .35 * metrics[i][3] + settings["complexityWeight"] * len(metrics[i][1]))
        score, program, _, _ = metrics.pop(best)
        selected.append((score, program))
    selected.extend((score, program) for score, program, _, _ in metrics[:count - len(selected)])
    return [program for _, program in selected]


def _curve_hints(info, origin):
    circles, angles = [], []
    def walk(value):
        if isinstance(value, dict):
            kind = value.get("kind", value.get("type"))
            center, radius = value.get("center"), value.get("radius", value.get("r"))
            if kind in ("arc", "circle") and isinstance(center, (list, tuple)) and len(center) == 2 and isinstance(radius, (int, float)):
                if radius > 0 and all(math.isfinite(float(n)) for n in (*center, radius)):
                    circles.append((float(center[0]) - origin[0], float(center[1]) - origin[1], float(radius)))
            if kind == "line":
                start, end = value.get("start"), value.get("end")
                if isinstance(start, (list, tuple)) and isinstance(end, (list, tuple)) and len(start) == len(end) == 2:
                    dx, dy = float(end[0]) - float(start[0]), float(end[1]) - float(start[1])
                    if math.isfinite(dx) and math.isfinite(dy) and math.hypot(dx, dy) > 0:
                        angles.append(math.degrees(math.atan2(dy, dx)) % 180)
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
    walk(info.get("paths", info.get("segments", [])))
    return list(dict.fromkeys(circles)), list(dict.fromkeys(angles))


def _geometry(mask):
    yy, xx = np.nonzero(mask)
    points = np.column_stack((xx + 0.5, yy + 0.5))
    center = points.mean(axis=0)
    covariance = np.cov(points.T) if len(points) > 2 else np.eye(2)
    _, vectors = np.linalg.eigh(covariance)
    angle = math.degrees(math.atan2(vectors[1, -1], vectors[0, -1])) % 180
    return points, center, angle


def _box(points, angle=0, shape="rectangle"):
    theta = math.radians(angle)
    cosine, sine = math.cos(theta), math.sin(theta)
    u, v = cosine * points[:, 0] + sine * points[:, 1], -sine * points[:, 0] + cosine * points[:, 1]
    uc, vc = (u.min() + u.max()) / 2, (v.min() + v.max()) / 2
    width, height = u.max() - u.min() + 1, v.max() - v.min() + 1
    if shape == "square":
        width = height = (width + height) / 2
    return _primitive(shape, cosine * uc - sine * vc, sine * uc + cosine * vc, width, height, angle)


def _largest_rectangle(mask):
    """One maximal solid rectangle seed, rather than a grid of pixel tiles."""
    heights = np.zeros(mask.shape[1], dtype=int)
    best = (0, None)
    for row in range(mask.shape[0]):
        heights = (heights + 1) * mask[row]
        stack = []
        for column, height in enumerate([*heights, 0]):
            start = column
            while stack and stack[-1][1] > height:
                left, previous = stack.pop()
                area = (column - left) * previous
                if area > best[0]:
                    best = (area, _primitive("rectangle", (left + column) / 2, row + 1 - previous / 2, column - left, previous))
                start = left
            if not stack or stack[-1][1] < height:
                stack.append((start, height))
    return best[1]


def _circle_seeds(mask, hinted):
    points, center, _ = _geometry(mask)
    box = _box(points)
    seeds = list(hinted)
    seeds.append((box["x"], box["y"], (box["width"] + box["height"]) / 4))
    boundary = _boundary(mask)
    fits = [_circle_fit(boundary)]
    radii = np.linalg.norm(boundary - center, axis=1)
    fits.append(_circle_fit(boundary[radii >= np.median(radii)]))
    holes = _holes(mask)
    if holes.any():
        fits.append(_circle_fit(_boundary(holes)))
    # Deterministic arc-circle hypotheses, followed by actual mask optimization.
    rng = np.random.default_rng(20261129)
    for _ in range(28):
        if len(boundary) >= 3:
            fits.append(_circle_fit(boundary[rng.choice(len(boundary), 3, replace=False)]))
    limit = max(mask.shape) * 2
    fitted = [fit for fit in fits if fit and 1 <= fit[2] <= limit and -limit <= fit[0] <= mask.shape[1] + limit and -limit <= fit[1] <= mask.shape[0] + limit]
    if fitted:
        fitted.sort(key=lambda fit: float(np.partition(abs(np.linalg.norm(boundary - np.asarray(fit[:2]), axis=1) - fit[2]), max(0, len(boundary) // 2 - 1))[:max(1, len(boundary) // 2)].mean()))
    seeds.extend(fitted[:6])
    unique = []
    for item in seeds:
        if not any(np.linalg.norm(np.asarray(item) - np.asarray(old)) < 1 for old in unique):
            unique.append(item)
    # Hints are ranked by actual visible support, never by their IR position.
    # In particular, a useful late arc must survive unrelated earlier arcs.
    def support(item):
        distance = abs(np.linalg.norm(boundary - np.asarray(item[:2]), axis=1) - item[2])
        rendered = _primitive_mask(_primitive("circle", item[0], item[1], item[2] * 2), mask.shape)
        iou = int((rendered & mask).sum()) / max(1, int((rendered | mask).sum()))
        return .65 * iou + .35 * float((distance <= 1.5).mean())
    return sorted(unique, key=lambda item: -support(item))[:10]


def _optimize(primitives, operation, target, settings, linked_centres=False, contour=None):
    primitives = copy.deepcopy(primitives)
    best, initial = _score(target, primitives, operation, settings, contour)
    initial_score = best
    diagonal = math.hypot(*target.shape)
    for step in (diagonal * 0.05, diagonal * 0.018, 0.5):
        for _ in range(settings["optimizationPasses"]):
            changed = False
            for index, item in enumerate(list(primitives)):
                keys = ("x", "y", "width") if item["shape"] in ("circle", "square") else ("x", "y", "width", "height", "angle")
                for key in keys:
                    for sign in (-1, 1):
                        candidate = copy.deepcopy(primitives)
                        delta = (3 if key == "angle" else step) * sign
                        candidate[index][key] += delta
                        if key in ("width", "height"):
                            candidate[index][key] = max(1, candidate[index][key])
                        if item["shape"] in ("circle", "square") and key == "width":
                            candidate[index]["height"] = candidate[index]["width"]
                        if linked_centres and key in ("x", "y"):
                            for other in range(len(candidate)):
                                if other != index:
                                    candidate[other][key] += delta
                        score, _ = _score(target, candidate, operation, settings, contour)
                        if score < best - 1e-10:
                            primitives, best, changed = candidate, score, True
                item = primitives[index]
            if not changed:
                break
    rendered = _render(primitives, operation, target.shape)
    return primitives, {"initialScore": initial_score, "optimizedScore": best, "initialError": initial["regionError"],
                        **_errors(target, rendered), **_feature_errors(rendered, contour)}


def _global(primitives, origin, factor=1):
    result = copy.deepcopy(primitives)
    for item in result:
        item.update(x=item["x"] * factor + origin[0], y=item["y"] * factor + origin[1], width=item["width"] * factor, height=item["height"] * factor)
    return result


def _local(match):
    ox, oy = match["origin"]
    return [{**item, "x": item["x"] - ox, "y": item["y"] - oy} for item in match["primitives"]]


def _parameters(name, primitives):
    first = primitives[0]
    result = {key: first[key] for key in ("x", "y", "width", "height", "angle")}
    if first["shape"] == "circle":
        result["R"] = first["width"] / 2
    if len(primitives) == 2 and all(item["shape"] == "circle" for item in primitives):
        result.update(r=primitives[1]["width"] / 2, dx=primitives[1]["x"] - first["x"], dy=primitives[1]["y"] - first["y"])
    return result


def _match(name, operation, primitives, original, origin, settings, hint_usage, fit=None, contour=None):
    rendered = _render([{**item, "x": item["x"] - origin[0], "y": item["y"] - origin[1]} for item in primitives], operation, original.shape)
    error = {**_errors(original, rendered), **_feature_errors(rendered, contour)}
    return {"template": name, "templateName": name, "route": "direct" if len(primitives) == 1 else "composite",
            "coordinateSpace": "working", "origin": list(origin), "params": _parameters(name, primitives),
            "primitives": primitives, "operation": operation, "color": "#ffffff",
            "targetMask": _pack(original), "hintUsage": hint_usage, "fit": {**(fit or {}), **error},
            "initialError": (fit or {}).get("initialError", error["regionError"]), "optimizedError": error["regionError"],
            "errors": {"regionToTemplate": error["regionError"], "templateToLayers": None},
            "score": error["regionError"] + settings["boundaryWeight"] * (error["normalizedBoundaryError"] + error.get("visibleBoundaryError", 0)) + settings["complexityWeight"] * len(primitives),
            "estimatedLayerCost": len(primitives), "occlusionRequirements": [], "compilerSettings": dict(settings)}


def build_template_candidates(region_mask, region_info=None, settings=None):
    """Fit actual primitive/Boolean parameters; vector arcs and lines seed fits."""
    settings = _settings(settings)
    info = dict(region_info or {})
    original = _mask(region_mask)
    if not original.any():
        return []
    origin = _origin(info)
    features = analyze_features(original, info)
    signature = boundary_signature(original, info, features)
    full_contour = {"signature": signature, "origin": origin, "scale": 1}
    guides = geometry_candidates(original, info, max_candidates=max(12, settings["beamWidth"] * 4), features=features)
    factor = max(1, max(original.shape) / settings["analysisMaxSide"])
    width, height = max(2, round(original.shape[1] / factor)), max(2, round(original.shape[0] / factor))
    target = np.asarray(Image.fromarray(original).resize((width, height), Image.Resampling.NEAREST))
    analysis_origin = origin
    if not target.any():
        # A valid one-pixel/thin vector region may fall between every nearest
        # neighbour sample on the bounded analysis grid. Keep its occupied
        # source cells represented; full-resolution replay still decides fit
        # quality and the compiler may honestly reject an undersized region.
        yy, xx = np.nonzero(original)
        x0, y0, x1, y1 = int(xx.min()), int(yy.min()), int(xx.max() + 1), int(yy.max() + 1)
        if (x1 - x0) * (y1 - y0) <= 262144:
            # Prefer its real compact coordinates to magnifying one occupied
            # analysis cell into a fictitiously large source primitive.
            target = original[y0:y1, x0:x1].copy()
            factor = 1
            analysis_origin = (origin[0] + x0, origin[1] + y0)
        else:
            target = np.zeros((height, width), dtype=bool)
            rows = np.minimum(height - 1, ((yy + .5) * height / original.shape[0]).astype(int))
            columns = np.minimum(width - 1, ((xx + .5) * width / original.shape[1]).astype(int))
            target[rows, columns] = True
    # Uniform scale, with tiny edge-rounding differences confined to analysis.
    circles, line_angles = _curve_hints(info, analysis_origin)
    circles.extend((arc["center"][0] - analysis_origin[0], arc["center"][1] - analysis_origin[1], arc["radius"]) for arc in features["arcs"])
    circles = [(x / factor, y / factor, r / factor) for x, y, r in circles]
    contour = {"signature": signature, "origin": analysis_origin, "scale": factor}
    local_guides = [{**item, "x": (item["x"] - analysis_origin[0]) / factor, "y": (item["y"] - analysis_origin[1]) / factor,
                     "width": item["width"] / factor, "height": item["height"] / factor} for item in guides]
    points, center, pca_angle = _geometry(target)
    circle_seeds = _circle_seeds(target, circles)
    seeds = []
    for cx, cy, radius in circle_seeds[:6]:
        seeds.append(("circle", "union", [_primitive("circle", cx, cy, 2 * radius)], False))
    # Keep contour-local starts as genuine geometric programs; names remain
    # primitive families while feature identity survives family deduplication.
    for item in local_guides[:settings["beamWidth"] * 2]:
        name = "isosceles_triangle" if item["shape"] == "triangle" else item["shape"]
        seeds.append((name, "union", [item], False))
    angles = list(dict.fromkeys([0.0, pca_angle, *line_angles[:4]]))
    for angle in angles:
        for name, primitive in (("rectangle", "rectangle"), ("square", "square")):
            seeds.append((name, "union", [_box(points, angle, primitive)], False))
        for turn in (0, 90, 180, 270):
            seeds.append(("isosceles_triangle", "union", [_box(points, angle + turn, "triangle")], False))
    solid_rectangle = _largest_rectangle(target)
    if solid_rectangle:
        seeds.append(("rectangle", "union", [solid_rectangle], False))
    pairs = []
    pair_seeds = circle_seeds[:7] if settings["maxPrimitives"] >= 2 else []
    for a in pair_seeds:
        for b in pair_seeds:
            if a == b:
                continue
            pair = [_primitive("circle", a[0], a[1], a[2] * 2), _primitive("circle", b[0], b[1], b[2] * 2)]
            for name, operation in (("crescent", "difference"), ("lens", "intersection")):
                pairs.append((name, operation, pair, False))
    holes = _holes(target)
    if holes.any() and settings["maxPrimitives"] >= 2:
        inner = _circle_fit(_boundary(holes))
        if inner:
            for outer in circle_seeds[:5]:
                pair = [_primitive("circle", inner[0], inner[1], outer[2] * 2), _primitive("circle", inner[0], inner[1], inner[2] * 2)]
                seeds.append(("ring", "difference", pair, True))
    for name in ("crescent", "lens"):
        candidates = [item for item in pairs if item[0] == name]
        candidates.sort(key=lambda item: _errors(target, _render(item[2], item[1], target.shape))["regionError"])
        seeds.extend(candidates[:2])
    # Genuine bounded grammar: every retained program can add ANY supported
    # primitive. Remaining visible support initializes its geometry; there is
    # no fixed list of permissible primitive programs. Cheap scores prune the
    # beam before expensive joint parameter/boundary refinement.
    direct = [seed[2] for seed in seeds if len(seed[2]) == 1]
    beam = _program_frontier([(_cheap_score(target, program, "union", settings, contour), program) for program in direct], target, settings, contour)
    considered_programs = len(direct)
    for depth in range(2, settings["maxPrimitives"] + 1):
        expanded = []
        for program in beam:
            remaining = target & ~_render(program, "union", target.shape)
            if remaining.sum() < 3:
                continue
            residual_points, _, residual_angle = _geometry(remaining)
            for kind in SHAPES:
                additions = []
                for angle in (0, residual_angle, *line_angles[:2]):
                    if kind == "circle":
                        box = _box(residual_points, angle)
                        additions.append(_primitive("circle", box["x"], box["y"], max(box["width"], box["height"])))
                    else:
                        additions.append(_box(residual_points, angle, kind))
                        if kind == "triangle":
                            additions.append(_box(residual_points, angle + 180, kind))
                if kind == "rectangle":
                    solid_rectangle = _largest_rectangle(remaining)
                    if solid_rectangle:
                        additions.append(solid_rectangle)
                if kind == "circle":
                    additions.extend(_primitive("circle", cx, cy, radius * 2) for cx, cy, radius in circle_seeds[:6])
                # Evaluate every reserved contour guide of this primitive
                # type against the residual, including late curved spans.
                additions.extend(copy.deepcopy(item) for item in local_guides if item["shape"] == kind
                                 and (_primitive_mask(item, target.shape) & remaining).any())
                for addition in additions:
                    candidate = [*copy.deepcopy(program), addition]
                    expanded.append((_cheap_score(target, candidate, "union", settings, contour), candidate))
                    considered_programs += 1
        beam = _program_frontier(expanded, target, settings, contour)
        for program in beam:
            seeds.append(("union_" + "_".join(item["shape"] for item in program), "union", program, False))
        if not beam:
            break
    # Optimize only the best seed for each family, preserving different routes.
    families = {}
    for seed in seeds:
        name, operation, primitives, linked = seed
        if not 1 <= len(primitives) <= settings["maxPrimitives"]:
            continue
        score, _ = _score(target, primitives, operation, settings, contour)
        feature = primitives[0].get("analysis", {}) if len(primitives) == 1 else {}
        key = (name, feature.get("featureKind"), feature.get("pathIndex"), feature.get("featureIndex"))
        if key not in families or score < families[key][0]:
            families[key] = (score, seed)
    matches = []
    hints = {"arcCircles": len(circles), "lineDirections": len(line_angles), "contourFeatures": features["statistics"],
             "localGeometryGuides": len(local_guides), "fallback": "contiguous contour circles/corners + mask PCA"}
    for _, (name, operation, primitives, linked) in families.values():
        initial_global = _global(primitives, analysis_origin, factor)
        initial_local = [{**item, "x": item["x"] - origin[0], "y": item["y"] - origin[1]} for item in initial_global]
        initial_score, initial_error = _score(original, initial_local, operation, settings, full_contour)
        optimized, fit = _optimize(primitives, operation, target, settings, linked, contour)
        global_primitives = _global(optimized, analysis_origin, factor)
        final_local = [{**item, "x": item["x"] - origin[0], "y": item["y"] - origin[1]} for item in global_primitives]
        final_score, _ = _score(original, final_local, operation, settings, full_contour)
        fit["analysisInitialScore"], fit["analysisOptimizedScore"] = fit["initialScore"], fit["optimizedScore"]
        if final_score > initial_score:
            global_primitives, final_score = initial_global, initial_score
        fit.update(initialScore=initial_score, optimizedScore=final_score, initialError=initial_error["regionError"])
        match = _match(name, operation, global_primitives, original, origin, settings, hints, fit, full_contour)
        match["boundarySignature"] = signature
        match["color"] = _colour(info.get("color", "#ffffff"))
        match["grammarStats"] = {"consideredPrograms": considered_programs, "compositionDepth": len(global_primitives),
                                 "maximumDepth": settings["maxPrimitives"], "beamWidth": settings["beamWidth"]}
        if name == "isosceles_triangle":
            match["geometryClass"] = "straight-sided wedge, not a circle difference"
        if operation == "difference":
            match["analysisMeaning"] = "mathematical circle difference; no background-colour eraser is permitted for transparent holes"
        matches.append(match)
    matches = [item for item in matches if len(item["primitives"]) <= settings["maxPrimitives"]]
    return sorted(matches, key=lambda item: item["score"])[:settings["maxCandidates"]]


def optimize_template(match, region_mask=None, settings=None):
    """Public deterministic refinement, also useful for testing a perturbed seed."""
    result = copy.deepcopy(match)
    target = _mask(region_mask) if region_mask is not None else _unpack(match["targetMask"])
    cfg = _settings(settings or match.get("compilerSettings"))
    signature = match.get("boundarySignature") or boundary_signature(target, {"origin": match["origin"]})
    contour = {"signature": signature, "origin": match["origin"], "scale": 1}
    primitives, fit = _optimize(_local(match), match["operation"], target, cfg, match["template"] == "ring", contour)
    result.update(primitives=_global(primitives, match["origin"]), fit=fit, initialError=fit["initialError"], optimizedError=fit["regionError"])
    result["params"] = _parameters(result["template"], result["primitives"])
    result["errors"] = {"regionToTemplate": fit["regionError"], "templateToLayers": None}
    result["score"] = fit["optimizedScore"]
    result["boundarySignature"] = signature
    return result


def _context(value, shape, origin):
    array = np.asarray(value)
    if array.shape[:2] == shape:
        return array
    x, y = map(round, origin)
    if x < 0 or y < 0 or array.shape[0] < y + shape[0] or array.shape[1] < x + shape[1]:
        raise ValueError("Context does not cover the region mask")
    return array[y:y + shape[0], x:x + shape[1]]


def _rgb(colour):
    from PIL import ImageColor
    return np.asarray(ImageColor.getrgb(colour), dtype=np.float32)


def _colour(value):
    rgb = _rgb(value)
    if rgb.shape != (3,):
        raise ValueError("Layer colours must be opaque RGB values")
    return "#" + "".join(f"{int(channel):02x}" for channel in rgb)


def build_composition_candidates(region_mask, region_info=None, target_rgb=None, foreground_mask=None, settings=None):
    """Explore bounded primitive programs and real foreground occlusion.

    With RGB/alpha context, a complete low-cost primitive can be covered by a
    later real foreground primitive of another colour. Covers are explicitly
    recorded, included in cost, and forbidden from painting alpha-zero holes.
    """
    cfg = _settings(settings)
    info = dict(region_info or {})
    target = _mask(region_mask)
    candidates = build_template_candidates(target, info, cfg)
    if not target.any() or target_rgb is None or foreground_mask is None or cfg["maxPrimitives"] < 2:
        return candidates
    origin = _origin(info)
    raw_rgb = np.asarray(_context(target_rgb, target.shape, origin))
    normalized_rgb = np.issubdtype(raw_rgb.dtype, np.floating) and raw_rgb.max(initial=0) <= 1
    rgb = np.asarray(raw_rgb, dtype=np.float32)
    if rgb.ndim != 3 or rgb.shape[2] < 3 or not np.isfinite(rgb).all():
        raise ValueError("target_rgb must have finite RGB channels")
    rgb = rgb[:, :, :3]
    if normalized_rgb:
        rgb = rgb * 255
    raw_foreground = _context(foreground_mask, target.shape, origin)
    if raw_foreground.ndim != 2 or not np.isfinite(raw_foreground).all():
        raise ValueError("foreground_mask must be a finite 2-D alpha/coverage mask")
    foreground = raw_foreground > 0
    contour = {"signature": candidates[0].get("boundarySignature", {}) if candidates else {}, "origin": origin, "scale": 1}
    hints, _ = _curve_hints(info, origin)
    features = analyze_features(target, info)
    hints.extend((arc["center"][0] - origin[0], arc["center"][1] - origin[1], arc["radius"]) for arc in features["arcs"])
    bases = [_primitive("circle", x, y, 2 * r) for x, y, r in _circle_seeds(target, hints)[:6]]
    # Existing different-kind union seeds are also valid overcomplete bases.
    sources = [[base] for base in bases]
    sources.extend(_local(item) for item in candidates[:cfg["beamWidth"]] if item["operation"] == "union")
    for base in sources[:10]:
        painted = _render(base, "union", target.shape)
        extra = painted & ~target
        if not extra.any() or (extra & ~foreground).any():
            continue
        yy, xx = np.nonzero(extra)
        points = np.column_stack((xx + .5, yy + .5))
        colour_values, counts = np.unique(np.uint8(np.clip(rgb[extra], 0, 255)), axis=0, return_counts=True)
        colour = colour_values[np.argmax(counts)]
        colour_hex = "#" + "".join(f"{int(v):02x}" for v in colour)
        if colour_hex == _colour(info.get("color", "#ffffff")):
            # Opaque paint of the same colour cannot subtract its own base.
            # Such mathematical differences previously displaced useful
            # curved programs despite changing no visible colour boundary.
            continue
        _, _, cover_angle = _geometry(extra)
        covers = [_box(points), _primitive("circle", (xx.min() + xx.max() + 1) / 2, (yy.min() + yy.max() + 1) / 2, max(xx.max() - xx.min() + 1, yy.max() - yy.min() + 1)),
                  _box(points, cover_angle, "triangle"), _box(points, cover_angle + 180, "triangle")]
        fitted = _circle_fit(_boundary(extra))
        if fitted:
            covers.append(_primitive("circle", fitted[0], fitted[1], fitted[2] * 2))
        for cover in covers:
            # Optimize the visible contour of the base-minus-cover. The cover
            # remains a real opaque foreground layer, not a transparent eraser.
            primitives = [*base, cover]
            if len(primitives) > cfg["maxPrimitives"]:
                continue
            if len(base) == 1:
                primitives, _ = _optimize(primitives, "occlusion", target, cfg, contour=contour)
            masks = [_primitive_mask(item, target.shape) for item in primitives]
            if any((mask & ~foreground).any() for mask in masks):
                continue
            visible = np.logical_or.reduce(masks[:-1]) & ~masks[-1]
            error = {**_errors(target, visible), **_feature_errors(visible, contour)}
            predicted = rgb.copy()
            for mask in masks[:-1]:
                predicted[mask] = _rgb(info.get("color", "#ffffff"))
            predicted[masks[-1]] = colour
            rgb_error = float(np.square(predicted - rgb).mean() / (255 * 255))
            item = _match("occluded_" + "_".join(p["shape"] for p in primitives), "occlusion", _global(primitives, origin), target, origin, cfg, {"context": "target RGB + real foreground alpha"}, contour=contour)
            item["boundarySignature"] = contour["signature"]
            item["route"] = "composite"
            item["grammarStats"] = {"consideredPrograms": len(sources) * len(covers), "compositionDepth": len(primitives),
                                    "maximumDepth": cfg["maxPrimitives"], "beamWidth": cfg["beamWidth"]}
            item["color"] = info.get("color", "#ffffff")
            item["occlusionRequirements"] = [{"primitiveIndex": len(primitives) - 1, "geometry": _global([primitives[-1]], origin)[0], "color": colour_hex, "role": "real-foreground-cover", "requiresForegroundAlpha": True}]
            item["foregroundMask"] = _pack(foreground)
            item["fit"].update(error, multiColorError=rgb_error)
            item["errors"]["regionToTemplate"] = error["regionError"]
            item["score"] = error["regionError"] + cfg["boundaryWeight"] * (error["normalizedBoundaryError"] + error.get("visibleBoundaryError", 0)) + cfg["complexityWeight"] * len(primitives) + rgb_error
            candidates.append(item)
    candidates = [item for item in candidates if len(item["primitives"]) <= cfg["maxPrimitives"]]
    return sorted(candidates, key=lambda item: item["score"])[:cfg["maxCandidates"]]


def render_template_mask(match):
    """Replay the analytic analysis IR, solely for error checks/atlas previews."""
    return _render(_local(match), match["operation"], _unpack(match["targetMask"]).shape)


def _legal_shape(primitive, colour, scale, minimum):
    if min(primitive["width"], primitive["height"]) * scale + 1e-6 < minimum:
        return None
    return {"kind": "shape", **{key: primitive[key] * scale for key in ("x", "y", "width", "height")},
            "shape": primitive["shape"], "angle": primitive.get("angle", 0) % 360, "color": colour, "previewOnly": True}


def _inside_circle_rectangle(primitive, circle, inside):
    theta = math.radians(primitive["angle"])
    c, s = math.cos(theta), math.sin(theta)
    dx, dy = circle["x"] - primitive["x"], circle["y"] - primitive["y"]
    u, v = c * dx + s * dy, -s * dx + c * dy
    hw, hh = primitive["width"] / 2, primitive["height"] / 2
    if inside:
        return math.hypot(abs(u) + hw, abs(v) + hh) <= circle["width"] / 2 - 1e-4
    distance = math.hypot(max(0, abs(u) - hw), max(0, abs(v) - hh))
    return distance >= circle["width"] / 2 + 1e-4


def _inscribed(primitive, operands, operation):
    """Conservative continuous checks protect holes, beyond pixel sampling."""
    if not all(item["shape"] == "circle" for item in operands):
        return True
    for index, circle in enumerate(operands):
        inside = operation != "difference" or index == 0
        if primitive["shape"] == "circle":
            distance = math.hypot(primitive["x"] - circle["x"], primitive["y"] - circle["y"])
            okay = distance + primitive["width"] / 2 <= circle["width"] / 2 - 1e-4 if inside else distance - primitive["width"] / 2 >= circle["width"] / 2 + 1e-4
        else:
            okay = _inside_circle_rectangle(primitive, circle, inside)
        if not okay:
            return False
    return True


def _subdivide(match, scale, minimum, budget):
    """Greedy large inscribed disks/scan bands; never pixel-grid microtiles."""
    operands = _local(match)
    shape = _unpack(match["targetMask"]).shape
    target = _render(operands, match["operation"], shape)
    minimum_work = minimum / scale
    proposals = []
    yy, xx = np.nonzero(target)
    if not len(xx):
        return []
    # Distance to the analytic disk boundaries determines a genuinely inscribed
    # disk radius for circle difference/intersection templates.
    if all(item["shape"] == "circle" for item in operands) and match["operation"] in ("difference", "intersection"):
        positions = np.linspace(0, len(xx) - 1, min(220, len(xx))).astype(int)
        for position in positions:
            x, y = xx[position] + .5, yy[position] + .5
            margins = []
            for index, circle in enumerate(operands):
                distance = math.hypot(x - circle["x"], y - circle["y"])
                margins.append(distance - circle["width"] / 2 if match["operation"] == "difference" and index else circle["width"] / 2 - distance)
            radius = min(margins) * .995
            if radius * 2 + 1e-6 >= minimum_work:
                primitive = _primitive("circle", x, y, radius * 2)
                if _inscribed(primitive, operands, match["operation"]):
                    proposals.append(primitive)
    band = max(1, math.ceil(minimum_work))
    for height in sorted({band, max(band, band * 2), max(band, int((yy.max() - yy.min() + 1) / 3))}, reverse=True):
        for top in range(int(yy.min()), int(yy.max()) - height + 2, max(1, height // 2)):
            columns = target[top:top + height].all(axis=0)
            transitions = np.diff(np.pad(columns.astype(np.int8), 1))
            for left, right in zip(np.flatnonzero(transitions == 1), np.flatnonzero(transitions == -1)):
                if right - left + 1e-6 >= minimum_work:
                    primitive = _primitive("rectangle", (left + right) / 2, top + height / 2, right - left, height)
                    if _inscribed(primitive, operands, match["operation"]):
                        proposals.append(primitive)
    covered = np.zeros(shape, dtype=bool)
    layers = []
    minimum_gain = max(1, float(target.sum()) * _settings(match.get("compilerSettings"))["complexityWeight"])
    while proposals and len(layers) < budget:
        masks = [_primitive_mask(item, shape) for item in proposals]
        gains = [int((mask & target & ~covered).sum()) - int((mask & ~target).sum()) * 8 for mask in masks]
        chosen = int(np.argmax(gains))
        if gains[chosen] < minimum_gain:
            break
        primitive = proposals.pop(chosen)
        covered |= masks[chosen]
        global_primitive = _global([primitive], match["origin"])[0]
        layer = _legal_shape(global_primitive, match["color"], scale, minimum)
        if layer:
            layers.append(layer)
        if int((target & ~covered).sum()) <= max(1, target.sum() * .015):
            break
    return layers


def _raster_layers(layers, shape, origin, scale, font_path):
    alpha = np.zeros(shape, dtype=np.float32)
    rgb = np.zeros((*shape, 3), dtype=np.float32)
    fonts = None
    for layer in layers:
        if layer["kind"] == "shape":
            primitive = {**layer, "x": layer["x"] / scale - origin[0], "y": layer["y"] / scale - origin[1], "width": layer["width"] / scale, "height": layer["height"] / scale}
            coverage = _primitive_mask(primitive, shape).astype(np.float32)
        else:
            import glyphflow_core as core
            if fonts is None:
                fonts = core._MaskFactory(str(font_path))
            template = fonts.make(layer["glyph"], max(3, round(layer["size"] / scale * core._SS)), layer["angle"], baseline=(layer["bx"] / scale, layer["by"] / scale))
            visible = core._visible(template, layer["x"] / scale - origin[0], layer["y"] / scale - origin[1], shape[1], shape[0])
            coverage = np.zeros(shape, dtype=np.float32)
            if visible:
                _, _, x0, y0, x1, y1, ink = visible
                coverage[y0:y1, x0:x1] = ink
        rgb = rgb * (1 - coverage[:, :, None]) + _rgb(layer["color"]) * coverage[:, :, None]
        alpha = alpha * (1 - coverage) + coverage
    return alpha, rgb


def _glyph_options(match, font_path, allowed, scale, height_limit, text_limit, trials):
    if not font_path or not allowed or trials <= 0:
        return []
    import glyphflow_core as core
    fonts = core._MaskFactory(str(font_path))
    target = _render(_local(match), match["operation"], _unpack(match["targetMask"]).shape)
    yy, xx = np.nonzero(target)
    if not len(xx):
        return []
    center = ((xx.min() + xx.max() + 1) / 2 + match["origin"][0], (yy.min() + yy.max() + 1) / 2 + match["origin"][1])
    desired_height = (yy.max() - yy.min() + 1) * scale
    angles = [0, 90, 180, 270]
    if len(match["primitives"]) == 2:
        a, b = match["primitives"]
        angles = list(dict.fromkeys([math.degrees(math.atan2(b["y"] - a["y"], b["x"] - a["x"])) % 360, *angles]))
    def make_layer(glyph, ratio, code, factor=1.0, angle=0):
        target_height = min(height_limit, desired_height * factor)
        pixels = max(3, round(target_height / scale / ratio * core._SS))
        while pixels >= 3:
            template = fonts.make(glyph, pixels, 0)
            if template["inkHeight"] * scale <= height_limit + 1e-6:
                break
            pixels -= 1
        template = fonts.make(glyph, pixels, angle)
        return {"kind": "text", "glyph": glyph, "x": center[0] * scale, "y": center[1] * scale,
                "size": template["size"] * scale, "angle": angle, "color": match["color"],
                **{key: template[key] * scale for key in ("bx", "by", "inkWidth", "inkHeight")},
                "code": code, "codeLength": len(code), "codeUtf16Units": len(code.encode("utf-16-le")) // 2, "previewOnly": True}

    # Every allowed, actually supported glyph receives one genuine mask probe
    # before any candidate consumes the fine-search allowance. Caller ordering
    # cannot starve a late ○/◯ or a well-fitting thin curve.
    probes = []
    protected = _holes(target)
    if match["operation"] in ("difference", "intersection"):
        protected |= _render(_local(match), "union", target.shape) & ~target
    for glyph in list(dict.fromkeys(allowed)):
        try:
            if not isinstance(glyph, str) or not glyph or any(ord(c) not in fonts.cmap for c in glyph):
                continue
            code = f"<{match['color']}>{glyph}"
            if max(len(code), len(code.encode("utf-16-le")) // 2) > text_limit:
                continue
            box = fonts.run_bbox(glyph, 1000)
            ratio = (box[3] - box[1]) / 1000
            if ratio <= 0:
                continue
            layer = make_layer(glyph, ratio, code, angle=angles[0])
            alpha, _ = _raster_layers([layer], target.shape, match["origin"], scale, font_path)
            error = _errors(target, alpha > .01)["regionError"]
            if ((alpha > .01) & protected).any():
                error += 2
            probes.append((error, glyph, ratio, code, layer))
        except (ValueError, OSError):
            continue
    probes.sort(key=lambda value: (value[0], value[1]))
    options = [probe[4] for probe in probes[:trials]]
    for factor in (0.88, 1.12, 1.0):
        for angle in angles:
            for _, glyph, ratio, code, _ in probes[:max(1, trials // 8)]:
                if len(options) >= trials:
                    return options
                options.append(make_layer(glyph, ratio, code, factor, angle))
    return options


def compile_template(match, font_path=None, allowedGlyphs=(), canvas_scale=1, minShapeSize=52,
                     maxGlyphHeight=174, textLimit=60, layerBudget=24):
    """Return (legal canvas-coordinate typed layers, honest compilation report).

    Partial positive decompositions can return needs_refinement. Unsupported
    geometry returns no layers; minimum dimensions and budget are never faked.
    """
    for name, value in (("canvas_scale", canvas_scale), ("minShapeSize", minShapeSize), ("maxGlyphHeight", maxGlyphHeight)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be finite and positive")
    if isinstance(layerBudget, bool) or not isinstance(layerBudget, int) or not 0 <= layerBudget <= 2000:
        raise ValueError("layerBudget must be an integer from 0 to 2000")
    if isinstance(textLimit, bool) or not isinstance(textLimit, int) or textLimit < 1:
        raise ValueError("textLimit must be a positive integer")
    if not isinstance(match, dict) or match.get("operation") not in ("union", "difference", "intersection", "occlusion"):
        raise ValueError("Unsupported analysis operation")
    if not isinstance(match.get("primitives"), list) or not 1 <= len(match["primitives"]) <= MAX_PRIMITIVES:
        raise ValueError(f"A template requires one to {MAX_PRIMITIVES} analytic primitives")
    for primitive in match["primitives"]:
        if primitive.get("shape") not in SHAPES:
            raise ValueError("Final compilation permits only circle/square/rectangle/triangle primitives")
        for field in ("x", "y", "width", "height", "angle"):
            value = primitive.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"Primitive {field} must be finite")
        if min(primitive["width"], primitive["height"]) <= 0:
            raise ValueError("Primitive dimensions must be positive")
        if primitive["shape"] in ("circle", "square") and abs(primitive["width"] - primitive["height"]) > 1e-6:
            raise ValueError("Circle/square dimensions must be equal")
    match = copy.deepcopy(match)
    match["color"] = _colour(match["color"])
    for requirement in match.get("occlusionRequirements", []):
        requirement["color"] = _colour(requirement["color"])
    cfg = _settings(match.get("compilerSettings"))
    if len(match["primitives"]) > cfg["maxPrimitives"]:
        raise ValueError("Analysis program exceeds its configured maxPrimitives")
    original = _unpack(match["targetMask"])
    local = _local(match)
    template_mask = _render(local, match["operation"], original.shape)
    foreground = _unpack(match["foregroundMask"]) if "foregroundMask" in match else original
    protected_holes = _holes(foreground)
    if match["operation"] in ("difference", "intersection"):
        protected_holes |= _render(local, "union", original.shape) & ~template_mask
    alternatives = []
    requirements = match.get("occlusionRequirements", [])
    if requirements or match["operation"] == "union":
        colours = {item["primitiveIndex"]: item["color"] for item in requirements}
        layers = [_legal_shape(item, colours.get(index, match["color"]), canvas_scale, minShapeSize) for index, item in enumerate(match["primitives"])]
        if all(layers) and len(layers) <= layerBudget:
            alternatives.append((layers, "direct" if len(layers) == 1 else "composite"))
    if not requirements and layerBudget:
        for glyph in _glyph_options(match, font_path, allowedGlyphs, canvas_scale, maxGlyphHeight, textLimit, cfg["glyphTrials"]):
            alternatives.append(([glyph], "glyph"))
        if match["operation"] != "union" or len(match["primitives"]) > 1:
            layers = _subdivide(match, canvas_scale, minShapeSize, layerBudget)
            if layers:
                alternatives.append((layers, "subdivide"))
    best = None
    for layers, route in alternatives:
        alpha, rgb = _raster_layers(layers, original.shape, match["origin"], canvas_scale, font_path)
        visible = alpha > .01
        # True holes remain empty; a black/white paint layer cannot fake alpha.
        if (visible & protected_holes).any():
            continue
        if requirements:
            if (visible & ~foreground).any():
                continue
            colour = _rgb(match["color"])
            visible_region = visible & (np.square(rgb - colour).sum(axis=2) < 16)
        else:
            visible_region = visible
        error = _errors(template_mask, visible_region)
        total = _errors(original, visible_region)
        score = total["regionError"] + cfg["complexityWeight"] * len(layers)
        if best is None or score < best[0]:
            best = score, layers, route, error, total
    if best is None:
        return [], {"status": "unsupported", "route": "subdivide", "template": match["template"],
                    "reason": "No legal bounded-layer decomposition preserves holes under the requested dimensions/font/budget.",
                    "errors": {"regionToTemplate": match["errors"]["regionToTemplate"], "templateToLayers": 1.0},
                    "occlusionRequirements": requirements, "layerCost": 0, "fallback": "local constrained hybrid refinement"}
    _, layers, route, error, total = best
    report = {"status": "compiled" if total["iou"] >= cfg["compileMinIoU"] else "needs_refinement",
              "template": match["template"], "route": route, "layerCost": len(layers),
              "shapeLayers": sum(layer["kind"] == "shape" for layer in layers),
              "textLayers": sum(layer["kind"] == "text" for layer in layers),
              "errors": {"regionToTemplate": match["errors"]["regionToTemplate"], "templateToLayers": error["regionError"]},
              "finalIoU": total["iou"], "boundaryError": total["boundaryError"],
              "holesPreserved": True, "occlusionRequirements": requirements,
              "occlusionLayerCost": len(requirements),
              "multiColorError": match.get("fit", {}).get("multiColorError"),
              "coordinateSpace": "canvas", "canvasScale": canvas_scale,
              "constraints": {"minShapeSize": minShapeSize, "maxGlyphHeight": maxGlyphHeight, "textLimit": textLimit, "layerBudget": layerBudget}}
    if report["status"] == "needs_refinement":
        report["fallback"] = "local constrained hybrid refinement; do not shrink shapes below the minimum"
    return layers, report


__all__ = ["MAX_PRIMITIVES", "build_template_candidates", "build_composition_candidates", "optimize_template", "render_template_mask", "compile_template"]
