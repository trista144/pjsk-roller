"""Validate and export honest, font-backed character and shape studies.

Scene schema 1.0 uses canvas/constraints/font/layers/gameCalibration objects.
Layer x/y is the unrotated ink centre in reference-canvas coordinates.  bx/by
locates the text baseline relative to that centre, size is a font em size, and
positive angle rotates clockwise, as in SVG.  inkWidth/inkHeight are measured
unrotated visible bounds; they are deliberately not treated as font sizes.
Schema 2.0 adds explicit kind='text'/'shape' layers. Shapes use a centre,
width/height and clockwise angle; their dimensions are unrelated to font sizes.
Optional canvas.transparentBackground omits the output background. Its alpha
comes only from replaying editable layers, never from a final foreground mask.

No game import format is claimed.  Exports always carry an unverified-game
notice, even if a caller supplies an optimistic calibration label.
"""

from __future__ import annotations

import base64
import copy
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import unicodedata
from typing import Any
import xml.etree.ElementTree as ET


SCHEMA_VERSION = "1.0"
SUPPORTED_SCHEMA_VERSIONS = ("1.0", "2.0")
ARTIFACT_NAMES = (
    "scene.json", "character-art.svg", "placement.csv", "report.json",
    "preview-font.ttf", "font-license.txt", "preview.png",
)
CALIBRATION_NOTICE = (
    "Browser composition reference; game font, size, rotation, coordinates, "
    "colour-tag support and character counting remain unverified."
)
CSV_STATUS = "浏览器构图参考；游戏字体、旋转、字号、位置、色码及计数方式待校准"
_COLOUR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_COLOUR_PREFIX = re.compile(r"^<(?:color=)?(#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?)>")
_SVG_NS = "http://www.w3.org/2000/svg"
_MAX_RASTER_PIXELS = 40_000_000


def _number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_unicode(value: str) -> bool:
    return not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _xml_text(value: str) -> bool:
    return all(
        ord(ch) in (9, 10, 13) or 0x20 <= ord(ch) <= 0xD7FF
        or 0xE000 <= ord(ch) <= 0xFFFD or 0x10000 <= ord(ch) <= 0x10FFFF
        for ch in value
    )


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _full_colour(value: str) -> str:
    value = value.lower()
    return "#" + "".join(c * 2 for c in value[1:]) if len(value) == 4 else value


def _layer_code(layer: dict[str, Any]) -> str:
    return layer.get("code", f"<{layer.get('color', '#000000')}>{layer.get('glyph', '')}")


def _layer_kind(scene: dict[str, Any], layer: dict[str, Any]) -> Any:
    return layer.get("kind", "text" if scene.get("schemaVersion") == "1.0" else None)


def _text_layers(scene: dict[str, Any]) -> list[dict[str, Any]]:
    return [layer for layer in scene.get("layers", []) if _layer_kind(scene, layer) == "text"]


def _outside_bounds(layer: dict[str, Any], width: float, height: float, local_width: float, local_height: float) -> tuple[bool, bool]:
    x, y = layer["x"], layer["y"]
    angle = math.radians(layer["angle"] % 360)
    half_width = (abs(math.cos(angle)) * local_width + abs(math.sin(angle)) * local_height) / 2
    half_height = (abs(math.sin(angle)) * local_width + abs(math.cos(angle)) * local_height) / 2
    return (
        not (0 <= x <= width and 0 <= y <= height),
        x - half_width < 0 or x + half_width > width or y - half_height < 0 or y + half_height > height,
    )


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _check_json(value: Any, label: str, errors: list[str], ancestors: set[int] | None = None) -> None:
    """Reject non-JSON values, invalid Unicode and nonfinite metadata as well."""
    ancestors = set() if ancestors is None else ancestors
    if isinstance(value, str):
        if not _valid_unicode(value):
            errors.append(f"{label} contains an unpaired Unicode surrogate")
    elif value is None or isinstance(value, bool):
        return
    elif isinstance(value, (int, float)):
        if not _number(value):
            errors.append(f"{label} must be a finite JSON number")
    elif isinstance(value, (dict, list)):
        if id(value) in ancestors or len(ancestors) > 80:
            errors.append(f"{label} contains a cycle or excessive nesting")
            return
        nested = ancestors | {id(value)}
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or not _valid_unicode(key):
                    errors.append(f"{label} has a non-string or invalid-Unicode object key")
                _check_json(item, f"{label}.{key}", errors, nested)
        else:
            for index, item in enumerate(value):
                _check_json(item, f"{label}[{index}]", errors, nested)
    else:
        errors.append(f"{label} contains a non-JSON value of type {type(value).__name__}")


