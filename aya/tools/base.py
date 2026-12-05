"""Base tools Aya always has: time, calculation, and a way to see data.

These are the tools a companion reaches for constantly — what time is it there,
what does this number work out to, what is inside this file — so they must be
fast, offline and dependency-free. Heavier work belongs in the sandbox
(`python_exec`, `browser_use`).

The old `time_fetch` returned UTC only, which is useless for "what time is it
for you" when she lives in Prague. `time_now` handles zones properly.
"""

from __future__ import annotations

import ast
import json
import logging
import math
import operator
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from aya.tools.runtime import Tool, ToolResult

LOGGER = logging.getLogger("aya.tools.base")

_MAX_DATA_BYTES = 2 * 1024 * 1024
_MAX_SAMPLE_ROWS = 50


# --------------------------------------------------------------------- time

# Aliases people actually type. Europe/Prague is first because that is where
# the owner lives and where Aya's own clock points.
_ZONE_ALIASES = {
    "prague": "Europe/Prague",
    "praha": "Europe/Prague",
    "cet": "Europe/Prague",
    "cest": "Europe/Prague",
    "utc": "UTC",
    "gmt": "UTC",
    "z": "UTC",
    "kyiv": "Europe/Kyiv",
    "kiev": "Europe/Kyiv",
    "london": "Europe/London",
    "berlin": "Europe/Berlin",
    "warsaw": "Europe/Warsaw",
    "nyc": "America/New_York",
    "new york": "America/New_York",
    "la": "America/Los_Angeles",
    "tokyo": "Asia/Tokyo",
}


def _zone(name: str):
    """Resolve a timezone, tolerating Windows without the tzdata wheel."""
    from zoneinfo import ZoneInfo

    key = str(name or "").strip()
    if key.lower() in _ZONE_ALIASES:
        key = _ZONE_ALIASES[key.lower()]
    if not key or key.lower() in {"local", "here"}:
        local = datetime.now().astimezone()
        return local.tzinfo, key or "local"
    try:
        return ZoneInfo(key), key
    except Exception:
        pass
    # Windows hosts often have no tzdata wheel. Fall back for the two zones
    # that matter instead of failing on the owner's own clock.
    if key.upper() in {"UTC", "GMT", "Z"}:
        return timezone.utc, "UTC"
    if key.lower() == "europe/prague":
        from aya.api.history import prague_datetime

        return prague_datetime().tzinfo, "Europe/Prague"
    raise ValueError(
        f"unknown timezone '{name}'; try Europe/Prague, UTC, or 'local'"
    )


