"""
trading_ai.observability.metrics
================================
Prometheus metrics with no extra dependency.

A small registry (counters, gauges, histograms, scrape-time collectors) that
renders the Prometheus text format (version 0.0.4), plus helpers that fill it
from a running engine without touching engine code:

    from trading_ai.observability import install_metrics
    install_metrics(app, engine)       # GET /metrics + per-request metrics

``/metrics`` answers loopback callers (Prometheus or Grafana Agent on the same
box), or anyone sending ``Authorization: Bearer <TRADING_METRICS_TOKEN>``.
The API's private-network allow-list still runs first, so a token only lets a
Tailscale peer in; it never opens the endpoint to the internet.

Why not ``prometheus_client``? It would be one more locked dependency for about
200 lines of well-specified text output, and the engine only needs a handful of
series. The format is checked against the exposition rules in the unit tests.
"""

# No `from __future__ import annotations`: FastAPI must resolve the locally
# imported `Request` annotation in install_metrics at definition time.

import bisect
import hmac
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
TOKEN_ENV = "TRADING_METRICS_TOKEN"
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)

_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

LabelValues = tuple[str, ...]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _labels(names: Sequence[str], values: Sequence[str],
            extra: tuple[str, str] | None = None) -> str:
    pairs = [f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)]
    if extra is not None:
        pairs.append(f'{extra[0]}="{_escape(extra[1])}"')
    return "{" + ",".join(pairs) + "}" if pairs else ""


# ── metric types ─────────────────────────────────────────────


class _Metric:
    kind = "untyped"

    def __init__(self, name: str, help: str, labelnames: Sequence[str] = ()) -> None:
        if not _NAME_RE.match(name):
            raise ValueError(f"invalid metric name {name!r}")
        for label in labelnames:
            if not _LABEL_RE.match(label) or label.startswith("__"):
                raise ValueError(f"invalid label name {label!r}")
        self.name = name
        self.help = help
        self.labelnames = tuple(labelnames)
        self._lock = threading.Lock()

    def _key(self, labels: Mapping[str, object]) -> LabelValues:
        if set(labels) != set(self.labelnames):
            raise ValueError(f"{self.name} needs labels {self.labelnames}, got {tuple(labels)}")
        return tuple(str(labels[n]) for n in self.labelnames)

    def header(self) -> list[str]:
        return [f"# HELP {self.name} {self.help.replace(chr(92), chr(92) * 2).replace(chr(10), ' ')}",
                f"# TYPE {self.name} {self.kind}"]

    def samples(self) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError


class Counter(_Metric):
    """Only goes up. Name it ``*_total``."""
    kind = "counter"

    def __init__(self, name: str, help: str, labelnames: Sequence[str] = ()) -> None:
        super().__init__(name, help, labelnames)
        self._values: dict[LabelValues, float] = {}

    def inc(self, amount: float = 1.0, **labels: object) -> None:
        if amount < 0:
            raise ValueError("counters can only increase")
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: object) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        if not items and not self.labelnames:
            items = [((), 0.0)]
        return [f"{self.name}{_labels(self.labelnames, k)} {_fmt(v)}" for k, v in items]


class Gauge(_Metric):
    """Any value that can go up and down."""
    kind = "gauge"

    def __init__(self, name: str, help: str, labelnames: Sequence[str] = ()) -> None:
        super().__init__(name, help, labelnames)
        self._values: dict[LabelValues, float] = {}

    def set(self, value: float, **labels: object) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: object) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: object) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return [f"{self.name}{_labels(self.labelnames, k)} {_fmt(v)}" for k, v in items]


