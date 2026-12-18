"""
trading_ai.models.lstm_model
=============================
LSTM and Transformer sequence models for directional prediction.

Both models treat market data as a temporal sequence and learn
patterns across a fixed lookback window of bars.

Install extras:  pip install torch  (or trading-ai[torch])

Architecture choices:
  LSTMModel       : 2-layer bidirectional LSTM + dropout + FC head
  TransformerModel: Multi-head attention encoder + positional encoding
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.models.base import AbstractMLModel, FeatureEngineer, Prediction


# ══════════════════════════════════════════════════════════════
#  PyTorch availability guard
# ══════════════════════════════════════════════════════════════

def _import_torch() -> Any:
    try:
        import torch
        return torch
    except ImportError as exc:
        raise ImportError(
            "PyTorch required for LSTM/Transformer models. "
            "Install with: pip install torch  or  pip install 'trading-ai[torch]'"
        ) from exc


# ══════════════════════════════════════════════════════════════
#  Dataset helper
# ══════════════════════════════════════════════════════════════

def _build_sequences(
    X: np.ndarray,
    y: np.ndarray,
    seq_len: int,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Slide a window of `seq_len` over feature matrix X.

    Returns (X_seq, y_seq) where:
      X_seq shape: (n_samples, seq_len, n_features)
      y_seq shape: (n_samples,)
    """
    xs, ys = [], []
    for i in range(seq_len, len(X)):
        xs.append(X[i - seq_len:i])
        ys.append(y[i])
    return np.array(xs, dtype=np.float32), np.array(ys, dtype=np.int64)


# ══════════════════════════════════════════════════════════════
#  LSTM Model
# ══════════════════════════════════════════════════════════════

