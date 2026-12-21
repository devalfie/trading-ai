"""
tests/contract/test_api_contract.py
===================================
Catches drift between the server, docs/mobile-api.md and the Android app.

* every route the doc names exists on the server, and every phone route the
  server has is documented (or explicitly listed as a known gap);
* every field in the doc's JSON examples is in the server's response schema;
* each route enforces the token the doc says it needs;
* docs/openapi.json and the Android snapshots match the server code.

When one of these fails after an intended API change: update the doc (via the
conductor), then run ``python scripts/export_openapi.py`` and commit the diff.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from loguru import logger

from tests.contract.stack import (
    CONTROL,
    FUNDING,
    MOBILE_DOC,
    OPENAPI_FILE,
    READ,
    SNAPSHOT_DIR,
    Stack,
    auth,
    build_stack,
    capture_responses,
    documented_examples,
    documented_routes,
    normalise,
    openapi_schema,
    shape,
    shape_diff,
)

# Server routes the doc doesn't describe yet. Shrink this list, never grow it
# without telling the conductor (who owns docs/mobile-api.md).
KNOWN_UNDOCUMENTED: set[tuple[str, str]] = set()

DOC = MOBILE_DOC.read_text()


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    logger.disable("trading_ai")
    with build_stack() as s:
        yield s
    logger.enable("trading_ai")


@pytest.fixture(scope="module")
def schema(stack: Stack) -> dict[str, Any]:
    return openapi_schema(stack.app)


def _server_routes(schema: dict[str, Any]) -> set[tuple[str, str]]:
    return {(method.upper(), normalise(path))
            for path, ops in schema["paths"].items() for method in ops
            if path.startswith("/api/v1/")}


def _concrete(path: str) -> str:
    return path.replace("{}", "tr_does_not_exist")


# ── routes ───────────────────────────────────────────────────

def test_every_documented_route_exists(schema: dict[str, Any]) -> None:
    missing = documented_routes(DOC) - _server_routes(schema)
    assert not missing, f"docs/mobile-api.md names routes the server lacks: {sorted(missing)}"


def test_every_server_route_is_documented(schema: dict[str, Any]) -> None:
    undocumented = _server_routes(schema) - documented_routes(DOC) - KNOWN_UNDOCUMENTED
    assert not undocumented, (
        f"server routes missing from docs/mobile-api.md: {sorted(undocumented)}")


def test_known_gaps_are_still_gaps(schema: dict[str, Any]) -> None:
    fixed = KNOWN_UNDOCUMENTED & documented_routes(DOC)
    gone = KNOWN_UNDOCUMENTED - _server_routes(schema)
    assert not fixed, f"now documented, remove from KNOWN_UNDOCUMENTED: {sorted(fixed)}"
    assert not gone, f"no longer on the server, remove from KNOWN_UNDOCUMENTED: {sorted(gone)}"


# ── documented fields ────────────────────────────────────────

def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while True:
        if "$ref" in node:
            node = schema["components"]["schemas"][node["$ref"].rsplit("/", 1)[-1]]
        elif "anyOf" in node:  # Optional[X] → X
            node = next((n for n in node["anyOf"] if n.get("type") != "null"), node["anyOf"][0])
        else:
            return node


def _missing_fields(schema: dict[str, Any], node: dict[str, Any], example: Any,
                    where: str) -> list[str]:
    node = _resolve(schema, node)
    if not node.get("type") and "properties" not in node:
        return []  # untyped (Any) in the server schema: nothing to check against
    if isinstance(example, list):
        if node.get("type") != "array":
            return [f"{where}: documented as a list, server returns {node.get('type')}"]
        return [m for item in example[:1]
                for m in _missing_fields(schema, node.get("items", {}), item, f"{where}[]")]
    if isinstance(example, dict):
        props = node.get("properties")
        if props is None:  # free-form object (e.g. risk limits)
            return []
        out = [f"{where}.{k}" for k in example if k not in props]
        for k, v in example.items():
            if k in props:
                out += _missing_fields(schema, props[k], v, f"{where}.{k}")
        return out
    return []


EXAMPLES = documented_examples(DOC)


def test_doc_has_examples_to_check() -> None:
    assert len(EXAMPLES) >= 7, sorted(EXAMPLES)


@pytest.mark.parametrize("route", sorted(EXAMPLES), ids=lambda r: f"{r[0]} {r[1]}")
def test_documented_example_fields_exist(schema: dict[str, Any], route: tuple[str, str]) -> None:
    method, path = route
    ops = next(ops for p, ops in schema["paths"].items() if normalise(p) == path)
    op = ops[method.lower()]
    ok = next(v for k, v in op["responses"].items() if k.startswith("2"))
    body = ok["content"]["application/json"]["schema"]
    missing = _missing_fields(schema, body, json.loads(EXAMPLES[route]), "$")
    assert not missing, f"{method} {path}: documented fields not in the server schema: {missing}"


# ── auth matrix ──────────────────────────────────────────────

# Redeems a one-time pairing code, so it takes no bearer token (rate limited instead).
PUBLIC = {("POST", "/api/v1/pair")}
# Paired devices only: legacy shared tokens get 400 (there is no device to push to).
DEVICE_ONLY = {("PUT", "/api/v1/devices/me/push"), ("DELETE", "/api/v1/devices/me/push"),
               ("POST", "/api/v1/devices/me/push/test")}


def _power(method: str, path: str) -> str:
    if path.startswith("/api/v1/control/"):
        return "control"
    if method == "DELETE" and path.startswith("/api/v1/devices/"):
        return "control"  # revoking another device; a device may still revoke itself
    if method != "GET" and (path.startswith("/api/v1/controls/") or path.startswith("/api/v1/strategies/")):
        return "control"  # bounded limit changes
    if method == "POST" and path.startswith("/api/v1/funding/"):
        return "funding"
    return "read"


def _call(stack: Stack, method: str, path: str, token: str | None) -> int:
    headers = auth(token) if token else {}
    if method == "GET":
        return stack.client.get(_concrete(path), headers=headers).status_code
    # The bodies don't matter: auth runs before validation for writes that must be refused.
    return stack.client.request(method, _concrete(path), headers=headers, json={}).status_code


def _phone_routes() -> list[tuple[str, str]]:
    return sorted((documented_routes(DOC) | KNOWN_UNDOCUMENTED) - PUBLIC - DEVICE_ONLY)


@pytest.mark.parametrize("route", sorted(DEVICE_ONLY), ids=lambda r: f"{r[0]} {r[1]}")
def test_push_routes_are_for_paired_devices_only(stack: Stack, route: tuple[str, str]) -> None:
    method, path = route
    assert _call(stack, method, path, None) in (401, 422)   # 422: body checked first on PUT
    for token in (READ, CONTROL, FUNDING):
        assert _call(stack, method, path, token) in (400, 422), token[:1]


def test_pair_needs_no_token_but_a_valid_code(stack: Stack) -> None:
    r = stack.client.post("/api/v1/pair", json={"code": "WRONG-CODE-123"})
    assert r.status_code in (400, 401, 404), r.text


@pytest.mark.parametrize("route", _phone_routes(), ids=lambda r: f"{r[0]} {r[1]}")
def test_no_or_bad_token_is_401(stack: Stack, route: tuple[str, str]) -> None:
    method, path = route
    assert _call(stack, method, path, None) == 401
    if _power(method, path) == "read":
        assert _call(stack, method, path, "x" * 40) == 401


@pytest.mark.parametrize("route", _phone_routes(), ids=lambda r: f"{r[0]} {r[1]}")
def test_each_route_needs_its_documented_token(stack: Stack, route: tuple[str, str]) -> None:
    method, path = route
    power = _power(method, path)
    if power == "read":
        # Any of the three tokens may read (the phone sends the read token).
        for token in (READ, CONTROL, FUNDING):
            assert _call(stack, method, path, token) in (200, 404), token[:1]
        return
    wrong = {"control": (READ, FUNDING), "funding": (READ, CONTROL)}[power]
    for token in wrong:
        assert _call(stack, method, path, token) == 403, f"{power} route accepted {token[:1]}"


def test_kill_needs_typed_confirmation(stack: Stack) -> None:
    r = stack.client.post("/api/v1/control/kill", headers=auth(CONTROL),
                          json={"confirm": "kill", "reason": "contract"})
    assert r.status_code == 400
    assert not stack.engine.is_paused


# ── generated artefacts ──────────────────────────────────────

def test_openapi_file_is_current(schema: dict[str, Any]) -> None:
    assert OPENAPI_FILE.exists(), "run: python scripts/export_openapi.py"
    assert json.loads(OPENAPI_FILE.read_text()) == schema, (
        "docs/openapi.json is stale: run python scripts/export_openapi.py and commit")


def test_android_snapshots_match_server() -> None:
    logger.disable("trading_ai")
    with build_stack() as fresh:  # its own stack: capture_responses moves money and pauses
        live = capture_responses(fresh)
    logger.enable("trading_ai")
    on_disk = {p.stem for p in SNAPSHOT_DIR.glob("*.json")}
    assert on_disk == set(live), (
        f"snapshot set differs (missing {sorted(set(live) - on_disk)}, "
        f"stale {sorted(on_disk - set(live))}): run python scripts/export_openapi.py")
    problems = []
    for name, body in live.items():
        old = json.loads((SNAPSHOT_DIR / f"{name}.json").read_text())
        problems += [f"{name}: {d}" for d in shape_diff(shape(old), shape(body))]
    assert not problems, "Android snapshots are stale:\n" + "\n".join(problems)


def test_snapshots_have_real_items() -> None:
    """Empty lists would let the Android test pass without parsing a single item."""
    for name in ("positions", "activity", "pnl_daily", "funding_transfers"):
        assert json.loads((SNAPSHOT_DIR / f"{name}.json").read_text()), name
    trades = json.loads((SNAPSHOT_DIR / "trades.json").read_text())
    risk = json.loads((SNAPSHOT_DIR / "risk.json").read_text())
    equity = json.loads((SNAPSHOT_DIR / "equity.json").read_text())
    perf = json.loads((SNAPSHOT_DIR / "performance.json").read_text())
    assert trades["items"] and risk["recent_rejections"] and equity["points"] and perf["exposure"]