def validate_scene(scene: Any) -> dict[str, Any]:
    """Return a JSON-safe {valid, errors, warnings, metrics} report.

    Code budgets conservatively use max(Unicode codepoints, UTF-16 units).
    This does not assert which convention the game actually enforces.
    Missing layer code is derived from its colour and glyph during export.
    """
    errors: list[str] = []
    warnings: list[str] = []
    metrics: dict[str, Any] = {}
    if not isinstance(scene, dict):
        return {"valid": False, "errors": ["scene must be an object"], "warnings": [], "metrics": {}}
    _check_json(scene, "scene", errors)
    if scene.get("schemaVersion") not in SUPPORTED_SCHEMA_VERSIONS:
        errors.append("schemaVersion must be a supported string: '1.0' or '2.0'")
    if "metrics" in scene and not isinstance(scene["metrics"], dict):
        errors.append("metrics must be an object when supplied")

    canvas = scene.get("canvas")
    if not isinstance(canvas, dict):
        errors.append("canvas must be an object")
        canvas = {}
    width, height = canvas.get("width"), canvas.get("height")
    for key, value in (("width", width), ("height", height)):
        if not _number(value) or value <= 0:
            errors.append(f"canvas.{key} must be a finite positive number")
    background = canvas.get("background", "#000000")
    if not isinstance(background, str) or not _COLOUR.fullmatch(background):
        errors.append("canvas.background must be a #RGB or #RRGGBB colour")
    if "transparentBackground" in canvas and not isinstance(canvas["transparentBackground"], bool):
        errors.append("canvas.transparentBackground must be a boolean")
    transparent = canvas.get("transparentBackground") is True
    preview_background = canvas.get("previewBackground", background)
    if not isinstance(preview_background, str) or not _COLOUR.fullmatch(preview_background):
        errors.append("canvas.previewBackground must be a #RGB or #RRGGBB colour when supplied")

    constraints = scene.get("constraints", {})
    if not isinstance(constraints, dict):
        errors.append("constraints must be an object")
        constraints = {}
    limits = {
        "totalLayerBudget": constraints.get("totalLayerBudget", 150),
        "backgroundLayers": constraints.get("backgroundLayers", 0 if transparent else 1),
        "reserveLayers": constraints.get("reserveLayers", 0),
        "textLimit": constraints.get("textLimit", 60),
    }
    for key, value in limits.items():
        minimum = 1 if key == "textLimit" else 0
        if not _integer(value) or value < minimum:
            errors.append(f"constraints.{key} must be an integer >= {minimum}")
    if transparent and limits["backgroundLayers"] != 0:
        errors.append("Transparent output requires constraints.backgroundLayers=0; canvas.background is only a reference colour")
    max_ink_height = constraints.get("maxGlyphHeight")
    if max_ink_height is not None and (not _number(max_ink_height) or max_ink_height <= 0):
        errors.append("constraints.maxGlyphHeight must be a finite positive measured ink height")
    min_shape_size = constraints.get("minShapeSize") if scene.get("schemaVersion") == "2.0" else None
    max_text_layers = constraints.get("maxTextLayers") if scene.get("schemaVersion") == "2.0" else None
    if scene.get("schemaVersion") == "2.0" and "minShapeSize" in constraints and (
        not _number(min_shape_size) or min_shape_size <= 0
    ):
        errors.append("constraints.minShapeSize must be a finite positive reference dimension")
    if scene.get("schemaVersion") == "2.0" and "maxTextLayers" in constraints and (
        not _integer(max_text_layers) or max_text_layers < 0
    ):
        errors.append("constraints.maxTextLayers must be an integer >= 0")
    font = scene.get("font", {})
    if not isinstance(font, dict):
        errors.append("font must be an object")
        font = {}
    if "family" in font and (not isinstance(font["family"], str) or not font["family"].strip()):
        errors.append("font.family must be a nonempty string when supplied")
    expected_sha = font.get("sourceSha256")
    if expected_sha is not None and (
        not isinstance(expected_sha, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha)
    ):
        errors.append("font.sourceSha256 must contain exactly 64 hexadecimal characters")

    layers = scene.get("layers", [])
    if not isinstance(layers, list):
        errors.append("layers must be a list")
        layers = []
    codes: list[int] = []
    utf16: list[int] = []
    sizes: list[float] = []
    ink_heights: list[float] = []
    glyphs: set[str] = set()
    outside: list[int] = []
    cropped: list[int] = []
    rotated = 0
    rotated_shapes = 0
    text_count = 0
    shape_count = 0
    for index, layer in enumerate(layers):
        label = f"layers[{index}]"
        if not isinstance(layer, dict):
            errors.append(f"{label} must be an object")
            continue
        kind = _layer_kind(scene, layer)
        if kind == "shape" and scene.get("schemaVersion") == "2.0":
            shape_count += 1
            shape = layer.get("shape")
            if shape not in ("rectangle", "square", "circle", "triangle"):
                errors.append(f"{label}.shape must be rectangle, square, circle or triangle")
            colour = layer.get("color")
            if not isinstance(colour, str) or not _COLOUR.fullmatch(colour):
                errors.append(f"{label}.color must be a #RGB or #RRGGBB colour")
            numeric_ok = True
            for key in ("x", "y", "width", "height", "angle"):
                value = layer.get(key)
                if not _number(value):
                    errors.append(f"{label}.{key} must be a finite number")
                    numeric_ok = False
                elif key in ("width", "height") and value <= 0:
                    errors.append(f"{label}.{key} must be positive")
                    numeric_ok = False
            if numeric_ok and shape in ("circle", "square") and not math.isclose(
                layer["width"], layer["height"], rel_tol=1e-9, abs_tol=1e-6,
            ):
                errors.append(f"{label}: {shape} requires equal width and height")
            if numeric_ok and _number(min_shape_size) and (
                layer["width"] + 1e-6 < min_shape_size or layer["height"] + 1e-6 < min_shape_size
            ):
                errors.append(f"{label}: width and height must meet constraints.minShapeSize reference minimum")
            if "previewOnly" in layer and layer["previewOnly"] is not True:
                errors.append(f"{label}.previewOnly must be true: this pipeline has no game-rendering calibration")
            if _number(layer.get("angle")) and abs(layer["angle"] % 360) > 1e-9:
                rotated_shapes += 1
            if numeric_ok and _number(width) and _number(height) and width > 0 and height > 0:
                centre_outside, bounds_outside = _outside_bounds(layer, width, height, layer["width"], layer["height"])
                if centre_outside:
                    outside.append(index + 1)
                if bounds_outside:
                    cropped.append(index + 1)
            continue
        if kind != "text":
            errors.append(f"{label}.kind must be 'text' or 'shape' in schema 2.0; schema 1.0 supports text only")
            continue
        text_count += 1
        glyph = layer.get("glyph")
        glyph_ok = isinstance(glyph, str) and bool(glyph) and _valid_unicode(glyph) and _xml_text(glyph)
        if not glyph_ok:
            errors.append(f"{label}.glyph must be a nonempty, valid Unicode/XML string")
        elif any(unicodedata.category(ch) == "Cc" for ch in glyph):
            errors.append(f"{label}.glyph cannot contain control characters or newlines; use separate text layers")
        else:
            glyphs.update(glyph)
            if "<" in glyph or ">" in glyph:
                warnings.append("Literal angle brackets in glyphs may be interpreted as game rich-text markup.")
        colour = layer.get("color")
        colour_ok = isinstance(colour, str) and bool(_COLOUR.fullmatch(colour))
        if not colour_ok:
            errors.append(f"{label}.color must be a #RGB or #RRGGBB colour")
        numeric_ok = True
        for key in ("x", "y", "size", "angle", "bx", "by", "inkWidth", "inkHeight"):
            value = layer.get(key)
            if not _number(value):
                errors.append(f"{label}.{key} must be a finite number")
                numeric_ok = False
            elif key in ("size", "inkWidth", "inkHeight") and value <= 0:
                errors.append(f"{label}.{key} must be positive")
                numeric_ok = False
        if _number(layer.get("size")):
            sizes.append(layer["size"])
        if _number(layer.get("inkHeight")):
            ink_heights.append(layer["inkHeight"])
            if _number(max_ink_height) and layer["inkHeight"] > max_ink_height + 1e-6:
                errors.append(f"{label}.inkHeight exceeds constraints.maxGlyphHeight; font-size is not the height limit")
        if _number(layer.get("angle")) and abs(layer["angle"] % 360) > 1e-9:
            rotated += 1
        if "previewOnly" in layer and layer["previewOnly"] is not True:
            errors.append(f"{label}.previewOnly must be true: this pipeline has no game-rendering calibration")

        if glyph_ok and colour_ok:
            code = _layer_code(layer)
            if not isinstance(code, str) or not _valid_unicode(code) or not _xml_text(code):
                errors.append(f"{label}.code must be a valid Unicode string")
            else:
                codepoints, units = len(code), _utf16_length(code)
                codes.append(codepoints)
                utf16.append(units)
                if "codeLength" in layer and (
                    not _integer(layer["codeLength"]) or layer["codeLength"] != codepoints
                ):
                    errors.append(f"{label}.codeLength must equal Python len(code), i.e. {codepoints}")
                if "codeUtf16Units" in layer and (
                    not _integer(layer["codeUtf16Units"]) or layer["codeUtf16Units"] != units
                ):
                    errors.append(f"{label}.codeUtf16Units must equal its UTF-16 length, i.e. {units}")
                if _integer(limits["textLimit"]) and max(codepoints, units) > limits["textLimit"]:
                    errors.append(f"{label}.code exceeds textLimit: {codepoints} codepoints / {units} UTF-16 units")
                match = _COLOUR_PREFIX.match(code)
                if match:
                    content = code[match.end():]
                    if content.endswith("</color>"):
                        content = content[:-8]
                    if content != glyph:
                        errors.append(f"{label}.code colour-tag content does not equal glyph")
                    if _full_colour(match.group(1)) != _full_colour(colour):
                        errors.append(f"{label}.code colour tag does not match color")
                elif code != glyph:
                    errors.append(f"{label}.code must be glyph alone or one matching colour tag followed by glyph")

        if numeric_ok and _number(width) and _number(height) and width > 0 and height > 0:
            x, y = layer["x"], layer["y"]
            if not (0 <= x <= width and 0 <= y <= height):
                outside.append(index + 1)
            angle = math.radians(layer["angle"] % 360)
            half_width = (abs(math.cos(angle)) * layer["inkWidth"] + abs(math.sin(angle)) * layer["inkHeight"]) / 2
            half_height = (abs(math.sin(angle)) * layer["inkWidth"] + abs(math.cos(angle)) * layer["inkHeight"]) / 2
            if x - half_width < 0 or x + half_width > width or y - half_height < 0 or y + half_height > height:
                cropped.append(index + 1)

    if _integer(max_text_layers) and text_count > max_text_layers:
        errors.append(f"Text-layer cap exceeded: {text_count} > constraints.maxTextLayers ({max_text_layers})")
    if all(_integer(v) for v in limits.values()):
        planned = len(layers) + limits["backgroundLayers"] + limits["reserveLayers"]
        if planned > limits["totalLayerBudget"]:
            errors.append(
                "Layer budget exceeded: "
                f"{len(layers)} {'text' if scene.get('schemaVersion') == '1.0' else 'drawable'} + {limits['backgroundLayers']} background + "
                f"{limits['reserveLayers']} reserve = {planned} > {limits['totalLayerBudget']}"
            )
        metrics.update({**limits, "textLayers": len(layers) if scene.get("schemaVersion") == "1.0" else text_count,
                        "shapeLayers": shape_count, "drawableLayers": len(layers), "plannedLayers": planned,
                        "remainingLayers": limits["totalLayerBudget"] - planned})
        if limits["backgroundLayers"] == 0 and not transparent:
            warnings.append("SVG background is shown, but zero game background layers are budgeted; this assumes a built-in background.")
    calibration = scene.get("gameCalibration", {})
    if not isinstance(calibration, dict):
        errors.append("gameCalibration must be an object")
    elif calibration.get("status", "unverified") != "unverified":
        warnings.append("Supplied calibration status is not evidence of a game test; export remains preview-only.")
    warnings.append(CALIBRATION_NOTICE)
    warnings.append("font-size is a font em size; inkHeight is measured visible height. Neither is a calibrated game size percentage.")
    warnings.append("Text limits use the larger of Unicode codepoints and UTF-16 units; the game's actual counting rule is unverified.")
    if transparent:
        warnings.append("Transparent output has no background layer; canvas.background/previewBackground is a reference colour, not an exported rectangle.")
    if transparent or "preprocessing" in scene:
        warnings.append("Any input foreground mask is target/optimization guidance only; exports replay editable layers without final clipPath/mask clipping.")
    if "preprocessing" in scene:
        warnings.append("Preprocessing metadata is caller-supplied; this exporter does not run or verify a background-removal model.")
    if outside:
        warnings.append(f"Layer centres outside the reference canvas: {outside}; game positioning/cropping is unverified.")
    if cropped:
        warnings.append(f"Estimated ink bounds cross the canvas edge in {len(cropped)} layers; preview uses viewport cropping.")
    metrics.update({
        "maxCodepoints": max(codes, default=0), "maxUtf16Units": max(utf16, default=0),
        "totalCodepoints": sum(codes), "totalUtf16Units": sum(utf16),
        "uniqueGlyphCodepoints": len(glyphs), "rotatedTextLayers": rotated,
        "rotatedShapeLayers": rotated_shapes,
        "outsideCentreLayers": outside, "estimatedCroppedLayers": cropped,
        "fontSizeRange": [min(sizes), max(sizes)] if sizes else [],
        "unrotatedInkHeightRange": [min(ink_heights), max(ink_heights)] if ink_heights else [],
        "maxGlyphHeightReference": max_ink_height if _number(max_ink_height) else None,
        "gameCalibrationStatus": "unverified", "lengthRule": "max(unicode_codepoints, utf16_units)",
        "svgBackgroundRects": 0 if transparent else 1, "backgroundRects": 0 if transparent else 1,
        "transparentBackground": transparent,
        "previewBackground": preview_background if isinstance(preview_background, str) else None,
        "finalForegroundMaskClipping": False,
    })
    if scene.get("schemaVersion") == "2.0":
        metrics.update({
            "minShapeSizeReference": min_shape_size if _number(min_shape_size) else None,
            "maxTextLayers": max_text_layers if _integer(max_text_layers) else None,
        })
    return {"valid": not errors, "errors": errors, "warnings": _unique(warnings), "metrics": metrics}


