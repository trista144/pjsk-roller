"""Local contour features and legal geometric guides, never final paths/masks.

Unlike an unordered fit to a whole colour region, each circular hypothesis is
supported by a contiguous contour span. Pixel-edge fallback paths are analysed
locally too. Genuine corners retain their two straight arms and get triangle
guides; they are not silently converted into arcs. Public coordinates are
global working-image pixels. This module has no dependency on templates.
"""
from __future__ import annotations

import math
import numpy as np
from PIL import Image, ImageFilter


def _origin(info):
    value = info.get("origin")
    if value is None:
        bbox = info.get("bbox", [0, 0])
        value = bbox[:2]
    return np.asarray(value, dtype=np.float64)


def _mask(value):
    array = np.asarray(value)
    if array.ndim != 2 or not array.size or not np.isfinite(array).all():
        raise ValueError("Contour support must be a finite H×W mask")
    return array > 0


def _fit_circle(points):
    points = np.asarray(points, dtype=np.float64)
    if len(points) < 5:
        return None
    mean = points.mean(axis=0)
    xy = points - mean
    try:
        x, y, value = np.linalg.lstsq(np.column_stack((2 * xy, np.ones(len(xy)))), np.square(xy).sum(axis=1), rcond=None)[0]
        radius = math.sqrt(max(0, value + x * x + y * y))
    except (ValueError, np.linalg.LinAlgError):
        return None
    if not math.isfinite(radius) or radius <= 0:
        return None
    center = mean + [x, y]
    error = float(np.sqrt(np.square(np.linalg.norm(points - center, axis=1) - radius).mean()))
    return center, radius, error