class Histogram(_Metric):
    """Distribution of observations (latencies). Exposes buckets, _sum and _count."""
    kind = "histogram"

    def __init__(self, name: str, help: str, labelnames: Sequence[str] = (),
                 buckets: Sequence[float] = DEFAULT_BUCKETS) -> None:
        super().__init__(name, help, labelnames)
        if "le" in self.labelnames:
            raise ValueError("'le' is reserved for histogram buckets")
        bounds = sorted(float(b) for b in buckets if not math.isinf(b))
        if not bounds:
            raise ValueError("a histogram needs at least one finite bucket")
        self.buckets = tuple(bounds)
        self._data: dict[LabelValues, tuple[list[int], float, int]] = {}

    def observe(self, value: float, **labels: object) -> None:
        key = self._key(labels)
        idx = bisect.bisect_left(self.buckets, value)
        with self._lock:
            counts, total, n = self._data.get(key, ([0] * len(self.buckets), 0.0, 0))
            if idx < len(counts):
                counts[idx] += 1
            self._data[key] = (counts, total + value, n + 1)

    @contextmanager
    def time(self, **labels: object) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self.observe(time.perf_counter() - start, **labels)

    def count(self, **labels: object) -> int:
        with self._lock:
            entry = self._data.get(self._key(labels))
        return entry[2] if entry else 0

    def samples(self) -> list[str]:
        with self._lock:
            items = sorted((k, (list(c), s, n)) for k, (c, s, n) in self._data.items())
        out: list[str] = []
        for key, (counts, total, n) in items:
            running = 0
            for bound, c in zip(self.buckets, counts, strict=True):
                running += c
                out.append(f"{self.name}_bucket"
                           f"{_labels(self.labelnames, key, ('le', _fmt(bound)))} {running}")
            out.append(f"{self.name}_bucket{_labels(self.labelnames, key, ('le', '+Inf'))} {n}")
            out.append(f"{self.name}_sum{_labels(self.labelnames, key)} {_fmt(total)}")
            out.append(f"{self.name}_count{_labels(self.labelnames, key)} {n}")
        return out


@dataclass(frozen=True)
class Sample:
    """One value produced by a scrape-time collector."""
    name: str
    kind: str          # "gauge" | "counter"
    help: str
    value: float
    labels: tuple[tuple[str, str], ...] = ()


Collector = Callable[[], Iterable[Sample]]


class Registry:
    """Holds metrics and collectors; ``render()`` is the /metrics body."""

    def __init__(self) -> None:
        self._metrics: dict[str, _Metric] = {}
        self._collectors: list[tuple[str, Collector]] = []
        self._lock = threading.Lock()

    def _add(self, metric: _Metric) -> Any:
        with self._lock:
            existing = self._metrics.get(metric.name)
            if existing is not None:
                if type(existing) is not type(metric) or existing.labelnames != metric.labelnames:
                    raise ValueError(f"metric {metric.name} already registered differently")
                return existing
            self._metrics[metric.name] = metric
            return metric

    def counter(self, name: str, help: str, labelnames: Sequence[str] = ()) -> Counter:
        return self._add(Counter(name, help, labelnames))  # type: ignore[no-any-return]

    def gauge(self, name: str, help: str, labelnames: Sequence[str] = ()) -> Gauge:
        return self._add(Gauge(name, help, labelnames))  # type: ignore[no-any-return]

    def histogram(self, name: str, help: str, labelnames: Sequence[str] = (),
                  buckets: Sequence[float] = DEFAULT_BUCKETS) -> Histogram:
        return self._add(Histogram(name, help, labelnames, buckets))  # type: ignore[no-any-return]

    def add_collector(self, name: str, fn: Collector) -> None:
        """``fn`` runs on every scrape; it must be quick. Replaces one of the same name."""
        with self._lock:
            self._collectors = [(n, f) for n, f in self._collectors if n != name]
            self._collectors.append((name, fn))

    def render(self) -> str:
        with self._lock:
            metrics = list(self._metrics.values())
            collectors = list(self._collectors)
        lines: list[str] = []
        for m in sorted(metrics, key=lambda m: m.name):
            samples = m.samples()
            if samples:
                lines += m.header() + samples
        grouped: dict[str, list[Sample]] = {}
        for cname, fn in collectors:
            try:
                for s in fn():
                    if not _NAME_RE.match(s.name) or s.name in self._metrics:
                        continue
                    grouped.setdefault(s.name, []).append(s)
            except Exception as exc:  # noqa: BLE001 - one bad collector must not break the scrape
                logger.warning(f"metrics collector {cname} failed: {exc}")
                grouped.setdefault("trading_ai_collector_errors", []).append(
                    Sample("trading_ai_collector_errors", "gauge",
                           "1 when a scrape-time collector raised on this scrape.", 1.0,
                           (("collector", cname),)))
        for name in sorted(grouped):
            group = grouped[name]
            first = group[0]
            lines.append(f"# HELP {name} {first.help}")
            lines.append(f"# TYPE {name} {first.kind}")
            for s in group:
                names = tuple(k for k, _ in s.labels)
                values = tuple(v for _, v in s.labels)
                lines.append(f"{name}{_labels(names, values)} {_fmt(s.value)}")
        return "\n".join(lines) + "\n"