def _subset_font(font_bytes: bytes, glyph_text: str) -> tuple[bytes, str, str, list[str]]:
    """Embed only requested characters and rename the modified font privately."""
    from fontTools import subset
    from fontTools.ttLib import TTFont

    digest = hashlib.sha256(font_bytes).hexdigest()
    subset_digest = hashlib.sha256(glyph_text.encode("utf-8")).hexdigest()
    family = "GlyphflowPreview" + digest[:12] + subset_digest[:8]
    font = TTFont(io.BytesIO(font_bytes), recalcTimestamp=False)
    try:
        original_family = font["name"].getBestFamilyName() or "Unknown source family"
        fs_type = getattr(font.get("OS/2"), "fsType", 0)
        if fs_type & (0x0002 | 0x0100 | 0x0200):
            raise ValueError("Font embedding/subsetting flags do not permit this outline subset; choose an appropriately licensed font")
        cmap = font.getBestCmap() or {}
        missing = sorted({ord(ch) for ch in glyph_text if ord(ch) not in cmap})
        if missing:
            raise ValueError("Source font lacks glyphs: " + ", ".join(f"U+{cp:04X}" for cp in missing))
        options = subset.Options()
        options.drop_tables = [*options.drop_tables, "FFTM"]
        options.name_IDs = [0, 1, 2, 3, 4, 5, 6, 13, 14, 16, 17]
        options.name_languages = ["*"]
        options.name_legacy = True
        options.recalc_timestamp = False
        options.ignore_missing_glyphs = False
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(text=glyph_text)
        subsetter.subset(font)
        names = {1: family, 2: "Regular", 3: family + "-Regular", 4: family + " Regular",
                 6: family + "-Regular", 16: family, 17: "Regular"}
        for record in font["name"].names:
            if record.nameID in names:
                record.string = names[record.nameID].encode(record.getEncoding(), errors="replace")
        for name_id, value in names.items():
            font["name"].setName(value, name_id, 3, 1, 0x409)
        font.flavor = None
        buf = io.BytesIO()
        font.save(buf)
        return buf.getvalue(), family, original_family, []
    finally:
        font.close()