class LSTMModel(AbstractMLModel):
    """
    Bidirectional 2-layer LSTM for directional classification.

    Architecture
    ------------
    Input  → BiLSTM(hidden_size, 2 layers) → Dropout → FC(3) → Softmax

    Parameters
    ----------
    seq_len      : Input sequence length (bars)
    hidden_size  : LSTM hidden units
    n_layers     : Number of stacked LSTM layers
    dropout      : Dropout probability
    epochs       : Training epochs
    batch_size   : Mini-batch size
    lr           : Learning rate
    """

    def __init__(
        self,
        name:        str   = "lstm",
        lookback:    int   = 500,
        seq_len:     int   = 30,
        hidden_size: int   = 128,
        n_layers:    int   = 2,
        dropout:     float = 0.3,
        epochs:      int   = 50,
        batch_size:  int   = 64,
        lr:          float = 1e-3,
        forward_bars: int  = 5,
    ) -> None:
        super().__init__(name, lookback)
        self.seq_len      = seq_len
        self.hidden_size  = hidden_size
        self.n_layers     = n_layers
        self.dropout      = dropout
        self.epochs       = epochs
        self.batch_size   = batch_size
        self.lr           = lr
        self.forward_bars = forward_bars
        self._n_features: int = 0
        self._device: Any = None

    def _get_device(self) -> Any:
        torch = _import_torch()
        if self._device is None:
            self._device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        return self._device

    def _build_model(self, n_features: int) -> Any:
        """Construct the PyTorch LSTM module."""
        torch = _import_torch()
        import torch.nn as nn

        class _LSTMNet(nn.Module):
            def __init__(self, n_feat: int, hidden: int, layers: int, drop: float) -> None:
                super().__init__()
                self.lstm = nn.LSTM(
                    input_size=n_feat,
                    hidden_size=hidden,
                    num_layers=layers,
                    dropout=drop if layers > 1 else 0,
                    batch_first=True,
                    bidirectional=True,
                )
                self.drop = nn.Dropout(drop)
                self.fc   = nn.Linear(hidden * 2, 3)  # *2 for bidirectional

            def forward(self, x: Any) -> Any:
                out, _ = self.lstm(x)
                out    = self.drop(out[:, -1, :])  # last time step
                return self.fc(out)

        return _LSTMNet(n_features, self.hidden_size, self.n_layers, self.dropout)

    def train(self, df: pd.DataFrame, forward_bars: int | None = None) -> dict[str, float]:
        torch = _import_torch()
        import torch.nn as nn
        from torch.utils.data import DataLoader, TensorDataset

        fwd = forward_bars or self.forward_bars
        df  = df.tail(self.lookback).copy()

        logger.info(f"Training LSTMModel on {len(df)} bars (seq={self.seq_len}, fwd={fwd})")

        X_raw = self.feature_engineer.fit_transform(df)
        y_raw = self._make_labels(df, forward_bars=fwd, threshold=0.003)

        # Remove label-less tail
        X_raw = X_raw[:-fwd]
        y_raw = y_raw[:-fwd]

        # Map -1/0/1 → 0/1/2
        label_map = {-1: 0, 0: 1, 1: 2}
        y_mapped  = np.array([label_map.get(int(l), 1) for l in y_raw])

        X_seq, y_seq = _build_sequences(X_raw, y_mapped, self.seq_len)
        self._n_features = X_seq.shape[2]

        device = self._get_device()
        X_t    = torch.FloatTensor(X_seq).to(device)
        y_t    = torch.LongTensor(y_seq).to(device)

        dataset  = TensorDataset(X_t, y_t)
        loader   = DataLoader(dataset, batch_size=self.batch_size, shuffle=True)

        self._model = self._build_model(self._n_features).to(device)
        optimizer   = torch.optim.Adam(self._model.parameters(), lr=self.lr)
        criterion   = nn.CrossEntropyLoss()
        scheduler   = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=self.epochs)

        self._model.train()
        losses = []
        for epoch in range(self.epochs):
            epoch_loss = 0.0
            for xb, yb in loader:
                optimizer.zero_grad()
                logits = self._model(xb)
                loss   = criterion(logits, yb)
                loss.backward()
                nn.utils.clip_grad_norm_(self._model.parameters(), 1.0)
                optimizer.step()
                epoch_loss += loss.item()
            scheduler.step()
            losses.append(epoch_loss / len(loader))
            if (epoch + 1) % 10 == 0:
                logger.debug(f"  Epoch {epoch+1}/{self.epochs} loss={losses[-1]:.4f}")

        self._trained = True
        logger.info(f"LSTM trained — final loss: {losses[-1]:.4f}")
        return {"final_loss": losses[-1], "n_samples": len(X_seq), "n_features": self._n_features}

    def predict(self, df: pd.DataFrame) -> Prediction:
        self._require_trained()
        torch = _import_torch()
        import torch.nn.functional as F

        X_raw = self.feature_engineer.transform(df)
        if len(X_raw) < self.seq_len:
            return Prediction(direction=0, probability=0.33, confidence=0.0,
                              model_name=self.name)

        seq    = torch.FloatTensor(X_raw[-self.seq_len:]).unsqueeze(0).to(self._get_device())
        device = self._get_device()

        self._model.eval()
        with torch.no_grad():
            logits = self._model(seq)
            probs  = F.softmax(logits, dim=1).cpu().numpy()[0]

        label_idx    = int(np.argmax(probs))
        inv_label    = {0: -1, 1: 0, 2: 1}
        direction    = inv_label[label_idx]
        prob         = float(probs[label_idx])
        confidence   = max(0.0, min(1.0, (prob - 0.333) / 0.667))

        return Prediction(
            direction=direction,
            probability=prob,
            confidence=confidence,
            raw_scores={"short": float(probs[0]), "flat": float(probs[1]), "long": float(probs[2])},
            model_name=self.name,
        )


# ══════════════════════════════════════════════════════════════
#  Transformer Model
# ══════════════════════════════════════════════════════════════