# ── default registry and the standard series ─────────────────

REGISTRY = Registry()


@dataclass
class TradingMetrics:
    """The series the engine and API update directly."""
    registry: Registry

    def __post_init__(self) -> None:
        r = self.registry
        self.http_requests = r.counter(
            "trading_ai_http_requests_total", "API requests by route and status.",
            ("method", "route", "status"))
        self.http_latency = r.histogram(
            "trading_ai_http_request_duration_seconds", "API request latency.",
            ("method", "route"))
        self.activity = r.counter(
            "trading_ai_activity_total", "Engine activity entries recorded, by kind.", ("kind",))
        self.orders = r.counter(
            "trading_ai_orders_total", "Order updates seen by the engine, by side and status.",
            ("side", "status"))
        self.cycles = r.counter(
            "trading_ai_cycles_total", "Trading-loop cycles completed (heartbeats).")
        self.last_cycle = r.gauge(
            "trading_ai_last_cycle_timestamp_seconds", "Unix time of the last completed cycle.")
        self.cycle_seconds = r.histogram(
            "trading_ai_cycle_duration_seconds", "Time one trading cycle took.",
            buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300))

    @contextmanager
    def time_cycle(self) -> Iterator[None]:
        """``with metrics.time_cycle(): engine.run_once()`` in the run loop."""
        with self.cycle_seconds.time():
            yield


_DEFAULT: TradingMetrics | None = None
_DEFAULT_LOCK = threading.Lock()


def default_metrics() -> TradingMetrics:
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = TradingMetrics(REGISTRY)
        return _DEFAULT


# ── engine wiring (no engine code changes) ───────────────────


def attach_engine_metrics(engine: Any, metrics: TradingMetrics) -> Callable[[], None]:
    """
    Count activity entries, order updates and cycles by wrapping
    ``engine.activity.record`` and ``engine.heartbeat`` on this instance (the
    same trick the phone-alert subscriber uses). Returns a detach function.
    """
    log = engine.activity
    orig_record = log.record
    orig_beat = engine.heartbeat

    def record(*args: Any, **kwargs: Any) -> Any:
        item = orig_record(*args, **kwargs)
        try:
            metrics.activity.inc(kind=item.kind)
            if item.kind == "order":
                metrics.orders.inc(side=str(item.data.get("side", "unknown")).lower(),
                                   status=str(item.data.get("status", "unknown")).lower())
        except Exception as exc:  # noqa: BLE001 - metrics never break trading
            logger.debug(f"metrics: activity not counted: {exc}")
        return item

    def heartbeat(*args: Any, **kwargs: Any) -> Any:
        result = orig_beat(*args, **kwargs)
        metrics.cycles.inc()
        metrics.last_cycle.set(time.time())
        return result

    log.record = record
    engine.heartbeat = heartbeat

    def detach() -> None:
        if log.record is record:
            log.record = orig_record
        if engine.heartbeat is heartbeat:
            engine.heartbeat = orig_beat

    return detach


