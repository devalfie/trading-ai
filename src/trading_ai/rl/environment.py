"""
trading_ai.rl.environment
==========================
Gymnasium-compatible trading environment for Reinforcement Learning.

The agent observes a window of market features and chooses:
  Action 0 : Hold / Do nothing
  Action 1 : Buy  (go long)
  Action 2 : Sell (go short / close long)

Reward function:
  Realised PnL per step, penalised for transaction costs and drawdown.
  Shaped to discourage excessive trading (turnover penalty).

Install extras:  pip install 'trading-ai[rl]'
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from trading_ai.models.base import FeatureEngineer


def _import_gym() -> Any:
    try:
        import gymnasium as gym
        return gym
    except ImportError as exc:
        raise ImportError(
            "Gymnasium required for RL environment. "
            "Install with: pip install 'trading-ai[rl]'"
        ) from exc


@dataclass
class EnvConfig:
    """Configuration for the TradingEnvironment."""
    window_size:       int   = 30       # observation window in bars
    initial_capital:   float = 100_000.0
    commission_pct:    float = 0.0005   # 0.05% per trade
    slippage_pct:      float = 0.0002   # 0.02% slippage
    max_position_pct:  float = 1.0      # full capital per trade
    reward_scaling:    float = 1000.0   # scale rewards for stability
    drawdown_penalty:  float = 2.0      # penalty multiplier for drawdown
    turnover_penalty:  float = 0.1      # penalty per unnecessary trade
    use_risk_adj:      bool  = True     # Sharpe-adjusted rewards


class TradingEnvironment:
    """
    Single-asset episodic trading environment.

    Wraps a historical OHLCV DataFrame and exposes the Gymnasium interface.
    Each episode steps through the entire price series.

    Observation space: flattened feature vector of shape (window_size * n_features,)
    Action space     : Discrete(3) — [hold, long, sell/flat]
    """

    metadata = {"render_modes": ["human"]}

    def __init__(self, df: pd.DataFrame, config: EnvConfig | None = None) -> None:
        gym = _import_gym()

        self.df      = df.reset_index(drop=True)
        self.config  = config or EnvConfig()
        self._fe     = FeatureEngineer(standardise=True)

        # Pre-compute all features
        self._features = self._fe.fit_transform(df)
        self._n_feat   = self._features.shape[1]

        obs_dim = self.config.window_size * self._n_feat
        self.observation_space = gym.spaces.Box(
            low=-10.0, high=10.0, shape=(obs_dim,), dtype=np.float32
        )
        self.action_space = gym.spaces.Discrete(3)

        # Episode state
        self._step:       int   = 0
        self._cash:       float = self.config.initial_capital
        self._position:   int   = 0      # +1 long, 0 flat, -1 short
        self._entry_price: float = 0.0
        self._equity_peak: float = self.config.initial_capital
        self._returns:    list[float] = []
        self._n_trades:   int   = 0

    # ── Gymnasium interface ──────────────────────────────────

    def reset(
        self,
        seed: int | None = None,
        options: dict | None = None,
    ) -> tuple[np.ndarray, dict]:
        if seed is not None:
            np.random.seed(seed)

        self._step        = self.config.window_size
        self._cash        = self.config.initial_capital
        self._position    = 0
        self._entry_price = 0.0
        self._equity_peak = self.config.initial_capital
        self._returns     = []
        self._n_trades    = 0

        obs = self._get_observation()
        return obs, {}

    def step(self, action: int) -> tuple[np.ndarray, float, bool, bool, dict]:
        """
        Execute one trading step.

        Parameters
        ----------
        action : 0=hold, 1=long, 2=sell/flat

        Returns
        -------
        observation, reward, terminated, truncated, info
        """
        assert 0 <= action <= 2, f"Invalid action: {action}"

        prev_step  = self._step
        self._step += 1

        price      = float(self.df["close"].iloc[self._step - 1])
        prev_price = float(self.df["close"].iloc[prev_step - 1])

        # ── Execute action ───────────────────────────────────
        trade_cost = 0.0
        prev_pos   = self._position

        if action == 1 and self._position != 1:
            # Open / switch to long
            if self._position == -1:
                # Close short first
                pnl = (self._entry_price - price) * self.config.max_position_pct
                self._cash += pnl * self.config.initial_capital
            trade_cost    = price * (self.config.commission_pct + self.config.slippage_pct)
            self._position   = 1
            self._entry_price = price + price * self.config.slippage_pct
            self._n_trades   += 1

        elif action == 2 and self._position != -1:
            # Flatten / go short
            if self._position == 1:
                pnl = (price - self._entry_price) * self.config.max_position_pct
                self._cash += pnl * self.config.initial_capital
            trade_cost    = price * (self.config.commission_pct + self.config.slippage_pct)
            self._position   = 0
            self._entry_price = 0.0
            self._n_trades   += 1

        # ── Compute equity ───────────────────────────────────
        unrealised = 0.0
        if self._position == 1:
            unrealised = (price - self._entry_price) / self._entry_price * self.config.initial_capital
        equity = self._cash + unrealised

        # ── Reward ──────────────────────────────────────────
        step_return = (price / prev_price) - 1
        position_return = step_return * self._position
        reward = position_return - trade_cost / self.config.initial_capital

        # Drawdown penalty
        self._equity_peak = max(self._equity_peak, equity)
        drawdown = (self._equity_peak - equity) / self._equity_peak
        if drawdown > 0.05:
            reward -= drawdown * self.config.drawdown_penalty

        # Turnover penalty (discourages flipping)
        if self._position != prev_pos:
            reward -= self.config.turnover_penalty * 0.001

        self._returns.append(position_return)
        reward *= self.config.reward_scaling

        # ── Termination ──────────────────────────────────────
        terminated = self._step >= len(self.df) - 1
        truncated  = equity < self.config.initial_capital * 0.5  # 50% loss → stop

        obs = self._get_observation()
        info = {
            "step":        self._step,
            "price":       price,
            "position":    self._position,
            "equity":      equity,
            "drawdown":    drawdown,
            "n_trades":    self._n_trades,
        }

        return obs, float(reward), terminated, truncated, info

    def _get_observation(self) -> np.ndarray:
        """Return flattened feature window as the observation."""
        start = max(0, self._step - self.config.window_size)
        end   = self._step
        window = self._features[start:end]

        # Pad with zeros if window is shorter than expected
        if len(window) < self.config.window_size:
            pad    = np.zeros((self.config.window_size - len(window), self._n_feat), dtype=np.float32)
            window = np.vstack([pad, window])

        obs = window.flatten().astype(np.float32)
        return np.clip(obs, -10.0, 10.0)

    def render(self, mode: str = "human") -> None:
        price    = float(self.df["close"].iloc[self._step - 1])
        pos_str  = {1: "LONG", 0: "FLAT", -1: "SHORT"}[self._position]
        print(f"Step {self._step:5d} | Price {price:10.4f} | {pos_str:5s} | "
              f"Cash {self._cash:12,.2f}")

    def sharpe_ratio(self) -> float:
        """Compute Sharpe ratio of episode returns so far."""
        if len(self._returns) < 2:
            return 0.0
        r  = np.array(self._returns)
        sr = np.mean(r) / (np.std(r) + 1e-9) * np.sqrt(252)
        return float(sr)

    # ── Factory ─────────────────────────────────────────────

    @classmethod
    def from_symbol(
        cls,
        symbol: str,
        start:  str = "2020-01-01",
        config: EnvConfig | None = None,
    ) -> "TradingEnvironment":
        """Create environment by downloading data for a symbol."""
        from datetime import datetime
        from trading_ai.data.providers.yfinance_provider import YFinanceProvider
        from trading_ai.core.models import TimeFrame

        provider = YFinanceProvider()
        df = provider.get_bars(symbol, TimeFrame.D1, start=datetime.fromisoformat(start))
        return cls(df, config)
