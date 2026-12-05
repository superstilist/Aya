"""Remember recent locally processed media paths and visual previews."""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path

_LOCK = threading.Lock()
_LAST: Path | None = None
_VISUAL_CACHE: OrderedDict[tuple[str, int, str], str] = OrderedDict()
_MAX_VISUAL_CACHE = 16


def remember_path(path: str | Path) -> None:
    global _LAST
    candidate = Path(path).expanduser()
    if not candidate.is_file():
        return
    with _LOCK:
        _LAST = candidate


def latest_path() -> Path | None:
    with _LOCK:
        return _LAST


def remember_visual(path: str | Path, data_url: str, *, kind: str = "auto") -> None:
    if not data_url:
        return
    candidate = Path(path).expanduser()
    try:
        mtime = candidate.stat().st_mtime_ns
    except OSError:
        return
    key = (str(candidate), mtime, kind or "auto")
    with _LOCK:
        _VISUAL_CACHE[key] = data_url
        _VISUAL_CACHE.move_to_end(key)
        while len(_VISUAL_CACHE) > _MAX_VISUAL_CACHE:
            _VISUAL_CACHE.popitem(last=False)


def cached_visual(path: str | Path, *, kind: str = "auto") -> str | None:
    candidate = Path(path).expanduser()
    try:
        mtime = candidate.stat().st_mtime_ns
    except OSError:
        return None
    key = (str(candidate), mtime, kind or "auto")
    with _LOCK:
        value = _VISUAL_CACHE.get(key)
        if value is not None:
            _VISUAL_CACHE.move_to_end(key)
        return value


__all__ = ["cached_visual", "latest_path", "remember_path", "remember_visual"]
