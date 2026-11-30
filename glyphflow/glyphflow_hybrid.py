"""Rate/distortion-limited basic-shape + real-glyph collage fitting.

Shapes are only rectangles, squares, circles and isosceles triangles. Text
uses glyphflow_core's real, uniformly scaled font masks. The solver first
considers large color regions, then admits a limited number of text layers.
Every checkpoint is independently refined and ablated; its layer count is a
ceiling rather than a target. ``fit_hybrid.last_stats[checkpoint]`` records
deterministic quality and pruning measurements, without timing values.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import math

import numpy as np
from PIL import Image, ImageDraw

import glyphflow_core as core
from glyphflow_contours import ContourObjective

DEFAULT_SETTINGS = {
    "minShapeSize": 52.0,
    "minGlyphHeight": 18.0,
    "maxTextLayers": 24,
    "shapeWarmupLayers": 24,
    "minRelativeGain": 0.00015,
    "layerPenalty": 0.00025,
    "pruneRelativeTolerance": 0.002,
    "refinementPasses": 2,
    "contourStrength": 0.0,
}


def extract_hybrid_palette(target, palette=12):
    """Extract distinct frequent actual pixel colors for flat-color artwork.

    Frequency-weighted farthest-point sampling avoids median-cut spending most
    slots on near-identical large-fill colors. Prefer calling this on the
    normalized *full-resolution* raster before downsampling narrow outlines;
    pass its colors explicitly to ``fit_hybrid``. Explicit candidates are
    retained exactly: they may have been extracted before thin-line colors
    were blended by downsampling, and must not be snapped back to that blend.
    A requested count is a ceiling: colors within RGB distance 16 are merged.
    """
    target = np.asarray(target)
    if target.ndim != 3 or target.shape[2] != 3 or not target.size:
        raise ValueError("Palette target must be a nonempty H×W×3 RGB array.")
    if target.shape[0] * target.shape[1] > core._MAX_CANVAS_PIXELS:
        raise ValueError("Palette target exceeds 32 million pixels.")
    if not np.isfinite(target).all() or target.min() < 0 or target.max() > 255:
        raise ValueError("Palette target requires finite RGB values between 0 and 255.")
    flat = np.uint8(np.rint(target)).reshape(-1, 3)
    # Bound histogram memory for large photographic inputs; every retained
    # representative is nevertheless an actual input pixel, never a centroid.
    stride = max(1, math.ceil(len(flat) / 4_000_000))
    pixels, counts = np.unique(flat[::stride], axis=0, return_counts=True)
    pixels = pixels.astype(np.float32)
    if not isinstance(palette, (int, np.integer)) or isinstance(palette, bool):
        if isinstance(palette, (str, bytes)):
            raise ValueError("palette must be a color count or a sequence of colors.")
        desired = [core._rgb(color) for color in palette]
        if not 1 <= len(desired) <= 64:
            raise ValueError("Explicit palette must contain 1–64 colors.")
        result = []
        for color in desired:
            actual = np.asarray(color, dtype=np.float32)
            if not any(np.array_equal(actual, prior) for prior in result):
                result.append(actual)
        return np.asarray(result, dtype=np.float32)
    count = core._integer(palette, "palette color count", 1, 64)
    if len(pixels) <= count:
        return pixels
    # Single-occurrence resampling/JPEG noise must not displace a recurring
    # ink color. Small targets retain all candidates instead.
    frequent = counts >= (2 if len(flat) >= 4096 else 1)
    if frequent.any():
        pixels, counts = pixels[frequent], counts[frequent]
    if len(pixels) > 40_000:
        selected_candidates = np.argsort(-counts, kind="stable")[:40_000]
        pixels, counts = pixels[selected_candidates], counts[selected_candidates]
    selected = [int(counts.argmax())]
    minimum_distance = np.square(pixels - pixels[selected[0]]).sum(axis=1)
    frequency = np.sqrt(counts.astype(np.float64))
    while len(selected) < min(count, len(pixels)):
        scores = frequency * minimum_distance
        scores[minimum_distance < 16.0 ** 2] = -1
        index = int(scores.argmax())
        if scores[index] < 0:
            break
        selected.append(index)
        minimum_distance = np.minimum(minimum_distance, np.square(pixels - pixels[index]).sum(axis=1))
    return pixels[selected].astype(np.float32)


class _Shapes:
    def __init__(self):
        self.cache = OrderedDict()

    def make(self, shape, width, height, angle):
        ss = core._SS
        w, h = max(1, math.ceil(width * ss - 1e-6)), max(1, math.ceil(height * ss - 1e-6))
        if shape in {"circle", "square"}:
            h = w
        key = shape, w, h, round(angle % 360, 5)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if max(w, h) > 8192 or w * h > 12_000_000:
            raise ValueError("Shape raster exceeds the working memory limit.")
        pad = 3 * ss
        tile = Image.new("L", (w + pad * 2, h + pad * 2))
        draw = ImageDraw.Draw(tile)
        box = (pad, pad, pad + w - 1, pad + h - 1)
        if shape in {"rectangle", "square"}:
            draw.rectangle(box, fill=255)
        elif shape == "circle":
            draw.ellipse(box, fill=255)
        elif shape == "triangle":
            draw.polygon(((pad + (w - 1) / 2, pad), (pad, pad + h - 1), (pad + w - 1, pad + h - 1)), fill=255)
        else:
            raise ValueError(f"Unsupported basic shape: {shape!r}")
        rotated = tile.rotate(-angle, Image.Resampling.BICUBIC, expand=True)
        pivot_x, pivot_y = rotated.width / 2, rotated.height / 2
        down_w, down_h = math.ceil(rotated.width / ss), math.ceil(rotated.height / ss)
        padded = Image.new("L", (down_w * ss, down_h * ss))
        padded.paste(rotated, (0, 0))
        down = padded.resize((down_w, down_h), Image.Resampling.LANCZOS)
        crop = down.getbbox()
        alpha = np.asarray(down.crop(crop), dtype=np.float32) / 255
        result = {
            "alpha": alpha, "pivotX": pivot_x / ss - crop[0],
            "pivotY": pivot_y / ss - crop[1], "shape": shape,
            "width": w / ss, "height": h / ss, "angle": angle % 360,
        }
        self.cache[key] = result
        if len(self.cache) > 192:
            self.cache.popitem(last=False)
        return result


def _settings(settings):
    result = dict(DEFAULT_SETTINGS)
    if settings:
        unknown = set(settings) - set(result)
        if unknown:
            raise ValueError("Unknown hybrid settings: " + ", ".join(sorted(unknown)))
        result.update(settings)
    for key in ("minShapeSize", "minGlyphHeight"):
        result[key] = core._number(result[key], key, 1, 4096)
    for key in ("maxTextLayers", "shapeWarmupLayers"):
        result[key] = core._integer(result[key], key, 0, 1000)
    result["refinementPasses"] = core._integer(result["refinementPasses"], "refinementPasses", 0, 4)
    for key in ("minRelativeGain", "layerPenalty", "pruneRelativeTolerance"):
        result[key] = core._number(result[key], key, 0, 0.25)
    result["contourStrength"] = core._number(result["contourStrength"], "contourStrength", 0, 10)
    return result


def _protected_alpha_holes(mask):
    """Find enclosed alpha-zero holes and preserve a nonempty inner core.

    Eight-connected alpha-zero pixels reaching the canvas border are exterior.
    This dual background connectivity avoids false pinholes formed by diagonal
    antialias halos on an ordinary thin stroke. Each genuinely enclosed zero
    component gets a one-pixel four-neighbour AA rim, except tiny holes without
    an eroded core: those remain protected in their entirety.
    """
    transparent = np.asarray(mask) <= 1e-6
    height, width = transparent.shape
    reached = np.zeros_like(transparent)
    queue = deque()
    for x in range(width):
        for y in (0, height - 1):
            if transparent[y, x] and not reached[y, x]:
                reached[y, x] = True; queue.append((x, y))
    for y in range(height):
        for x in (0, width - 1):
            if transparent[y, x] and not reached[y, x]:
                reached[y, x] = True; queue.append((x, y))
    neighbors = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1))
    while queue:
        x, y = queue.popleft()
        for dx, dy in neighbors:
            nx, ny = x + dx, y + dy
            if 0 <= nx < width and 0 <= ny < height and transparent[ny, nx] and not reached[ny, nx]:
                reached[ny, nx] = True; queue.append((nx, ny))
    holes = transparent & ~reached
    padded = np.pad(holes, 1)
    eroded = holes & padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
    core = np.zeros_like(holes)
    seen = np.zeros_like(holes)
    count = 0
    for y, x in zip(*np.nonzero(holes)):
        if seen[y, x]:
            continue
        count += 1; seen[y, x] = True; queue.append((int(x), int(y)))
        component = []
        while queue:
            cx, cy = queue.popleft(); component.append((cx, cy))
            for dx, dy in neighbors:
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < width and 0 <= ny < height and holes[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True; queue.append((nx, ny))
        inner = [(cx, cy) for cx, cy in component if eroded[cy, cx]]
        for cx, cy in inner or component:
            core[cy, cx] = True
    return holes, core, count


def _make_foreground_guard(mask, max_layer_spill=0.03, max_outside_excess=0.03, contour_fidelity=False):
    """Shared physical-coverage guard for greedy fitting and program replay."""
    height, width = mask.shape
    padded = np.pad(mask, 1, mode="edge")
    dilated = np.maximum.reduce([padded[y:y + height, x:x + width] for y in range(3) for x in range(3)])
    outside = 1 - mask
    holes, core, count = _protected_alpha_holes(mask)
    far_outside = None
    if contour_fidelity:
        support = mask >= min(.5, float(mask.max()) * .5)
        expanded = np.pad(support, 3)
        near = np.maximum.reduce([expanded[3 + dy:3 + dy + height, 3 + dx:3 + dx + width]
                                  for dy in range(-3, 4) for dx in range(-3, 4) if dx * dx + dy * dy <= 9])
        far_outside = ~near
    return {"outside": outside, "strictOutside": 1 - dilated,
            "maxLayerSpill": max_layer_spill,
            "maxOutsideExcessMass": max_outside_excess * float(outside.sum()),
            "protectedHoles": holes, "protectedHoleCore": core,
            "protectedHoleCount": count, "maxProtectedHoleAlpha": 1 / 255.0,
            "farOutside": far_outside, "maxFarOutsideAlpha": .05,
            "exteriorContourToleranceWorkingPixels": 3}


def _hole_alpha_max(coverage, guard, x0=0, y0=0):
    """Measure actual drawn alpha over protected interior, never clip it."""
    if guard is None or not guard.get("protectedHoleCount", 0):
        return 0.0
    core = guard["protectedHoleCore"][y0:y0 + coverage.shape[0], x0:x0 + coverage.shape[1]]
    return float(coverage[core].max()) if core.any() else 0.0


def _far_alpha_max(coverage, guard, x0=0, y0=0):
    if guard is None or guard.get("farOutside") is None:
        return 0.0
    outside = guard["farOutside"][y0:y0 + coverage.shape[0], x0:x0 + coverage.shape[1]]
    return float(coverage[outside].max()) if outside.any() else 0.0


def _paint(current, descriptor, shapes, fonts, coverage=None):
    template = _template(descriptor, shapes, fonts)
    visible = core._visible(template, descriptor["x"], descriptor["y"], current.shape[1], current.shape[0])
    if visible is not None:
        _, _, x0, y0, x1, y1, alpha = visible
        a3 = alpha[:, :, None]
        current[y0:y1, x0:x1] = current[y0:y1, x0:x1] * (1 - a3) + descriptor["rgb"] * a3
        if coverage is not None:
            coverage[y0:y1, x0:x1] = coverage[y0:y1, x0:x1] * (1 - alpha) + alpha
    return template, visible


def _template(descriptor, shapes, fonts):
    if descriptor["kind"] == "shape":
        return shapes.make(descriptor["shape"], descriptor["width"], descriptor["height"], descriptor["angle"])
    return fonts.make(descriptor["glyph"], descriptor["pixels"], descriptor["angle"], baseline=descriptor.get("baseline"))


def _image(descriptors, background, width, height, shapes, fonts, return_coverage=False):
    current = np.empty((height, width, 3), dtype=np.float32)
    current[:] = background
    coverage = np.zeros((height, width), dtype=np.float32) if return_coverage else None
    for descriptor in descriptors:
        _paint(current, descriptor, shapes, fonts, coverage)
    return (current, coverage) if return_coverage else current


def _components(target, colors, full_resolution=False, foreground_mask=None):
    """Coarse connected target-color regions, retaining full-image positions."""
    height, width = target.shape[:2]
    step = 1 if full_resolution else max(1, math.ceil(max(width / 128, height / 96)))
    small = target[::step, ::step]
    labels = np.square(small[:, :, None, :] - colors[None, None, :, :]).sum(axis=3).argmin(axis=2)
    seen = np.full(labels.shape, -1, dtype=np.int32)
    if foreground_mask is not None:
        seen[foreground_mask[::step, ::step] <= 1e-4] = -2
    sizes = []
    for y in range(labels.shape[0]):
        for x in range(labels.shape[1]):
            if seen[y, x] != -1:
                continue
            component = len(sizes)
            seen[y, x] = component
            queue = deque([(x, y)])
            count = 0
            while queue:
                cx, cy = queue.popleft()
                count += 1
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1), (cx - 1, cy - 1), (cx + 1, cy - 1), (cx - 1, cy + 1), (cx + 1, cy + 1)):
                    if 0 <= nx < labels.shape[1] and 0 <= ny < labels.shape[0] and seen[ny, nx] == -1 and labels[ny, nx] == labels[y, x]:
                        seen[ny, nx] = component
                        queue.append((nx, ny))
            sizes.append(count)
    expanded = np.repeat(np.repeat(seen, step, axis=0), step, axis=1)[:height, :width]
    chosen = sorted(range(len(sizes)), key=lambda index: sizes[index], reverse=True)[:256 if full_resolution else 128]
    result = []
    for index in chosen:
        if sizes[index] < 3:
            continue
        component_mask = expanded == index
        if foreground_mask is not None:
            component_mask &= foreground_mask > 1e-4
        yy, xx = np.nonzero(component_mask)
        if len(xx) < 3:
            continue
        result.append((yy, xx))
    return result


def _glyph_geometry(fonts, glyphs):
    """True-mask principal axes, spans and ink centroids per uniform em."""
    result = []
    for glyph in glyphs:
        template = fonts.make(glyph, 240, 0)
        alpha = template["alpha"]
        yy, xx = np.nonzero(alpha > 0.2)
        if len(xx) < 2:
            continue
        mass = alpha[yy, xx].astype(np.float64)
        x = xx.astype(np.float64) + 0.5 - template["pivotX"]
        y = yy.astype(np.float64) + 0.5 - template["pivotY"]
        cx, cy = float((x * mass).sum() / mass.sum()), float((y * mass).sum() / mass.sum())
        dx, dy = x - cx, y - cy
        covariance = np.array([[(dx * dx * mass).sum(), (dx * dy * mass).sum()], [(dx * dy * mass).sum(), (dy * dy * mass).sum()]]) / mass.sum()
        values, vectors = np.linalg.eigh(covariance)
        axis = vectors[:, -1]
        major = axis[0] * dx + axis[1] * dy
        minor = -axis[1] * dx + axis[0] * dy
        major_span, minor_span = float(np.ptp(major) + 1), float(np.ptp(minor) + 1)
        result.append({
            "glyph": glyph, "angle": math.degrees(math.atan2(axis[1], axis[0])),
            "majorPerEm": major_span / template["size"],
            "aspect": max(1.0, major_span / max(1.0, minor_span)),
            "centroidXPerEm": cx / template["size"],
            "centroidYPerEm": cy / template["size"],
        })
    return result


def _text_region_candidates(regions, residual, geometry, fonts, minimum_height, maximum_height, angles, budget):
    """Match small/elongated residual components with uniform real glyphs."""
    if not geometry or budget <= 0:
        return []
    total_area = residual.size
    ranked = []
    for yy, xx in regions:
        error = residual[yy, xx].astype(np.float64)
        active = error > max(0.01, float(error.max()) * 0.03)
        if active.sum() < 3:
            continue
        x, y, mass = xx[active].astype(np.float64), yy[active].astype(np.float64), error[active]
        total = float(mass.sum())
        if total < 1e-4:
            continue
        cx, cy = float((x * mass).sum() / total), float((y * mass).sum() / total)
        dx, dy = x - cx, y - cy
        covariance = np.array([[(dx * dx * mass).sum(), (dx * dy * mass).sum()], [(dx * dy * mass).sum(), (dy * dy * mass).sum()]]) / total
        values, vectors = np.linalg.eigh(covariance)
        axis = vectors[:, -1]
        u, v = axis[0] * dx + axis[1] * dy, -axis[1] * dx + axis[0] * dy
        major, minor = float(np.ptp(u) + 1), float(np.ptp(v) + 1)
        aspect = major / max(1.0, minor)
        if major < 2 or (len(x) > total_area * 0.18 and aspect < 4):
            continue
        rank = total * min(3.0, math.sqrt(max(1.0, aspect)))
        ranked.append((rank, cx, cy, major, aspect, math.degrees(math.atan2(axis[1], axis[0]))))
    ranked.sort(key=lambda value: value[0], reverse=True)
    full_angles = len(angles) >= 24 and max((angles[(index + 1) % len(angles)] - value) % 360 for index, value in enumerate(angles)) <= 15.00001
    proposals = []
    for _, cx, cy, major, aspect, direction in ranked[:16]:
        eligible = sorted(geometry, key=lambda item: abs(math.log(max(1.0, aspect) / item["aspect"])))
        per_component = []
        for info in eligible:
            em_size = major * 1.04 / info["majorPerEm"]
            pixels = max(3, round(em_size * core._SS))
            template = fonts.make(info["glyph"], pixels, 0)
            if not minimum_height <= template["inkHeight"] <= maximum_height + 1e-7:
                continue
            for reverse in (0, 180):
                angle = (direction - info["angle"] + reverse) % 360
                if not full_angles:
                    angle = min(angles, key=lambda candidate: abs((candidate - angle + 180) % 360 - 180))
                theta = math.radians(angle)
                offset_x = info["centroidXPerEm"] * template["size"]
                offset_y = info["centroidYPerEm"] * template["size"]
                per_component.append({
                    "kind": "text", "glyph": info["glyph"], "pixels": pixels,
                    "x": cx - math.cos(theta) * offset_x + math.sin(theta) * offset_y,
                    "y": cy - math.sin(theta) * offset_x - math.cos(theta) * offset_y,
                    "angle": angle, "minInkHeight": minimum_height,
                    "maxInkHeight": maximum_height,
                })
            if len(per_component) >= 8:
                break
        proposals.append(per_component)
    # Round robin gives separate small facial/stroke components a chance;
    # the first high-error component cannot consume the entire guide budget.
    combined = []
    for offset in range(8):
        for component in proposals:
            if offset < len(component):
                combined.append(component[offset])
                if len(combined) >= budget:
                    return combined
    return combined


def _residual_components(residual, foreground=None, limit=8):
    """Split current mistakes, rather than treating every same-color island as one."""
    active = residual > max(.01, float(residual.max()) * .025)
    if foreground is not None:
        active &= foreground > .5
    seen = np.zeros_like(active)
    height, width = active.shape
    parts = []
    for y, x in zip(*np.nonzero(active)):
        if seen[y, x]:
            continue
        seen[y, x] = True; queue = deque([(int(x), int(y))]); xx, yy = [], []
        while queue:
            cx, cy = queue.popleft(); xx.append(cx); yy.append(cy)
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < width and 0 <= ny < height and active[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True; queue.append((nx, ny))
        if len(xx) >= 3:
            coords = (np.asarray(yy), np.asarray(xx))
            parts.append((float(residual[coords].sum()), coords))
    return [coords for _, coords in sorted(parts, key=lambda item: -item[0])[:limit]]


def _region_candidates(regions, residual, min_size, angles, continuous_angles=False, tip_anchors=False):
    ranked = sorted(regions, key=lambda coords: float(residual[coords].sum()), reverse=True)[:9]
    proposals = []
    for yy, xx in ranked:
        error = residual[yy, xx].astype(np.float64)
        total = error.sum()
        if total <= 1e-5:
            continue
        active = error > max(float(error.max()) * 0.025, 0.01)
        if active.sum() < 3:
            continue
        x, y, error = xx[active].astype(np.float64), yy[active].astype(np.float64), error[active]
        total = error.sum()
        cx, cy = float((x * error).sum() / total), float((y * error).sum() / total)
        dx, dy = x - cx, y - cy
        covariance = np.array([[(dx * dx * error).sum(), (dx * dy * error).sum()], [(dx * dy * error).sum(), (dy * dy * error).sum()]]) / total
        _, vectors = np.linalg.eigh(covariance)
        principal = math.degrees(math.atan2(vectors[1, -1], vectors[0, -1])) % 360
        relevant = {(desired % 360 if continuous_angles and len(angles) >= 24 else min(angles, key=lambda angle: abs((angle - desired + 180) % 360 - 180))) for desired in (0, principal, principal + 90, principal + 180, principal + 270)}
        for angle in sorted(relevant):
            theta = math.radians(angle)
            u, v = math.cos(theta) * dx + math.sin(theta) * dy, -math.sin(theta) * dx + math.cos(theta) * dy
            uw, vh = max(min_size, float(u.max() - u.min() + 1)), max(min_size, float(v.max() - v.min() + 1))
            offset_u, offset_v = float((u.max() + u.min()) / 2), float((v.max() + v.min()) / 2)
            bx = cx + math.cos(theta) * offset_u - math.sin(theta) * offset_v
            by = cy + math.sin(theta) * offset_u + math.cos(theta) * offset_v
            for factor in (0.78, 1.0, 1.18):
                proposals.append({"kind": "shape", "shape": "rectangle", "x": bx, "y": by, "width": max(min_size, uw * factor), "height": max(min_size, vh * factor), "angle": angle})
            proposals.append({"kind": "shape", "shape": "triangle", "x": bx, "y": by, "width": uw, "height": vh, "angle": angle})
            if tip_anchors and len(x) <= 32:
                peak = int(np.argmax(error)); tip_x, tip_y = x[peak] + .5, y[peak] + .5
                h = max(min_size, min(vh, min_size * 2)); w = max(min_size, min(uw, min_size * 2))
                proposals.append({"kind": "shape", "shape": "triangle", "x": tip_x - math.sin(theta) * h / 2,
                                  "y": tip_y + math.cos(theta) * h / 2, "width": w, "height": h, "angle": angle})
        diameter = max(min_size, min(float(x.max() - x.min() + 1), float(y.max() - y.min() + 1)))
        for kind in ("circle", "square"):
            proposals.append({"kind": "shape", "shape": kind, "x": cx, "y": cy, "width": diameter, "height": diameter, "angle": angles[0]})
    return proposals


def _alpha_context(target, weights, source, base, guard=None):
    if target is None:
        return None
    result = {"target": target, "weights": weights, "source": source, "base": base, "guard": guard}
    if guard is not None:
        result["outsideExcessMass"] = float((guard["outside"] * np.maximum(base - target, 0)).sum())
    return result


def _score(candidate, target, weights, palette, source, base, shapes, fonts, tail=None, alpha_context=None, contour_context=None):
    template = _template(candidate, shapes, fonts)
    visible = core._visible(template, candidate["x"], candidate["y"], target.shape[1], target.shape[0])
    if visible is None:
        return None
    left, top, x0, y0, x1, y1, alpha = visible
    guard = None if alpha_context is None else alpha_context.get("guard")
    if guard is not None:
        if _far_alpha_max(alpha, guard, x0, y0) > guard["maxFarOutsideAlpha"] + 1e-7:
            return None
        if _hole_alpha_max(alpha, guard, x0, y0) > guard["maxProtectedHoleAlpha"] + 1e-7:
            return None
        alpha_mass = float(alpha.sum())
        layer_spill = float((alpha * guard["strictOutside"][y0:y1, x0:x1]).sum()) / max(alpha_mass, 1e-9)
        if layer_spill > guard["maxLayerSpill"] + 1e-7:
            return None
    weight = weights[y0:y1, x0:x1]
    if tail is not None:
        alpha = alpha * tail[y0:y1, x0:x1]
    denominator = float((weight * alpha * alpha).sum())
    if denominator < 0.01:
        return None
    s = source[y0:y1, x0:x1]
    residual = target[y0:y1, x0:x1] - base[y0:y1, x0:x1]
    a3 = alpha[:, :, None]
    optimum = ((weight * alpha)[:, :, None] * (residual + a3 * s)).sum(axis=(0, 1)) / denominator
    color = palette[np.square(palette - optimum).sum(axis=1).argmin()]
    delta = a3 * (color - s)
    gain = float((weight[:, :, None] * (2 * residual * delta - delta * delta)).sum())
    delta_alpha = None
    if alpha_context is not None:
        prior = alpha_context["source"][y0:y1, x0:x1]
        actual_alpha = alpha_context["base"][y0:y1, x0:x1]
        desired_alpha = alpha_context["target"][y0:y1, x0:x1]
        delta_alpha = alpha * (1 - prior)
        if guard is not None:
            old_excess = np.maximum(actual_alpha - desired_alpha, 0)
            new_excess = np.maximum(actual_alpha + delta_alpha - desired_alpha, 0)
            if _hole_alpha_max(actual_alpha + delta_alpha, guard, x0, y0) > guard["maxProtectedHoleAlpha"] + 1e-7:
                return None
            if _far_alpha_max(actual_alpha + delta_alpha, guard, x0, y0) > guard["maxFarOutsideAlpha"] + 1e-7:
                return None
            extra_mass = float((guard["outside"][y0:y1, x0:x1] * (new_excess - old_excess)).sum())
            if alpha_context["outsideExcessMass"] + extra_mass > guard["maxOutsideExcessMass"] + 1e-5:
                return None
        gain += float((alpha_context["weights"][y0:y1, x0:x1] * (2 * (desired_alpha - actual_alpha) * delta_alpha - delta_alpha * delta_alpha)).sum())
    if contour_context is not None:
        gain += contour_context.patch_gain(delta, delta_alpha, x0, y0)
    result = dict(candidate)
    result.update({"x": left + template["pivotX"], "y": top + template["pivotY"], "rgb": color})
    if result["kind"] == "shape":
        result.update(width=template["width"], height=template["height"])
    return gain, result


def _mutations(candidate, radius, min_size, angles, shape_sizes=True, fonts=None):
    for dx, dy in ((-radius, 0), (radius, 0), (0, -radius), (0, radius)):
        yield dict(candidate, x=candidate["x"] + dx, y=candidate["y"] + dy)
    if candidate["kind"] == "shape" and shape_sizes:
        for key in ("width", "height"):
            for sign in (-1, 1):
                altered = dict(candidate)
                altered[key] = max(min_size, candidate[key] + sign * radius * 2)
                if candidate["shape"] in {"circle", "square"}:
                    altered["width"] = altered["height"] = altered[key]
                yield altered
    elif candidate["kind"] == "text" and fonts is not None:
        for step in sorted({1, max(1, round(radius * core._SS))}):
            for direction in (-1, 1):
                pixels = candidate["pixels"] + direction * step
                if pixels < 3:
                    continue
                template = fonts.make(candidate["glyph"], pixels, 0)
                if candidate["minInkHeight"] <= template["inkHeight"] <= candidate["maxInkHeight"] + 1e-7:
                    yield dict(candidate, pixels=pixels)
    # Refine only within allowed sampling angles, so quarter-turn trials do
    # not silently gain rotations unavailable in their selected profile.
    position = min(range(len(angles)), key=lambda index: abs((angles[index] - candidate["angle"] + 180) % 360 - 180))
    if len(angles) > 1:
        for offset in (-1, 1):
            yield dict(candidate, angle=angles[(position + offset) % len(angles)])
        # A full 15-degree concept search may refine between coarse samples.
        # Quarter-turn-only trial profiles remain strictly restricted.
        gaps = [(angles[(index + 1) % len(angles)] - value) % 360 for index, value in enumerate(angles)]
        if max(gaps) <= 15.00001:
            step = min(7.5, max(1.0, radius * 1.5))
            for offset in (-step, step):
                yield dict(candidate, angle=(candidate["angle"] + offset) % 360)


def _export(descriptors, scale, shapes, fonts):
    layers = []
    for item in descriptors:
        common = {"kind": item["kind"], "x": round(item["x"] * scale, 8), "y": round(item["y"] * scale, 8), "angle": item["angle"], "color": "#" + "".join(f"{int(channel):02x}" for channel in item["rgb"]), "previewOnly": True}
        if item["kind"] == "shape":
            common.update({key: round(item[key] * scale, 8) for key in ("width", "height")})
            common["shape"] = item["shape"]
        else:
            template = _template(item, shapes, fonts)
            code, budget = core._color_code(item["rgb"], item["glyph"])
            if budget > 60:
                raise ValueError("Text layer exceeds its conservative 60-character budget.")
            common.update({"glyph": item["glyph"], "size": round(template["size"] * scale, 8), "bx": round(template["bx"] * scale, 8), "by": round(template["by"] * scale, 8), "inkWidth": round(template["inkWidth"] * scale, 8), "inkHeight": round(template["inkHeight"] * scale, 8), "code": code, "codeLength": len(code), "codeUtf16Units": len(code.encode("utf-16-le")) // 2})
        layers.append(common)
    return layers


def _replacement_candidates(item, min_size, angles, geometry_proposals):
    """Compare shape families after later covers are known, at no layer cost."""
    if item["kind"] != "shape":
        return
    width, height = item["width"], item["height"]
    for kind in ("circle", "square", "rectangle", "triangle"):
        sizes = [(width, height)] if kind in ("rectangle", "triangle") else [(d, d) for d in dict.fromkeys((min(width, height), math.sqrt(width * height), max(width, height)))]
        for w, h in sizes:
            angle = item["angle"]
            if kind != "circle" and len(angles) < 24:
                angle = min(angles, key=lambda a: abs((angle - a + 180) % 360 - 180))
            yield {**item, "shape": kind, "width": max(min_size, w), "height": max(min_size, h), "angle": angle}
    nearby = []
    extent = max(width, height)
    for proposal in geometry_proposals:
        distance = math.hypot(proposal["x"] - item["x"], proposal["y"] - item["y"])
        area_ratio = proposal["width"] * proposal["height"] / max(width * height, 1e-6)
        if distance <= extent * .8 and .15 <= area_ratio <= 5:
            nearby.append((distance, proposal))
    for _, proposal in sorted(nearby, key=lambda pair: pair[0])[:8]:
        yield {**item, **proposal}


def _finish(descriptors, target, weights, palette, bg, settings, min_size, angles, shapes, fonts, initial_sse, alpha_target=None, alpha_weights=None, mask_metadata=None, foreground_guard=None, contour_objective=None, geometry_proposals=()):
    height, width = target.shape[:2]
    result = [dict(item) for item in descriptors]
    normalizer = float(weights.sum() * 3)
    def sse(image, coverage):
        loss = float((np.square(target - image).sum(axis=2) * weights).sum())
        if alpha_target is not None:
            loss += float((np.square(alpha_target - coverage) * alpha_weights).sum())
        if contour_objective is not None:
            loss += contour_objective.loss(image, coverage)
        return loss
    # Backward coordinate descent accounts for all later occluding layers.
    for _ in range(settings["refinementPasses"]):
        prefixes = []
        prefix_coverages = []
        current = np.empty_like(target); current[:] = bg
        coverage = np.zeros((height, width), dtype=np.float32)
        for item in result:
            prefixes.append(current.copy())
            prefix_coverages.append(coverage.copy())
            _paint(current, item, shapes, fonts, coverage)
        current_sse = sse(current, coverage)
        transmission = np.ones((height, width), dtype=np.float32)
        suffix = np.zeros_like(target)
        for index in range(len(result) - 1, -1, -1):
            prefix = prefixes[index]
            base = prefix * transmission[:, :, None] + suffix
            base_coverage = 1 - transmission + prefix_coverages[index] * transmission
            base_sse = sse(base, base_coverage)
            alpha_context = _alpha_context(alpha_target, alpha_weights, prefix_coverages[index], base_coverage, foreground_guard)
            contour_context = contour_objective.context(base, base_coverage) if contour_objective is not None else None
            best = (base_sse - current_sse, result[index])
            if contour_context is not None:
                for candidate in _replacement_candidates(result[index], min_size, angles, geometry_proposals):
                    scored = _score(candidate, target, weights, palette, prefix, base, shapes, fonts, transmission, alpha_context, contour_context)
                    if scored is not None and scored[0] > best[0] + 1e-5:
                        best = scored
            for radius in ((2, 0.67, 1 / core._SS) if contour_context is not None else (2, 0.67)):
                for candidate in _mutations(best[1], radius, min_size, angles, fonts=fonts):
                    scored = _score(candidate, target, weights, palette, prefix, base, shapes, fonts, transmission, alpha_context, contour_context)
                    if scored is not None and scored[0] > best[0] + 1e-5:
                        best = scored
            result[index] = best[1]
            current_sse = base_sse - best[0]
            template = _template(result[index], shapes, fonts)
            visible = core._visible(template, result[index]["x"], result[index]["y"], width, height)
            if visible:
                _, _, x0, y0, x1, y1, alpha = visible
                suffix[y0:y1, x0:x1] += transmission[y0:y1, x0:x1, None] * alpha[:, :, None] * result[index]["rgb"]
                transmission[y0:y1, x0:x1] *= 1 - alpha
    before_pruning, before_coverage = _image(result, bg, width, height, shapes, fonts, return_coverage=True)
    baseline_sse = sse(before_pruning, before_coverage)
    maximum_sse = baseline_sse * (1 + settings["pruneRelativeTolerance"]) + 1e-5
    prefixes = []
    prefix_coverages = []
    current = np.empty_like(target); current[:] = bg
    coverage = np.zeros((height, width), dtype=np.float32)
    for item in result:
        prefixes.append(current.copy()); prefix_coverages.append(coverage.copy())
        _paint(current, item, shapes, fonts, coverage)
    current_sse = baseline_sse
    transmission = np.ones((height, width), dtype=np.float32)
    suffix = np.zeros_like(target)
    keep = [True] * len(result)
    for index in range(len(result) - 1, -1, -1):
        without = prefixes[index] * transmission[:, :, None] + suffix
        without_coverage = 1 - transmission + prefix_coverages[index] * transmission
        removal_sse = sse(without, without_coverage)
        cost = removal_sse - current_sse
        if removal_sse <= maximum_sse and cost <= max(1e-4, settings["layerPenalty"] * initial_sse):
            keep[index] = False
            current_sse = removal_sse
            continue
        template = _template(result[index], shapes, fonts)
        visible = core._visible(template, result[index]["x"], result[index]["y"], width, height)
        if visible:
            _, _, x0, y0, x1, y1, alpha = visible
            suffix[y0:y1, x0:x1] += transmission[y0:y1, x0:x1, None] * alpha[:, :, None] * result[index]["rgb"]
            transmission[y0:y1, x0:x1] *= 1 - alpha
    kept = [item for item, wanted in zip(result, keep) if wanted]
    final_image, final_coverage = _image(kept, bg, width, height, shapes, fonts, return_coverage=True)
    final_sse = sse(final_image, final_coverage)
    if final_sse > maximum_sse + max(0.1, maximum_sse * 1e-6):
        # Never publish a pruning result whose measured quality violates its
        # configured global tolerance, even after floating-point accumulation.
        kept, final_sse = result, baseline_sse
        final_image, final_coverage = before_pruning, before_coverage
    stats = {
        "rawLayers": len(descriptors), "keptLayers": len(kept),
        "removedLayers": len(descriptors) - len(kept),
        "shapeLayers": sum(item["kind"] == "shape" for item in kept),
        "textLayers": sum(item["kind"] == "text" for item in kept),
        "weightedMse": final_sse / normalizer,
        "initialWeightedMse": initial_sse / normalizer,
        "pruningLossDelta": (final_sse - baseline_sse) / normalizer,
        "paletteHex": ["#" + "".join(f"{int(channel):02x}" for channel in color) for color in palette],
        "contourStrength": settings["contourStrength"],
        "weightedContourMse": contour_objective.loss(final_image, final_coverage) / normalizer if contour_objective is not None else 0.0,
        "contourObjective": "actual-visible-RGB-and-alpha oriented differences and turns at 1/3 working pixels" if contour_objective is not None else "disabled",
    }
    if alpha_target is not None:
        outside = 1 - alpha_target
        outside_excess = float((outside * np.maximum(final_coverage - alpha_target, 0)).sum() / outside.sum()) if outside.sum() > 0 else 0.0
        maximum_layer_spill = 0.0
        if foreground_guard is not None:
            for item in kept:
                template = _template(item, shapes, fonts)
                visible = core._visible(template, item["x"], item["y"], width, height)
                if visible is not None:
                    _, _, x0, y0, x1, y1, alpha = visible
                    spill = float((alpha * foreground_guard["strictOutside"][y0:y1, x0:x1]).sum()) / max(float(alpha.sum()), 1e-9)
                    maximum_layer_spill = max(maximum_layer_spill, spill)
            outside_mass = outside_excess * float(outside.sum())
            if outside_mass > foreground_guard["maxOutsideExcessMass"] + 0.05 or maximum_layer_spill > foreground_guard["maxLayerSpill"] + 1e-6:
                raise ValueError("Foreground fit violates its primitive spill/union coverage guard; refusing an invalid transparent scene.")
            if _hole_alpha_max(final_coverage, foreground_guard) > foreground_guard["maxProtectedHoleAlpha"] + 1e-7:
                raise ValueError("Foreground fit paints an enclosed transparent-hole interior; refusing an invalid transparent scene.")
            if _far_alpha_max(final_coverage, foreground_guard) > foreground_guard["maxFarOutsideAlpha"] + 1e-7:
                raise ValueError("Foreground fit protrudes beyond its local contour tolerance.")
        stats.update(mask_metadata or {})
        stats.update({
            "weightedRgbMse": float((np.square(target - final_image).sum(axis=2) * weights).sum()) / normalizer,
            "weightedAlphaMse": float((np.square(alpha_target - final_coverage) * alpha_weights).sum()) / normalizer,
            "foregroundCoverage": float((alpha_target * final_coverage).sum() / alpha_target.sum()),
            "outsideCoverage": float((outside * final_coverage).sum() / outside.sum()) if outside.sum() > 0 else 0.0,
            "outsideAlphaError": float((outside * np.square(alpha_target - final_coverage)).sum() / outside.sum()) if outside.sum() > 0 else 0.0,
            "outsideExcessCoverage": outside_excess,
            "maxLayerSpillObserved": maximum_layer_spill,
            "foregroundGuardPassed": True,
            "protectedHoleCount": foreground_guard["protectedHoleCount"] if foreground_guard is not None else 0,
            "protectedHoleCorePixels": int(foreground_guard["protectedHoleCore"].sum()) if foreground_guard is not None else 0,
            "protectedHoleCoreMaxAlpha": _hole_alpha_max(final_coverage, foreground_guard),
            "farOutsideMaxAlpha": _far_alpha_max(final_coverage, foreground_guard),
            "exteriorContourToleranceWorkingPixels": foreground_guard["exteriorContourToleranceWorkingPixels"] if foreground_guard is not None and foreground_guard.get("farOutside") is not None else None,
        })
    return kept, stats


def fit_hybrid(target, font_path, glyphs, layer_checkpoints, seed=20261129, candidates=600, max_glyph_height=174, canvas_width=1803, canvas_height=800, importance_regions=(), palette=12, background="#000000", angles=None, progress=None, settings=None, foreground_mask=None, background_weight=0.0, spill_penalty=0.35, max_layer_spill=0.03, max_outside_excess=0.03, initial_layers=None, geometry_proposals=None):
    """Fit mixed drawable layers; snapshots and last_stats use budget keys.

    Optional ``foreground_mask`` is working H×W alpha in [0,1]. The caller
    supplies RGB already composited on ``background``. Fully transparent RGB
    is canonicalized to that background; partially transparent RGB is *not*
    composited twice. RGB and actual primitive-union alpha are both fitted.
    Background weight is floored by spill_penalty (0.2–1), so opaque geometry
    cannot leak into transparent regions for free, even with identical RGB.
    Alpha is evaluated at the 255 RGB scale. No final primitive is clipped or
    masked; the silhouette must be represented by the editable primitives.
    Foreground primitives must also meet a hard spill limit, measured beyond
    a one-working-pixel antialias tolerance, and their actual union may not
    exceed the mask's desired exterior alpha by max_outside_excess. This
    prevents irreversible early opaque fills from sacrificing transparency.
    With mask=None, the original v2 RGB-only fitting behavior is preserved.
    """
    fit_hybrid.last_stats = {}
    target = core._validate_target(target)
    canvas_width, canvas_height = core._dimensions(canvas_width, canvas_height)
    height, width = target.shape[:2]
    background_weight = core._number(background_weight, "background_weight", 0, 1)
    spill_penalty = core._number(spill_penalty, "spill_penalty", 0.2, 1)
    max_layer_spill = core._number(max_layer_spill, "max_layer_spill", 0, 0.25)
    max_outside_excess = core._number(max_outside_excess, "max_outside_excess", 0, 0.25)
    mask = None
    if foreground_mask is not None:
        mask = np.asarray(foreground_mask, dtype=np.float32)
        if mask.shape != (height, width) or not np.isfinite(mask).all() or mask.min() < 0 or mask.max() > 1:
            raise ValueError("foreground_mask must be a finite working H×W alpha array in [0,1].")
        if float(mask.sum()) <= 1e-6:
            raise ValueError("foreground_mask is empty; no visible foreground can be fitted.")
        mask = np.ascontiguousarray(mask)
    scale = canvas_width / width
    if abs(height * scale - canvas_height) > scale * 1.01:
        raise ValueError("target aspect does not match canvas; normalize it with load_target first.")
    candidates = core._integer(candidates, "candidates", 8, 5000)
    seed = core._integer(seed, "seed", 0, 2**63 - 1)
    maximum_height = core._number(max_glyph_height, "max_glyph_height", 2, 4096)
    settings = _settings(settings)
    if settings["minGlyphHeight"] > maximum_height:
        raise ValueError("minGlyphHeight must not exceed max_glyph_height.")
    checkpoints = sorted(set(core._integer(value, "layer checkpoint", 1, 1000) for value in layer_checkpoints))
    if not checkpoints or len(checkpoints) > 32:
        raise ValueError("Supply 1–32 layer checkpoint ceilings.")
    if progress is not None and not callable(progress):
        raise ValueError("progress must be callable or None.")
    angles = list(range(0, 360, 15)) if angles is None else list(angles)
    if not 1 <= len(angles) <= 72:
        raise ValueError("Supply 1–72 finite rotation angles.")
    angles = sorted(set(round(core._number(value, "angle", -36000, 36000) % 360, 6) for value in angles))
    bg = np.asarray(core._rgb(background), dtype=np.float32)
    weights = core._weights((height, width), importance_regions)
    alpha_weights = None
    mask_metadata = None
    foreground_guard = None
    palette_target = target
    if mask is not None:
        target = target.copy()
        target[mask == 0] = bg
        factor = mask + (1 - mask) * max(background_weight, spill_penalty)
        weights *= factor
        alpha_weights = weights * (3 * 255.0 ** 2)
        foreground_guard = _make_foreground_guard(mask, max_layer_spill, max_outside_excess, settings["contourStrength"] > 0)
        support = mask >= 0.5
        if not support.any():
            support = mask > 0
        palette_target = target[support].reshape(1, -1, 3)
        mask_metadata = {
            "maskMode": "foreground-priority-rgb-plus-alpha",
            "foregroundFraction": float(mask.mean()),
            "backgroundWeight": background_weight,
            "spillPenalty": spill_penalty,
            "effectiveBackgroundWeight": max(background_weight, spill_penalty),
            "alphaWeightScale": 3 * 255.0 ** 2,
            "maxLayerSpill": max_layer_spill,
            "maxOutsideExcessCoverage": max_outside_excess,
            "layerSpillAntialiasToleranceWorkingPixels": 1,
            "holeProtection": "eight-connected exterior alpha-zero flood; enclosed core with one-pixel four-neighbor AA rim, whole hole when erosion would erase it",
            "holeExteriorConnectivity": 8,
            "holeCoreErosionConnectivity": 4,
            "holeTransparentAlphaThreshold": 1e-6,
            "maxProtectedHoleAlpha": foreground_guard["maxProtectedHoleAlpha"],
        }
    colors = extract_hybrid_palette(palette_target, palette)
    shapes = _Shapes()
    fonts = None
    text_options = []
    if settings["maxTextLayers"] and glyphs:
        font_path, glyphs = core._validate_glyphs(font_path, glyphs)
        fonts = core._MaskFactory(font_path)
        for glyph in glyphs:
            box = fonts.run_bbox(glyph, 1000)
            ratio = (box[3] - box[1]) / 1000
            if ratio <= 0:
                raise ValueError(f"Glyph {glyph!r} has no ink.")
            for glyph_height in np.geomspace(settings["minGlyphHeight"], maximum_height, 7):
                pixels = max(3, int(glyph_height / scale / ratio * core._SS))
                while pixels >= 3:
                    template = fonts.make(glyph, pixels, 0)
                    if template["inkHeight"] * scale <= maximum_height + 1e-6:
                        if template["inkHeight"] * scale >= settings["minGlyphHeight"] - scale / core._SS:
                            text_options.append((glyph, pixels))
                        break
                    pixels -= 1
        text_options = list(dict.fromkeys(text_options))
    rng = np.random.default_rng(seed)
    min_size = settings["minShapeSize"] / scale
    contour_objective = ContourObjective(target, mask, weights, settings["contourStrength"]) if settings["contourStrength"] else None
    guide_pool, guide_items, signatures = [], [], set()
    for source_guide in list(geometry_proposals or [])[:1024]:
        if source_guide.get("kind", "shape") != "shape" or source_guide.get("shape") not in {"circle", "square", "rectangle", "triangle"}:
            raise ValueError("Geometry guides must be legal basic shapes.")
        guide = {"kind": "shape", "shape": source_guide["shape"]}
        for key in ("x", "y", "width", "height", "angle"):
            guide[key] = core._number(source_guide.get(key, 0), f"geometry guide {key}", -100000, 100000)
        if min(guide["width"], guide["height"]) < min_size - 1e-6:
            continue
        if guide["shape"] in {"circle", "square"} and abs(guide["width"] - guide["height"]) > 1e-5:
            raise ValueError("Geometry circle/square guide must have equal dimensions.")
        guide["angle"] %= 360
        guide["proposalSource"] = "visible-contour"
        if guide["shape"] != "circle" and len(angles) < 24:
            guide["angle"] = min(angles, key=lambda a: abs((guide["angle"] - a + 180) % 360 - 180))
        signature = (guide["shape"], *(round(guide[key], 3) for key in ("x", "y", "width", "height", "angle")))
        if signature in signatures:
            continue
        signatures.add(signature)
        template = _template(guide, shapes, fonts)
        visible = core._visible(template, guide["x"], guide["y"], width, height)
        if visible is not None:
            guide_pool.append((guide, visible)); guide_items.append(guide)
    regions = _components(target, colors, foreground_mask=mask)
    text_regions = _components(target, colors, full_resolution=True, foreground_mask=mask) if text_options else []
    text_geometry = _glyph_geometry(fonts, glyphs) if text_options else []
    current = np.empty_like(target); current[:] = bg
    coverage = np.zeros((height, width), dtype=np.float32) if mask is not None else None
    initial_sse = float((np.square(target - current).sum(axis=2) * weights).sum())
    if mask is not None:
        initial_sse += float((np.square(mask - coverage) * alpha_weights).sum())
    if contour_objective is not None:
        initial_sse += contour_objective.loss(current, coverage)
    descriptors, snapshots, statistics = [], {}, {}
    text_count = 0
    total = checkpoints[-1]
    normalizer = float(weights.sum() * 3)
    # Structural/template programs may initialise the editable layer stack.
    # Import the actual geometry and baseline, never a clipped raster shortcut.
    initial_layers=[] if initial_layers is None else list(initial_layers)
    if len(initial_layers)>total:
        raise ValueError('Initial structural layers exceed the drawable budget.')
    for layer in initial_layers:
        item={'kind':layer.get('kind','text'),'x':float(layer['x'])/scale,'y':float(layer['y'])/scale,
              'angle':float(layer.get('angle',0)),'rgb':np.asarray(core._rgb(layer['color']),dtype=np.float32)}
        if not all(math.isfinite(item[key]) for key in ('x','y','angle')):
            raise ValueError('Initial structural transforms must be finite.')
        if item['kind']=='shape':
            item.update(shape=layer['shape'],width=core._number(layer['width'],'initial width',settings['minShapeSize']-1e-6,32000)/scale,
                        height=core._number(layer['height'],'initial height',settings['minShapeSize']-1e-6,32000)/scale)
            if item['shape'] in ('circle','square') and abs(item['width']-item['height'])>1e-5:
                raise ValueError('Initial circle/square must have equal width and height.')
        elif item['kind']=='text':
            if fonts is None or layer['glyph'] not in glyphs:
                raise ValueError('Initial text uses an unavailable glyph group.')
            item.update(glyph=layer['glyph'],pixels=max(3,round(float(layer['size'])/scale*core._SS)),
                        minInkHeight=settings['minGlyphHeight']/scale,maxInkHeight=maximum_height/scale)
            template=fonts.make(item['glyph'],item['pixels'],item['angle'])
            theta=math.radians(item['angle']);co,si=math.cos(theta),math.sin(theta)
            dx=float(layer['bx'])/scale-template['bx'];dy=float(layer['by'])/scale-template['by']
            item['x']+=co*dx-si*dy;item['y']+=si*dx+co*dy
            if not item['minInkHeight']-1/core._SS<=template['inkHeight']<=item['maxInkHeight']+1e-6:
                raise ValueError('Initial text is outside the configured ink-height range.')
            text_count+=1
            if text_count>settings['maxTextLayers']:
                raise ValueError('Initial text exceeds maxTextLayers.')
        else:
            raise ValueError('Initial structural layer must be shape or text.')
        template=_template(item,shapes,fonts)
        visible=core._visible(template,item['x'],item['y'],width,height)
        if foreground_guard is not None and visible is not None:
            _,_,x0,y0,x1,y1,alpha=visible
            if _hole_alpha_max(alpha,foreground_guard,x0,y0)>foreground_guard['maxProtectedHoleAlpha']+1e-7:
                raise ValueError('Initial structural primitive paints a protected transparent-hole interior.')
            spill=float((alpha*foreground_guard['strictOutside'][y0:y1,x0:x1]).sum())/max(float(alpha.sum()),1e-9)
            if spill>max_layer_spill+1e-6:
                raise ValueError('Initial structural primitive violates foreground spill guard.')
            if _far_alpha_max(alpha, foreground_guard, x0, y0) > foreground_guard['maxFarOutsideAlpha'] + 1e-7:
                raise ValueError('Initial structural primitive protrudes beyond the local contour tolerance.')
        descriptors.append(item);_paint(current,item,shapes,fonts,coverage)
        if mask is not None:
            if _hole_alpha_max(coverage,foreground_guard)>foreground_guard['maxProtectedHoleAlpha']+1e-7:
                raise ValueError('Initial structural program paints a protected transparent-hole interior.')
            excess=float(((1-mask)*np.maximum(coverage-mask,0)).sum())
            if excess>foreground_guard['maxOutsideExcessMass']+1e-5:
                raise ValueError('Initial structural program violates foreground union guard.')
            if _far_alpha_max(coverage, foreground_guard) > foreground_guard['maxFarOutsideAlpha'] + 1e-7:
                raise ValueError('Initial structural program protrudes beyond the local contour tolerance.')
        if len(descriptors) in checkpoints:
            optimized,stats=_finish(descriptors,target,weights,colors,bg,settings,min_size,angles,shapes,fonts,initial_sse,mask,alpha_weights,mask_metadata,foreground_guard,contour_objective,guide_items)
            stats['initialStructuralLayers']=len(initial_layers)
            snapshots[len(descriptors)]=_export(optimized,scale,shapes,fonts);statistics[len(descriptors)]=stats
    alternating_refinements = 0
    for _search_step in range(len(descriptors),total):
        index = len(descriptors)
        residual = np.square(target - current).sum(axis=2) * weights
        if mask is not None:
            residual += np.square(mask - coverage) * alpha_weights
        current_sse = float(residual.sum())
        if contour_objective is not None:
            current_sse += contour_objective.loss(current, coverage)
        if current_sse < 1e-5:
            break
        text_allowed = (index >= settings["shapeWarmupLayers"] or current_sse <= initial_sse * 0.12) and text_count < settings["maxTextLayers"] and bool(text_options)
        focused_residual = residual if mask is None else residual * mask
        proposals = _region_candidates(regions, focused_residual, min_size, angles, contour_objective is not None)
        # Connected-region proposals get priority, but never consume the whole
        # candidate budget: randomized residual anchors escape poor partitions.
        region_budget = candidates // 3 if guide_pool else candidates // 2
        if len(proposals) > region_budget:
            allowance = max(1, region_budget // 2) if contour_objective is not None else max(1, region_budget)
            chosen = rng.choice(len(proposals), size=allowance, replace=False)
            proposals = [proposals[int(value)] for value in chosen]
        if contour_objective is not None:
            local = _region_candidates(_residual_components(focused_residual, mask), focused_residual, min_size, angles, True, True)
            count = max(0, region_budget - len(proposals))
            if len(local) > count:
                picked = rng.choice(len(local), size=count, replace=False)
                local = [local[int(index)] for index in picked]
            proposals.extend(local)
        if guide_pool:
            guide_ranks = []
            for guide, visible in guide_pool:
                _, _, x0, y0, x1, y1, ink = visible
                mass = float(ink.sum())
                priority = float((focused_residual[y0:y1, x0:x1] * ink).sum()) / max(mass, 1) ** .25
                guide_ranks.append((priority, guide))
            guide_ranks.sort(key=lambda pair: pair[0], reverse=True)
            proposals.extend(dict(item) for _, item in guide_ranks[:max(1, min(96, candidates // 3))])
        if text_allowed:
            guide_budget = min(candidates // 2, max(8, candidates // 4))
            proposals.extend(_text_region_candidates(text_regions, focused_residual, text_geometry, fonts, settings["minGlyphHeight"] / scale, maximum_height / scale, angles, guide_budget))
        probabilities = np.maximum(residual, 0.01).ravel().astype(np.float64)
        if mask is not None:
            probabilities *= mask.ravel()
        probabilities /= probabilities.sum()
        locations = rng.choice(width * height, size=candidates - len(proposals), p=probabilities)
        for trial, location in enumerate(locations):
            x, y = float(location % width), float(location // width)
            angle = angles[int(rng.integers(len(angles)))]
            if text_allowed and trial % 3 == 0:
                glyph, pixels = text_options[int(rng.integers(len(text_options)))]
                proposals.append({"kind": "text", "glyph": glyph, "pixels": pixels, "x": x, "y": y, "angle": angle, "minInkHeight": settings["minGlyphHeight"] / scale, "maxInkHeight": maximum_height / scale})
            else:
                kind = ("rectangle", "rectangle", "circle", "triangle", "square")[int(rng.integers(5))]
                w = float(np.exp(rng.uniform(math.log(min_size), math.log(max(min_size + 1, width * 1.4)))))
                h = w if kind in {"circle", "square"} else float(np.exp(rng.uniform(math.log(min_size), math.log(max(min_size + 1, height * 1.4)))))
                proposals.append({"kind": "shape", "shape": kind, "width": w, "height": h, "x": x, "y": y, "angle": angle})
        best = None
        alpha_context = _alpha_context(mask, alpha_weights, coverage, coverage, foreground_guard)
        contour_context = contour_objective.context(current, coverage) if contour_objective is not None else None
        for candidate in proposals:
            scored = _score(candidate, target, weights, colors, current, current, shapes, fonts, alpha_context=alpha_context, contour_context=contour_context)
            if scored is not None and (best is None or scored[0] > best[0]):
                best = scored
        if best is not None:
            for radius in (max(2, min_size * 0.35), 1):
                for candidate in _mutations(best[1], radius, min_size, angles, fonts=fonts):
                    scored = _score(candidate, target, weights, colors, current, current, shapes, fonts, alpha_context=alpha_context, contour_context=contour_context)
                    if scored is not None and scored[0] > best[0]:
                        best = scored
        threshold = max(settings["minRelativeGain"] * current_sse, settings["layerPenalty"] * initial_sse, 1e-5)
        if best is None or best[0] < threshold:
            # Coarse accepted layers can block every new proposal. Refine the
            # actual visible stack first, then search its *new* residual;
            # stopping before this update stranded dress curves and details.
            if contour_objective is not None and descriptors and alternating_refinements < 3:
                refined, _ = _finish(descriptors, target, weights, colors, bg, settings, min_size, angles, shapes, fonts, initial_sse, mask, alpha_weights, mask_metadata, foreground_guard, contour_objective, guide_items)
                image, alpha = _image(refined, bg, width, height, shapes, fonts, return_coverage=True)
                refined_loss = float((np.square(target - image).sum(axis=2) * weights).sum()) + contour_objective.loss(image, alpha)
                if mask is not None:
                    refined_loss += float((np.square(mask - alpha) * alpha_weights).sum())
                alternating_refinements += 1
                if refined_loss < current_sse - max(1e-4, current_sse * 1e-6):
                    descriptors = refined; current = image; coverage = alpha if mask is not None else None
                    text_count = sum(item["kind"] == "text" for item in descriptors)
                    continue
            break
        descriptors.append(best[1])
        text_count += best[1]["kind"] == "text"
        _paint(current, best[1], shapes, fonts, coverage)
        if progress is not None:
            loss = float((np.square(target - current).sum(axis=2) * weights).sum()) / normalizer
            if mask is not None:
                loss += float((np.square(mask - coverage) * alpha_weights).sum()) / normalizer
            if contour_objective is not None:
                loss += contour_objective.loss(current, coverage) / normalizer
            progress({"layer": len(descriptors), "total": total, "loss": loss, "gain": best[0], "kind": best[1]["kind"], "textLayers": text_count})
        if len(descriptors) in checkpoints:
            optimized, stats = _finish(descriptors, target, weights, colors, bg, settings, min_size, angles, shapes, fonts, initial_sse, mask, alpha_weights, mask_metadata, foreground_guard, contour_objective, guide_items)
            snapshots[len(descriptors)] = _export(optimized, scale, shapes, fonts)
            statistics[len(descriptors)] = stats
    for checkpoint in checkpoints:
        if checkpoint not in snapshots:
            optimized, stats = _finish(descriptors, target, weights, colors, bg, settings, min_size, angles, shapes, fonts, initial_sse, mask, alpha_weights, mask_metadata, foreground_guard, contour_objective, guide_items)
            snapshots[checkpoint] = _export(optimized, scale, shapes, fonts)
            statistics[checkpoint] = stats
    for stats in statistics.values():
        stats['initialStructuralLayers']=len(initial_layers)
        stats['contourGeometryGuides']=len(guide_items)
        stats['alternatingContourRefinements']=alternating_refinements
    fit_hybrid.last_stats = statistics
    return snapshots


fit_hybrid.last_stats = {}


def _paint_shape_bounded(current, item):
    """Render final-canvas basic geometry in bounded, antialiased stripes.

    No giant off-canvas mask is allocated: even a 4k circle only visits its
    visible canvas intersection. A working-width replay uses the original
    fitting masks instead, preserving its exact score/geometry comparison.
    """
    height, width = current.shape[:2]
    cx, cy, w, h = item["x"], item["y"], item["width"], item["height"]
    theta = math.radians(item["angle"])
    cosine, sine = math.cos(theta), math.sin(theta)
    if item["shape"] == "circle":
        extent_x = extent_y = w / 2
    else:
        extent_x = (abs(cosine) * w + abs(sine) * h) / 2
        extent_y = (abs(sine) * w + abs(cosine) * h) / 2
    left, right = max(0, math.floor(cx - extent_x - 1)), min(width, math.ceil(cx + extent_x + 1))
    top, bottom = max(0, math.floor(cy - extent_y - 1)), min(height, math.ceil(cy + extent_y + 1))
    if right <= left or bottom <= top:
        return
    xx = np.arange(left, right, dtype=np.float32)[None, :]
    for row in range(top, bottom, 128):
        end = min(bottom, row + 128)
        yy = np.arange(row, end, dtype=np.float32)[:, None]
        coverage = np.zeros((end - row, right - left), dtype=np.float32)
        for ox, oy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
            dx, dy = xx + ox - cx, yy + oy - cy
            if item["shape"] == "circle":
                inside = dx * dx + dy * dy <= (w / 2) ** 2
            else:
                u, v = cosine * dx + sine * dy, -sine * dx + cosine * dy
                if item["shape"] in {"rectangle", "square"}:
                    inside = (np.abs(u) <= w / 2) & (np.abs(v) <= h / 2)
                elif item["shape"] == "triangle":
                    inside = (v >= -h / 2) & (v <= h / 2) & (np.abs(u) <= w / 2 * (v + h / 2) / h)
                else:
                    raise ValueError(f"Unsupported basic shape: {item['shape']!r}")
            coverage += inside.astype(np.float32) * 0.25
        alpha = coverage[:, :, None]
        current[row:end, left:right] = current[row:end, left:right] * (1 - alpha) + item["rgb"] * alpha


def render_hybrid(layers, font_path, canvas_width, canvas_height, background, working_width=None):
    """Replay only supported basic geometry and true uniform glyph masks."""
    canvas_width, canvas_height = core._dimensions(canvas_width, canvas_height)
    width = canvas_width if working_width is None else core._integer(working_width, "working_width", 8, 8192)
    scale = canvas_width / width
    height = max(1, round(canvas_height / scale))
    if width * height > core._MAX_CANVAS_PIXELS:
        raise ValueError("Rendered scene exceeds 32 million pixels.")
    shapes = _Shapes()
    fonts = core._MaskFactory(str(font_path)) if any(layer.get("kind") == "text" for layer in layers) else None
    descriptors = []
    for layer in layers:
        common = {"kind": layer.get("kind"), "x": float(layer["x"]) / scale, "y": float(layer["y"]) / scale, "angle": float(layer.get("angle", 0)), "rgb": np.asarray(core._rgb(layer["color"]), dtype=np.float32)}
        if common["kind"] == "shape":
            common.update({"shape": layer["shape"], "width": core._number(layer["width"], "shape width", 0.001, 32000) / scale, "height": core._number(layer["height"], "shape height", 0.001, 32000) / scale})
            if layer["shape"] in {"circle", "square"} and abs(layer["width"] - layer["height"]) > 1e-5:
                raise ValueError("Circle and square layers require equal width and height.")
        elif common["kind"] == "text":
            common.update({"glyph": layer["glyph"], "pixels": max(3, round(core._number(layer["size"], "text size", 0.001, 32000) / scale * core._SS)), "baseline": (core._number(layer["bx"], "text bx", -100000, 100000) / scale, core._number(layer["by"], "text by", -100000, 100000) / scale)})
        else:
            raise ValueError("Hybrid layers require kind 'shape' or 'text'.")
        if not all(math.isfinite(common[key]) for key in ("x", "y", "angle")):
            raise ValueError("Layer transforms must be finite.")
        descriptors.append(common)
    bg = np.asarray(core._rgb(background), dtype=np.float32)
    if working_width is None:
        pixels = np.empty((height, width, 3), dtype=np.float32)
        pixels[:] = bg
        for item in descriptors:
            if item["kind"] == "shape":
                _paint_shape_bounded(pixels, item)
            else:
                _paint(pixels, item, shapes, fonts)
    else:
        pixels = _image(descriptors, bg, width, height, shapes, fonts)
    return Image.fromarray(np.uint8(np.rint(np.clip(pixels, 0, 255))))
