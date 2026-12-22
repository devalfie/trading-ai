"""
trading_ai.models.registry
==========================
Versioned, tamper-evident store for trained models, with a "champion"
pointer per symbol that the live engine loads at start-up.

Layout (default root ``models/registry``)::

    <root>/<SYMBOL>/<version>/booster.json   model (XGBoost JSON, no pickle)
                             /meta.json      settings, scaler, CV report
                             /manifest.json  metrics, data range, sha256 of files
    <root>/<SYMBOL>/champion.json            {"version": "..."} — what live trading uses

Promotion is gated: a challenger only replaces the champion when its
out-of-sample score beats the champion's by ``min_improvement`` (unless
forced). Every file is hashed, and loading refuses a model whose files no
longer match their hashes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from trading_ai.models.xgboost_model import XGBoostModel

_SAFE = re.compile(r"[^A-Za-z0-9._=-]")


def _safe_symbol(symbol: str) -> str:
    return _SAFE.sub("_", symbol.upper())


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@dataclass(frozen=True)
class ModelVersion:
    symbol: str
    version: str
    path: Path
    manifest: dict[str, Any]

    @property
    def score(self) -> float | None:
        v = self.manifest.get("metrics", {}).get(self.manifest.get("score_metric", ""))
        return float(v) if isinstance(v, (int, float)) else None


class IntegrityError(RuntimeError):
    """A registered model's files do not match their recorded hashes."""


class ModelRegistry:
    """
    Parameters
    ----------
    root            : registry directory
    score_metric    : metric (higher = better) used by the promotion gate,
                      e.g. ``oos_sharpe`` from a walk-forward run
    min_improvement : challenger must beat champion by at least this much
    """

    def __init__(
        self,
        root: str | Path = "models/registry",
        score_metric: str = "oos_sharpe",
        min_improvement: float = 0.05,
    ) -> None:
        self.root = Path(root)
        self.score_metric = score_metric
        self.min_improvement = min_improvement

    # ── write ────────────────────────────────────────────────

    def register(
        self,
        model: XGBoostModel,
        symbol: str,
        metrics: dict[str, float],
        data_info: dict[str, Any] | None = None,
        notes: str = "",
    ) -> ModelVersion:
        """Save a trained model as a new immutable version (not yet champion)."""
        sym = _safe_symbol(symbol)
        version = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = self.root / sym / version
        model.save_portable(path)
        files = {p.name: _sha256(p) for p in sorted(path.iterdir()) if p.is_file()}
        scores = {k: float(v) for k, v in metrics.items() if isinstance(v, (int, float))}
        manifest: dict[str, Any] = {
            "symbol": sym,
            "version": version,
            "created_at": datetime.now(UTC).isoformat(),
            "model_class": type(model).__name__,
            "score_metric": self.score_metric,
            "metrics": scores,
            "data": data_info or {},
            "notes": notes,
            "files": files,
        }
        _atomic_write(path / "manifest.json", json.dumps(manifest, indent=2, default=str))
        logger.info(f"Registered model {sym}/{version} ({self.score_metric}="
                    f"{scores.get(self.score_metric)})")
        return ModelVersion(sym, version, path, manifest)

    def promote(self, symbol: str, version: str, force: bool = False) -> bool:
        """
        Make ``version`` the champion if it beats the current champion by
        ``min_improvement`` on ``score_metric`` (or ``force``). Returns
        whether the champion changed.
        """
        challenger = self.get(symbol, version)
        champion = self.champion(symbol)
        if not force and champion is not None and champion.version != version:
            c_score, ch_score = challenger.score, champion.score
            if c_score is None:
                logger.warning(f"Not promoting {version}: no {self.score_metric}")
                return False
            if ch_score is not None and c_score < ch_score + self.min_improvement:
                logger.info(f"Not promoting {version}: {c_score:.3f} does not beat "
                            f"champion {champion.version} ({ch_score:.3f}) by {self.min_improvement}")
                return False
        pointer = {"version": version, "promoted_at": datetime.now(UTC).isoformat(),
                   "previous": champion.version if champion else None, "forced": force}
        _atomic_write(self.root / _safe_symbol(symbol) / "champion.json", json.dumps(pointer, indent=2))
        logger.info(f"Champion for {symbol} is now {version}")
        return True

    def rollback(self, symbol: str) -> bool:
        """Restore the previous champion (one step)."""
        ptr = self._pointer(symbol)
        if not ptr or not ptr.get("previous"):
            return False
        return self.promote(symbol, ptr["previous"], force=True)

    # ── read ─────────────────────────────────────────────────

    def versions(self, symbol: str) -> list[ModelVersion]:
        base = self.root / _safe_symbol(symbol)
        if not base.exists():
            return []
        out = []
        for d in sorted(p for p in base.iterdir() if p.is_dir()):
            mf = d / "manifest.json"
            if mf.exists():
                out.append(ModelVersion(_safe_symbol(symbol), d.name, d, json.loads(mf.read_text(encoding="utf-8"))))
        return out

    def get(self, symbol: str, version: str) -> ModelVersion:
        if _SAFE.search(version):
            raise ValueError(f"Invalid version id {version!r}")
        path = self.root / _safe_symbol(symbol) / version
        mf = path / "manifest.json"
        if not mf.exists():
            raise FileNotFoundError(f"No model {symbol}/{version}")
        return ModelVersion(_safe_symbol(symbol), version, path, json.loads(mf.read_text(encoding="utf-8")))

    def champion(self, symbol: str) -> ModelVersion | None:
        ptr = self._pointer(symbol)
        if not ptr:
            return None
        try:
            return self.get(symbol, ptr["version"])
        except (FileNotFoundError, ValueError):
            logger.warning(f"Champion pointer for {symbol} is dangling")
            return None

    def load(self, symbol: str, version: str) -> XGBoostModel:
        """Load a specific version after verifying every file's hash."""
        mv = self.get(symbol, version)
        for name, digest in mv.manifest.get("files", {}).items():
            fp = mv.path / name
            if not fp.exists() or _sha256(fp) != digest:
                raise IntegrityError(f"{symbol}/{version}: {name} is missing or modified")
        return XGBoostModel.load_portable(mv.path)

    def load_champion(self, symbol: str) -> XGBoostModel | None:
        """The model live trading should use, or None if there is none / it fails checks."""
        champ = self.champion(symbol)
        if champ is None:
            return None
        try:
            return self.load(symbol, champ.version)
        except Exception as exc:
            logger.error(f"Could not load champion model for {symbol}: {exc}")
            return None

    def _pointer(self, symbol: str) -> dict[str, Any] | None:
        p = self.root / _safe_symbol(symbol) / "champion.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None


def load_champion_ensemble(symbol: str, registry: ModelRegistry | None = None) -> Any | None:
    """
    Convenience for start-up wiring: a ``ModelEnsemble`` holding the
    symbol's champion, or None (the generator then runs without ML).
    """
    from trading_ai.models.ensemble import ModelEnsemble, WeightingStrategy

    model = (registry or ModelRegistry()).load_champion(symbol)
    if model is None:
        return None
    ens = ModelEnsemble([model], strategy=WeightingStrategy.CONFIDENCE)
    ens._trained = model.is_trained  # pre-trained model: no ensemble.train() call needed
    return ens
