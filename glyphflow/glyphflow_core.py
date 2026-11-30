"""Deterministic raster-to-glyph fitting, without browser or game dependencies.

Only real font glyphs, uniform font sizes and rotations are fitted. Coordinates
are in the requested reference canvas. ``x, y`` locate the *unrotated ink
centre*; ``bx, by`` locate the baseline relative to that centre. SVG replay is
``translate(x,y) rotate(angle)`` followed by text at ``bx,by`` and ``size``.
Angles are clockwise in screen coordinates. Preview output is not a game
import format, and changing the font requires calibration and a new fit.

``fit_glyphs`` returns {checkpoint: [layer, ...]}. Checkpoints are ceilings:
a uniform background or a fit with no further positive gain can finish early.
An optional progress callback receives a dict with layer/total/loss/gain.
``render_scene`` replays the same semantics with Pillow; passing the original
working_width reproduces the fitting raster, modulo RGB integer rounding.
"""
from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import hashlib
import math
from typing import Callable, Sequence

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps
from fontTools.ttLib import TTFont

_SS = 3
_MAX_SOURCE_PIXELS = 40_000_000
_MAX_CANVAS_PIXELS = 32_000_000
_MAX_WORK_PIXELS = 600_000


def _integer(value, name, lower, upper):
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer.")
    value = int(value)
    if not lower <= value <= upper:
        raise ValueError(f"{name} must be between {lower} and {upper}.")
    return value


def _number(value, name, lower, upper):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(number) or not lower <= number <= upper:
        raise ValueError(f"{name} must be finite and between {lower} and {upper}.")
    return number


def _rgb(value):
    if isinstance(value, str):
        result = ImageColor.getrgb(value)
    else:
        try:
            result = tuple(value)
        except TypeError as exc:
            raise ValueError("A background or palette color must be RGB or a CSS color.") from exc
    if len(result) != 3:
        raise ValueError("Colors must have exactly three RGB channels.")
    return tuple(int(_number(channel, "RGB channel", 0, 255)) for channel in result)


def _dimensions(width, height):
    width = _integer(width, "canvas_width", 16, 8192)
    height = _integer(height, "canvas_height", 16, 8192)
    if width * height > _MAX_CANVAS_PIXELS:
        raise ValueError("Reference canvas exceeds 32 million pixels.")
    return width, height