def _num(value: float) -> str:
    return format(value, ".10g")


def _svg_bytes(scene: dict[str, Any], embedded_font: bytes, family: str) -> bytes:
    ET.register_namespace("", _SVG_NS)
    tag = lambda name: f"{{{_SVG_NS}}}{name}"
    canvas = scene["canvas"]
    width, height = canvas["width"], canvas["height"]
    transparent = canvas.get("transparentBackground") is True
    text_count = len(_text_layers(scene))
    shape_count = len(scene["layers"]) - text_count
    root = ET.Element(tag("svg"), {
        "viewBox": f"0 0 {_num(width)} {_num(height)}", "width": _num(width), "height": _num(height),
        "role": "img", "aria-labelledby": "glyphflow-title glyphflow-desc", "overflow": "hidden",
    })
    ET.SubElement(root, tag("title"), {"id": "glyphflow-title"}).text = (
        f"Composition study: {text_count} text + {shape_count} shape layers, "
        + ("transparent output" if transparent else "background separate")
    )
    ET.SubElement(root, tag("desc"), {"id": "glyphflow-desc"}).text = (
        CALIBRATION_NOTICE + (
            " No background rectangle is exported; the preview background colour is a reference only. "
            if transparent else " One background rectangle is separate from the drawable-layer count. "
        ) +
        "Text uses real font glyphs; shapes use explicit geometric primitives. "
        "Reference coordinates, shape dimensions, font em sizes and measured ink heights are distinct. "
        "No foreground clipPath or mask is applied to the editable layers."
    )
    ET.SubElement(root, tag("metadata")).text = json.dumps({
        "schemaVersion": scene["schemaVersion"], "previewOnly": True,
        "textLayers": text_count, "shapeLayers": shape_count, "drawableLayers": len(scene["layers"]),
        "transparentBackground": transparent, "backgroundRects": 0 if transparent else 1,
        "previewBackground": canvas.get("previewBackground", canvas.get("background", "#000000")),
        "finalForegroundMaskClipping": False,
        "gameCalibrationStatus": "unverified",
        "fontSourceSha256": scene["font"]["sourceSha256"],
        "fontLicenseFile": "font-license.txt", "notice": CALIBRATION_NOTICE,
    }, ensure_ascii=False)
    ET.SubElement(root, tag("style")).text = (
        f"@font-face{{font-family:{family};src:url(data:font/ttf;base64,"
        + base64.b64encode(embedded_font).decode("ascii")
        + ") format('truetype');font-weight:400;font-style:normal;}"
        + f"text{{font-family:{family};font-weight:400;font-style:normal;"
        "font-kerning:none;font-variant-ligatures:none;white-space:pre;}"
    )
    if not transparent:
        ET.SubElement(root, tag("rect"), {
            "width": _num(width), "height": _num(height), "fill": canvas.get("background", "#000000"),
            "data-role": "background",
        })
    for index, layer in enumerate(scene["layers"], 1):
        kind = _layer_kind(scene, layer)
        group = ET.SubElement(root, tag("g"), {
            "data-layer": str(index), "data-kind": kind,
            "data-text-layer" if kind == "text" else "data-shape-layer": str(index),
            "transform": f"translate({_num(layer['x'])} {_num(layer['y'])}) rotate({_num(layer['angle'])})",
        })
        if kind == "text":
            ET.SubElement(group, tag("text"), {
                "x": _num(layer["bx"]), "y": _num(layer["by"]), "font-size": _num(layer["size"]),
                "fill": layer["color"], "{http://www.w3.org/XML/1998/namespace}space": "preserve",
            }).text = layer["glyph"]
        elif layer["shape"] in ("rectangle", "square"):
            ET.SubElement(group, tag("rect"), {
                "x": _num(-layer["width"] / 2), "y": _num(-layer["height"] / 2),
                "width": _num(layer["width"]), "height": _num(layer["height"]), "fill": layer["color"],
            })
        elif layer["shape"] == "circle":
            ET.SubElement(group, tag("circle"), {
                "cx": "0", "cy": "0", "r": _num(layer["width"] / 2), "fill": layer["color"],
            })
        else:
            half_width, half_height = layer["width"] / 2, layer["height"] / 2
            ET.SubElement(group, tag("polygon"), {
                "points": f"0,{_num(-half_height)} {_num(-half_width)},{_num(half_height)} {_num(half_width)},{_num(half_height)}",
                "fill": layer["color"],
            })
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    # Structural assertion checks the generated tree, never text contents.
    allowed = {"svg", "title", "desc", "metadata", "style", "rect", "g", "text"}
    if scene["schemaVersion"] == "2.0":
        allowed.update(("circle", "polygon"))
    if any(node.tag.rsplit("}", 1)[-1] not in allowed for node in root.iter()):
        raise AssertionError("Unexpected SVG drawing element outside the permitted text/geometric primitives")
    return data


