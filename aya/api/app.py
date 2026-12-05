"""FastAPI application factory for Aya (single native 9Router provider)."""

from __future__ import annotations

from contextlib import asynccontextmanager

from aya.api.shared import (
    ConfigManager,
    FastAPI,
    JSONResponse,
    Request,
    _DATA_DIR,
    LOGGER,
    asyncio,
    build_registry,
    json,
    load_tool_documentation,
    time,
)
from aya.api.prompt_helpers import _resolve_system_prompt
from aya.api.helpers import _background_loop
from aya.memory.diary import build_diary_engine, configure_default_engine
from aya.memory.entities import get_default_memory_graph
from aya.model_router import ModelRouter, configure_model_router
from aya.router_client import RouterClient, configure_router_client, get_router_settings
from aya.telegram_bridge import is_remote_telegram

from aya.api.routes import (
    fallback,
    harness,
    inference,
    memory,
    router_proxy,
    sdk,
    settings,
    system,
    voice,
)


async def _sync_diary_index(engine) -> None:
    try:
        indexed = await engine.sync_index()
        if indexed:
            LOGGER.info("Diary vector index synced (%d entries)", indexed)
    except Exception as exc:  # noqa: BLE001 - startup must not crash
        LOGGER.warning("Diary vector index sync failed: %s", exc)


def _sync_memory_graph(engine) -> None:
    graph = getattr(engine, "memory_graph", None)
    if graph is None:
        return
    try:
        stats = graph.ingest_entries(engine.entries)
        LOGGER.info("Memory graph indexed %d facts/entities", stats)
    except Exception as exc:  # noqa: BLE001 - startup must not crash
        LOGGER.warning("Memory graph sync failed: %s", exc)


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        engine = getattr(application.state, "diary_engine", None)
        if engine is not None:
            await engine.initialize()
            _sync_memory_graph(engine)
            application.state.diary_sync_task = asyncio.create_task(
                _sync_diary_index(engine)
            )
        application.state.last_activity = time.time()
        application.state.last_proactive = 0.0
        application.state.last_diary_consolidation = 0.0
        application.state.last_memory_flush = time.time()
        application.state.proactive_messages = []
        application.state._background_task = asyncio.create_task(
            _background_loop(application)
        )
        from aya.harness_client import close_harness_client, startup_check
        from aya.harness_permissions import (
            PermissionBroker,
            configure_permission_broker,
        )

        # One broker per process: the callback route, the dashboard route and
        # the Telegram dialogue all resolve permissions through it.
        application.state.permission_broker = PermissionBroker()
        configure_permission_broker(application.state.permission_broker)

        await startup_check()
        try:
            yield
        finally:
            configure_permission_broker(None)
            for name in ("_background_task", "diary_sync_task"):
                task = getattr(application.state, name, None)
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
            if engine is not None:
                await engine.close()
            router = getattr(application.state, "router_client", None)
            if router is not None:
                await router.close()
            await close_harness_client()
            from aya.tools.runtime import configure_telegram_outbox

            configure_telegram_outbox(None)

    app = FastAPI(title="Aya", version="0.2.0", lifespan=lifespan)

    @app.exception_handler(json.JSONDecodeError)
    async def _json_decode_handler(
        request: Request, exc: json.JSONDecodeError
    ) -> JSONResponse:
        return JSONResponse({"error": f"Invalid JSON body: {exc}"}, status_code=400)

    config_mgr = ConfigManager()
    app.state.config = config_mgr
    app.state.started_at = time.time()
    app.state.telegram_proactive_available = is_remote_telegram()
    app.state.proactive_messages = []
    if is_remote_telegram():
        app.state.telegram_chat_store = None
        app.state.telegram_control = None
    else:
        try:
            from aya.telegram.chat_store import get_default_chat_store
            from aya.telegram.control import get_default_control_store

            app.state.telegram_chat_store = get_default_chat_store()
            app.state.telegram_control = get_default_control_store(config_mgr)
        except ImportError:
            app.state.telegram_chat_store = None
            app.state.telegram_control = None
    from aya.tools.runtime import configure_telegram_outbox

    configure_telegram_outbox(lambda item: app.state.proactive_messages.append(item))

    router = RouterClient(get_router_settings())
    app.state.router_client = router
    app.state.model = router.model
    configure_router_client(router)
    model_router = ModelRouter(
        router.settings, config_mgr.get_nested("models", default={}) or {}
    )
    app.state.model_router = model_router
    configure_model_router(model_router)

    app.state.system_prompt = _resolve_system_prompt(config_mgr)
    app.state.tool_registry = build_registry()
    app.state.tool_documentation = load_tool_documentation()

    diary_engine = build_diary_engine(
        config_mgr,
        diary_dir=_DATA_DIR / "diary",
    )
    memory_graph = get_default_memory_graph()
    diary_engine.memory_graph = memory_graph
    app.state.diary_engine = diary_engine
    app.state.memory_graph = memory_graph
    configure_default_engine(diary_engine)

    system.register(app)
    inference.register(app)
    settings.register(app)
    memory.register(app)
    router_proxy.register(app)
    harness.register(app)
    sdk.register(app)
    voice.register(app)
    fallback.register(app)

    return app
