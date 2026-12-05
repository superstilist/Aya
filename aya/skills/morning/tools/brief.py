"""Morning brief — reference implementation of a script-backed skill tool.

Run standalone::

    python aya/skills/morning/tools/brief.py --list
    python aya/skills/morning/tools/brief.py --tool morning_brief --args '{}'

Aya injects ``AYA_SDK_URL``, ``AYA_SDK_TOKEN`` and ``AYA_SKILL_NAME``; the
manifest grants ``http.network``, ``diary.read`` and ``telegram.send``.
"""

from __future__ import annotations

import json

from aya_sdk import ToolError, aya, tool

WEATHER_URL = "https://wttr.in/?format=%l:+%C+%t"


@tool(
    description="Fetch the weather, one relevant diary note, and send a brief.",
    parameters={"chat_id": "Telegram chat id to send to (required)"},
)
def morning_brief(args: dict) -> str:
    chat_id = args.get("chat_id")
    if not chat_id:
        raise ToolError("chat_id is required")

    try:
        weather = aya.http.get(WEATHER_URL, timeout=10).strip()
    except Exception as exc:  # noqa: BLE001 - a missing forecast is not fatal
        weather = f"weather unavailable ({exc})"

    try:
        notes = aya.diary.search("plans today appointment", limit=1)
    except Exception:  # noqa: BLE001 - the brief still works without memory
        notes = []
    note = notes[0]["text"].strip().split("\n\n")[-1] if notes else ""
    if len(note) > 300:
        note = note[:300].rstrip() + "…"

    working = aya.working.read()
    goals = [str(item) for item in (working.get("current_goals") or [])][:3]

    lines = [weather or "weather unavailable"]
    if note:
        lines.append(note)
    if goals:
        lines.append("Today: " + "; ".join(goals))

    aya.telegram.send("\n".join(lines), chat_id=chat_id)
    return json.dumps({"sent": True, "lines": len(lines)})


if __name__ == "__main__":
    from aya_sdk.decorator import main

    raise SystemExit(main())
