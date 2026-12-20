"""Population stability index (PSI) for score and feature drift."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

import numpy as np

DriftLevel = Literal["stable", "watch", "drift"]
WATCH, DRIFT = 0.10, 0.25          # common PSI rules of thumb


def psi(reference: Sequence[float] | np.ndarray, current: Sequence[float] | np.ndarray,
        bins: int = 10, eps: float = 1e-4) -> float:
    """
    PSI = Σ (cur% − ref%) · ln(cur% / ref%) over quantile bins of ``reference``.
    0 = identical distributions; > 0.25 is usually read as a material shift.
    """
    ref = np.asarray(reference, dtype=float)
    cur = np.asarray(current, dtype=float)
    ref, cur = ref[np.isfinite(ref)], cur[np.isfinite(cur)]
    if len(ref) < bins or len(cur) == 0:
        return 0.0
    edges = np.unique(np.quantile(ref, np.linspace(0, 1, bins + 1)))
    if len(edges) < 2:                       # constant reference
        return 0.0 if np.allclose(cur, ref[0]) else float("inf")
    edges[0], edges[-1] = -np.inf, np.inf
    r = np.histogram(ref, edges)[0] / len(ref)
    c = np.histogram(cur, edges)[0] / len(cur)
    r, c = np.clip(r, eps, None), np.clip(c, eps, None)
    return float(np.sum((c - r) * np.log(c / r)))


def drift_level(value: float) -> DriftLevel:
    if value >= DRIFT:
        return "drift"
    return "watch" if value >= WATCH else "stable"
