"""Quadratic, multiscale fidelity of the actually visible RGB/alpha contour.

The objective compares oriented differences and turns with the source image.
It does not reward round primitives by name: a real sharp corner is itself a
target feature. Hidden portions contribute only through their visible replay.
Patch gains use the same linear stencils as full-scene measurements, so search,
occlusion-aware refinement and pruning cannot disagree about contour cost.
"""
from __future__ import annotations

import math
import numpy as np


_OPERATORS = (
    (((-1, 0, -.5), (1, 0, .5)), .7),
    (((0, -1, -.5), (0, 1, .5)), .7),
    (((-3, 0, -.5), (3, 0, .5)), 1.0),
    (((0, -3, -.5), (0, 3, .5)), 1.0),
    (((-3, 0, .25), (3, 0, .25), (0, -3, .25), (0, 3, .25), (0, 0, -1.0)), .8),
)


def _apply(field, stencil):
    """Same-sized zero-exterior linear stencil, including canvas edges."""
    height, width = field.shape[:2]
    out = np.zeros_like(field, dtype=np.float32)
    for dx, dy, coefficient in stencil:
        left, right = max(0, -dx), min(width, width - dx)
        top, bottom = max(0, -dy), min(height, height - dy)
        if right > left and bottom > top:
            out[top:bottom, left:right] += coefficient * field[top + dy:bottom + dy, left + dx:right + dx]
    return out


class ContourObjective:
    def __init__(self, target_rgb, alpha=None, weights=None, strength=1.5):
        if isinstance(strength, bool) or not isinstance(strength, (int, float)) or not math.isfinite(strength) or not 0 <= strength <= 10:
            raise ValueError("contour strength must be finite in [0,10]")
        self.strength = float(strength)
        self.target_rgb = np.asarray(target_rgb, dtype=np.float32)
        if self.target_rgb.ndim != 3 or self.target_rgb.shape[2] != 3:
            raise ValueError("Contour target must be RGB")
        self.height, self.width = self.target_rgb.shape[:2]
        self.weights = np.ones((self.height, self.width), dtype=np.float32) if weights is None else np.asarray(weights, dtype=np.float32)
        if self.weights.shape != (self.height, self.width) or not np.isfinite(self.weights).all() or (self.weights < 0).any():
            raise ValueError("Contour weights must be finite nonnegative H×W")
        self.alpha_scale = np.float32(255 * math.sqrt(3) * 1.35)
        self.has_alpha = alpha is not None
        self.target = self._field(self.target_rgb, alpha)
        self.target_features = [_apply(self.target, stencil) for stencil, _ in _OPERATORS]
        self.radius = 3

    def _field(self, rgb, alpha):
        rgb = np.asarray(rgb, dtype=np.float32)
        if not self.has_alpha:
            return rgb
        alpha = np.asarray(alpha, dtype=np.float32)
        if alpha.shape != rgb.shape[:2]:
            raise ValueError("Actual alpha must match RGB dimensions")
        return np.concatenate((rgb, alpha[:, :, None] * self.alpha_scale), axis=2)

    def loss(self, rgb, alpha=None):
        if not self.strength:
            return 0.0
        field = self._field(rgb, alpha)
        return self.strength * sum(float((np.square(reference - _apply(field, stencil)).sum(axis=2) * self.weights).sum()) * coefficient
                                   for (stencil, coefficient), reference in zip(_OPERATORS, self.target_features))

    def context(self, rgb, alpha=None):
        return _ContourContext(self, self._field(rgb, alpha)) if self.strength else None


class _ContourContext:
    def __init__(self, objective, base):
        self.objective = objective
        self.residuals = [reference - _apply(base, stencil) for (stencil, _), reference in zip(_OPERATORS, objective.target_features)]

    def patch_gain(self, delta_rgb, delta_alpha, x0, y0):
        objective = self.objective
        height, width = delta_rgb.shape[:2]
        r = objective.radius
        left, top = max(0, x0 - r), max(0, y0 - r)
        right, bottom = min(objective.width, x0 + width + r), min(objective.height, y0 + height + r)
        field = np.zeros((bottom - top, right - left, 4 if objective.has_alpha else 3), dtype=np.float32)
        ys, xs = slice(y0 - top, y0 - top + height), slice(x0 - left, x0 - left + width)
        field[ys, xs, :3] = delta_rgb
        if objective.has_alpha:
            field[ys, xs, 3] = delta_alpha * objective.alpha_scale
        weight = objective.weights[top:bottom, left:right]
        gain = 0.0
        for (stencil, coefficient), residual in zip(_OPERATORS, self.residuals):
            change = _apply(field, stencil)
            local_residual = residual[top:bottom, left:right]
            gain += coefficient * float(((2 * local_residual * change - change * change).sum(axis=2) * weight).sum())
        return gain * objective.strength


__all__ = ["ContourObjective"]