def load_target(path, canvas_width, canvas_height, background, fit="contain", working_width=360):
    """Load an actual raster input, apply EXIF and composite its transparency.

    Returns ``(reference_canvas_RGB, working_float32_RGB, metadata)``. ``fit``
    is centred contain or centred cover. The working height is rounded once;
    all later geometry uses canvas_width / working_width, never a second
    independent vertical scale. Vector files must first be rasterized by the
    caller. File provenance is deliberately not inferred: a manually redrawn
    study must not be relabelled as an original upload by downstream callers.
    """
    canvas_width, canvas_height = _dimensions(canvas_width, canvas_height)
    working_width = _integer(working_width, "working_width", 32, 768)
    working_height = max(1, round(canvas_height * working_width / canvas_width))
    if working_height < 8 or working_height > 1024 or working_width * working_height > _MAX_WORK_PIXELS:
        raise ValueError("Working raster must be 8–1024 px high and at most 600,000 pixels.")
    if fit not in {"contain", "cover"}:
        raise ValueError("fit must be 'contain' or 'cover'.")
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Input raster not found: {path}")
    if path.suffix.lower() in {".svg", ".svgz", ".pdf", ".eps", ".ps"}:
        raise ValueError("Vector input is unsupported; rasterize the original input to PNG first.")
    bg = _rgb(background)
    try:
        with Image.open(path) as opened:
            original_size = opened.size
            if opened.width * opened.height > _MAX_SOURCE_PIXELS:
                raise ValueError("Input raster exceeds 40 million pixels.")
            source_format = opened.format
            source = ImageOps.exif_transpose(opened).convert("RGBA")
    except (Image.UnidentifiedImageError, OSError) as exc:
        raise ValueError("Input must be a Pillow-readable raster such as PNG, JPEG or WebP.") from exc
    if source.getchannel("A").getextrema()[1] == 0:
        raise ValueError("Input is fully transparent and contains no visible pixels.")
    ratio = min(canvas_width / source.width, canvas_height / source.height) if fit == "contain" else max(canvas_width / source.width, canvas_height / source.height)
    # A single inverse-affine scale avoids stretching from separately rounded
    # resize dimensions; transparent pixels outside the source become bg.
    offset_x = (canvas_width - source.width * ratio) / 2
    offset_y = (canvas_height - source.height * ratio) / 2
    fitted = source.transform(
        (canvas_width, canvas_height), Image.Transform.AFFINE,
        (1 / ratio, 0, -offset_x / ratio, 0, 1 / ratio, -offset_y / ratio),
        resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0, 0),
    )
    canvas_rgba = Image.new("RGBA", fitted.size, bg + (255,))
    canvas_rgba.alpha_composite(fitted)
    canvas = canvas_rgba.convert("RGB")
    working = np.asarray(canvas.resize((working_width, working_height), Image.Resampling.LANCZOS), dtype=np.float32)
    scale = canvas_width / working_width
    metadata = {
        "sourcePath": str(path),
        "sourceSHA256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "sourceFormat": source_format,
        "sourceOriginalSize": list(original_size),
        "sourceOrientedSize": list(source.size),
        "sourceKind": "raster-file",
        "sourceProvenance": "unspecified; caller must identify original upload versus reconstruction",
        "fit": fit,
        "sourceToCanvasScale": ratio,
        "sourceToCanvasOffset": [offset_x, offset_y],
        "background": "#" + "".join(f"{channel:02x}" for channel in bg),
        "canvas": {"width": canvas_width, "height": canvas_height},
        "working": {
            "width": working_width, "height": working_height,
            "canvasUnitsPerPixel": scale,
            "heightRoundingErrorInCanvasUnits": working_height * scale - canvas_height,
            "heightRounding": "nearest integer; geometry uses width-derived uniform scale",
        },
    }
    return canvas, working, metadata


def _validate_target(target):
    target = np.asarray(target)
    if target.ndim != 3 or target.shape[2] != 3 or target.shape[0] < 8 or target.shape[1] < 8:
        raise ValueError("target must be a nonempty H×W×3 RGB array, at least 8×8.")
    if max(target.shape[:2]) > 1024 or target.shape[0] * target.shape[1] > _MAX_WORK_PIXELS:
        raise ValueError("Working target exceeds 1024 px per side or 600,000 pixels.")
    target = np.asarray(target, dtype=np.float32)
    if not np.isfinite(target).all() or target.min() < 0 or target.max() > 255:
        raise ValueError("target values must be finite RGB values between 0 and 255.")
    return np.ascontiguousarray(target)


def extract_palette(target, palette=12):
    """Return fixed RGB colors sampled from the target's actual pixels.

    ``palette`` is either a color count (1–64) or 1–64 desired colors. Explicit
    colors and median-cut centroids are snapped to actual input pixel colors.
    """
    target = _validate_target(target)
    raster = np.uint8(np.rint(target))
    pixels = np.unique(raster.reshape(-1, 3), axis=0).astype(np.float32)
    if isinstance(palette, (int, np.integer)) and not isinstance(palette, bool):
        count = _integer(palette, "palette color count", 1, 64)
        if len(pixels) <= count:
            return pixels
        quantized = Image.fromarray(raster).quantize(colors=count, method=Image.Quantize.MEDIANCUT)
        frequencies = sorted(quantized.getcolors() or [], reverse=True)
        raw_palette = quantized.getpalette()
        wanted = [raw_palette[index * 3:index * 3 + 3] for _, index in frequencies]
    else:
        if isinstance(palette, (str, bytes)):
            raise ValueError("palette must be a color count or a sequence of colors.")
        wanted = [_rgb(color) for color in palette]
        if not 1 <= len(wanted) <= 64:
            raise ValueError("palette must contain 1–64 colors.")
    colors = []
    for desired in wanted:
        color = pixels[np.square(pixels - np.asarray(desired)).sum(axis=1).argmin()]
        if not any(np.array_equal(color, previous) for previous in colors):
            colors.append(color)
    return np.asarray(colors, dtype=np.float32)


