"""
Per-call indicator memo.

Several components compute the same indicator on the same bars within one
signal (the regime detector and the trend score both need ADX(14), for
example). Inside ``with indicator_cache():`` a function decorated with
:func:`memoize` returns the stored result for the same DataFrame object and
arguments instead of recomputing it. Outside the block it is a plain call,
so results are bit-identical either way; the cache only lives for one block.
"""

from __future__ import annotations

import contextvars
import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

_CACHE: contextvars.ContextVar[dict[Any, Any] | None] = contextvars.ContextVar(
    "indicator_cache", default=None)


@contextmanager
def indicator_cache() -> Iterator[None]:
    token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(token)


def memoize(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(df: Any, *args: Any, **kwargs: Any) -> Any:
        store = _CACHE.get()
        if store is None:
            return fn(df, *args, **kwargs)
        # id() is safe here: the stored entry keeps ``df`` alive for the block.
        key = (fn.__qualname__, id(df), args, tuple(sorted(kwargs.items())))
        hit = store.get(key)
        if hit is not None and hit[0] is df:
            return hit[1].copy()
        out = fn(df, *args, **kwargs)
        store[key] = (df, out)
        return out.copy()
    return wrapper  # type: ignore[return-value]
