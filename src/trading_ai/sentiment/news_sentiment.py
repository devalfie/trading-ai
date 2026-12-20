"""
trading_ai.sentiment.news_sentiment
=====================================
News and social sentiment analysis.

Sources supported:
  - NewsAPI (https://newsapi.org)  — headlines from 80k+ sources
  - VADER   — rule-based sentiment, fast and reliable for financial text
  - FinBERT — transformer-based (optional, requires transformers library)

Sentiment scores are normalised to [-1, +1] for easy weighting
alongside technical indicators.

Usage
-----
analyser = NewsSentimentAnalyser(api_key="your_newsapi_key")
score = analyser.get_sentiment("AAPL", lookback_hours=24)
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

# ══════════════════════════════════════════════════════════════
#  Data classes
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Article:
    """A single news article with sentiment score."""
    title:        str
    description:  str
    source:       str
    url:          str
    published_at: datetime
    sentiment:    float   # -1 to +1
    relevance:    float   # 0 to 1


@dataclass(frozen=True)
class SentimentResult:
    """Aggregated sentiment for a symbol over a time window."""
    symbol:           str
    score:            float        # -1 to +1
    magnitude:        float        # 0 to 1 (confidence / amount of news)
    article_count:    int
    bullish_count:    int
    bearish_count:    int
    neutral_count:    int
    articles:         tuple[Article, ...]
    computed_at:      datetime

    @property
    def signal(self) -> int:
        """Convert to integer signal: +1 bullish, -1 bearish, 0 neutral."""
        if self.score >  0.15 and self.magnitude > 0.3:
            return  1
        if self.score < -0.15 and self.magnitude > 0.3:
            return -1
        return 0

    def __str__(self) -> str:
        return (f"Sentiment({self.symbol}): score={self.score:+.3f}, "
                f"magnitude={self.magnitude:.2f}, n={self.article_count}, "
                f"bullish={self.bullish_count}, bearish={self.bearish_count})")


# ══════════════════════════════════════════════════════════════
#  Sentiment Analysers
# ══════════════════════════════════════════════════════════════

class VADERSentiment:
    """
    VADER rule-based sentiment — fast, no GPU, works well for financial
    headlines and tweets. Scores: compound ∈ [-1, +1].
    """

    def __init__(self) -> None:
        try:
            from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer  # type: ignore[import]
            self._analyser = SentimentIntensityAnalyzer()
            self._available = True
        except ImportError:
            logger.warning("vaderSentiment not installed — sentiment will return 0.0")
            self._analyser  = None
            self._available = False

    def score(self, text: str) -> float:
        """Return compound sentiment in [-1, +1]."""
        if not self._available or not text:
            return 0.0
        scores = self._analyser.polarity_scores(text)
        return float(scores["compound"])


class FinBERTSentiment:
    """
    FinBERT transformer-based financial sentiment (optional).
    Install: pip install transformers torch
    """

    def __init__(self, model_name: str = "ProsusAI/finbert") -> None:
        self._pipeline: Any = None
        self._model_name    = model_name

    def _load(self) -> None:
        if self._pipeline is not None:
            return
        try:
            from transformers import pipeline  # type: ignore[import]
            self._pipeline = pipeline(
                "text-classification",
                model=self._model_name,
                return_all_scores=True,
            )
            logger.info(f"FinBERT loaded: {self._model_name}")
        except ImportError as exc:
            raise ImportError("transformers library required for FinBERT") from exc

    def score(self, text: str) -> float:
        """Return sentiment score in [-1, +1] from FinBERT."""
        self._load()
        result = self._pipeline(text[:512])[0]
        scores = {r["label"]: r["score"] for r in result}
        return float(scores.get("positive", 0) - scores.get("negative", 0))


# ══════════════════════════════════════════════════════════════
#  NewsAPI client
# ══════════════════════════════════════════════════════════════

class NewsAPIClient:
    """Thin wrapper around the NewsAPI REST endpoint."""

    BASE_URL = "https://newsapi.org/v2"

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def search(
        self,
        query:   str,
        from_dt: datetime,
        to_dt:   datetime | None = None,
        language: str = "en",
        page_size: int = 20,
    ) -> list[dict]:
        """Return raw article dicts from NewsAPI."""
        try:
            import requests
        except ImportError as exc:
            raise ImportError("requests library required for NewsAPI") from exc

        params: dict[str, str | int] = {
            "q":        query,
            "from":     from_dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "language": language,
            "pageSize": page_size,
            "sortBy":   "publishedAt",
            "apiKey":   self.api_key,
        }
        if to_dt:
            params["to"] = to_dt.strftime("%Y-%m-%dT%H:%M:%S")

        try:
            resp = requests.get(f"{self.BASE_URL}/everything", params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            return data.get("articles", [])
        except Exception as exc:
            logger.warning(f"NewsAPI request failed: {exc}")
            return []


# ══════════════════════════════════════════════════════════════
#  Main Analyser
# ══════════════════════════════════════════════════════════════

class NewsSentimentAnalyser:
    """
    Combines NewsAPI headlines with VADER (and optionally FinBERT)
    to produce a timestamped, magnitude-weighted sentiment score.

    Parameters
    ----------
    api_key      : NewsAPI key (or set env var NEWS_API_KEY)
    use_finbert  : Use FinBERT for scoring (better but slower)
    cache_ttl    : Cache results for N seconds (default 5 minutes)
    """

    # Symbol → company name mappings for better search queries
    _COMPANY_MAP: dict[str, str] = {
        "AAPL":  "Apple",
        "MSFT":  "Microsoft",
        "GOOGL": "Google Alphabet",
        "AMZN":  "Amazon",
        "META":  "Meta Facebook",
        "TSLA":  "Tesla",
        "NVDA":  "NVIDIA",
        "BTC-USD": "Bitcoin",
        "ETH-USD": "Ethereum",
    }

    def __init__(
        self,
        api_key:     str | None = None,
        use_finbert: bool = False,
        cache_ttl:   int  = 300,
    ) -> None:
        self._api_key = api_key or os.environ.get("NEWS_API_KEY", "")
        self._client  = NewsAPIClient(self._api_key) if self._api_key else None
        self._vader   = VADERSentiment()
        self._finbert = FinBERTSentiment() if use_finbert else None
        self._cache:  dict[str, tuple[float, SentimentResult]] = {}
        self._cache_ttl = cache_ttl

    def get_sentiment(
        self,
        symbol:         str,
        lookback_hours: int = 24,
        page_size:      int = 25,
    ) -> SentimentResult:
        """
        Fetch and score news for `symbol` over the last `lookback_hours`.

        Returns SentimentResult with aggregated score in [-1, +1].
        Falls back to neutral (0.0) if no API key or no articles found.
        """
        cache_key = f"{symbol}_{lookback_hours}"
        if cache_key in self._cache:
            expires, result = self._cache[cache_key]
            if time.time() < expires:
                return result

        if not self._client or not self._api_key:
            return self._neutral(symbol)

        # Build search query
        company  = self._COMPANY_MAP.get(symbol, symbol.split("-")[0])
        query    = f'"{company}" OR "{symbol}"'
        from_dt  = datetime.now(UTC) - timedelta(hours=lookback_hours)

        raw_articles = self._client.search(query, from_dt, page_size=page_size)

        if not raw_articles:
            return self._neutral(symbol)

        articles = []
        for art in raw_articles:
            text  = f"{art.get('title','') or ''} {art.get('description','') or ''}"
            score = self._score_text(text)
            rel   = self._relevance(text, symbol, company)

            try:
                pub = datetime.fromisoformat(
                    art.get("publishedAt", "").replace("Z", "+00:00")
                )
            except Exception:
                pub = datetime.now(UTC)

            articles.append(Article(
                title=art.get("title", "")[:200],
                description=(art.get("description") or "")[:300],
                source=art.get("source", {}).get("name", ""),
                url=art.get("url", ""),
                published_at=pub,
                sentiment=score,
                relevance=rel,
            ))

        result = self._aggregate(symbol, articles)
        self._cache[cache_key] = (time.time() + self._cache_ttl, result)
        return result

    def _score_text(self, text: str) -> float:
        """Score text with FinBERT if available, else VADER."""
        if self._finbert:
            try:
                return self._finbert.score(text)
            except Exception:
                pass
        return self._vader.score(text)

    def _relevance(self, text: str, symbol: str, company: str) -> float:
        """Estimate how relevant an article is to the target symbol."""
        text_lower = text.lower()
        hits = sum([
            symbol.lower() in text_lower,
            company.lower().split()[0] in text_lower,
            "earnings" in text_lower or "revenue" in text_lower,
        ])
        return min(1.0, hits / 2)

    def _aggregate(self, symbol: str, articles: list[Article]) -> SentimentResult:
        """Weighted average of article sentiments by relevance."""
        if not articles:
            return self._neutral(symbol)

        total_weight = sum(a.relevance for a in articles)
        if total_weight == 0:
            total_weight = len(articles)
            weights = [1.0] * len(articles)
        else:
            weights = [a.relevance for a in articles]

        weighted_score = sum(a.sentiment * w for a, w in zip(articles, weights)) / total_weight
        magnitude      = min(1.0, len(articles) / 20) * min(1.0, abs(weighted_score) * 2 + 0.2)

        bullish = sum(1 for a in articles if a.sentiment >  0.05)
        bearish = sum(1 for a in articles if a.sentiment < -0.05)
        neutral = len(articles) - bullish - bearish

        return SentimentResult(
            symbol=symbol,
            score=float(np.clip(weighted_score, -1, 1)) if _np_available() else
                  max(-1.0, min(1.0, weighted_score)),
            magnitude=magnitude,
            article_count=len(articles),
            bullish_count=bullish,
            bearish_count=bearish,
            neutral_count=neutral,
            articles=tuple(articles[:10]),  # store top 10
            computed_at=datetime.now(UTC),
        )

    def _neutral(self, symbol: str) -> SentimentResult:
        """Return a neutral (no data) result."""
        return SentimentResult(
            symbol=symbol,
            score=0.0,
            magnitude=0.0,
            article_count=0,
            bullish_count=0,
            bearish_count=0,
            neutral_count=0,
            articles=(),
            computed_at=datetime.now(UTC),
        )


def _np_available() -> bool:
    try:
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


import numpy as np  # noqa: E402  (numpy is a hard dependency)