class TransformerModel(AbstractMLModel):
    """
    Multi-head self-attention Transformer encoder for directional classification.

    Architecture
    ------------
    Positional encoding → N × (MultiHeadAttention + FFN) → Pooling → FC(3)
    """

    def __init__(
        self,
        name:       str   = "transformer",
        lookback:   int   = 500,
        seq_len:    int   = 40,
        d_model:    int   = 64,
        n_heads:    int   = 4,
        n_layers:   int   = 2,
        ffn_dim:    int   = 128,
        dropout:    float = 0.1,
        epochs:     int   = 50,
        batch_size: int   = 64,
        lr:         float = 5e-4,
        forward_bars: int = 5,
    ) -> None:
        super().__init__(name, lookback)
        self.seq_len     = seq_len
        self.d_model     = d_model
        self.n_heads     = n_heads
        self.n_layers    = n_layers
        self.ffn_dim     = ffn_dim
        self.dropout     = dropout
        self.epochs      = epochs
        self.batch_size  = batch_size
        self.lr          = lr
        self.forward_bars = forward_bars
        self._n_features: int = 0

    def _build_model(self, n_features: int) -> Any:
        torch = _import_torch()
        import torch.nn as nn
        import math

        class _PositionalEncoding(nn.Module):
            def __init__(self, d_model: int, max_len: int = 200, dropout: float = 0.1) -> None:
                super().__init__()
                self.drop = nn.Dropout(dropout)
                pe = torch.zeros(max_len, d_model)
                pos = torch.arange(0, max_len, dtype=torch.float).unsqueeze(1)
                div = torch.exp(torch.arange(0, d_model, 2).float() * (-math.log(10000.0) / d_model))
                pe[:, 0::2] = torch.sin(pos * div)
                pe[:, 1::2] = torch.cos(pos * div)
                self.register_buffer("pe", pe.unsqueeze(0))

            def forward(self, x: Any) -> Any:
                return self.drop(x + self.pe[:, :x.size(1)])

        class _TransformerNet(nn.Module):
            def __init__(self, n_feat: int, d_model: int, n_heads: int,
                         n_layers: int, ffn: int, drop: float) -> None:
                super().__init__()
                self.input_proj = nn.Linear(n_feat, d_model)
                self.pos_enc    = _PositionalEncoding(d_model, dropout=drop)
                encoder_layer   = nn.TransformerEncoderLayer(
                    d_model=d_model, nhead=n_heads, dim_feedforward=ffn,
                    dropout=drop, batch_first=True,
                )
                self.encoder  = nn.TransformerEncoder(encoder_layer, num_layers=n_layers)
                self.pool     = nn.AdaptiveAvgPool1d(1)
                self.fc       = nn.Linear(d_model, 3)

            def forward(self, x: Any) -> Any:
                x = self.pos_enc(self.input_proj(x))
                x = self.encoder(x)
                x = self.pool(x.transpose(1, 2)).squeeze(-1)
                return self.fc(x)

        return _TransformerNet(n_features, self.d_model, self.n_heads,
                               self.n_layers, self.ffn_dim, self.dropout)

    def train(self, df: pd.DataFrame, forward_bars: int | None = None) -> dict[str, float]:
        torch = _import_torch()
        import torch.nn as nn
        from torch.utils.data import DataLoader, TensorDataset

        fwd = forward_bars or self.forward_bars
        df  = df.tail(self.lookback).copy()
        logger.info(f"Training TransformerModel on {len(df)} bars")

        X_raw = self.feature_engineer.fit_transform(df)
        y_raw = self._make_labels(df, forward_bars=fwd, threshold=0.003)
        X_raw, y_raw = X_raw[:-fwd], y_raw[:-fwd]

        label_map = {-1: 0, 0: 1, 1: 2}
        y_mapped  = np.array([label_map.get(int(l), 1) for l in y_raw])
        X_seq, y_seq = _build_sequences(X_raw, y_mapped, self.seq_len)
        self._n_features = X_seq.shape[2]

        device  = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        X_t     = torch.FloatTensor(X_seq).to(device)
        y_t     = torch.LongTensor(y_seq).to(device)
        loader  = DataLoader(TensorDataset(X_t, y_t), batch_size=self.batch_size, shuffle=True)

        self._model = self._build_model(self._n_features).to(device)
        optimizer   = torch.optim.AdamW(self._model.parameters(), lr=self.lr, weight_decay=1e-4)
        criterion   = nn.CrossEntropyLoss()

        losses = []
        for epoch in range(self.epochs):
            self._model.train()
            epoch_loss = 0.0
            for xb, yb in loader:
                optimizer.zero_grad()
                loss = criterion(self._model(xb), yb)
                loss.backward()
                nn.utils.clip_grad_norm_(self._model.parameters(), 1.0)
                optimizer.step()
                epoch_loss += loss.item()
            losses.append(epoch_loss / len(loader))
            if (epoch + 1) % 10 == 0:
                logger.debug(f"  Epoch {epoch+1}/{self.epochs} loss={losses[-1]:.4f}")

        self._trained = True
        return {"final_loss": losses[-1], "n_samples": len(X_seq)}

    def predict(self, df: pd.DataFrame) -> Prediction:
        self._require_trained()
        torch = _import_torch()
        import torch.nn.functional as F

        X_raw = self.feature_engineer.transform(df)
        if len(X_raw) < self.seq_len:
            return Prediction(direction=0, probability=0.33, confidence=0.0, model_name=self.name)

        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        seq    = torch.FloatTensor(X_raw[-self.seq_len:]).unsqueeze(0).to(device)
        self._model.eval()
        with torch.no_grad():
            probs = F.softmax(self._model(seq), dim=1).cpu().numpy()[0]

        label_idx = int(np.argmax(probs))
        direction = {0: -1, 1: 0, 2: 1}[label_idx]
        prob      = float(probs[label_idx])

        return Prediction(
            direction=direction,
            probability=prob,
            confidence=max(0.0, min(1.0, (prob - 0.333) / 0.667)),
            raw_scores={"short": float(probs[0]), "flat": float(probs[1]), "long": float(probs[2])},
            model_name=self.name,
        )
