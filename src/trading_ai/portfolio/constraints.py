"""
Portfolio constraints: limits on the whole book, not one trade.

``PortfolioConstraints.project(weights)`` returns the nearest weights (by
uniform shrinking, never by flipping sides or adding positions) that satisfy
every limit:

1. per-symbol cap ``max_weight``;
2. per-sector gross cap (static map, ``config/sectors.yaml``);
3. per-cluster gross cap: symbols whose |correlation| >= ``corr_threshold``
   are clustered together, so two near-identical stocks can't both take a
   full position (the "inter-position correlation" check that
   ``risk_manager.py`` listed but never implemented);
4. total gross ``max_gross`` and net ``|max_net|``.

Each step only shrinks magnitudes, so a later step can't break an earlier
one, and the result always satisfies all limits (property-tested).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import yaml

DEFAULT_SECTORS_FILE = Path(__file__).resolve().parents[3] / "config" / "sectors.yaml"
_EPS = 1e-12


# ══════════════════════════════════════════════════════════════
#  Sector map
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class SectorMap:
    """symbol → sector. Unknown symbols have no sector (only clusters apply)."""

    sectors: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path | None = None) -> SectorMap:
        """Read ``{sector: [symbols]}`` YAML. A missing default file gives an empty map."""
        p = Path(path) if path is not None else DEFAULT_SECTORS_FILE
        if not p.exists():
            if path is None:
                return cls({})
            raise FileNotFoundError(p)
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{p}: expected a mapping of sector -> list of symbols")
        mapping: dict[str, str] = {}
        for sector, symbols in raw.items():
            if not isinstance(symbols, list):
                raise ValueError(f"{p}: sector {sector!r} must list symbols")
            for sym in symbols:
                key = str(sym).upper()
                if key in mapping and mapping[key] != sector:
                    raise ValueError(f"{p}: {key} is in both {mapping[key]!r} and {sector!r}")
                mapping[key] = str(sector)
        return cls(mapping)

    def sector(self, symbol: str) -> str | None:
        return self.sectors.get(symbol.upper())

    def groups(self, symbols: Iterable[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for s in symbols:
            sec = self.sector(s)
            if sec is not None:
                out.setdefault(sec, []).append(s)
        return out


# ══════════════════════════════════════════════════════════════
#  Correlation clusters
# ══════════════════════════════════════════════════════════════

def correlation_clusters(corr: pd.DataFrame, threshold: float) -> list[list[str]]:
    """Connected components of the graph "|corr| >= threshold" (single linkage).

    Only clusters with two or more symbols are returned.
    """
    syms = [str(s) for s in corr.index]
    parent = {s: s for s in syms}

    def find(s: str) -> str:
        while parent[s] != s:
            parent[s] = parent[parent[s]]
            s = parent[s]
        return s

    values = corr.to_numpy()
    for i in range(len(syms)):
        for j in range(i + 1, len(syms)):
            if abs(values[i, j]) >= threshold:
                parent[find(syms[i])] = find(syms[j])
    comps: dict[str, list[str]] = {}
    for s in syms:
        comps.setdefault(find(s), []).append(s)
    return sorted((sorted(c) for c in comps.values() if len(c) > 1), key=lambda c: c[0])


# ══════════════════════════════════════════════════════════════
#  Constraints
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class PortfolioConstraints:
    """Book-level limits, all as fractions of equity."""

    max_weight: float = 0.10          # |w| per symbol
    max_sector_weight: float = 0.30   # gross per sector
    max_cluster_weight: float = 0.15  # gross per correlation cluster
    corr_threshold: float = 0.80      # |corr| at which symbols cluster
    max_gross: float = 1.00           # sum |w|
    max_net: float = 1.00             # |sum w|
    allow_short: bool = False

    def __post_init__(self) -> None:
        for name in ("max_weight", "max_sector_weight", "max_cluster_weight",
                     "max_gross", "max_net"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        if not 0.0 < self.corr_threshold <= 1.0:
            raise ValueError("corr_threshold must be in (0, 1]")

    def groups(self, symbols: Iterable[str], sectors: SectorMap | None,
               corr: pd.DataFrame | None) -> list[tuple[str, list[str], float]]:
        """(label, members, gross cap) for every sector and correlation cluster."""
        syms = list(symbols)
        out: list[tuple[str, list[str], float]] = []
        if sectors is not None:
            for sec, members in sorted(sectors.groups(syms).items()):
                out.append((f"sector:{sec}", members, self.max_sector_weight))
        if corr is not None and not corr.empty:
            known = [s for s in syms if s in corr.index]
            if len(known) > 1:
                for cluster in correlation_clusters(corr.loc[known, known], self.corr_threshold):
                    out.append((f"cluster:{'+'.join(cluster)}", cluster,
                                self.max_cluster_weight))
        return out

    def project(self, weights: Mapping[str, float], *, sectors: SectorMap | None = None,
                corr: pd.DataFrame | None = None) -> dict[str, float]:
        """Shrink ``weights`` until every limit holds. Never flips a sign."""
        w = {s: float(v) for s, v in weights.items()}
        if not self.allow_short:
            w = {s: max(v, 0.0) for s, v in w.items()}

        for s, v in w.items():                                # 1. per symbol
            if abs(v) > self.max_weight:
                w[s] = self.max_weight if v > 0 else -self.max_weight

        for _label, members, cap in self.groups(w, sectors, corr):   # 2-3. groups
            gross = sum(abs(w[m]) for m in members)
            if gross > cap + _EPS:
                k = cap / gross
                for m in members:
                    w[m] *= k

        gross = sum(abs(v) for v in w.values())               # 4a. gross
        if gross > self.max_gross + _EPS:
            k = self.max_gross / gross
            w = {s: v * k for s, v in w.items()}

        longs = sum(v for v in w.values() if v > 0)           # 4b. net
        shorts = -sum(v for v in w.values() if v < 0)
        net = longs - shorts
        if net > self.max_net + _EPS and longs > 0:
            k = (shorts + self.max_net) / longs
            w = {s: (v * k if v > 0 else v) for s, v in w.items()}
        elif -net > self.max_net + _EPS and shorts > 0:
            k = (longs + self.max_net) / shorts
            w = {s: (v * k if v < 0 else v) for s, v in w.items()}
        return {s: (0.0 if abs(v) < _EPS else v) for s, v in w.items()}

    def violations(self, weights: Mapping[str, float], *, sectors: SectorMap | None = None,
                   corr: pd.DataFrame | None = None, tol: float = 1e-9) -> list[str]:
        """Human-readable list of broken limits (empty = all satisfied)."""
        out: list[str] = []
        for s, v in weights.items():
            if abs(v) > self.max_weight + tol:
                out.append(f"{s} weight {v:.4f} > {self.max_weight}")
            if v < -tol and not self.allow_short:
                out.append(f"{s} short {v:.4f} not allowed")
        for label, members, cap in self.groups(weights, sectors, corr):
            gross = sum(abs(weights[m]) for m in members)
            if gross > cap + tol:
                out.append(f"{label} gross {gross:.4f} > {cap}")
        gross = sum(abs(v) for v in weights.values())
        if gross > self.max_gross + tol:
            out.append(f"gross {gross:.4f} > {self.max_gross}")
        net = sum(weights.values())
        if abs(net) > self.max_net + tol:
            out.append(f"net {net:.4f} beyond ±{self.max_net}")
        return out
