"""Color-region vector intermediate representation, not game drawing layers.

The IR contains real closed line/circular-arc/quadratic paths, holes and color
adjacency. ``render_vector`` and default ``region_mask`` rasterize those paths;
source mask RLE is retained separately for topology/error measurement only.
Coordinates and radii use working-image pixels. Arc angles are degrees and
positive sweeps are clockwise in screen coordinates. Intermediate SVG paths
are permitted here; a downstream compiler must replace them with legal game
primitives and evaluate the final replay against the original raster.
"""
from __future__ import annotations

from collections import deque
from pathlib import Path
import json
import math

import numpy as np
from PIL import Image


DEFAULT_SETTINGS = {
    "paletteSize": 12,
    "contourTolerance": 1.2,
    "curveTolerance": 1.5,
    "minRegionArea": 3,
    "maxRegions": 128,
    "maxSegments": 256,
}


def _settings(settings):
    result = dict(DEFAULT_SETTINGS)
    if settings:
        unknown = set(settings) - set(result)
        if unknown:
            raise ValueError("Unknown vector settings: " + ", ".join(sorted(unknown)))
        result.update(settings)
    for key, lower, upper in (("paletteSize", 1, 64), ("minRegionArea", 1, 10000), ("maxRegions", 1, 512), ("maxSegments", 4, 4096)):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or not lower <= value <= upper:
            raise ValueError(f"{key} must be an integer in [{lower}, {upper}].")
        result[key] = int(value)
    for key in ("contourTolerance", "curveTolerance"):
        value = float(result[key])
        if not math.isfinite(value) or not 0.05 <= value <= 20:
            raise ValueError(f"{key} must be finite and between 0.05 and 20 working pixels.")
        result[key] = value
    return result


def _hex(rgb):
    return "#" + "".join(f"{int(round(channel)):02x}" for channel in rgb)


def _rgb(color):
    if isinstance(color, str) and len(color) == 7 and color.startswith("#"):
        return tuple(int(color[index:index + 2], 16) for index in (1, 3, 5))
    return tuple(int(channel) for channel in color)


def _rle(mask, origin=(0, 0)):
    flat = np.asarray(mask, dtype=np.uint8).ravel()
    changes = np.diff(np.pad(flat.astype(np.int8), (1, 1)))
    starts, ends = np.flatnonzero(changes == 1), np.flatnonzero(changes == -1)
    runs = np.column_stack((starts, ends - starts)).ravel().tolist()
    return {"origin": list(origin), "width": int(mask.shape[1]), "height": int(mask.shape[0]), "runs": runs}


def _unrle(data):
    width, height = int(data["width"]), int(data["height"])
    flat = np.zeros(width * height, dtype=bool)
    runs = data["runs"]
    if len(runs) % 2:
        raise ValueError("Invalid region mask RLE.")
    for start, length in zip(runs[::2], runs[1::2]):
        if start < 0 or length < 0 or start + length > len(flat):
            raise ValueError("Region mask RLE exceeds its bounds.")
        flat[start:start + length] = True
    return flat.reshape(height, width)


def _components(labels, valid):
    height, width = labels.shape
    seen = np.zeros((height, width), dtype=bool)
    result = []
    neighbors = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1))
    for y in range(height):
        for x in range(width):
            if seen[y, x] or not valid[y, x]:
                continue
            color = int(labels[y, x])
            seen[y, x] = True
            queue = deque([(x, y)])
            xx, yy = [], []
            while queue:
                cx, cy = queue.popleft()
                xx.append(cx); yy.append(cy)
                for dx, dy in neighbors:
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < width and 0 <= ny < height and not seen[ny, nx] and valid[ny, nx] and labels[ny, nx] == color:
                        seen[ny, nx] = True; queue.append((nx, ny))
            result.append((color, np.asarray(yy, dtype=np.int32), np.asarray(xx, dtype=np.int32)))
    return result


