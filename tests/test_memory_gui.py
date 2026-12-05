"""Tests for Aya JSON memory endpoints and the Gram-PCA graph projection."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aya.api.routes import memory
from aya.memory.graph import build_graph, gram_pca


class Entry:
    def __init__(self, entry_id: str, text: str) -> None:
        self.entry_id = entry_id
        self.text = text
        self.confidence = 0.5
        self.score = 0.0
        self.usage_count = 0
        self.last_used = 0.0
        self.created_at = 0.0
        self.updated_at = 0.0
        self.memory_type = "episodic"
        self.metadata: dict = {}


class Engine:
    def __init__(self) -> None:
        self.entries = [Entry("1", "hello world"), Entry("2", "second memory")]
        self.index = SimpleNamespace(store=SimpleNamespace(list_points=self._points))
        self.queries: list[tuple[str, int, float, float]] = []

    async def _points(self, limit: int = 200):
        return [
            {"entry_id": "1", "vector": [1.0, 0.0, 0.0], "payload": {"text": "hello", "memoryType": "fact"}},
            {"entry_id": "2", "vector": [0.0, 1.0, 0.0], "payload": {"text": "world", "memoryType": "reflection"}},
        ]

    async def query(self, question, top_k=5, threshold=0.0, similarity_threshold=0.0):
        self.queries.append((question, top_k, threshold, similarity_threshold))
        return [
            SimpleNamespace(
                entry=self.entries[0], similarity=0.9, confidence=0.5, final_score=0.9, rank=1
            )
        ]


class RouterClient:
    def __init__(self) -> None:
        self.messages: list = []

    async def chat(self, messages, **kwargs):
        self.messages.append(messages)
        return {"choices": [{"message": {"content": "Because the diary says so."}}]}


def _aya_app(engine: Engine, client: RouterClient) -> FastAPI:
    app = FastAPI()
    app.state.diary_engine = engine
    app.state.router_client = client
    app.state.model = "test-model"
    memory.register(app)
    return app


def test_gram_pca_projects_and_builds_graph() -> None:
    coordinates = gram_pca([[1.0, 0.0], [0.9, 0.1], [0.0, 1.0], [0.1, 0.9]])
    assert len(coordinates) == 4
    assert len(coordinates[0]) == 3
    graph = build_graph(
        [
            {"entry_id": "a", "vector": [1.0, 0.0], "payload": {"text": "alpha", "memoryType": "fact"}},
            {"entry_id": "b", "vector": [0.9, 0.1], "payload": {"text": "beta", "memoryType": "fact"}},
            {"entry_id": "c", "vector": [0.0, 1.0], "payload": {"text": "gamma", "memoryType": "reflection"}},
        ]
    )
    assert len(graph["nodes"]) == 3
    assert {node["id"] for node in graph["nodes"]} == {"a", "b", "c"}
    assert all(len(node["x"] if isinstance(node["x"], list) else [node["x"]]) >= 1 for node in graph["nodes"])
    assert graph["edges"]


def test_aya_memory_endpoints_are_json_only() -> None:
    engine = Engine()
    router = RouterClient()
    app = _aya_app(engine, router)
    client = TestClient(app)

    json_response = client.get("/memory/diary")
    assert json_response.status_code == 200
    assert json_response.headers["content-type"].startswith("application/json")
    assert [entry["entry_id"] for entry in json_response.json()["entries"]] == ["1", "2"]

    also_json = client.get("/memory/diary", headers={"Accept": "text/html"})
    assert also_json.status_code == 200
    assert also_json.headers["content-type"].startswith("application/json")

    graph_response = client.get("/3d/graph")
    assert graph_response.status_code == 200
    assert len(graph_response.json()["nodes"]) == 2

    answer_response = client.post("/memory/ask", json={"question": "what happened?"})
    assert answer_response.status_code == 200
    assert answer_response.json()["answer"] == "Because the diary says so."
    assert answer_response.json()["sources"] == ["1"]
    assert engine.queries == [("what happened?", 8, 0.0, 0.0)]
    assert router.messages
