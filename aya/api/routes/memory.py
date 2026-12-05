"""Memory routes: diary, vector index, sleep, working memory, cache."""

from __future__ import annotations

import asyncio

from aya.api.shared import (
    Any,
    FastAPI,
    JSONResponse,
    Request,
    _DIARY_CACHE,
    _DIARY_CACHE_TTL,
    datetime,
    time,
    timezone,
)
def _entry_summary(entry) -> dict[str, Any]:
    return {
        "entry_id": entry.entry_id,
        "text": entry.text,
        "confidence": entry.confidence,
        "score": entry.score,
        "usageCount": entry.usage_count,
        "lastUsed": entry.last_used,
        "createdAt": entry.created_at,
        "updatedAt": entry.updated_at,
        "memoryType": entry.memory_type,
        "metadata": entry.metadata,
    }


def register(app: FastAPI) -> None:
    @app.get("/memory/diary")
    async def list_diary_entries(request: Request) -> Any:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return {"entries": []}
        entries = [_entry_summary(e) for e in engine.entries]
        return {"entries": entries}

    @app.post("/memory/diary")
    async def add_diary_entry(request: Request) -> JSONResponse:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return JSONResponse({"error": "Diary not available"}, status_code=503)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            return JSONResponse({"error": "text is required"}, status_code=400)
        title = str(body.get("title", "Memory")).strip() or "Memory"
        now = datetime.now(timezone.utc)
        formatted = (
            f"# Aya's Diary\n\n## {now:%Y-%m-%d}\n\n### {title}\n\n"
            f"*{now:%H:%M UTC}*\n\n{text}\n\n---"
        )
        source = str(body.get("source", "manual"))
        metadata = {
            key: body[key]
            for key in ("memoryType", "confidence", "pinned")
            if key in body
        }
        entry = await engine.add_async(formatted, source=source, **metadata)
        return JSONResponse({"entry": entry.to_dict()})

    @app.get("/memory/diary/search")
    async def search_diary_entries(request: Request) -> dict[str, Any]:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return {"results": []}
        query = str(request.query_params.get("q", "")).strip()
        if not query:
            return {"results": []}
        try:
            top_k = max(1, min(50, int(request.query_params.get("top_k", 5))))
        except ValueError:
            top_k = 5
        try:
            threshold = max(0.0, min(1.0, float(request.query_params.get("threshold", 0.35))))
        except ValueError:
            threshold = 0.35
        try:
            similarity_threshold = max(
                0.0,
                min(1.0, float(request.query_params.get("similarity_threshold", 0.62))),
            )
        except ValueError:
            similarity_threshold = 0.62
        memory_type = str(request.query_params.get("memory_type", "")).strip()
        results = await engine.retriever.search(
            query,
            top_k=top_k,
            threshold=threshold,
            similarity_threshold=similarity_threshold,
            memory_types=[memory_type] if memory_type else None,
        )
        return {
            "results": [
                {
                    "entry_id": r.entry.entry_id,
                    "text": r.entry.text,
                    "memoryType": r.entry.memory_type,
                    "similarity": r.similarity,
                    "confidence": r.confidence,
                    "final_score": r.final_score,
                    "rank": r.rank,
                }
                for r in results
            ]
        }

    @app.delete("/memory/diary/{entry_id}")
    async def delete_diary_entry(entry_id: str) -> JSONResponse:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return JSONResponse({"error": "Diary not available"}, status_code=503)
        deleted = await engine.delete_async(entry_id)
        if not deleted:
            return JSONResponse({"deleted": False, "error": "not found"}, status_code=404)
        return JSONResponse({"deleted": True, "entry_id": entry_id})

    @app.get("/memory/vector/status")
    async def vector_status() -> dict[str, Any]:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return {"error": "Diary not available"}
        return await engine.status()

    @app.post("/memory/vector/rebuild")
    async def rebuild_vector_index() -> dict[str, Any]:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return JSONResponse({"error": "Diary not available"}, status_code=503)
        _DIARY_CACHE.clear()
        return await engine.rebuild_index()

    @app.post("/memory/sleep")
    async def run_sleep_consolidation(request: Request) -> JSONResponse:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        if not engine:
            return JSONResponse({"error": "Diary not available"}, status_code=503)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw.strip():
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:  # noqa: BLE001
            body = {}

        consolidated = await engine.run_sleep()
        reason = str(body.get("reason") or "").strip()
        minutes = body.get("minutes")
        enter_sleep = bool(body.get("enter_sleep")) or minutes is not None or bool(reason)
        control = getattr(app.state, "telegram_control", None)
        sleep_until = 0.0
        if enter_sleep and control is not None:
            sleep_minutes = float(minutes) if minutes is not None else 480.0
            sleep_until = control.enter_sleep(sleep_minutes, reason=reason)
        entry_id = ""
        if enter_sleep or consolidated:
            now = datetime.now(timezone.utc)
            note = (
                f"Entered sleep mode ({reason or 'rest'}), consolidated {len(consolidated)} entries."
                if enter_sleep
                else f"Sleep consolidation merged/updated {len(consolidated)} entries."
            )
            formatted = (
                f"# Aya's Diary\n\n## {now:%Y-%m-%d}\n\n### Sleep\n\n"
                f"*{now:%H:%M UTC}*\n\n{note}\n\n---"
            )
            entry = await engine.add_async(formatted, source="sleep", memoryType="reflection")
            entry_id = entry.entry_id
        return JSONResponse(
            {
                "consolidated": [e.entry_id for e in consolidated],
                "count": len(consolidated),
                "sleeping": bool(control and control.is_sleeping()),
                "sleep_until": sleep_until,
                "entry_id": entry_id,
            }
        )

    @app.post("/memory/wake")
    async def wake_from_sleep(request: Request) -> JSONResponse:
        control = getattr(app.state, "telegram_control", None)
        info = control.wake() if control is not None else {"was_sleeping": False, "started_at": 0.0, "reason": ""}
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw.strip():
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:  # noqa: BLE001
            body = {}

        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            from aya.memory.diary import get_default_engine

            engine = get_default_engine()
        entry_id = ""
        if engine is not None and (info.get("was_sleeping") or body.get("force_diary")):
            now = datetime.now(timezone.utc)
            who = str(body.get("who") or "").strip()
            wake_text = str(body.get("text") or "").strip()
            detail = (
                f"Sleep interrupted by {who}: {wake_text[:160]}"
                if who and wake_text
                else f"Woke up ({body.get('reason') or 'sleep finished'})."
            )
            formatted = (
                f"# Aya's Diary\n\n## {now:%Y-%m-%d}\n\n### Woke Up\n\n"
                f"*{now:%H:%M UTC}*\n\n{detail}\n\n---"
            )
            entry = await engine.add_async(formatted, source="sleep", memoryType="episodic")
            entry_id = entry.entry_id
        return JSONResponse(
            {
                "ok": True,
                "was_sleeping": bool(info.get("was_sleeping")),
                "entry_id": entry_id,
            }
        )

    @app.get("/memory/working")
    async def get_working_memory() -> dict[str, Any]:
        from aya.core.working_memory import WorkingMemoryManager

        wm = WorkingMemoryManager.get_instance().get()
        return {
            "user_nickname": wm.user_nickname,
            "known_nicknames": wm.known_nicknames,
            "tasks": wm.tasks,
            "current_goals": wm.current_goals,
            "recent_context": wm.recent_context,
            "actions": wm.actions,
            "user_location": wm.user_location,
            "last_updated": wm.last_updated.replace(tzinfo=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
            if isinstance(wm.last_updated, datetime)
            else wm.last_updated,
        }

    @app.put("/memory/working")
    async def update_working_memory(request: Request) -> JSONResponse:
        from aya.core.working_memory import WorkingMemoryManager

        body = await request.json()
        wmm = WorkingMemoryManager.get_instance()
        allowed = {
            "user_nickname",
            "tasks",
            "current_goals",
            "recent_context",
            "actions",
            "known_nicknames",
        }
        updates = {k: v for k, v in body.items() if k in allowed}
        wmm.get().update(**updates)
        wm = wmm.get()
        return JSONResponse(
            {
                "user_nickname": wm.user_nickname,
                "known_nicknames": wm.known_nicknames,
                "tasks": wm.tasks,
                "current_goals": wm.current_goals,
                "recent_context": wm.recent_context,
                "actions": wm.actions,
                "user_location": wm.user_location,
                "last_updated": wm.last_updated.replace(tzinfo=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
                if isinstance(wm.last_updated, datetime)
                else wm.last_updated,
            }
        )

    @app.get("/memory/graph")
    async def memory_graph_data(request: Request) -> dict[str, Any]:
        graph = getattr(app.state, "memory_graph", None)
        if graph is None:
            return {"nodes": [], "edges": [], "facts": [], "stats": {}}
        try:
            limit = max(1, min(500, int(request.query_params.get("limit", 120))))
        except ValueError:
            limit = 120
        data = await asyncio.to_thread(graph.graph, limit=limit)
        data["stats"] = await asyncio.to_thread(graph.stats)
        return data

    @app.get("/memory/recall")
    async def memory_recall(request: Request) -> dict[str, Any]:
        graph = getattr(app.state, "memory_graph", None)
        query = str(request.query_params.get("q", "")).strip()
        if graph is None or not query:
            return {"results": []}
        try:
            limit = max(1, min(30, int(request.query_params.get("limit", 8))))
        except ValueError:
            limit = 8
        return {"results": await asyncio.to_thread(graph.recall, query, limit=limit)}

    @app.post("/memory/graph/rebuild")
    async def memory_graph_rebuild() -> dict[str, Any]:
        graph = getattr(app.state, "memory_graph", None)
        engine = getattr(app.state, "diary_engine", None)
        if graph is None:
            return JSONResponse({"error": "Memory graph unavailable"}, status_code=503)
        ingested = 0
        if engine is not None:
            ingested = await asyncio.to_thread(graph.ingest_entries, engine.entries)
        stats = await asyncio.to_thread(graph.consolidate)
        return {"ingested": ingested, **stats}

    @app.get("/memory/cache/stats")
    async def diary_cache_stats() -> dict[str, Any]:
        """Stats on the in-memory diary query cache."""
        now = time.time()
        total = len(_DIARY_CACHE)
        live = sum(
            1 for _, (_, ts) in _DIARY_CACHE.items() if now - ts < _DIARY_CACHE_TTL
        )
        return {
            "total_entries": total,
            "live_entries": live,
            "expired_entries": total - live,
            "ttl_seconds": _DIARY_CACHE_TTL,
        }

    @app.delete("/memory/cache")
    async def clear_diary_cache() -> dict[str, Any]:
        """Clear the diary query cache."""
        count = len(_DIARY_CACHE)
        _DIARY_CACHE.clear()
        return {"cleared": count}

    def _instant_target(request: Request) -> tuple[int, str, Any]:
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store
        from aya.tools.runtime import _resolve_telegram_target

        store = (
            getattr(app.state, "telegram_chat_store", None)
            or get_default_chat_store()
        )
        control = (
            getattr(app.state, "telegram_control", None)
            or get_default_control_store()
        )
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        target = str(request.query_params.get("target", "owner") or "owner").strip()
        chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
        return int(chat_id or 0), error, store

    @app.get("/memory/instant")
    async def get_instant_memory(request: Request) -> JSONResponse:
        """Last 60 Telegram turns rendered as a normal OpenAI chat template."""
        from aya.telegram_bridge import is_remote_telegram, remote_request_async

        if is_remote_telegram() and getattr(app.state, "telegram_chat_store", None) is None:
            target = str(request.query_params.get("target", "owner") or "owner").strip()
            save = str(request.query_params.get("save", "1") or "1").strip()
            status, data = await remote_request_async(
                "GET", "/internal/instant", params={"target": target, "save": save}
            )
            return JSONResponse(data, status_code=status)

        from aya.api.instant_memory import render_instant_memory

        chat_id, error, store = _instant_target(request)
        if error:
            return JSONResponse({"error": error}, status_code=404)
        save = (
            str(request.query_params.get("save", "1") or "1").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        data = render_instant_memory(
            store,
            chat_id,
            config_mgr=getattr(app.state, "config", None),
            save=save,
        )
        return JSONResponse(data)

    @app.delete("/memory/instant")
    async def delete_instant_memory(request: Request) -> JSONResponse:
        """Drop the saved instant-memory template for one chat."""
        from aya.telegram_bridge import is_remote_telegram, remote_request_async

        if is_remote_telegram() and getattr(app.state, "telegram_chat_store", None) is None:
            target = str(request.query_params.get("target", "owner") or "owner").strip()
            status, data = await remote_request_async(
                "DELETE", "/internal/instant", params={"target": target}
            )
            return JSONResponse(data, status_code=status)

        from aya.api.instant_memory import clear_instant_memory

        chat_id, error, _store = _instant_target(request)
        if error:
            return JSONResponse({"error": error}, status_code=404)
        return JSONResponse({"ok": clear_instant_memory(chat_id), "chat_id": chat_id})

    @app.get("/3d/graph")
    async def memory_graph_data() -> dict[str, Any]:
        engine = getattr(app.state, "diary_engine", None)
        if engine is None:
            return {"nodes": [], "edges": []}
        store = getattr(engine.index, "store", None)
        list_points = getattr(store, "list_points", None)
        if list_points is None:
            return {"nodes": [], "edges": []}
        try:
            points = await list_points(limit=120)
        except Exception:  # noqa: BLE001
            return {"nodes": [], "edges": []}
        from aya.memory.graph import build_graph

        return build_graph(points)

    @app.post("/memory/ask")
    async def memory_ask(request: Request) -> Any:
        body: dict[str, Any] = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:  # noqa: BLE001
            body = {}
        question = str(body.get("question") or "").strip()
        if not question:
            return {"error": "question is required"}
        engine = getattr(app.state, "diary_engine", None)
        client = getattr(app.state, "router_client", None)
        if engine is None or client is None:
            return JSONResponse({"error": "Memory QA is unavailable"}, status_code=503)
        try:
            results = await engine.query(
                question, top_k=8, threshold=0.0, similarity_threshold=0.0
            )
        except Exception:  # noqa: BLE001
            results = []
        if not results:
            try:
                from types import SimpleNamespace

                from aya.memory.diary.retriever import _tokens

                retriever = getattr(engine, "retriever", None)
                tokens = _tokens(question)
                scored = (
                    [
                        (retriever._lexical_score(tokens, entry.text), entry)
                        for entry in engine.entries
                    ]
                    if retriever is not None
                    else []
                )
                scored = [pair for pair in scored if pair[0] > 0.0]
                scored.sort(key=lambda pair: pair[0], reverse=True)
                results = [
                    SimpleNamespace(
                        entry=entry,
                        entry_id=entry.entry_id,
                        text=entry.text,
                        similarity=score,
                        final_score=score,
                    )
                    for score, entry in scored[:6]
                ]
            except Exception:  # noqa: BLE001
                results = []
        context = (
            "\n\n".join(
                f"[{r.entry.entry_id}] {r.entry.text[:600]}" for r in results
            )
            or "(No diary context available.)"
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "You are Aya. Answer the user's question using only the diary context "
                    "below. If the context does not contain the answer, say you don't know. "
                    "Be concise and plain."
                ),
            },
            {
                "role": "user",
                "content": f"Diary context:\n{context}\n\nQuestion: {question}",
            },
        ]
        try:
            result = await client.chat(messages=messages, max_tokens=500)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": f"model error: {exc}"}, status_code=502)
        if isinstance(result, dict) and result.get("error"):
            return JSONResponse(
                {"error": f"model error: {result['error']}"}, status_code=502
            )
        answer = str(
            result.get("choices", [{}])[0].get("message", {}).get("content", "")
        ).strip()
        return {
            "answer": answer or "No answer.",
            "sources": [r.entry.entry_id for r in results],
        }