def _signed_area(points):
    points = np.asarray(points, dtype=np.float64)
    return float((points[:, 0] * np.roll(points[:, 1], -1) - np.roll(points[:, 0], -1) * points[:, 1]).sum() / 2)


def _trace(mask, origin):
    """Trace exposed pixel edges with filled pixels on the right side."""
    height, width = mask.shape
    padded = np.pad(mask, 1)
    adjacent = {}
    def add(start, end, direction):
        adjacent.setdefault(start, []).append((end, direction))
    for y, x in zip(*np.nonzero(mask & ~padded[:-2, 1:-1])):
        add((int(x), int(y)), (int(x + 1), int(y)), 0)
    for y, x in zip(*np.nonzero(mask & ~padded[1:-1, 2:])):
        add((int(x + 1), int(y)), (int(x + 1), int(y + 1)), 1)
    for y, x in zip(*np.nonzero(mask & ~padded[2:, 1:-1])):
        add((int(x + 1), int(y + 1)), (int(x), int(y + 1)), 2)
    for y, x in zip(*np.nonzero(mask & ~padded[1:-1, :-2])):
        add((int(x), int(y + 1)), (int(x), int(y)), 3)
    loops = []
    turn_priority = {1: 0, 0: 1, 3: 2, 2: 3}
    for start in list(adjacent):
        while adjacent[start]:
            end, direction = adjacent[start].pop()
            points = [start]
            here = end
            count = 0
            while here != start:
                points.append(here)
                options = adjacent.get(here, [])
                if not options:
                    raise ValueError("Open pixel boundary encountered during region tracing.")
                choice = min(range(len(options)), key=lambda index: turn_priority[(options[index][1] - direction) % 4])
                here, direction = options.pop(choice)
                count += 1
                if count > 4 * width * height + 4:
                    raise ValueError("Region boundary exceeds its finite pixel-edge budget.")
            if len(points) >= 3:
                loops.append(np.asarray(points, dtype=np.float64) + np.asarray(origin))
    return loops


def _line_errors(points):
    start, end = points[0], points[-1]
    delta = end - start
    denominator = float(delta @ delta)
    if denominator < 1e-12:
        return np.linalg.norm(points - start, axis=1)
    t = np.clip(((points - start) @ delta) / denominator, 0, 1)
    return np.linalg.norm(points - (start + t[:, None] * delta), axis=1)


def _rdp_indices(points, tolerance):
    wanted = {0, len(points) - 1}
    pending = [(0, len(points) - 1)]
    while pending:
        left, right = pending.pop()
        if right - left < 2:
            continue
        errors = _line_errors(points[left:right + 1])
        split = left + int(errors.argmax())
        if errors.max() > tolerance and left < split < right:
            wanted.add(split); pending.extend(((left, split), (split, right)))
    return sorted(wanted)


def _closed_simplification(points, tolerance):
    farthest = int(np.square(points - points[0]).sum(axis=1).argmax())
    if farthest == 0:
        return [0]
    first = _rdp_indices(points[:farthest + 1], tolerance)
    second_points = np.vstack((points[farthest:], points[:1]))
    second = [(index + farthest) % len(points) for index in _rdp_indices(second_points, tolerance)]
    return sorted(set(first + second))


def _point(point):
    return [round(float(point[0]), 6), round(float(point[1]), 6)]


def _line(start, end):
    return {"kind": "line", "start": _point(start), "end": _point(end)}