def _csv_safe(value: str) -> str:
    # Preserve copy-code text (which starts with '<') while protecting spreadsheet
    # glyph/name cells from formula execution when CSVs are opened in Excel.
    return "'" + value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def _csv_bytes(scene: dict[str, Any]) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow([
        "图层顺序", "图层类型", "图形", "图形宽px", "图形高px",
        "文本层顺序", "字符", "Unicode码点", "复制代码", "代码Unicode码点数", "代码UTF16单元数",
        "颜色", "参考画布宽", "参考画布高", "参考墨迹中心X", "参考墨迹中心Y",
        "中心X百分比", "中心Y百分比", "预览font-size非墨迹字高", "未旋转墨迹字高px",
        "未旋转墨迹宽px", "预览顺时针旋转角度", "基线偏移X", "基线偏移Y", "状态",
    ])
    width, height = scene["canvas"]["width"], scene["canvas"]["height"]
    text_index = 0
    for index, layer in enumerate(scene["layers"], 1):
        is_text = _layer_kind(scene, layer) == "text"
        if is_text:
            text_index += 1
        glyph = layer["glyph"] if is_text else ""
        code = layer["code"] if is_text else ""
        writer.writerow([
            index, "text" if is_text else "shape", layer.get("shape", "") if not is_text else "",
            layer["width"] if not is_text else "", layer["height"] if not is_text else "",
            text_index if is_text else "", _csv_safe(glyph), " ".join(f"U+{ord(c):04X}" for c in glyph),
            _csv_safe(code), len(code) if is_text else "", _utf16_length(code) if is_text else "", layer["color"], width, height,
            layer["x"], layer["y"], round(layer["x"] / width * 100, 6),
            round(layer["y"] / height * 100, 6), layer["size"] if is_text else "", layer["inkHeight"] if is_text else "",
            layer["inkWidth"] if is_text else "", layer["angle"], layer["bx"] if is_text else "", layer["by"] if is_text else "",
            CSV_STATUS if is_text else "浏览器图形参考；坐标为局部边界框中心；游戏旋转、尺寸、位置及颜色待校准",
        ])
    return out.getvalue().encode("utf-8-sig")