def _resample(points, closed=True):
    points = np.asarray(points, dtype=np.float64)
    if len(points) < 3:
        return None, 0
    if closed and np.linalg.norm(points[-1] - points[0]) > 1e-7:
        points = np.vstack((points, points[0]))
    lengths = np.linalg.norm(np.diff(points, axis=0), axis=1)
    keep = np.r_[True, lengths > 1e-7]
    points = points[keep]
    if len(points) < 3:
        return None, 0
    distance = np.r_[0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
    count = min(768, max(8, int(math.ceil(distance[-1]))))
    if distance[-1] < 4:
        return None, 0
    positions = np.linspace(0, distance[-1], count, endpoint=not closed)
    result = np.column_stack([np.interp(positions, distance, points[:, axis]) for axis in (0, 1)])
    return result, float(distance[-1] / (count if closed else max(1, count - 1)))


def _segment_points(segment):
    kind = segment.get("kind")
    if kind == "arc" and "center" in segment and "radius" in segment:
        radius = float(segment["radius"])
        start = math.radians(float(segment.get("startAngle", 0)))
        sweep = math.radians(float(segment.get("sweepAngle", 360)))
        n = min(192, max(8, int(abs(radius * sweep)) + 1))
        angles = np.linspace(start, start + sweep, n)
        return np.asarray(segment["center"]) + radius * np.column_stack((np.cos(angles), np.sin(angles)))
    if "start" not in segment or "end" not in segment:
        return None
    start, end = np.asarray(segment["start"], float), np.asarray(segment["end"], float)
    if kind == "quadratic" and "control" in segment:
        control = np.asarray(segment["control"], float)
        n = min(128, max(6, int(np.linalg.norm(control - start) + np.linalg.norm(end - control)) + 1))
        t = np.linspace(0, 1, n)[:, None]
        return (1 - t) ** 2 * start + 2 * (1 - t) * t * control + t ** 2 * end
    return np.vstack((start, end))


def _line_error(points):
    a, b = points[0], points[-1]
    direction = b - a
    length = np.linalg.norm(direction)
    if length < 1e-7:
        return math.inf
    return float(np.abs((points[:, 0] - a[0]) * direction[1] - (points[:, 1] - a[1]) * direction[0]).mean() / length)


def _boundary(mask):
    padded = np.pad(mask, 1)
    inside = padded[1:-1, 1:-1] & padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
    yy, xx = np.nonzero(mask & ~inside)
    return np.column_stack((xx + .5, yy + .5))


def _normal_field(mask):
    # Zero is the true exterior even when a local mask ends at occupied ink.
    padded = np.pad(np.uint8(mask) * 255, 3)
    blurred = np.asarray(Image.fromarray(padded).filter(ImageFilter.GaussianBlur(1)), dtype=np.float32) / 255
    gy, gx = np.gradient(blurred)
    return gy[3:-3, 3:-3], gx[3:-3, 3:-3]


def analyze_features(region_mask, region_info=None):
    """Return JSON-safe contiguous arcs, corners and lines in working pixels."""
    mask = _mask(region_mask)
    info = dict(region_info or {})
    origin = _origin(info)
    if not mask.any():
        return {"arcs": [], "corners": [], "lines": [], "origin": origin.tolist(), "statistics": {"arcCount": 0, "cornerCount": 0}}
    paths = list(info.get("paths") or [])
    if not paths:
        from glyphflow_vector import _trace, _signed_area
        paths = [{"closed": True, "isHole": _signed_area(loop) < 0,
                  "segments": [{"kind": "line", "start": a.tolist(), "end": b.tolist()} for a, b in zip(loop, np.roll(loop, -1, axis=0))]}
                 for loop in _trace(mask, origin)]
    boundary = _boundary(mask) + origin
    boundary_grid = np.zeros_like(mask)
    boundary_cells = np.floor(boundary - origin).astype(int)
    boundary_grid[boundary_cells[:, 1], boundary_cells[:, 0]] = True
    arcs, corners, lines = [], [], []
    path_count = 0
    for path_index, path in enumerate(paths):
        pieces = []
        for segment_index, segment in enumerate(path.get("segments", [])):
            points = _segment_points(segment)
            if points is None or not np.isfinite(points).all():
                continue
            pieces.extend(points[:-1])
            if segment.get("kind") == "arc":
                radius = float(segment["radius"])
                length = abs(math.radians(float(segment.get("sweepAngle", 360))) * radius)
                if length >= 4:
                    # Only boundary cells within the support tolerance can
                    # matter. Avoid samples × all image-edge allocations.
                    offsets = np.asarray([(x, y) for y in range(-2, 3) for x in range(-2, 3)])
                    cells = np.floor(points - origin).astype(int)[:, None, :] + offsets
                    valid = (cells[:, :, 0] >= 0) & (cells[:, :, 0] < mask.shape[1]) & (cells[:, :, 1] >= 0) & (cells[:, :, 1] < mask.shape[0])
                    xx, yy = np.clip(cells[:, :, 0], 0, mask.shape[1] - 1), np.clip(cells[:, :, 1], 0, mask.shape[0] - 1)
                    near = np.linalg.norm(cells + .5 + origin - points[:, None, :], axis=2)
                    support = float(((near <= 1.6) & valid & boundary_grid[yy, xx]).any(axis=1).mean())
                    if support >= .5:
                        arcs.append({"center": list(map(float, segment["center"])), "radius": radius,
                                     "startAngle": float(segment.get("startAngle", 0)), "sweepAngle": float(segment.get("sweepAngle", 360)),
                                     "points": points.tolist(), "length": length, "error": 0.0,
                                     "pathIndex": path_index, "source": "ir-arc", "support": support, "isHole": bool(path.get("isHole"))})
        sampled, spacing = _resample(pieces, path.get("closed", True))
        if sampled is None:
            continue
        count = len(sampled)
        path_count += 1
        half = max(2, min(count // 5, round(5 / max(spacing, .5))))
        raw_corners = []
        # A raster tip can mimic a tiny circle over a five-pixel window.
        # Its longer straight arms disambiguate it from genuine curvature.
        corner_halves = sorted({half, max(half, min(count // 5, round(9 / max(spacing, .5))))})
        for corner_half in corner_halves:
            for index in range(count):
                indices = (np.arange(index - corner_half, index + corner_half + 1) % count)
                window = sampled[indices]
                left, right = window[:corner_half + 1], window[corner_half:]
                a, b = left[0] - sampled[index], right[-1] - sampled[index]
                la, lb = np.linalg.norm(a), np.linalg.norm(b)
                if min(la, lb) < 2.5:
                    continue
                opening = math.degrees(math.acos(float(np.clip(a @ b / (la * lb), -1, 1))))
                turn = 180 - opening
                straight_error = max(_line_error(left), _line_error(right))
                circle = _fit_circle(window)
                circle_error = circle[2] if circle else math.inf
                if turn >= 36 and straight_error <= .6 and circle_error > max(.5, straight_error * 1.35):
                    raw_corners.append({"point": sampled[index].tolist(), "left": (a / la).tolist(), "right": (b / lb).tolist(),
                                        "openingAngle": opening, "turnAngle": turn, "armLength": float(min(la, lb)),
                                        "pathIndex": path_index, "sampleIndex": index, "source": "contiguous-two-arm-corner",
                                        "strength": turn / (1 + straight_error)})
        selected_corners = []
        for corner in sorted(raw_corners, key=lambda item: -item["strength"]):
            if all(min(abs(corner["sampleIndex"] - old["sampleIndex"]), count - abs(corner["sampleIndex"] - old["sampleIndex"])) > half for old in selected_corners):
                selected_corners.append(corner)
        corners.extend(selected_corners[:16])
        corner_indices = [item["sampleIndex"] for item in selected_corners]
        for physical_span in (8, 14, 22, 34):
            window_size = max(6, round(physical_span / spacing))
            if window_size >= count * .6:
                continue
            for index in range(0, count, max(2, window_size // 4)):
                if any(min(abs(index - old), count - abs(index - old)) < window_size * .4 for old in corner_indices):
                    continue
                points = sampled[np.arange(index - window_size // 2, index + window_size // 2 + 1) % count]
                fit = _fit_circle(points)
                if fit is None:
                    continue
                center, radius, error = fit
                angles = np.unwrap(np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0]))
                sweep = math.degrees(float(angles[-1] - angles[0]))
                length = float(np.linalg.norm(np.diff(points, axis=0), axis=1).sum())
                if 12 <= abs(sweep) <= 165 and 1.2 <= radius <= max(mask.shape) * 4 and error <= .55 + length * .008:
                    arcs.append({"center": center.tolist(), "radius": float(radius), "startAngle": math.degrees(float(angles[0])),
                                 "sweepAngle": sweep, "points": points.tolist(), "length": length, "error": error,
                                 "pathIndex": path_index, "source": "contiguous-local-circle-fit", "support": 1.0,
                                 "isHole": bool(path.get("isHole"))})
        for index in range(0, count, max(3, half)):
            points = sampled[np.arange(index - half, index + half + 1) % count]
            if _line_error(points) < .35 and np.linalg.norm(points[-1] - points[0]) >= 5:
                lines.append({"start": points[0].tolist(), "end": points[-1].tolist(), "length": float(np.linalg.norm(points[-1] - points[0])),
                              "pathIndex": path_index, "source": "contiguous-straight-arm"})
    # Remove duplicate geometric fits while reserving separate visible spans.
    selected = []
    for arc in sorted(arcs, key=lambda item: -(item["length"] * item["support"] / (1 + item["error"]))):
        midpoint = np.asarray(arc["points"])[len(arc["points"]) // 2]
        if any(arc["pathIndex"] == old["pathIndex"] and np.linalg.norm(midpoint - np.asarray(old["points"])[len(old["points"]) // 2]) < 3
               and abs(arc["radius"] - old["radius"]) < max(2, arc["radius"] * .15) for old in selected):
            continue
        selected.append(arc)
        if len(selected) >= 48:
            break
    return {"coordinateSpace": "working", "origin": origin.tolist(), "arcs": selected,
            "corners": sorted(corners, key=lambda item: -item["strength"])[:32], "lines": sorted(lines, key=lambda item: -item["length"])[:24],
            "statistics": {"arcCount": len(selected), "cornerCount": min(32, len(corners)), "lineCount": min(24, len(lines)),
                           "contiguousPaths": path_count, "irArcCount": sum(item["source"] == "ir-arc" for item in selected)}}


def _context(value, shape, origin):
    array = np.asarray(value)
    if array.shape == shape:
        return array > 0
    x, y = map(round, origin)
    if array.ndim != 2 or x < 0 or y < 0 or array.shape[0] < y + shape[0] or array.shape[1] < x + shape[1]:
        raise ValueError("Foreground context does not cover the working mask")
    return array[y:y + shape[0], x:x + shape[1]] > 0


def _contains(mask, point, origin):
    x, y = np.floor(np.asarray(point) - origin).astype(int)
    return 0 <= x < mask.shape[1] and 0 <= y < mask.shape[0] and bool(mask[y, x])


def _coverage(primitive, mask, origin):
    cx, cy = primitive["x"] - origin[0], primitive["y"] - origin[1]
    w, h = primitive["width"], primitive["height"]
    if primitive["shape"] == "circle":
        bounds = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    else:
        vertices = np.asarray([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]]) if primitive["shape"] == "rectangle" else np.asarray([[0, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]])
        angle = math.radians(primitive["angle"])
        vertices = vertices @ np.asarray([[math.cos(angle), math.sin(angle)], [-math.sin(angle), math.cos(angle)]]) + [cx, cy]
        bounds = (*vertices.min(axis=0), *vertices.max(axis=0))
    # The part outside a local/canvas mask is unknown/transparent. Never let
    # a clipped raster test turn an off-canvas disk into an inscribed disk.
    if bounds[0] < -1e-7 or bounds[1] < -1e-7 or bounds[2] > mask.shape[1] + 1e-7 or bounds[3] > mask.shape[0] + 1e-7:
        return 0., 1.
    extent = max(w, h) if primitive["shape"] != "circle" else w / 2
    left, right = max(0, math.floor(cx - extent - 1)), min(mask.shape[1], math.ceil(cx + extent + 1))
    top, bottom = max(0, math.floor(cy - extent - 1)), min(mask.shape[0], math.ceil(cy + extent + 1))
    if right <= left or bottom <= top:
        return 0., 1.
    yy, xx = np.mgrid[top:bottom, left:right]
    dx, dy = xx + .5 - cx, yy + .5 - cy
    if primitive["shape"] == "circle":
        inside = dx * dx + dy * dy <= (w / 2) ** 2
    else:
        angle = math.radians(primitive["angle"])
        u, v = math.cos(angle) * dx + math.sin(angle) * dy, -math.sin(angle) * dx + math.cos(angle) * dy
        inside = (abs(u) <= w / 2) & (abs(v) <= h / 2) if primitive["shape"] == "rectangle" else (v >= -h / 2) & (v <= h / 2) & (abs(u) <= w / 2 * (v + h / 2) / h)
    count = int(inside.sum())
    if not count:
        return 0., 1.
    mass = int((inside & mask[top:bottom, left:right]).sum())
    return float(mass), 1 - mass / count


def _max_rectangle(mask):
    heights = np.zeros(mask.shape[1], dtype=int)
    best, box = 0, None
    for y, row in enumerate(mask):
        heights = np.where(row, heights + 1, 0)
        stack = []
        for x in range(mask.shape[1] + 1):
            height = int(heights[x]) if x < mask.shape[1] else 0
            start = x
            while stack and stack[-1][1] > height:
                left, previous = stack.pop()
                area = previous * (x - left)
                if area > best:
                    best, box = area, (left, y + 1 - previous, x, y + 1)
                start = left
            if not stack or stack[-1][1] < height:
                stack.append((start, height))
    return box


def _rectangle_guides(mask, foreground, origin, features, min_size):
    """Inscribed straight bands at measured, continuous contour directions."""
    yy, xx = np.nonzero(mask)
    points = np.column_stack((xx + .5, yy + .5))
    if len(points) < 4:
        return []
    center = points.mean(axis=0)
    covariance = np.cov(points.T)
    _, vectors = np.linalg.eigh(covariance)
    pca_angle = math.degrees(math.atan2(vectors[1, -1], vectors[0, -1])) % 90
    angles = [pca_angle]
    # Adjacent raster unit edges do not define the oblique arm direction;
    # the locally straight contiguous spans do, without a 15-degree snap.
    for line in features["lines"]:
        delta = np.asarray(line["end"]) - line["start"]
        angle = math.degrees(math.atan2(delta[1], delta[0])) % 90
        if all(min(abs(angle - old), 90 - abs(angle - old)) > 2 for old in angles):
            angles.append(angle)
        if len(angles) >= 4:
            break
    if all(min(abs(old), 90 - abs(old)) > 2 for old in angles):
        angles.append(0.)
    proposals = []
    for angle_index, angle in enumerate(angles):
        theta = math.radians(angle)
        rotation = np.asarray([[math.cos(theta), math.sin(theta)], [-math.sin(theta), math.cos(theta)]])
        projected = (points - center) @ rotation.T
        lower = np.floor(projected.min(axis=0) - 1)
        upper = np.ceil(projected.max(axis=0) + 1)
        width, height = (upper - lower).astype(int)
        rows, columns = np.indices((height, width))
        grid = np.stack((columns + .5 + lower[0], rows + .5 + lower[1]), axis=-1)
        source = grid @ rotation + center
        sx, sy = np.floor(source).astype(int).transpose(2, 0, 1)
        valid = (sx >= 0) & (sy >= 0) & (sx < mask.shape[1]) & (sy < mask.shape[0])
        sx, sy = np.clip(sx, 0, mask.shape[1] - 1), np.clip(sy, 0, mask.shape[0] - 1)
        for scope, domain in (("region-inscribed", mask), ("foreground-safe", foreground)):
            box = _max_rectangle(valid & domain[sy, sx])
            if box is None:
                continue
            x0, y0, x1, y1 = box
            w, h = float(x1 - x0), float(y1 - y0)
            c = (np.asarray([(x0 + x1) / 2, (y0 + y1) / 2]) + lower) @ rotation + center + origin
            primitive = {"kind": "shape", "shape": "rectangle", "x": float(c[0]), "y": float(c[1]),
                         "width": w, "height": h, "angle": float(angle)}
            # The projected sampling grid only proposes geometry. Its full
            # actual rotated ink must pass the same foreground/region test.
            for _ in range(13):
                if min(primitive["width"], primitive["height"]) < min_size:
                    break
                if _coverage(primitive, domain, origin)[1] <= .001 and _coverage(primitive, foreground, origin)[1] <= .001:
                    mass, spill = _coverage(primitive, mask, origin)
                    primitive["analysis"] = {"featureKind": "straight-band", "featureIndex": angle_index, "pathIndex": -1,
                                             "source": "contiguous-line-and-pca-inscribed-rectangle", "scope": scope,
                                             "supportLength": 2 * max(primitive["width"], primitive["height"]), "regionSpill": spill,
                                             "priority": math.sqrt(mass) * .6 - spill}
                    proposals.append(primitive)
                    break
                primitive["width"] -= .5
                primitive["height"] -= .5
    return proposals


def geometry_candidates(region_mask, region_info=None, foreground_mask=None, min_size=1, max_candidates=48, features=None):
    """Return diverse basic shape guides in full working-image coordinates.

    Tangent disks are clipped by no raster mask: their whole ink must be legal
    foreground. A region-inscribed and a foreground-safe route are considered
    separately, allowing later real-colour occluders without faking alpha holes.
    """
    mask = _mask(region_mask)
    if not mask.any() or max_candidates <= 0:
        return []
    if not math.isfinite(min_size) or min_size <= 0:
        raise ValueError("min_size must be positive")
    info = dict(region_info or {})
    origin = _origin(info)
    foreground = _context(foreground_mask, mask.shape, origin) if foreground_mask is not None else mask
    features = features or analyze_features(mask, info)
    proposals = _rectangle_guides(mask, foreground, origin, features, min_size)
    for feature_index, arc in enumerate(features["arcs"]):
        center, radius = np.asarray(arc["center"]), arc["radius"]
        points = np.asarray(arc["points"])
        for fraction in (.2, .5, .8):
            point = points[min(len(points) - 1, round((len(points) - 1) * fraction))]
            unit = (center - point) / max(np.linalg.norm(center - point), 1e-9)
            normal = unit if _contains(mask, point + unit * .8, origin) else -unit
            if not _contains(mask, point + normal * 1.1, origin):
                continue
            for scope, domain in (("region-inscribed", mask), ("foreground-safe", foreground)):
                low, high = min_size / 2, min(radius, max(mask.shape) * 1.2)
                if high < low:
                    continue
                best = None
                for _ in range(8):
                    r = (low + high) / 2
                    c = point + normal * (r + .35)
                    primitive = {"kind": "shape", "shape": "circle", "x": float(c[0]), "y": float(c[1]), "width": 2 * r, "height": 2 * r, "angle": 0.0}
                    _, outside = _coverage(primitive, domain, origin)
                    if outside <= .001:
                        best, low = primitive, r
                    else:
                        high = r
                if best is None:
                    r = min_size / 2
                    c = point + normal * (r + .35)
                    primitive = {"kind": "shape", "shape": "circle", "x": float(c[0]), "y": float(c[1]), "width": 2 * r, "height": 2 * r, "angle": 0.0}
                    if _coverage(primitive, domain, origin)[1] > .001:
                        continue
                    best = primitive
                if _coverage(best, foreground, origin)[1] > .001:
                    continue
                r = best["width"] / 2
                distances = abs(np.linalg.norm(points - np.asarray([best["x"], best["y"]]), axis=1) - r)
                support = float((distances <= 1.25).mean())
                mass, spill = _coverage(best, mask, origin)
                best["analysis"] = {"featureKind": "arc-tangent", "featureIndex": feature_index, "pathIndex": arc["pathIndex"],
                                    "source": arc["source"], "scope": scope, "supportLength": arc["length"] * support,
                                    "arcCoverage": support, "regionSpill": spill, "fitError": arc["error"], "sourceRadius": radius}
                best["analysis"]["priority"] = (arc["length"] * support) / (1 + arc["error"]) + min(8, math.sqrt(mass)) * .1 - spill
                proposals.append(best)
    for index, corner in enumerate(features["corners"]):
        point = np.asarray(corner["point"])
        left, right = np.asarray(corner["left"]), np.asarray(corner["right"])
        bisector = left + right
        norm = np.linalg.norm(bisector)
        if norm < .05:
            continue
        bisector /= norm
        if not _contains(mask, point + bisector, origin):
            continue
        half = math.radians(corner["openingAngle"] / 2)
        required = max(min_size / max(2 * math.sin(half), .01), min_size / max(math.cos(half), .01))
        for length in (max(required, corner["armLength"]), max(required, corner["armLength"] * 1.8)):
            w, h = 2 * length * math.sin(half), length * math.cos(half)
            c = point + bisector * (h / 2)
            primitive = {"kind": "shape", "shape": "triangle", "x": float(c[0]), "y": float(c[1]), "width": float(w), "height": float(h),
                         "angle": math.degrees(math.atan2(bisector[1], bisector[0])) - 90}
            if _coverage(primitive, foreground, origin)[1] > .001:
                continue
            mass, spill = _coverage(primitive, mask, origin)
            primitive["analysis"] = {"featureKind": "corner", "featureIndex": index, "pathIndex": corner["pathIndex"],
                                     "source": corner["source"], "openingAngle": corner["openingAngle"], "supportLength": corner["armLength"] * 2,
                                     "regionSpill": spill, "priority": corner["armLength"] * (1 - spill) + min(4, math.sqrt(mass)) * .1}
            proposals.append(primitive)
    # Reserve feature/shape diversity before priority: one long arc cannot
    # consume every slot and starve a late visible hemline or a true point.
    proposals.sort(key=lambda item: -item["analysis"]["priority"])
    selected, seen_features = [], set()
    # Real corners receive slots even when numerous fitted arc spans have a
    # larger support length. Within each type, reserve distinct visible spans.
    kinds = list(dict.fromkeys(item["analysis"]["featureKind"] for item in proposals))
    first_round = []
    for kind in kinds:
        group, seen = [], set()
        for item in proposals:
            key = (item["analysis"]["pathIndex"], item["analysis"]["featureIndex"])
            if item["analysis"]["featureKind"] == kind and key not in seen:
                group.append(item); seen.add(key)
        first_round.append(group)
    diverse = [group[index] for index in range(max(map(len, first_round), default=0)) for group in first_round if index < len(group)]
    for pass_index in range(2):
        for item in (diverse if pass_index == 0 else proposals):
            key = (item["analysis"]["featureKind"], item["analysis"]["pathIndex"], item["analysis"]["featureIndex"])
            if pass_index == 0 and key in seen_features:
                continue
            if any(item["shape"] == old["shape"] and np.linalg.norm(np.asarray([item["x"], item["y"]]) - [old["x"], old["y"]]) < 1
                   and abs(item["width"] - old["width"]) < 1 and abs(item["height"] - old["height"]) < 1
                   and (item["shape"] == "circle" or abs((item["angle"] - old["angle"] + 180) % 360 - 180) < 2) for old in selected):
                continue
            selected.append(item); seen_features.add(key)
            if len(selected) >= max_candidates:
                return selected
    return selected


def boundary_signature(region_mask, region_info=None, features=None, max_samples=80):
    """Small JSON-safe true-boundary position/normal sample set for ranking."""
    mask = _mask(region_mask)
    info = dict(region_info or {})
    origin = _origin(info)
    features = features or analyze_features(mask, info)
    boundary = _boundary(mask)
    if not len(boundary):
        return {"samples": [], "statistics": features["statistics"]}
    gy, gx = _normal_field(mask)
    raw = []
    for corner in features["corners"]:
        p = np.asarray(corner["point"])
        raw.extend((point, "corner", 1.5) for point in (p, p + np.asarray(corner["left"]) * corner["armLength"] * .5, p + np.asarray(corner["right"]) * corner["armLength"] * .5))
    for arc in features["arcs"]:
        points = np.asarray(arc["points"])
        raw.extend((points[index], "curve", min(2, arc["length"] / 12)) for index in np.linspace(0, len(points) - 1, min(7, len(points))).astype(int))
    samples, seen = [], set()
    # Distribute across raw contour features instead of truncating paths by ID.
    if len(raw) > max_samples * 2:
        raw = [raw[index] for index in np.linspace(0, len(raw) - 1, max_samples * 2).astype(int)]
    for point, kind, weight in raw:
        index = int(np.square(boundary - (np.asarray(point) - origin)).sum(axis=1).argmin())
        q = boundary[index]
        x, y = np.floor(q).astype(int)
        normal = np.asarray([gx[y, x], gy[y, x]])
        length = np.linalg.norm(normal)
        if length < .01 or (x, y, kind) in seen:
            continue
        seen.add((x, y, kind))
        samples.append({"point": (q + origin).tolist(), "normal": (normal / length).tolist(), "kind": kind, "weight": float(weight)})
    if len(samples) > max_samples:
        samples = [samples[index] for index in np.linspace(0, len(samples) - 1, max_samples).astype(int)]
    return {"samples": samples, "statistics": features["statistics"]}


def visible_boundary_error(rendered_mask, signature, origin=(0, 0), scale=1):
    """Position plus tangent-normal error of the actual visible union contour."""
    mask = _mask(rendered_mask)
    samples = signature.get("samples", [])
    if not samples or min(mask.shape) < 2:
        return {"error": 0., "curveError": 0., "cornerError": 0., "coverage": 1.}
    boundary = np.zeros_like(mask)
    points = _boundary(mask)
    if len(points):
        positions = np.floor(points).astype(int); boundary[positions[:, 1], positions[:, 0]] = True
    gy, gx = _normal_field(mask)
    sample_points = (np.asarray([sample["point"] for sample in samples]) - origin) / scale
    offsets = np.asarray([(x, y) for y in range(-3, 4) for x in range(-3, 4)])
    positions = np.floor(sample_points).astype(int)[:, None, :] + offsets
    valid = (positions[:, :, 0] >= 0) & (positions[:, :, 0] < mask.shape[1]) & (positions[:, :, 1] >= 0) & (positions[:, :, 1] < mask.shape[0])
    xx = np.clip(positions[:, :, 0], 0, mask.shape[1] - 1)
    yy = np.clip(positions[:, :, 1], 0, mask.shape[0] - 1)
    distances = np.linalg.norm(positions + .5 - sample_points[:, None, :], axis=2)
    distances[~(valid & boundary[yy, xx])] = np.inf
    chosen = distances.argmin(axis=1)
    rows = np.arange(len(samples))
    distance = distances[rows, chosen]
    normals = np.column_stack((gx[yy[rows, chosen], xx[rows, chosen]], gy[yy[rows, chosen], xx[rows, chosen]]))
    target_normals = np.asarray([sample["normal"] for sample in samples])
    agreement = np.einsum("ij,ij->i", normals, target_normals) / np.maximum(np.linalg.norm(normals, axis=1), 1e-9)
    agreement = np.where(agreement > 1 - 1e-6, 1, np.where(agreement < -1 + 1e-6, -1, agreement))
    angle = np.arccos(np.clip(agreement, -1, 1)) / math.pi
    error = np.where(np.isfinite(distance), .45 * np.minimum(1, distance / 3) + .55 * angle, 1.)
    covered = (distance <= 1.5) & (angle < .25)
    weights = np.asarray([sample["weight"] for sample in samples])
    kinds = np.asarray([sample["kind"] for sample in samples])
    average = lambda values, select: float(np.sum(values[select] * weights[select]) / max(1e-9, weights[select].sum()))
    return {"error": average(error, np.ones(len(samples), bool)), "curveError": average(error, kinds == "curve"),
            "cornerError": average(error, kinds == "corner"), "coverage": average(covered, np.ones(len(samples), bool))}


__all__ = ["analyze_features", "geometry_candidates", "boundary_signature", "visible_boundary_error"]
