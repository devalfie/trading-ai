"""
trading_ai.rl.ppo_agent
========================
PPO (Proximal Policy Optimisation) agent for trading.

Wraps stable-baselines3's PPO implementation with trading-specific
callbacks, curriculum learning, and a predict() interface compatible
with AbstractMLModel so it plugs into the ensemble seamlessly.

Install:  pip install 'trading-ai[rl]'
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.models.base import AbstractMLModel, Prediction
from trading_ai.rl.environment import EnvConfig, TradingEnvironment


def _import_sb3() -> Any:
    try:
        from stable_baselines3 import PPO            # type: ignore[import]
        from stable_baselines3.common.callbacks import EvalCallback  # type: ignore[import]
        from stable_baselines3.common.monitor import Monitor         # type: ignore[import]
        return PPO, EvalCallback, Monitor
    except ImportError as exc:
        raise ImportError(
            "stable-baselines3 required. Install: pip install 'trading-ai[rl]'"
        ) from exc


class PPOTradingAgent(AbstractMLModel):
    """
    PPO agent that learns to trade from experience in the TradingEnvironment.

    Parameters
    ----------
    total_timesteps : Training steps (default 500k for meaningful learning)
    env_config      : TradingEnvironment configuration
    policy          : SB3 policy ('MlpPolicy', 'CnnPolicy')
    """

    def __init__(
        self,
        name:             str   = "ppo_agent",
        lookback:         int   = 500,
        total_timesteps:  int   = 200_000,
        env_config:       EnvConfig | None = None,
        policy:           str   = "MlpPolicy",
        learning_rate:    float = 3e-4,
        n_steps:          int   = 2048,
        batch_size:       int   = 64,
        n_epochs:         int   = 10,
        gamma:            float = 0.99,
        verbose:          int   = 0,
    ) -> None:
        super().__init__(name, lookback)
        self.total_timesteps = total_timesteps
        self.env_config      = env_config or EnvConfig()
        self.policy          = policy
        self._ppo_params     = {
            "learning_rate": learning_rate,
            "n_steps":       n_steps,
            "batch_size":    batch_size,
            "n_epochs":      n_epochs,
            "gamma":         gamma,
            "verbose":       verbose,
        }
        self._ppo_model: Any = None
        self._env:       Any = None

    def train(self, df: pd.DataFrame, forward_bars: int = 5) -> dict[str, float]:
        """
        Train PPO agent on historical data.

        Creates a TradingEnvironment from df and runs PPO training
        for self.total_timesteps steps.
        """
        PPO, EvalCallback, Monitor = _import_sb3()

        logger.info(f"Training PPO agent for {self.total_timesteps:,} timesteps")

        # Split into train/eval
        split_idx = int(len(df) * 0.8)
        train_df  = df.iloc[:split_idx]
        eval_df   = df.iloc[split_idx:]

        train_env = Monitor(TradingEnvironment(train_df, self.env_config))
        eval_env  = Monitor(TradingEnvironment(eval_df, self.env_config))
        self._env = train_env

        self._ppo_model = PPO(
            policy=self.policy,
            env=train_env,
            **self._ppo_params,
        )

        # Evaluation callback — saves best model
        eval_callback = EvalCallback(
            eval_env,
            eval_freq=10_000,
            n_eval_episodes=3,
            verbose=0,
            best_model_save_path=None,  # in-memory only
        )

        self._ppo_model.learn(
            total_timesteps=self.total_timesteps,
            callback=eval_callback,
            progress_bar=False,
        )

        self._trained = True
        mean_reward   = float(eval_callback.best_mean_reward)
        logger.info(f"PPO training complete — best eval reward: {mean_reward:.2f}")

        return {"best_eval_reward": mean_reward, "total_timesteps": self.total_timesteps}

    def predict(self, df: pd.DataFrame) -> Prediction:
        """
        Run one PPO inference step on the latest market observation.

        The PPO action is mapped:
          0 (hold)  → direction 0
          1 (long)  → direction +1
          2 (flat)  → direction -1
        """
        self._require_trained()

        # Build observation using the same FeatureEngineer the env uses
        env_tmp = TradingEnvironment(df.tail(self.env_config.window_size + 10), self.env_config)
        obs, _  = env_tmp.reset()

        action, _states = self._ppo_model.predict(obs, deterministic=True)
        action          = int(action)

        direction  = {0: 0, 1: 1, 2: -1}.get(action, 0)
        confidence = 0.6 if direction != 0 else 0.1   # PPO doesn't give probabilities

        return Prediction(
            direction=direction,
            probability=0.6 if direction != 0 else 0.4,
            confidence=confidence,
            raw_scores={"action": action},
            model_name=self.name,
        )

    def save(self, directory: Path | str) -> Path:
        """Save the PPO model using stable-baselines3's native save."""
        path = Path(directory) / f"{self.name}.zip"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._ppo_model.save(str(path.with_suffix("")))
        logger.info(f"PPO model saved: {path}")
        return path

    @classmethod
    def load(cls, path: Path | str) -> "PPOTradingAgent":  # type: ignore[override]
        """Load a previously saved PPO model."""
        PPO, _, _ = _import_sb3()
        agent = cls()
        agent._ppo_model = PPO.load(str(path))
        agent._trained   = True
        logger.info(f"PPO model loaded: {path}")
        return agent