def _format_offset(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


class TimeNow(Tool):
    name = "time_now"
    description = (
        "Current date and time in a chosen timezone (default: the owner's "
        "Europe/Prague), plus UTC and the day of week. Use it before saying "
        "'today', 'now', or a weekday."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        zone_name = str(arguments.get("timezone") or "Europe/Prague").strip()
        try:
            tz, label = _zone(zone_name)
        except ValueError as exc:
            return ToolResult(False, "", str(exc))

        now = datetime.now(tz)
        utc = datetime.now(timezone.utc)
        offset = now.utcoffset() or timedelta(0)
        return ToolResult(
            True,
            json.dumps(
                {
                    "timezone": label,
                    "local": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "weekday": now.strftime("%A"),
                    "offset": _format_offset(offset),
                    "utc": utc.strftime("%Y-%m-%d %H:%M:%S"),
                    "unix": int(utc.timestamp()),
                },
                ensure_ascii=False,
            ),
        )


class TimeSince(Tool):
    name = "time_since"
    description = (
        "Whole days/hours between two ISO timestamps, or between a timestamp "
        "and now. Use it instead of doing date arithmetic in your head."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        def parse(value: Any) -> datetime:
            text = str(value or "").strip()
            if not text:
                return datetime.now(timezone.utc)
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

        try:
            start = parse(arguments.get("start"))
            end = parse(arguments.get("end"))
        except ValueError as exc:
            return ToolResult(False, "", f"invalid timestamp: {exc}")
        if start > end:
            start, end = end, start
        delta = end - start
        total_seconds = int(delta.total_seconds())
        return ToolResult(
            True,
            json.dumps(
                {
                    "days": delta.days,
                    "hours": total_seconds // 3600,
                    "minutes": total_seconds // 60,
                    "total_seconds": total_seconds,
                    "human": _human_delta(delta),
                },
                ensure_ascii=False,
            ),
        )


def _human_delta(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h {(total % 3600) // 60}m"
    return f"{delta.days}d {(total % 86400) // 3600}h"


# --------------------------------------------------------------- calculate

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}

_SAFE_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "len": len,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "floor": math.floor,
    "ceil": math.ceil,
    "hypot": math.hypot,
    "degrees": math.degrees,
    "radians": math.radians,
}
_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau}

# Units deliberately limited to what people actually ask for. Factor to base
# unit: length -> metres, mass -> grams, data -> bytes, time -> seconds.
_UNITS: dict[str, dict[str, float]] = {
    "length": {
        "mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0,
        "in": 0.0254, "ft": 0.3048, "yd": 0.9144, "mi": 1609.344,
    },
    "mass": {
        "mg": 0.001, "g": 1.0, "kg": 1000.0, "t": 1_000_000.0,
        "oz": 28.349523125, "lb": 453.59237,
    },
    "data": {
        "b": 1.0, "kb": 1024.0, "mb": 1024.0**2, "gb": 1024.0**3,
        "tb": 1024.0**4,
    },
    "time": {
        "s": 1.0, "min": 60.0, "h": 3600.0, "d": 86400.0, "wk": 604800.0,
    },
}


class Calculate(Tool):
    name = "calculate"
    description = (
        "Evaluate an arithmetic expression exactly, or convert between units. "
        "Use it instead of doing sums in your head. Supports + - * / // % **, "
        "sqrt/log/sin/cos/round/min/max, and units like '12 km to mi', "
        "'2.5 h to min', '5 GB to MB'."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        expression = str(arguments.get("expression") or "").strip()
        if not expression:
            return ToolResult(False, "", "expression is required")
        if len(expression) > 500:
            return ToolResult(False, "", "expression too long")

        conversion = _parse_conversion(expression)
        if conversion is not None:
            amount, source, target = conversion
            try:
                result = _convert(amount, source, target)
            except ValueError as exc:
                return ToolResult(False, "", str(exc))
            return ToolResult(
                True,
                json.dumps(
                    {
                        "expression": expression,
                        "result": result,
                        "formatted": f"{_trim(amount)} {source} = {_trim(result)} {target}",
                    },
                    ensure_ascii=False,
                ),
            )

        try:
            value = _evaluate(expression)
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        except ZeroDivisionError:
            return ToolResult(False, "", "division by zero")
        except OverflowError:
            return ToolResult(False, "", "result is too large")
        except SyntaxError:
            return ToolResult(False, "", f"could not parse '{expression}'")
        except (TypeError, RecursionError) as exc:
            return ToolResult(False, "", f"could not evaluate: {exc}")
        return ToolResult(
            True,
            json.dumps(
                {"expression": expression, "result": value, "formatted": _trim(value)},
                ensure_ascii=False,
                default=str,
            ),
        )


def _trim(value: Any) -> str:
    """Format a number for humans without losing precision or blowing up."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        # Arbitrary-precision ints must never go through float formatting:
        # `f"{2**10000:.10g}"` raises OverflowError.
        return str(value)
    if isinstance(value, float):
        if value != value:
            return "nan"
        if value in (float("inf"), float("-inf")):
            return "inf" if value > 0 else "-inf"
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return f"{value:.10g}"
    return str(value)


_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")


def _evaluate(expression: str) -> float:
    """Whitelisted AST evaluation — no `eval`, no attribute access, no names."""

    # `1,000` is a thousands separator, `max(3, 9)` is an argument list. Only
    # the former may lose its comma.
    expression = _THOUSANDS.sub("", expression)
    for source, target in {"^": "**", "×": "*", "÷": "/", "−": "-"}.items():
        expression = expression.replace(source, target)
    tree = ast.parse(expression, mode="eval")

    def walk(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise ValueError("only numbers are allowed")
        if isinstance(node, ast.BinOp):
            func = _BIN_OPS.get(type(node.op))
            if func is None:
                raise ValueError(f"unsupported operator: {type(node.op).__name__}")
            left = walk(node.left)
            right = walk(node.right)
            if isinstance(node.op, ast.Pow):
                # `2**2**64` would hang the process; cap the exponent instead.
                try:
                    if abs(float(right)) > 10000:
                        raise ValueError("exponent too large")
                except (TypeError, ValueError) as exc:
                    if "exponent too large" in str(exc):
                        raise
                    raise ValueError("exponent must be a number") from exc
            return func(left, right)
        if isinstance(node, ast.UnaryOp):
            func = _UNARY_OPS.get(type(node.op))
            if func is None:
                raise ValueError("unsupported unary operator")
            return func(walk(node.operand))
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS:
                raise ValueError("unsupported function")
            if node.keywords:
                raise ValueError("keyword arguments are not supported")
            return _SAFE_FUNCS[node.func.id](*[walk(arg) for arg in node.args])
        if isinstance(node, ast.Name):
            if node.id in _CONSTANTS:
                return _CONSTANTS[node.id]
            raise ValueError(f"unknown name: {node.id}")
        if isinstance(node, (ast.List, ast.Tuple)):
            return [walk(item) for item in node.elts]
        raise ValueError(f"unsupported expression: {type(node).__name__}")

    return walk(tree)


_CONVERSION_RE = re.compile(
    r"^\s*(-?[\d.]+)\s*([a-z]+)\s*(?:to|in|->|→)\s*([a-z]+)\s*$", re.IGNORECASE
)


def _parse_conversion(expression: str) -> tuple[float, str, str] | None:
    match = _CONVERSION_RE.match(expression)
    if not match:
        return None
    try:
        amount = float(match.group(1))
    except ValueError:
        return None
    # Keep the spelling the caller used for the reply, lower-case only for lookup.
    return amount, match.group(2), match.group(3)


def _convert(amount: float, source: str, target: str) -> float:
    source_key, target_key = source.lower(), target.lower()
    for group in _UNITS.values():
        if source_key in group and target_key in group:
            return amount * group[source_key] / group[target_key]
    raise ValueError(
        f"cannot convert {source} to {target}; "
        "units must be from the same family (length, mass, data, time)"
    )


# -------------------------------------------------------------- see data

class DataPeek(Tool):
    name = "data_peek"
    description = (
        "Look inside a local file without loading all of it: CSV/TSV columns "
        "and rows, JSON keys and shape, plain text head, file size. Paths are "
        "relative to the project, data or sandbox directory."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from pathlib import Path

        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return ToolResult(False, "", "path is required")
        try:
            limit = max(1, min(int(arguments.get("limit", 10)), _MAX_SAMPLE_ROWS))
        except (TypeError, ValueError):
            limit = 10

        path = _resolve_data_path(raw_path)
        if path is None:
            return ToolResult(False, "", f"path not allowed or not found: {raw_path}")
        try:
            size = path.stat().st_size
        except OSError as exc:
            return ToolResult(False, "", str(exc))
        if size > _MAX_DATA_BYTES:
            return ToolResult(
                False,
                "",
                f"file is {size // 1024} KB; data_peek reads up to "
                f"{_MAX_DATA_BYTES // 1024} KB. Use python_exec for anything bigger.",
            )

        suffix = path.suffix.lower()
        try:
            if suffix in {".csv", ".tsv"}:
                return ToolResult(True, _peek_table(path, suffix, limit))
            if suffix == ".json":
                return ToolResult(True, _peek_json(path, limit))
            if suffix == ".jsonl":
                return ToolResult(True, _peek_jsonl(path, limit))
            return ToolResult(True, _peek_text(path, limit))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ToolResult(False, "", f"could not read {path.name}: {exc}")


def _resolve_data_path(raw: str):
    """Resolve a caller path against the project root and the allowed roots.

    `data/x.csv` must mean `<project>/data/x.csv`, not `<root>/data/x.csv` for
    every root — joining blindly gives `data/data/x.csv` and silently fails.
    """
    from pathlib import Path

    from aya.tools.runtime import _ALLOWED_FILE_ROOTS, _PROJECT_ROOT

    roots = [root for root in _ALLOWED_FILE_ROOTS] + [Path("/sandbox")]

    def allowed(candidate: Path) -> bool:
        resolved = candidate.resolve()
        if not resolved.is_file():
            return False
        return any(
            resolved == root.resolve() or root.resolve() in resolved.parents
            for root in roots
        )

    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate.resolve() if allowed(candidate) else None

    # Relative: the project root first, so `data/...` and `aya/...` work as
    # written, then each root on its own for bare filenames like `notes.csv`.
    for base in [_PROJECT_ROOT, *roots]:
        try:
            resolved = (base / raw).resolve()
        except OSError:
            continue
        if allowed(resolved):
            return resolved
    return None


def _peek_table(path, suffix: str, limit: int) -> str:
    delimiter = "\t" if suffix == ".tsv" else ","
    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        header_line = handle.readline()
        if not header_line:
            return json.dumps({"path": path.name, "rows": 0, "note": "empty file"})
        header = [cell.strip() for cell in header_line.rstrip("\r\n").split(delimiter)]
        rows: list[list[str]] = []
        total = 0
        for line in handle:
            total += 1
            if len(rows) < limit:
                cells = line.rstrip("\r\n").split(delimiter)
                rows.append(cells[: len(header)])
    return json.dumps(
        {
            "path": path.name,
            "kind": "table",
            "columns": header,
            "column_count": len(header),
            "row_count": total,
            "sample_rows": rows,
            "truncated": total > limit,
        },
        ensure_ascii=False,
    )


def _peek_json(path, limit: int) -> str:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    if isinstance(data, dict):
        return json.dumps(
            {
                "path": path.name,
                "kind": "object",
                "keys": list(data)[:limit],
                "key_count": len(data),
                "sample": {key: _shorten(data[key]) for key in list(data)[:limit]},
            },
            ensure_ascii=False,
        )
    if isinstance(data, list):
        return json.dumps(
            {
                "path": path.name,
                "kind": "array",
                "length": len(data),
                "sample": [_shorten(item) for item in data[:limit]],
            },
            ensure_ascii=False,
        )
    return json.dumps({"path": path.name, "kind": "scalar", "value": data})


def _peek_jsonl(path, limit: int) -> str:
    records: list[Any] = []
    total = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            total += 1
            if len(records) < limit:
                try:
                    records.append(_shorten(json.loads(line)))
                except json.JSONDecodeError:
                    records.append(line.strip()[:200])
    return json.dumps(
        {
            "path": path.name,
            "kind": "jsonl",
            "record_count": total,
            "sample": records,
        },
        ensure_ascii=False,
    )


def _peek_text(path, limit: int) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        lines = [handle.readline().rstrip("\n") for _ in range(limit)]
    return json.dumps(
        {
            "path": path.name,
            "kind": "text",
            "size_bytes": path.stat().st_size,
            "head": lines,
        },
        ensure_ascii=False,
    )


def _shorten(value: Any, width: int = 120) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if not isinstance(value, str) else value[:width]
    if isinstance(value, list):
        return [_shorten(item, width // 2) for item in value[:5]]
    if isinstance(value, dict):
        return {key: _shorten(item, width // 2) for key, item in list(value.items())[:5]}
    return str(value)[:width]


BASE_TOOLS = (TimeNow, TimeSince, Calculate, DataPeek)


def register_base_tools(registry: Any) -> int:
    """Register the always-on base pack. Returns how many were added."""
    for tool_type in BASE_TOOLS:
        registry.register(tool_type())
    return len(BASE_TOOLS)


__all__ = [
    "BASE_TOOLS",
    "Calculate",
    "DataPeek",
    "TimeNow",
    "TimeSince",
    "register_base_tools",
]