def _arc_open(points, tolerance):
    if len(points) < 5:
        return None
    start, end = points[0], points[-1]
    chord = end - start
    length = float(np.linalg.norm(chord))
    if length < 1e-5:
        return None
    midpoint = (start + end) / 2
    normal = np.array([-chord[1], chord[0]]) / length
    shifted = points - midpoint
    a = 2 * (shifted @ normal)
    b = np.square(shifted).sum(axis=1) - length * length / 4
    denominator = float(a @ a)
    if denominator < 1e-9:
        return None
    center = midpoint + normal * float(a @ b) / denominator
    radius = float(np.linalg.norm(start - center))
    if radius > max(2.0, float(np.ptp(points, axis=0).max())) * 100:
        return None
    residual = np.abs(np.linalg.norm(points - center, axis=1) - radius)
    angles = np.unwrap(np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0]))
    sweep = float(angles[-1] - angles[0])
    if residual.max() > tolerance or not math.radians(18) <= abs(sweep) <= math.radians(355):
        return None
    differences = np.diff(angles)
    if np.mean(differences * sweep >= -1e-5) < 0.85:
        return None
    return {"kind": "arc", "start": _point(start), "end": _point(end), "center": _point(center), "radius": round(radius, 6), "startAngle": round(math.degrees(float(angles[0])), 6), "sweepAngle": round(math.degrees(sweep), 6)}


def _quadratic(points, tolerance):
    if len(points) < 4:
        return None
    lengths = np.linalg.norm(np.diff(points, axis=0), axis=1)
    if lengths.sum() < 1e-9:
        return None
    t = np.concatenate(([0.0], np.cumsum(lengths))) / lengths.sum()
    coefficient = 2 * t * (1 - t)
    denominator = float(coefficient @ coefficient)
    base = (1 - t[:, None]) ** 2 * points[0] + t[:, None] ** 2 * points[-1]
    control = (coefficient[:, None] * (points - base)).sum(axis=0) / denominator
    fitted = base + coefficient[:, None] * control
    if np.linalg.norm(points - fitted, axis=1).max() > tolerance:
        return None
    return {"kind": "quadratic", "start": _point(points[0]), "control": _point(control), "end": _point(points[-1])}


