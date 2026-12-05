"""Prompts for Aya."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping


_PROMPTS_DIR = Path(__file__).parent


def load_prompt(name: str, *, default: str = "") -> str:
    path = _PROMPTS_DIR / name
    candidates = [path]
    if not path.suffix:
        candidates.extend([path.with_suffix(".md"), path.with_suffix(".txt")])
    for candidate in candidates:
        if candidate.exists():
            try:
                return candidate.read_text(encoding="utf-8").strip()
            except Exception:
                return default
    return default


def load_all() -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in _PROMPTS_DIR.iterdir():
        if entry.is_file() and entry.suffix.lower() in {".txt", ".md"}:
            result[entry.stem] = load_prompt(entry.stem)
    return result


def as_mapping() -> Mapping[str, str]:
    return load_all()


__all__ = ["as_mapping", "load_all", "load_prompt"]