def _composite_coverage(image: Any, colour: str, coverage: Any, x: int, y: int) -> None:
    """Source-over a true layer, including opaque black, using its ink alpha."""
    import numpy as np
    from PIL import Image, ImageColor

    alpha = Image.fromarray(np.uint8(np.rint(np.clip(coverage, 0, 1) * 255)))
    patch = Image.new("RGBA", alpha.size, (*ImageColor.getrgb(colour), 255))
    patch.putalpha(alpha)
    image.alpha_composite(patch, (x, y))


def _composite_shape_rgba(image: Any, layer: dict[str, Any]) -> None:
    """Bounded analytic primitive coverage; no segmentation mask is consulted."""
    import numpy as np

    canvas_width, canvas_height = image.size
    cx, cy = layer["x"], layer["y"]
    width, height = layer["width"], layer["height"]
    if max(width, height) > 32000 or max(abs(cx), abs(cy)) > 100000:
        raise ValueError("RGBA shape exceeds the rendering geometry safety limit")
    angle = math.radians(layer["angle"] % 360)
    cosine, sine = math.cos(angle), math.sin(angle)
    if layer["shape"] == "circle":
        extent_x = extent_y = width / 2
    else:
        extent_x = (abs(cosine) * width + abs(sine) * height) / 2
        extent_y = (abs(sine) * width + abs(cosine) * height) / 2
    left = max(0, math.floor(cx - extent_x - 1))
    right = min(canvas_width, math.ceil(cx + extent_x + 1))
    top = max(0, math.floor(cy - extent_y - 1))
    bottom = min(canvas_height, math.ceil(cy + extent_y + 1))
    if right <= left or bottom <= top:
        return
    xx = np.arange(left, right, dtype=np.float32)[None, :]
    for row in range(top, bottom, 128):
        end = min(bottom, row + 128)
        yy = np.arange(row, end, dtype=np.float32)[:, None]
        coverage = np.zeros((end - row, right - left), dtype=np.float32)
        for ox, oy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
            dx, dy = xx + ox - cx, yy + oy - cy
            if layer["shape"] == "circle":
                inside = dx * dx + dy * dy <= (width / 2) ** 2
            else:
                u, v = cosine * dx + sine * dy, -sine * dx + cosine * dy
                if layer["shape"] in ("rectangle", "square"):
                    inside = (np.abs(u) <= width / 2) & (np.abs(v) <= height / 2)
                else:
                    inside = (v >= -height / 2) & (v <= height / 2) & (
                        np.abs(u) <= width / 2 * (v + height / 2) / height
                    )
            coverage += inside.astype(np.float32) * 0.25
        _composite_coverage(image, layer["color"], coverage, left, row)


