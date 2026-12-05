---
name: morning
description: Brief the owner with the weather and the most relevant diary note.
provides:
  - morning_brief
capabilities:
  - http.network
  - diary.read
  - telegram.send
---

# Morning brief

One message, no questions. The owner is half asleep; a wall of text is worse
than three lines.

## What to gather

1. Current weather for the owner's location — one line, no forecast table.
2. The single most relevant diary note from the last few weeks. Search with a
   concrete query ("plans today", "appointment"), not a generic one.
3. Anything already in working memory that is due today.

## How to send it

`morning_brief` collects and sends in one call. Do not call it twice in a
turn, and do not also call `telegram_send` — the brief already sends.

If the brief fails, say so plainly and offer to send a shorter version. Do not
silently retry with different arguments.