def _fit_open(points, contour_tolerance, curve_tolerance, budget):
    errors = _line_errors(points)
    if len(points) <= 2 or errors.max() <= contour_tolerance or budget <= 1:
        return [_line(points[0], points[-1])]
    arc = _arc_open(points, curve_tolerance)
    if arc is not None:
        return [arc]
    quadratic = _quadratic(points, curve_tolerance)
    if quadratic is not None:
        return [quadratic]
    split = int(errors.argmax())
    if not 0 < split < len(points) - 1:
        split = len(points) // 2
    left_budget = max(1, budget // 2)
    return _fit_open(points[:split + 1], contour_tolerance, curve_tolerance, left_budget) + _fit_open(points[split:], contour_tolerance, curve_tolerance, max(1, budget - left_budget))


def _full_circle(points, tolerance):
    design = np.column_stack((points[:, 0], points[:, 1], np.ones(len(points))))
    solution, *_ = np.linalg.lstsq(design, -np.square(points).sum(axis=1), rcond=None)
    center = -solution[:2] / 2
    squared = float(center @ center - solution[2])
    if squared <= 0:
        return None
    radius = math.sqrt(squared)
    if np.abs(np.linalg.norm(points - center, axis=1) - radius).max() > tolerance:
        return None
    sign = 1 if _signed_area(points) > 0 else -1
    start_angle = math.atan2(points[0, 1] - center[1], points[0, 0] - center[0])
    segments = []
    for index in range(2):
        a0, a1 = start_angle + sign * index * math.pi, start_angle + sign * (index + 1) * math.pi
        start = center + radius * np.array([math.cos(a0), math.sin(a0)])
        end = center + radius * np.array([math.cos(a1), math.sin(a1)])
        segments.append({"kind": "arc", "start": _point(start), "end": _point(end), "center": _point(center), "radius": round(radius, 6), "startAngle": round(math.degrees(a0), 6), "sweepAngle": sign * 180.0})
    return segments


def _fit_path(points, settings):
    area = _signed_area(points)
    span = np.ptp(points, axis=0)
    # Small holes must not disappear just because the global tolerance is
    # larger than their diameter. Their local topology takes precedence.
    tolerance = min(settings["contourTolerance"], max(0.12, float(span.min()) * 0.12))
    curve_tolerance = min(settings["curveTolerance"], max(0.2, float(span.min()) * 0.18))
    selected = _closed_simplification(points, tolerance)
    vertices = points[selected]
    corners = []
    for index in range(len(vertices)):
        incoming, outgoing = vertices[index] - vertices[index - 1], vertices[(index + 1) % len(vertices)] - vertices[index]
        denominator = float(np.linalg.norm(incoming) * np.linalg.norm(outgoing))
        if denominator > 1e-9 and math.degrees(math.acos(float(np.clip(incoming @ outgoing / denominator, -1, 1)))) >= 62:
            corners.append(selected[index])
    segments = None
    if not corners and len(points) >= 12:
        segments = _full_circle(points, curve_tolerance)
    if segments is None:
        breaks = sorted(set(corners))
        if len(breaks) < 2:
            breaks = sorted(set([0, len(points) // 4, len(points) // 2, 3 * len(points) // 4]))
        segments = []
        per_chunk = max(1, settings["maxSegments"] // len(breaks))
        for position, start in enumerate(breaks):
            end = breaks[(position + 1) % len(breaks)]
            chunk = points[start:end + 1] if end > start else np.vstack((points[start:], points[:end + 1]))
            segments.extend(_fit_open(chunk, tolerance, curve_tolerance, per_chunk))
    return {"closed": True, "isHole": area < 0, "winding": "counterclockwise" if area < 0 else "clockwise", "signedSourceArea": round(area, 6), "sourceBoundaryPoints": len(points), "segments": segments}


def _flatten(path):
    points = []
    for segment in path["segments"]:
        start, end = np.asarray(segment["start"]), np.asarray(segment["end"])
        if not points:
            points.append(start)
        if segment["kind"] == "line":
            points.append(end)
        elif segment["kind"] == "arc":
            a0, sweep = math.radians(segment["startAngle"]), math.radians(segment["sweepAngle"])
            count = max(4, min(2048, math.ceil(abs(sweep) * segment["radius"] * 2)))
            angles = a0 + np.linspace(0, sweep, count + 1)[1:]
            arc = np.asarray(segment["center"]) + segment["radius"] * np.column_stack((np.cos(angles), np.sin(angles)))
            points.extend(arc)
            points[-1] = end
        elif segment["kind"] == "quadratic":
            control = np.asarray(segment["control"])
            length = float(np.linalg.norm(start - control) + np.linalg.norm(end - control))
            count = max(8, min(512, math.ceil(length * 2)))
            t = np.linspace(0, 1, count + 1)[1:, None]
            points.extend((1 - t) ** 2 * start + 2 * (1 - t) * t * control + t ** 2 * end)
        else:
            raise ValueError("Unknown vector segment kind.")
    return np.asarray(points, dtype=np.float64)


def _path_bbox(paths, width, height):
    points = np.vstack([_flatten(path) for path in paths])
    return [max(0, int(math.floor(points[:, 0].min()))), max(0, int(math.floor(points[:, 1].min()))), min(width, int(math.ceil(points[:, 0].max()))), min(height, int(math.ceil(points[:, 1].max())))]


def _raster_paths(paths, bbox, supersample=3):
    x0, y0, x1, y1 = bbox
    if x1 <= x0 or y1 <= y0:
        return Image.new("L", (max(1, x1 - x0), max(1, y1 - y0)))
    # Pixel-centre even/odd scan conversion avoids ImageDraw's inclusive edge
    # convention opening/closing one-pixel holes at diagonal contacts. This
    # evaluates path geometry only; source RLE is never consulted.
    starts, ends = [], []
    for path in paths:
        points = _flatten(path)
        if len(points) >= 3:
            starts.append(points); ends.append(np.roll(points, -1, axis=0))
    high_width, high_height = (x1 - x0) * supersample, (y1 - y0) * supersample
    raster = np.zeros((high_height, high_width), dtype=np.uint8)
    if starts:
        first, second = np.vstack(starts), np.vstack(ends)
        for row in range(high_height):
            scan_y = y0 + (row + 0.5) / supersample
            crossing = (first[:, 1] > scan_y) != (second[:, 1] > scan_y)
            a, b = first[crossing], second[crossing]
            if not len(a):
                continue
            intersections = np.sort(a[:, 0] + (b[:, 0] - a[:, 0]) * (scan_y - a[:, 1]) / (b[:, 1] - a[:, 1]))
            for left, right in zip(intersections[::2], intersections[1::2]):
                start = min(high_width, max(0, int(math.ceil((left - x0) * supersample - 0.5))))
                end = max(0, min(high_width, int(math.ceil((right - x0) * supersample - 0.5))))
                if start < end:
                    raster[row, start:end] = 255
    return Image.fromarray(raster).resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS)


def region_mask(ir, region, local=True, source=False):
    """Reconstruct an IR-path bool mask; source=True explicitly reads RLE.

    Default local origin is region['bbox'][:2]. Source local origin is
    region['maskRLE']['origin']; use local=False for a common full-image grid.
    """
    if isinstance(region, (str, int)):
        region = next(item for item in ir["regions"] if item["id"] == region)
    if source:
        mask = _unrle(region["maskRLE"])
        origin = region["maskRLE"]["origin"]
    else:
        mask = np.asarray(_raster_paths(region["paths"], region["bbox"])) >= 128
        origin = region["bbox"][:2]
    if local:
        return mask
    result = np.zeros((ir["height"], ir["width"]), dtype=bool)
    x0, y0 = origin
    result[y0:y0 + mask.shape[0], x0:x0 + mask.shape[1]] = mask
    return result


def _topology(mask):
    padded = np.pad(np.asarray(mask, dtype=bool), 1)
    labels = padded.astype(np.int8)
    components = _components(labels, padded)
    # Background uses the dual four-connectivity: diagonal foreground contacts
    # cannot accidentally open or close an interior hole.
    seen = np.zeros(padded.shape, dtype=bool)
    holes = 0
    for y, x in zip(*np.nonzero(~padded)):
        if seen[y, x]:
            continue
        seen[y, x] = True; queue = deque([(x, y)]); outside = False
        while queue:
            cx, cy = queue.popleft()
            outside |= cx == 0 or cy == 0 or cx == padded.shape[1] - 1 or cy == padded.shape[0] - 1
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < padded.shape[1] and 0 <= ny < padded.shape[0] and not seen[ny, nx] and not padded[ny, nx]:
                    seen[ny, nx] = True; queue.append((nx, ny))
        holes += not outside
    return {"components": len(components), "holes": int(holes)}


def _contains(point, polygon):
    x, y = point
    inside = False
    for first, second in zip(polygon, np.roll(polygon, -1, axis=0)):
        if (first[1] > y) != (second[1] > y) and x < (second[0] - first[0]) * (y - first[1]) / (second[1] - first[1]) + first[0]:
            inside = not inside
    return inside


def render_vector(ir):
    """Replay real IR curves to RGB; original mask RLE is never rendered."""
    canvas = Image.new("RGB", (ir["width"], ir["height"]), _rgb(ir["background"]))
    by_id = {region["id"]: region for region in ir["regions"]}
    for identifier in ir.get("drawOrder", list(by_id)):
        region = by_id[identifier]
        bbox = region["bbox"]
        mask = _raster_paths(region["paths"], bbox)
        color = Image.new("RGB", mask.size, _rgb(region["color"]))
        canvas.paste(color, (bbox[0], bbox[1]), mask)
    return canvas


def vectorize_image(targetRGB, palette, foreground_mask=None, settings=None):
    """Extract topology-aware color regions and actual piecewise curves."""
    settings = _settings(settings)
    target = np.asarray(targetRGB, dtype=np.float32)
    if target.ndim != 3 or target.shape[2] != 3 or min(target.shape[:2]) < 3 or target.shape[0] * target.shape[1] > 600000 or max(target.shape[:2]) > 1024:
        raise ValueError("Vector target must be a nonempty working H×W×3 raster, at most 600k pixels/1024px per side.")
    if not np.isfinite(target).all() or target.min() < 0 or target.max() > 255:
        raise ValueError("Vector target must contain finite RGB values in [0,255].")
    colors = np.asarray([_rgb(color) for color in palette], dtype=np.float32)
    if colors.ndim != 2 or colors.shape[1] != 3 or not 1 <= len(colors) <= 64 or not np.isfinite(colors).all() or colors.min() < 0 or colors.max() > 255:
        raise ValueError("Supply 1–64 valid RGB palette colors.")
    height, width = target.shape[:2]
    valid = np.ones((height, width), dtype=bool)
    alpha = None
    if foreground_mask is not None:
        alpha = np.asarray(foreground_mask, dtype=np.float32)
        if alpha.shape != (height, width) or not np.isfinite(alpha).all() or alpha.min() < 0 or alpha.max() > 1 or alpha.sum() <= 1e-6:
            raise ValueError("foreground_mask must be a nonempty finite H×W alpha mask in [0,1].")
        valid = alpha >= 0.5
        if not valid.any():
            valid = alpha > 0
    labels = np.square(target[:, :, None, :] - colors[None, None, :, :]).sum(axis=3).argmin(axis=2)
    background_pixels = target[~valid] if (~valid).any() else np.concatenate((target[0], target[-1], target[:, 0], target[:, -1]))
    bg_values, bg_counts = np.unique(np.uint8(np.rint(background_pixels)), axis=0, return_counts=True)
    background = bg_values[int(bg_counts.argmax())]
    components = _components(labels, valid)
    color_areas = np.bincount(labels[valid].ravel(), minlength=len(colors))
    retained = []
    dropped_pixels = 0
    for color, yy, xx in components:
        area = len(xx)
        span_x, span_y = int(xx.max() - xx.min() + 1), int(yy.max() - yy.min() + 1)
        rare_or_thin = area >= 2 and (max(span_x, span_y) >= 3 * min(span_x, span_y) or color_areas[color] <= max(12, int(valid.sum() * 0.01)))
        if area < settings["minRegionArea"] and not rare_or_thin:
            dropped_pixels += area
            continue
        retained.append((color, yy, xx))
    # Retain at least the largest component of every palette color before
    # spending the remaining region budget on secondary fragments.
    by_color = {}
    for index, (color, yy, xx) in enumerate(retained):
        if color not in by_color or len(xx) > len(retained[by_color[color]][2]):
            by_color[color] = index
    priority = set(by_color.values())
    ranked = sorted(range(len(retained)), key=lambda index: (index in priority, len(retained[index][2])), reverse=True)
    chosen = ranked[:settings["maxRegions"]]
    dropped_pixels += sum(len(retained[index][2]) for index in ranked[settings["maxRegions"]:])
    retained = [retained[index] for index in chosen]
    retained.sort(key=lambda component: (-len(component[2]), component[0], int(component[1].min()), int(component[2].min())))
    ir = {"schemaVersion": "glyphflow-vector-1.0", "coordinateSpace": "working-pixels", "angleUnits": "degrees-clockwise-screen", "width": width, "height": height, "background": _hex(background), "transparentBackground": alpha is not None, "palette": [_hex(color) for color in colors], "settings": settings, "regions": [], "strokes": [], "curveFeatures": [], "drawOrder": [], "statistics": {}}
    owner = np.full((height, width), -1, dtype=np.int32)
    for index, (color, yy, xx) in enumerate(retained):
        x0, y0, x1, y1 = int(xx.min()), int(yy.min()), int(xx.max() + 1), int(yy.max() + 1)
        mask = np.zeros((y1 - y0, x1 - x0), dtype=bool)
        mask[yy - y0, xx - x0] = True
        loops = _trace(mask, (x0, y0))
        paths = [_fit_path(loop, settings) for loop in loops]
        bbox = _path_bbox(paths, width, height)
        region = {"id": f"r{index:04d}", "color": _hex(colors[color]), "paletteIndex": color, "area": len(xx), "sourceBBox": [x0, y0, x1, y1], "bbox": bbox, "centroid": [round(float(xx.mean() + 0.5), 6), round(float(yy.mean() + 0.5), 6)], "representativePoint": [float(xx[0] + 0.5), float(yy[0] + 0.5)], "paths": paths, "outerContourIndices": [i for i, path in enumerate(paths) if not path["isHole"]], "holeContourIndices": [i for i, path in enumerate(paths) if path["isHole"]], "maskRLE": _rle(mask, (x0, y0)), "adjacentRegionIds": [], "enclosingRegionIds": [], "touchesCanvasBoundary": x0 == 0 or y0 == 0 or x1 == width or y1 == height, "topologyFallback": False}
        source_topology = _topology(mask)
        vector_topology = _topology(region_mask(ir, region))
        if source_topology != vector_topology:
            region["paths"] = [{"closed": True, "isHole": _signed_area(loop) < 0, "winding": "counterclockwise" if _signed_area(loop) < 0 else "clockwise", "signedSourceArea": _signed_area(loop), "sourceBoundaryPoints": len(loop), "segments": [_line(point, loop[(j + 1) % len(loop)]) for j, point in enumerate(loop)]} for loop in loops]
            region["bbox"] = [x0, y0, x1, y1]
            region["topologyFallback"] = True
            vector_topology = _topology(region_mask(ir, region))
        region["topology"] = {"source": source_topology, "vector": vector_topology, "preserved": source_topology == vector_topology}
        region["segmentBudgetExceededForTopology"] = any(len(path["segments"]) > settings["maxSegments"] for path in region["paths"])
        ir["regions"].append(region)
        ir["drawOrder"].append(region["id"])
        owner[yy, xx] = index
        centered = np.column_stack((xx - xx.mean(), yy - yy.mean())).astype(np.float64)
        if len(xx) >= 3:
            values, vectors = np.linalg.eigh(centered.T @ centered / len(xx))
            major = vectors[:, -1]
            elongation = math.sqrt(float((values[-1] + 0.1) / (values[0] + 0.1)))
            if elongation >= 2.8:
                ir["strokes"].append({"regionId": region["id"], "color": region["color"], "center": region["centroid"], "principalAngle": math.degrees(math.atan2(major[1], major[0])), "elongation": elongation, "area": len(xx), "source": "color-region-geometry"})
        for path_index, path in enumerate(region["paths"]):
            for segment_index, segment in enumerate(path["segments"]):
                if segment["kind"] != "line":
                    ir["curveFeatures"].append({"regionId": region["id"], "pathIndex": path_index, "segmentIndex": segment_index, **segment})
    adjacency = [set() for _ in ir["regions"]]
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        ya, yb = (slice(0, -dy), slice(dy, None)) if dy else (slice(None), slice(None))
        if dx == 1:
            xa, xb = slice(0, -1), slice(1, None)
        elif dx == -1:
            xa, xb = slice(1, None), slice(0, -1)
        else:
            xa = xb = slice(None)
        first, second = owner[ya, xa], owner[yb, xb]
        different = (first >= 0) & (second >= 0) & (first != second)
        for a, b in np.unique(np.column_stack((first[different], second[different])), axis=0):
            adjacency[int(a)].add(int(b)); adjacency[int(b)].add(int(a))
    for index, region in enumerate(ir["regions"]):
        region["adjacentRegionIds"] = [ir["regions"][other]["id"] for other in sorted(adjacency[index])]
        point = region["representativePoint"]
        for other in ir["regions"]:
            if other["id"] == region["id"]:
                continue
            if any(_contains(point, _flatten(path)) for path in other["paths"] if not path["isHole"]):
                region["enclosingRegionIds"].append(other["id"])
    rendered = np.asarray(render_vector(ir), dtype=np.float32)
    quantized = colors[labels].copy()
    quantized[~valid] = background
    segment_counts = {kind: 0 for kind in ("line", "arc", "quadratic")}
    mismatches = 0
    for region in ir["regions"]:
        for path in region["paths"]:
            for segment in path["segments"]:
                segment_counts[segment["kind"]] += 1
        mismatches += int(np.count_nonzero(region_mask(ir, region, local=False) ^ region_mask(ir, region, local=False, source=True)))
    ir["statistics"] = {"regionCount": len(ir["regions"]), "originalComponentCount": len(components), "droppedPixels": dropped_pixels, "paletteColorCount": len(colors), "segmentCounts": segment_counts, "segmentCount": sum(segment_counts.values()), "pathCount": sum(len(region["paths"]) for region in ir["regions"]), "holeCount": sum(region["topology"]["vector"]["holes"] for region in ir["regions"]), "explicitHoleContourCount": sum(len(region["holeContourIndices"]) for region in ir["regions"]), "topologyFallbackRegions": sum(region["topologyFallback"] for region in ir["regions"]), "topologyPreserved": all(region["topology"]["preserved"] for region in ir["regions"]), "originalToVectorMse": float(np.square(target - rendered).mean()), "originalToVectorMae": float(np.abs(target - rendered).mean()), "paletteQuantizationMse": float(np.square(target - quantized).mean()), "regionMaskMismatchPixels": mismatches, "segmentBudgetExceededForTopology": any(region["segmentBudgetExceededForTopology"] for region in ir["regions"]), "maxSegmentsInterpretation": "per contour fitting target; explicit exact-boundary fallback may exceed it to preserve raster topology", "renderSource": "actual-line-arc-quadratic-paths", "gameLayerFormat": False}
    if alpha is not None:
        ir["foregroundMaskRLE"] = _rle(valid)
    return ir


def _svg_path(path):
    segments = path["segments"]
    if not segments:
        return ""
    start = segments[0]["start"]
    parts = [f"M{start[0]:.6g},{start[1]:.6g}"]
    for segment in segments:
        end = segment["end"]
        if segment["kind"] == "line":
            parts.append(f"L{end[0]:.6g},{end[1]:.6g}")
        elif segment["kind"] == "arc":
            radius = segment["radius"]
            parts.append(f"A{radius:.6g},{radius:.6g} 0 {int(abs(segment['sweepAngle']) > 180)} {int(segment['sweepAngle'] > 0)} {end[0]:.6g},{end[1]:.6g}")
        elif segment["kind"] == "quadratic":
            control = segment["control"]
            parts.append(f"Q{control[0]:.6g},{control[1]:.6g} {end[0]:.6g},{end[1]:.6g}")
    if path.get("closed"):
        parts.append("Z")
    return " ".join(parts)


def write_vector_artifacts(ir, output_dir):
    """Write inspectable intermediate paths, their IR and true curve replay."""
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    json_path, svg_path, png_path = output / "vector-ir.json", output / "vector.svg", output / "vector-preview.png"
    json_path.write_text(json.dumps(ir, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{ir["width"]}" height="{ir["height"]}" viewBox="0 0 {ir["width"]} {ir["height"]}">', '<title>Intermediate color-region curves; not editable game-layer output</title>']
    if not ir.get("transparentBackground"):
        lines.append(f'<rect width="100%" height="100%" fill="{ir["background"]}"/>')
    by_id = {region["id"]: region for region in ir["regions"]}
    for identifier in ir["drawOrder"]:
        region = by_id[identifier]
        data = " ".join(_svg_path(path) for path in region["paths"])
        lines.append(f'<path id="{identifier}" d="{data}" fill="{region["color"]}" fill-rule="evenodd"/>')
    lines.append("</svg>")
    svg_path.write_text("\n".join(lines), encoding="utf-8")
    render_vector(ir).save(png_path)
    return {"ir": str(json_path), "svg": str(svg_path), "preview": str(png_path)}