def render_scene_rgba(scene: dict[str, Any], font_path: str | Path) -> Any:
    """Replay editable geometry/glyphs as RGBA, honoring transparentBackground.

    Alpha is built by source-over compositing each real primitive or freshly
    rasterized font layer. Preprocessing metadata and input foreground masks
    are deliberately never read here. This preserves black eye lines and
    antialiased edges instead of removing pixels by their colour.
    """
    from PIL import Image
    import glyphflow_core as core

    report = validate_scene(scene)
    if not report["valid"]:
        raise ValueError("Invalid RGBA scene: " + "; ".join(report["errors"]))
    canvas = scene["canvas"]
    width, height = round(canvas["width"]), round(canvas["height"])
    if width < 1 or height < 1 or width * height > _MAX_RASTER_PIXELS:
        raise ValueError("RGBA canvas exceeds the raster safety limit or rounds to zero pixels")
    if any(layer["size"] > 8192 for layer in _text_layers(scene)):
        raise ValueError("RGBA font size exceeds the raster safety limit")
    background = (0, 0, 0, 0) if canvas.get("transparentBackground") is True else (
        *core._rgb(canvas.get("background", "#000000")), 255,
    )
    image = Image.new("RGBA", (width, height), background)
    fonts = core._MaskFactory(str(Path(font_path).expanduser())) if _text_layers(scene) else None
    for layer in scene.get("layers", []):
        if _layer_kind(scene, layer) == "shape":
            _composite_shape_rgba(image, layer)
            continue
        size = core._number(layer["size"], "text size", 0.001, 8192)
        x = core._number(layer["x"], "text x", -100000, 100000)
        y = core._number(layer["y"], "text y", -100000, 100000)
        baseline = (
            core._number(layer["bx"], "text bx", -100000, 100000),
            core._number(layer["by"], "text by", -100000, 100000),
        )
        template = fonts.make(layer["glyph"], max(3, round(size * core._SS)), layer["angle"] % 360, baseline=baseline)
        visible = core._visible(template, x, y, width, height)
        if visible is not None:
            _, _, x0, y0, _, _, alpha = visible
            _composite_coverage(image, layer["color"], alpha, x0, y0)
    return image


def _png_bytes(scene: dict[str, Any], font_path: str | Path) -> bytes:
    """Replay real outlines through the core's shared baseline/advance model.

    render_scene runs at the final canvas resolution, not the fitting-mask
    resolution. Its explicit BASIC/individual-codepoint/hmtx layout avoids
    optional libraqm features and matches SVG's disabled kerning/ligatures.
    """
    if scene["schemaVersion"] == "2.0":
        from glyphflow_hybrid import render_hybrid as render_scene
    else:
        from glyphflow_core import render_scene

    canvas = scene["canvas"]
    width, height = round(canvas["width"]), round(canvas["height"])
    if width < 1 or height < 1 or width * height > _MAX_RASTER_PIXELS:
        raise ValueError("PNG canvas exceeds the raster safety limit or rounds to zero pixels")
    if any(layer["size"] > 8192 for layer in _text_layers(scene)):
        raise ValueError("PNG font size exceeds the raster safety limit")
    if hashlib.sha256(Path(font_path).read_bytes()).hexdigest() != scene["font"]["sourceSha256"]:
        raise ValueError("Source font changed during export")
    if canvas.get("transparentBackground") is True:
        result = render_scene_rgba(scene, font_path)
    else:
        result = render_scene(scene["layers"], font_path, width, height, canvas.get("background", "#000000"))
    buf = io.BytesIO()
    result.save(buf, format="PNG")
    return buf.getvalue()


