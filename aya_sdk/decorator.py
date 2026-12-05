"""The ``@tool`` decorator and the script entrypoint contract.

A script's shape is fixed so Aya can run any of them the same way::

    # aya/skills/morning/tools/brief.py
    from aya_sdk import tool, aya

    @tool
    def morning_brief(args: dict) -> str:
        ...

    if __name__ == "__main__":
        from aya_sdk.decorator import main
        main()

Aya runs ``python brief.py --tool morning_brief --args '<json>'``. The script
prints exactly one JSON object on stdout::

    {"ok": true, "output": "..."}
    {"ok": false, "error": "..."}

Nothing else may go to stdout — stray prints corrupt the result. Use
``sys.stderr`` for logging; Aya keeps it in the tool result's error trail.
"""

from __future__ import annotations

import json
import sys
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

Handler = Callable[[dict[str, Any]], Any]


@dataclass
class ToolSpec:
    """Metadata Aya reads to advertise the tool without running it."""

    name: str
    description: str
    handler: Handler
    parameters: dict[str, str] = field(default_factory=dict)

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


_REGISTRY: dict[str, ToolSpec] = {}


def tool(
    _fn: Handler | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    parameters: dict[str, str] | None = None,
) -> Any:
    """Register a function as a tool. Usable bare or with arguments."""

    def wrap(fn: Handler) -> Handler:
        tool_name = name or fn.__name__
        spec = ToolSpec(
            name=tool_name,
            description=description or (fn.__doc__ or "").strip().split("\n")[0],
            handler=fn,
            parameters=parameters or {},
        )
        _REGISTRY[tool_name] = spec
        return fn

    if _fn is not None:
        return wrap(_fn)
    return wrap


def registered() -> dict[str, ToolSpec]:
    return dict(_REGISTRY)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write("\n")
    sys.stdout.flush()


def _parse_args(argv: list[str]) -> tuple[str, dict[str, Any]]:
    tool_name = ""
    raw = "{}"
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--tool" and index + 1 < len(argv):
            tool_name = argv[index + 1]
            index += 2
            continue
        if item == "--args" and index + 1 < len(argv):
            raw = argv[index + 1]
            index += 2
            continue
        if item == "--list":
            tool_name = "__list__"
        index += 1
    try:
        args = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        args = {}
    return tool_name, args if isinstance(args, dict) else {}


def main(argv: list[str] | None = None) -> int:
    """Entrypoint: dispatch one tool call and print one JSON object."""
    tool_name, args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    if tool_name == "__list__":
        _emit({"ok": True, "tools": [spec.schema() for spec in _REGISTRY.values()]})
        return 0
    if not tool_name:
        _emit(
            {
                "ok": False,
                "error": "no --tool given; available: " + ", ".join(sorted(_REGISTRY)),
            }
        )
        return 2
    spec = _REGISTRY.get(tool_name)
    if spec is None:
        _emit(
            {
                "ok": False,
                "error": f"unknown tool '{tool_name}'; available: "
                + ", ".join(sorted(_REGISTRY)),
            }
        )
        return 2
    try:
        result = spec.handler(args)
    except Exception as exc:  # noqa: BLE001 - the script must always answer
        traceback.print_exc(file=sys.stderr)
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1
    if isinstance(result, (dict, list)):
        _emit({"ok": True, "output": json.dumps(result, ensure_ascii=False)})
    else:
        _emit({"ok": True, "output": str(result)})
    return 0


__all__ = ["Handler", "ToolSpec", "main", "registered", "tool"]