def _color_code(color, glyph):
    channels = tuple(int(channel) for channel in color)
    if all(channel % 17 == 0 for channel in channels):
        tag = "<#" + "".join(f"{channel // 17:x}" for channel in channels) + ">"
    else:
        tag = "<#" + "".join(f"{channel:02x}" for channel in channels) + ">"
    code = tag + glyph
    length = max(len(code), len(code.encode("utf-16-le")) // 2)
    return code, length


def _validate_glyphs(font_path, glyphs):
    font_path = Path(font_path).expanduser().resolve()
    if not font_path.is_file() or font_path.stat().st_size > 30_000_000:
        raise ValueError("font_path must point to a font file no larger than 30 MB.")
    if isinstance(glyphs, str):
        glyphs = list(glyphs)
    glyphs = list(glyphs)
    if any(not isinstance(glyph, str) for glyph in glyphs):
        raise ValueError("Each glyph group must be a Unicode string.")
    glyphs = list(dict.fromkeys(glyphs))
    if not 1 <= len(glyphs) <= 48:
        raise ValueError("Supply 1–48 glyph strings; repeated-character groups are allowed.")
    with TTFont(font_path, lazy=True) as font:
        cmap = font.getBestCmap() or {}
    for glyph in glyphs:
        if not isinstance(glyph, str) or not glyph or not glyph.strip():
            raise ValueError("Glyph strings must contain visible, non-whitespace characters.")
        if any(ord(char) < 32 or char in "<>" for char in glyph):
            raise ValueError("Glyph strings may not contain control characters or rich-text delimiters.")
        missing = sorted({ord(char) for char in glyph if ord(char) not in cmap})
        if missing:
            raise ValueError(f"Font does not support {glyph!r}: " + ", ".join(f"U+{code:04X}" for code in missing))
        if _color_code((1, 2, 3), glyph)[1] > 60:
            raise ValueError(f"Glyph group {glyph!r} exceeds 60 characters including its color tag.")
    return str(font_path), glyphs


class _MaskFactory:
    def __init__(self, font_path):
        self.font_path = font_path
        self.fonts = OrderedDict()
        self.cache = OrderedDict()
        with TTFont(font_path, lazy=True) as font:
            self.cmap = font.getBestCmap() or {}
            self.advances = dict(font["hmtx"].metrics)
            self.units_per_em = font["head"].unitsPerEm

    def font(self, pixels):
        if pixels not in self.fonts:
            self.fonts[pixels] = ImageFont.truetype(
                self.font_path, pixels, layout_engine=ImageFont.Layout.BASIC,
            )
            if len(self.fonts) > 96:
                self.fonts.popitem(last=False)
        self.fonts.move_to_end(pixels)
        return self.fonts[pixels]

    def _advance(self, char, pixels):
        glyph_name = self.cmap.get(ord(char))
        if glyph_name is None:
            raise ValueError(f"Font does not support {char!r} (U+{ord(char):04X}).")
        return self.advances[glyph_name][0] * pixels / self.units_per_em

    def run_bbox(self, glyph, pixels):
        """Union single-codepoint ink metrics at explicit, unkerned advances.

        BASIC still applies some FreeType pair kerning. Drawing each codepoint
        separately, using hmtx rather than rounded BASIC run advances, matches
        the SVG policy ``font-kerning:none; font-variant-ligatures:none`` for
        symbol groups and simple text without requiring optional libraqm.
        Contextual/complex-script shaping remains outside this trial format.
        """
        font = self.font(pixels)
        position = 0.0
        boxes = []
        for char in glyph:
            left, top, right, bottom = font.getbbox(char, anchor="ls")
            if right > left and bottom > top:
                boxes.append((left + position, top, right + position, bottom))
            position += self._advance(char, pixels)
        if not boxes:
            return (0, 0, 0, 0)
        return (
            math.floor(min(box[0] for box in boxes)),
            math.floor(min(box[1] for box in boxes)),
            math.ceil(max(box[2] for box in boxes)),
            math.ceil(max(box[3] for box in boxes)),
        )

    def draw_run(self, draw, position, glyph, pixels, fill=255):
        font = self.font(pixels)
        offset = 0.0
        for char in glyph:
            draw.text(
                (position[0] + offset, position[1]), char,
                font=font, anchor="ls", fill=fill,
            )
            offset += self._advance(char, pixels)

    def make(self, glyph, pixels, angle, baseline=None):
        """Rasterize at _SS; preserve the original pivot through rotation/crop.

        ``baseline`` optionally specifies a logical SVG baseline relative to
        the pivot, in working pixels, for faithful replay of exported bx/by.
        """
        key = (glyph, pixels, angle, baseline)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        font = self.font(pixels)
        raw = self.run_bbox(glyph, pixels)
        raw_width, raw_height = raw[2] - raw[0], raw[3] - raw[1]
        if raw_width <= 0 or raw_height <= 0 or max(raw_width, raw_height) > 8192 or raw_width * raw_height > 16_000_000:
            raise ValueError(f"Glyph {glyph!r} has an empty or excessively large raster.")
        theta_bound = math.radians(angle)
        bound_width = abs(math.cos(theta_bound)) * (raw_width + 6 * _SS) + abs(math.sin(theta_bound)) * (raw_height + 6 * _SS)
        bound_height = abs(math.sin(theta_bound)) * (raw_width + 6 * _SS) + abs(math.cos(theta_bound)) * (raw_height + 6 * _SS)
        if bound_width * bound_height > 16_000_000:
            raise ValueError(f"Rotated glyph {glyph!r} exceeds the raster memory limit.")
        image = Image.new("L", (raw_width + 8, raw_height + 8))
        ax, ay = 4 - raw[0], 4 - raw[1]
        self.draw_run(ImageDraw.Draw(image), (ax, ay), glyph, pixels)
        ink_box = image.getbbox()
        if ink_box is None:
            raise ValueError(f"Glyph {glyph!r} has no visible ink in this font.")
        ink = image.crop(ink_box)
        bx = (ax - (ink_box[0] + ink_box[2]) / 2) / _SS
        by = (ay - (ink_box[1] + ink_box[3]) / 2) / _SS
        padding = 3 * _SS
        tile = Image.new("L", (ink.width + 2 * padding, ink.height + 2 * padding))
        tile.paste(ink, (padding, padding))
        rotated = tile.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=True)
        # The original ink centre goes to rotated.size / 2, not to the centre
        # of the rotated ink's bounding box. That distinction matters for '('!
        delta_x = delta_y = 0.0
        if baseline is not None:
            delta_x = (bx - baseline[0]) * _SS
            delta_y = (by - baseline[1]) * _SS
        theta = math.radians(angle)
        pivot_x = rotated.width / 2 + math.cos(theta) * delta_x - math.sin(theta) * delta_y
        pivot_y = rotated.height / 2 + math.sin(theta) * delta_x + math.cos(theta) * delta_y
        # Pad to a multiple of _SS before downsizing: a genuinely uniform
        # reduction, rather than independently rounding both crop dimensions.
        down_width = math.ceil(rotated.width / _SS)
        down_height = math.ceil(rotated.height / _SS)
        padded = Image.new("L", (down_width * _SS, down_height * _SS))
        padded.paste(rotated, (0, 0))
        down = padded.resize((down_width, down_height), Image.Resampling.LANCZOS)
        crop = down.getbbox()
        if crop is None:
            raise ValueError(f"Glyph {glyph!r} disappears at this working resolution.")
        alpha = np.asarray(down.crop(crop), dtype=np.float32) / 255
        result = {
            "glyph": glyph, "fontPixels": pixels, "size": pixels / _SS,
            "angle": angle, "alpha": alpha,
            "bx": bx, "by": by,
            "inkWidth": ink.width / _SS, "inkHeight": ink.height / _SS,
            "pivotX": pivot_x / _SS - crop[0],
            "pivotY": pivot_y / _SS - crop[1],
        }
        self.cache[key] = result
        if len(self.cache) > 512:
            self.cache.popitem(last=False)
        return result