def export_bundle(
    scene: dict[str, Any], font_path: str | Path, output_dir: str | Path,
    font_license_path: str | Path | None = None,
) -> dict[str, str]:
    """Export validated artifacts, refusing to overwrite any intended output.

    A license file is required because this function redistributes a renamed
    font subset inside SVG and as preview-font.ttf.  The caller is responsible
    for selecting a license permitting that use.  Validation failures and
    provenance mismatches raise ValueError; collisions raise FileExistsError.
    Returns artifact-name -> absolute path.  PNG is optional if PIL rendering
    is unavailable or the scene exceeds its safe raster dimensions.
    """
    report = validate_scene(scene)
    if not report["valid"]:
        raise ValueError("Invalid scene: " + "; ".join(report["errors"]))
    output = Path(output_dir).expanduser().absolute()
    for name in ARTIFACT_NAMES:
        target = output / name
        if os.path.lexists(target):
            raise FileExistsError(f"Refusing to overwrite existing output: {target}")
    if font_license_path is None:
        raise ValueError("font_license_path is required to redistribute the embedded preview font")
    font_file = Path(font_path)
    license_file = Path(font_license_path)
    if not font_file.is_file() or not license_file.is_file():
        raise ValueError("font_path and font_license_path must be existing regular files")
    font_bytes = font_file.read_bytes()
    license_bytes = license_file.read_bytes()
    if not license_bytes.strip():
        raise ValueError("Font license file is empty")
    source_sha = hashlib.sha256(font_bytes).hexdigest()
    expected_sha = scene.get("font", {}).get("sourceSha256")
    if expected_sha is not None and expected_sha.lower() != source_sha:
        raise ValueError("font.sourceSha256 does not match the actual font file")
    normal = copy.deepcopy(scene)
    normal.setdefault("font", {})["sourceSha256"] = source_sha
    normal["font"]["license"] = "font-license.txt"
    normal["font"]["sourceFileName"] = font_file.name
    normal["gameCalibration"] = {
        **normal.get("gameCalibration", {}), "status": "unverified", "notice": CALIBRATION_NOTICE,
    }
    normal.setdefault("canvas", {}).setdefault("background", "#000000")
    transparent = normal["canvas"].get("transparentBackground") is True
    if transparent:
        normal["canvas"].setdefault("previewBackground", normal["canvas"]["background"])
    normal.setdefault("layers", [])
    normal.setdefault("constraints", {})
    for key, value in (("totalLayerBudget", 150), ("backgroundLayers", 0 if transparent else 1), ("reserveLayers", 0), ("textLimit", 60)):
        normal["constraints"].setdefault(key, value)
    for layer in normal["layers"]:
        layer["previewOnly"] = True
        if _layer_kind(normal, layer) == "text":
            layer["code"] = _layer_code(layer)
            layer["codeLength"] = len(layer["code"])
            layer["codeUtf16Units"] = _utf16_length(layer["code"])
    font_subset, private_family, original_family, font_warnings = _subset_font(
        font_bytes, "".join(layer["glyph"] for layer in _text_layers(normal))
    )
    normal["font"]["sourceFamily"] = original_family
    normal["font"]["family"] = private_family
    normal["font"]["embeddedSubsetSha256"] = hashlib.sha256(font_subset).hexdigest()
    normal["font"]["embeddedFile"] = "preview-font.ttf"
    artifacts: dict[str, bytes] = {
        "character-art.svg": _svg_bytes(normal, font_subset, private_family),
        "placement.csv": _csv_bytes(normal),
        "preview-font.ttf": font_subset, "font-license.txt": license_bytes,
    }
    try:
        artifacts["preview.png"] = _png_bytes(normal, font_file)
    except (ImportError, ValueError, OSError) as exc:
        report["warnings"].append(f"PNG preview omitted: {exc}")
    report["warnings"] = _unique(report["warnings"] + font_warnings)
    report["font"] = {
        "sourceSha256": source_sha, "privateFamily": private_family,
        "subsetSha256": normal["font"]["embeddedSubsetSha256"], "licenseFile": "font-license.txt",
    }
    report["artifacts"] = sorted([*artifacts, "scene.json", "report.json"])
    report["notice"] = CALIBRATION_NOTICE
    report["rendering"] = {
        "transparentBackground": transparent,
        "backgroundRects": 0 if transparent else 1,
        "previewBackground": normal["canvas"].get("previewBackground", normal["canvas"]["background"]),
        "pngMode": ("RGBA" if transparent else "RGB") if "preview.png" in artifacts else None,
        "alphaSource": "editable-layer coverage" if transparent else "opaque background",
        "finalForegroundMaskClipping": False,
    }
    if "preprocessing" in normal:
        report["preprocessing"] = copy.deepcopy(normal["preprocessing"])
        report["preprocessingVerification"] = "Caller-supplied metadata only; exporter did not execute or verify a background-removal model."
    normal["metrics"] = {**normal.get("metrics", {}), **report["metrics"]}
    normal["validation"] = {
        "valid": True, "metrics": report["metrics"], "warnings": report["warnings"],
    }
    artifacts["scene.json"] = (json.dumps(normal, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    artifacts["report.json"] = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    output.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    try:
        for name, data in artifacts.items():
            target = output / name
            with target.open("xb") as handle:
                created.append(target)
                handle.write(data)
    except BaseException:
        for target in reversed(created):
            target.unlink(missing_ok=True)
        raise
    return {name: str(output / name) for name in artifacts}


__all__ = ["SCHEMA_VERSION", "SUPPORTED_SCHEMA_VERSIONS", "ARTIFACT_NAMES", "CALIBRATION_NOTICE", "validate_scene", "render_scene_rgba", "export_bundle"]
