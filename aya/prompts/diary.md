# Aya's Diary

Persistent Markdown memory indexed in Qdrant. This is where things that should
outlive the conversation live.

## Tools
- `diary_create_write` — add a memory (optional `title`).
- `diary_read` / `diary_search_similar` — find what you already know.
- `diary_edit_write` — correct or extend an entry.
- `diary_delete` — remove one (confirm the exact id in a separate message first).

## What belongs here
- Durable facts, preferences, decisions, ongoing projects, promises.
- Reflections worth recalling later.
- A note when a real conversation or call ended and something mattered in it.

## What does not
- Ordinary chat, greetings, or filler. That already lives in the conversation
  window; duplicating it drowns the useful entries.
- Anything you only guess at. If you are unsure it is true, do not write it.

Only claim something is saved after the tool returns success.