def _visible(template, x, y, width, height):
    alpha = template["alpha"]
    ah, aw = alpha.shape
    left = round(x - template["pivotX"])
    top = round(y - template["pivotY"])
    x0, y0 = max(0, left), max(0, top)
    x1, y1 = min(width, left + aw), min(height, top + ah)
    if x1 <= x0 or y1 <= y0:
        return None
    return left, top, x0, y0, x1, y1, alpha[y0 - top:y1 - top, x0 - left:x1 - left]


def _weights(shape, importance_regions):
    height, width = shape
    regions = list(importance_regions)
    if len(regions) > 64:
        raise ValueError("At most 64 importance regions are allowed.")
    weights = np.ones(shape, dtype=np.float32)
    for region in regions:
        if not isinstance(region, dict) or not all(key in region for key in ("x", "y", "w", "h", "weight")):
            raise ValueError("Each importance region needs normalized x, y, w, h and weight.")
        x, y, w, h = (_number(region[key], f"region {key}", 0, 1) for key in ("x", "y", "w", "h"))
        weight = _number(region["weight"], "region weight", 1, 100)
        if w <= 0 or h <= 0 or x + w > 1.000001 or y + h > 1.000001:
            raise ValueError("Importance regions must have positive area within normalized canvas bounds.")
        x0, y0 = int(x * width), int(y * height)
        x1, y1 = min(width, math.ceil((x + w) * width)), min(height, math.ceil((y + h) * height))
        weights[y0:y1, x0:x1] = np.maximum(weights[y0:y1, x0:x1], weight)
    return weights