def engine_collector(engine: Any, cache_seconds: float = 10.0) -> Collector:
    """
    Scrape-time engine state: alive, paused, halted, equity, positions, P&L,
    breaker. ``engine.status()`` may ask the broker for the account, so the
    result is cached for ``cache_seconds`` to keep scrapes off the broker's
    rate limit.
    """
    cache: dict[str, Any] = {"at": -math.inf, "status": None}
    lock = threading.Lock()

    def status() -> dict[str, Any] | None:
        with lock:
            now = time.monotonic()
            if now - cache["at"] >= cache_seconds:
                try:
                    cache["status"] = engine.status()
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"metrics: engine status unavailable: {exc}")
                    cache["status"] = None
                cache["at"] = now
            return cache["status"]  # type: ignore[no-any-return]

    def collect() -> Iterator[Sample]:
        yield Sample("trading_ai_engine_alive", "gauge",
                     "1 while the trading loop heartbeat is fresh (same rule as /healthz).",
                     1.0 if engine.is_alive() else 0.0)
        beat = getattr(engine, "_heartbeat_at", None)
        if beat is not None:
            yield Sample("trading_ai_heartbeat_age_seconds", "gauge",
                         "Seconds since the trading loop last ticked.",
                         max(0.0, time.monotonic() - beat))
        st = status()
        yield Sample("trading_ai_engine_status_ok", "gauge",
                     "1 if the engine status (and broker account) could be read.",
                     0.0 if st is None else 1.0)
        if st is None:
            return
        flags = {"paused": "1 while trading is paused (manual, reconciliation, kill).",
                 "risk_halted": "1 while risk limits halt new orders.",
                 "running": "1 while the engine loop is running.",
                 "paper_mode": "1 in paper mode, 0 when trading real money."}
        for key, help_text in flags.items():
            if key in st:
                yield Sample(f"trading_ai_engine_{key}", "gauge", help_text,
                             1.0 if st.get(key) else 0.0)
        for key, name, help_text in (
                ("equity", "trading_ai_equity", "Account equity in account currency."),
                ("open_positions", "trading_ai_open_positions", "Open positions."),
                ("daily_pnl", "trading_ai_daily_pnl", "Profit or loss since the day started.")):
            value = st.get(key)
            if isinstance(value, int | float):
                yield Sample(name, "gauge", help_text, float(value))
        breaker = st.get("circuit_breaker") or {}
        if isinstance(breaker, Mapping):
            yield Sample("trading_ai_circuit_breaker_tripped", "gauge",
                         "1 when the daily-loss / drawdown circuit breaker has tripped.",
                         1.0 if breaker.get("tripped") else 0.0)
            for key, name in (("daily_loss_pct", "trading_ai_daily_loss_pct"),
                              ("drawdown_pct", "trading_ai_drawdown_pct")):
                value = breaker.get(key)
                if isinstance(value, int | float):
                    yield Sample(name, "gauge", f"Circuit breaker input: {key}.", float(value))
        recon = st.get("reconciliation")
        if isinstance(recon, Mapping) and recon.get("ok") is not None:
            yield Sample("trading_ai_reconciliation_mismatch", "gauge",
                         "1 while the last reconciliation found records disagreeing with the broker.",
                         0.0 if recon.get("ok") else 1.0)

    return collect


_BACKUP_RE = re.compile(r"^trading-(\d{8}T\d{6}Z)\.(sqlite\.gz|pgdump)$")


