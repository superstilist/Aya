"""Shared imports, paths and caches for the Aya API package."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fastapi import FastAPI, Request
    from fastapi.responses import (
        HTMLResponse,
        JSONResponse,
        PlainTextResponse,
        StreamingResponse,
    )
except ImportError as exc:
    raise RuntimeError(
        "FastAPI is required to launch Aya. Install with: pip install fastapi uvicorn"
    ) from exc

from aya.core.config import ConfigManager
from aya.core.info import build_info, render_cli
from aya.tools.runtime import (
    build_registry,
    load_tool_documentation,
    looks_like_tool_call,
    parse_tool_calls,
)

LOGGER = logging.getLogger("aya.proactive")

_DATA_DIR = Path(__file__).parent.parent.parent / "data"

# Diary query cache: {query_hash: (result, timestamp)}
_DIARY_CACHE: dict[str, tuple[str, float]] = {}
_DIARY_CACHE_TTL = 60.0  # seconds