def fit_glyphs(
    target, font_path, glyphs, layer_checkpoints, seed=20261129,
    candidates=600, max_glyph_height=174, canvas_width=1803,
    canvas_height=800, importance_regions=(), progress: Callable | None = None,
    palette=12, background=None, angles: Sequence[float] | None = None,
):
    """Greedily fit actual glyph masks; return checkpoint -> replayable layers.

    ``max_glyph_height`` is the unrotated, visible ink height in canvas pixels,
    not font-em size. ``glyphs`` is a sequence such as ["●", "█", "████"].
    The optional fixed palette is extracted from target; no face coordinates
    or picture-specific colors are built in. Default rotations are 15° steps;
    an uncalibrated game trial can explicitly restrict angles to quarter turns.
    Text budgets count both Unicode characters and UTF-16 units, conservatively.
    """
    target = _validate_target(target)
    canvas_width, canvas_height = _dimensions(canvas_width, canvas_height)
    height, width = target.shape[:2]
    scale = canvas_width / width
    if abs(height * scale - canvas_height) > scale * 1.01:
        raise ValueError("target aspect does not match canvas; normalize it with load_target first.")
    candidates = _integer(candidates, "candidates", 8, 5000)
    max_glyph_height = _number(max_glyph_height, "max_glyph_height", 2, 4096)
    seed = _integer(seed, "seed", 0, 2**63 - 1)
    checkpoints = sorted(set(_integer(value, "layer checkpoint", 1, 1000) for value in layer_checkpoints))
    if not checkpoints or len(checkpoints) > 32:
        raise ValueError("Supply 1–32 layer checkpoints, each between 1 and 1000.")
    if progress is not None and not callable(progress):
        raise ValueError("progress must be callable or None.")
    font_path, glyphs = _validate_glyphs(font_path, glyphs)
    if angles is None:
        angles = list(range(0, 360, 15))
    else:
        angles = list(angles)
    if not 1 <= len(angles) <= 72:
        raise ValueError("Supply 1–72 finite rotation angles.")
    angles = sorted(set(round(_number(angle, "angle", -36000, 36000) % 360, 6) for angle in angles))
    fixed_palette = extract_palette(target, palette)
    if background is None:
        edge = np.concatenate((target[0], target[-1], target[:, 0], target[:, -1]))
        edge_labels = np.square(edge[:, None, :] - fixed_palette[None, :, :]).sum(axis=2).argmin(axis=1)
        bg = fixed_palette[np.bincount(edge_labels, minlength=len(fixed_palette)).argmax()]
    else:
        bg = np.asarray(_rgb(background), dtype=np.float32)
    weights = _weights((height, width), importance_regions)
    current = np.empty_like(target)
    current[:] = bg
    rng = np.random.default_rng(seed)
    factory = _MaskFactory(font_path)
    size_options = []
    for glyph in glyphs:
        box = factory.run_bbox(glyph, 1000)
        ratio = (box[3] - box[1]) / 1000
        if ratio <= 0:
            raise ValueError(f"Glyph {glyph!r} has no visible height.")
        sizes = sorted(set(max(3, int(max_glyph_height / scale * fraction / ratio * _SS)) for fraction in (0.075, 0.11, 0.17, 0.25, 0.37, 0.53, 0.74, 1)))
        for pixels in sizes:
            # Hinting can add an ink row. Reduce the font instead of silently
            # exceeding a game-calibration height ceiling.
            while pixels >= 3:
                template = factory.make(glyph, pixels, 0)
                if template["inkHeight"] * scale <= max_glyph_height + 1e-7:
                    size_options.append((glyph, pixels))
                    break
                pixels -= 1
    size_options = list(dict.fromkeys(size_options))
    if not size_options:
        raise ValueError("No visible glyph fits max_glyph_height at this working resolution; increase working_width.")

    def evaluate(template, x, y):
        visible = _visible(template, x, y, width, height)
        if visible is None:
            return None
        left, top, x0, y0, x1, y1, alpha = visible
        weight = weights[y0:y1, x0:x1]
        actual, desired = current[y0:y1, x0:x1], target[y0:y1, x0:x1]
        denominator = float((weight * alpha * alpha).sum())
        if denominator < 0.01:
            return None
        a3 = alpha[:, :, None]
        optimum = ((weight * alpha)[:, :, None] * (desired - (1 - a3) * actual)).sum(axis=(0, 1)) / denominator
        color = fixed_palette[np.square(fixed_palette - optimum).sum(axis=1).argmin()]
        delta = a3 * (color - actual)
        gain = float((weight[:, :, None] * (2 * (desired - actual) * delta - delta * delta)).sum())
        return gain, (template, visible, color)

    layers, snapshots = [], {}
    total = checkpoints[-1]
    for index in range(total):
        residual = np.square(target - current).sum(axis=2) * weights
        if float(residual.sum()) < 1e-6:
            break
        probabilities = np.maximum(residual, 0.01).ravel().astype(np.float64)
        probabilities /= probabilities.sum()
        locations = rng.choice(width * height, size=candidates, p=probabilities)
        best = None
        for location in locations:
            glyph, pixels = size_options[int(rng.integers(len(size_options)))]
            angle = angles[int(rng.integers(len(angles)))]
            template = factory.make(glyph, pixels, angle)
            ah, aw = template["alpha"].shape
            if aw > width * 3 or ah > height * 3 or ah * aw > 250_000:
                continue
            x = float(location % width) + float(rng.uniform(-0.25, 0.25)) * aw
            y = float(location // width) + float(rng.uniform(-0.25, 0.25)) * ah
            result = evaluate(template, x, y)
            if result is not None and (best is None or result[0] > best[0]):
                best = result
        if best is None or best[0] <= 1e-5:
            break
        for radius in (4, 1):
            template, visible, _ = best[1]
            cx = visible[0] + template["pivotX"]
            cy = visible[1] + template["pivotY"]
            for dx, dy in ((-radius, 0), (radius, 0), (0, -radius), (0, radius)):
                result = evaluate(template, cx + dx, cy + dy)
                if result is not None and result[0] > best[0]:
                    best = result
        gain, (template, visible, color) = best
        left, top, x0, y0, x1, y1, alpha = visible
        a3 = alpha[:, :, None]
        current[y0:y1, x0:x1] = current[y0:y1, x0:x1] * (1 - a3) + color * a3
        code, code_length = _color_code(color, template["glyph"])
        if code_length > 60:
            raise ValueError("Internal text budget error: a generated layer exceeds 60 characters.")
        layer = {
            "glyph": template["glyph"],
            "x": round((left + template["pivotX"]) * scale, 8),
            "y": round((top + template["pivotY"]) * scale, 8),
            "size": round(template["size"] * scale, 8),
            "angle": template["angle"],
            "color": "#" + "".join(f"{int(channel):02x}" for channel in color),
            "bx": round(template["bx"] * scale, 8),
            "by": round(template["by"] * scale, 8),
            "inkWidth": round(template["inkWidth"] * scale, 8),
            "inkHeight": round(template["inkHeight"] * scale, 8),
            "code": code, "codeLength": len(code),
            "codeUtf16Units": len(code.encode("utf-16-le")) // 2,
            "previewOnly": True,
        }
        layers.append(layer)
        if len(layers) in checkpoints:
            snapshots[len(layers)] = [dict(item) for item in layers]
        if progress is not None:
            loss = float((np.square(target - current).sum(axis=2) * weights).sum() / (weights.sum() * 3))
            progress({"layer": len(layers), "total": total, "loss": loss, "gain": gain})
    for checkpoint in checkpoints:
        if checkpoint not in snapshots:
            snapshots[checkpoint] = [dict(item) for item in layers]
    return snapshots


def render_scene(layers, font_path, canvas_width, canvas_height, background, working_width=None):
    """Replay layers as RGB Pillow pixels using the same uniform geometry.

    A working_width equal to the fit target width gives the fitting-resolution
    replay. Omit it for a full-canvas raster. Baseline offsets, not a freshly
    assumed rotated bounding-box centre, establish each rotation anchor.
    """
    canvas_width, canvas_height = _dimensions(canvas_width, canvas_height)
    width = canvas_width if working_width is None else _integer(working_width, "working_width", 8, 8192)
    scale = canvas_width / width
    height = max(1, round(canvas_height / scale))
    if width * height > _MAX_CANVAS_PIXELS:
        raise ValueError("Rendered scene exceeds 32 million pixels.")
    current = np.empty((height, width, 3), dtype=np.float32)
    current[:] = _rgb(background)
    factory = _MaskFactory(str(Path(font_path).expanduser().resolve()))
    for layer in layers:
        glyph = layer["glyph"]
        size = _number(layer["size"], "layer size", 0.001, 32000)
        angle = _number(layer.get("angle", 0), "layer angle", -36000, 36000) % 360
        x = _number(layer["x"], "layer x", -100000, 100000) / scale
        y = _number(layer["y"], "layer y", -100000, 100000) / scale
        baseline = (_number(layer["bx"], "layer bx", -100000, 100000) / scale, _number(layer["by"], "layer by", -100000, 100000) / scale)
        template = factory.make(glyph, max(3, round(size / scale * _SS)), angle, baseline=baseline)
        visible = _visible(template, x, y, width, height)
        if visible is None:
            continue
        _, _, x0, y0, x1, y1, alpha = visible
        a3 = alpha[:, :, None]
        color = np.asarray(_rgb(layer["color"]), dtype=np.float32)
        current[y0:y1, x0:x1] = current[y0:y1, x0:x1] * (1 - a3) + color * a3
    return Image.fromarray(np.uint8(np.rint(np.clip(current, 0, 255))))