def backup_collector(backup_dir: str | os.PathLike[str] | None = None,
                     drill_dir: str | os.PathLike[str] | None = None) -> Collector:
    """
    Age of the newest nightly backup and the result of the last DR drill, so
    an alert fires when backups stop or the monthly drill fails or is skipped.
    """
    from datetime import UTC, datetime

    bdir = Path(backup_dir or os.environ.get("TRADING_AI_BACKUP_DIR", "data/backups"))
    ddir = Path(drill_dir) if drill_dir else bdir / "drills"

    def collect() -> Iterator[Sample]:
        stamps: list[float] = []
        if bdir.is_dir():
            for p in bdir.iterdir():
                m = _BACKUP_RE.match(p.name)
                if m:
                    when = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
                    stamps.append(when.timestamp())
        yield Sample("trading_ai_backups", "gauge", "Backups currently kept.", float(len(stamps)))
        if stamps:
            yield Sample("trading_ai_backup_last_timestamp_seconds", "gauge",
                         "Unix time of the newest backup.", max(stamps))
        last = ddir / "last.json"
        if last.is_file():
            import json
            data = json.loads(last.read_text(encoding="utf-8"))
            yield Sample("trading_ai_dr_drill_last_run_timestamp_seconds", "gauge",
                         "Unix time the last disaster-recovery drill finished.",
                         float(data.get("finished_at_unix", 0)))
            yield Sample("trading_ai_dr_drill_success", "gauge",
                         "1 if the last disaster-recovery drill passed.",
                         1.0 if data.get("ok") else 0.0)
            if data.get("ok") and data.get("finished_at_unix"):
                yield Sample("trading_ai_dr_drill_last_success_timestamp_seconds", "gauge",
                             "Unix time of the last passing disaster-recovery drill.",
                             float(data["finished_at_unix"]))
            for key, name in (("restore_seconds", "trading_ai_dr_drill_restore_seconds"),
                              ("backup_age_seconds", "trading_ai_dr_drill_backup_age_seconds")):
                if isinstance(data.get(key), int | float):
                    yield Sample(name, "gauge", f"Last drill: {key.replace('_', ' ')}.",
                                 float(data[key]))

    return collect


def build_info_collector() -> Collector:
    from trading_ai import __version__

    def collect() -> Iterator[Sample]:
        yield Sample("trading_ai_build_info", "gauge", "Always 1; labels carry the version.",
                     1.0, (("version", __version__),))
    return collect


# ── HTTP: endpoint, middleware, one-call install ─────────────

_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def metrics_token(env: Mapping[str, str] | None = None) -> str | None:
    """TRADING_METRICS_TOKEN, or the contents of TRADING_METRICS_TOKEN_FILE."""
    env = os.environ if env is None else env
    token = (env.get(TOKEN_ENV) or "").strip()
    path = (env.get(f"{TOKEN_ENV}_FILE") or "").strip()
    if not token and path:
        token = Path(path).read_text(encoding="utf-8").strip()
    return token or None


def allowed(client_host: str | None, authorization: str | None, token: str | None) -> bool:
    if client_host in _LOOPBACK or (client_host or "").startswith("127.") \
            or (client_host or "").startswith("::ffff:127."):
        return True
    if not token or not authorization:
        return False
    scheme, _, given = authorization.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(),
                                                              token.encode())


def install_metrics(app: Any, engine: Any | None = None, *,
                    metrics: TradingMetrics | None = None,
                    token: str | None = None,
                    backup_dir: str | os.PathLike[str] | None = None,
                    instrument_engine: bool = True) -> TradingMetrics:
    """
    Add ``GET /metrics`` and per-request metrics to a FastAPI ``app``, and
    (with ``engine``) engine state collectors and activity/cycle counters.
    Call once, before the server starts.
    """
    from fastapi import Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    m = metrics or default_metrics()
    reg = m.registry
    tok = token if token is not None else metrics_token()
    reg.add_collector("build_info", build_info_collector())
    reg.add_collector("backups", backup_collector(backup_dir))
    if engine is not None:
        reg.add_collector("engine", engine_collector(engine))
        if instrument_engine:
            attach_engine_metrics(engine, m)

    @app.middleware("http")
    async def record_request(request: Request, call_next):  # type: ignore[no-untyped-def]
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            # Route templates (/api/v1/trades/{id}) keep label cardinality bounded.
            path = getattr(route, "path", None) or "unmatched"
            m.http_requests.inc(method=request.method, route=path, status=str(status))
            m.http_latency.observe(time.perf_counter() - start,
                                   method=request.method, route=path)

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request) -> Any:
        host = request.client.host if request.client else None
        if not allowed(host, request.headers.get("authorization"), tok):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        return PlainTextResponse(reg.render(), media_type=CONTENT_TYPE)

    return m
