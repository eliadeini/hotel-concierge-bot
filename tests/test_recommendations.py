import json
from types import SimpleNamespace

import pytest

from app.api.chat import get_engine_factory, get_knowledge_source
from app.config import settings
from app.engines import factory as engine_factory
from app.engines.base import GuestRecommendation, parse_recommendations
from app.knowledge.markdown_source import MarkdownFileSource
from app.main import app
from app.models import Recommendation, RecommendationStatus, UserNote
from scripts.export_recommendations import main as export
from tests.conftest import ADMIN_HEADERS, FakeEngine, FakeKnowledgeSource
from tests.test_engines import make_claude_adapter, make_openai_adapter, mock_client

HEADERS = {"X-Admin-Token": "test-admin-token"}
CAFE = {"name": "קפה: הים", "category": "cafes", "details": "קפה מצוין מול הים.", "tags": ["קפה", "נוף"]}


class RecommendingEngine(FakeEngine):
    def __init__(self, out_of_scope=False):
        super().__init__()
        self.out_of_scope = out_of_scope
        self.notes = []

    def ask(self, *args, **kwargs):
        return super().ask(*args, **kwargs).model_copy(
            update={
                "guest_recommendations": [GuestRecommendation(**CAFE)],
                "out_of_scope": self.out_of_scope,
            }
        )

    def extract_recommendations(self, note, question, answer):
        self.notes.append((note, question, answer))
        return [GuestRecommendation(**CAFE)]


def chat(client, engine, question="We loved the cafe"):
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: lambda hotel_id, db: engine
    response = client.post(
        "/chat", headers=ADMIN_HEADERS, json={"hotel_id": "h1", "region": "nahariya", "question": question}
    )
    assert response.status_code == 200
    return response.json()


def test_chat_recommendation_is_stored_but_not_returned(client, db):
    body = chat(client, RecommendingEngine())
    row = db.query(Recommendation).one()
    assert (row.hotel_id, row.region, row.name) == ("h1", "nahariya", CAFE["name"])
    assert row.tags == CAFE["tags"]
    assert row.conversation_log_id == body["conversation_id"]
    assert row.user_note_id is None
    assert row.status == RecommendationStatus.new
    assert "guest_recommendations" not in body


def test_ordinary_and_out_of_scope_messages_store_nothing(client, db):
    chat(client, FakeEngine())
    chat(client, RecommendingEngine(out_of_scope=True))
    assert db.query(Recommendation).count() == 0


def test_note_recommendation_is_stored(client, db, monkeypatch):
    conversation_id = chat(client, FakeEngine(), "Where to eat?")["conversation_id"]
    engine = RecommendingEngine()
    monkeypatch.setattr(engine_factory, "get_engine", lambda hotel_id, db: engine)

    client.post("/notes", json={"conversation_id": conversation_id, "sentiment": "like"})
    assert engine.notes == []  # nothing to read, so no AI call

    client.post("/notes", json={"conversation_id": conversation_id, "message": "Try the cafe"})
    assert engine.notes == [("Try the cafe", "Where to eat?", "echo: Where to eat?")]
    row = db.query(Recommendation).one()
    assert row.note.message == "Try the cafe"
    assert row.conversation_log_id == conversation_id


@pytest.mark.parametrize("failure", ["limit", "engine"])
def test_note_is_kept_when_collecting_fails(client, db, monkeypatch, failure):
    conversation_id = chat(client, FakeEngine())["conversation_id"]
    engine = RecommendingEngine()
    if failure == "limit":
        monkeypatch.setattr(settings, "chat_global_per_day", 1)
    else:
        def fail(*args):
            raise RuntimeError("provider down")
        engine.extract_recommendations = fail
    monkeypatch.setattr(engine_factory, "get_engine", lambda hotel_id, db: engine)

    response = client.post(
        "/notes", json={"conversation_id": conversation_id, "message": "Try the cafe"}
    )
    assert response.status_code == 200
    assert engine.notes == []
    assert db.query(UserNote).count() == 1
    assert db.query(Recommendation).count() == 0


def test_admin_review(client, db):
    assert client.get("/admin/recommendations").status_code == 401
    assert client.post("/admin/recommendations/1/status", json={"status": "approved"}).status_code == 401
    chat(client, RecommendingEngine())

    [item] = client.get("/admin/recommendations?status=new", headers=HEADERS).json()
    assert item["guest_text"] == "We loved the cafe"
    assert item["source"] == "chat"

    url = f"/admin/recommendations/{item['id']}/status"
    assert client.post(url, json={"status": "nonsense"}, headers=HEADERS).status_code == 422
    response = client.post(url, json={"status": "approved"}, headers=HEADERS)
    assert response.json() == {"id": item["id"], "status": "approved"}
    assert client.get("/admin/recommendations?status=new", headers=HEADERS).json() == []
    assert client.post(
        "/admin/recommendations/999/status", json={"status": "approved"}, headers=HEADERS
    ).status_code == 404


def test_export_contains_only_approved(client, db, tmp_path):
    for _ in range(2):
        chat(client, RecommendingEngine())
    db.query(Recommendation).first().status = RecommendationStatus.approved
    db.commit()

    region = tmp_path / "nahariya"
    region.mkdir()
    export(["markdown", str(region / "guests.md")])
    context = MarkdownFileSource(tmp_path).get_context("h1", "nahariya", category="cafes")
    assert context.count(f"### {CAFE['name']}") == 1  # the bot's own loader reads it
    assert CAFE["details"] in context

    output = tmp_path / "guests.jsonl"
    export(["jsonl", str(output)])
    [line] = output.read_text(encoding="utf-8").splitlines()
    document = json.loads(line)
    assert CAFE["details"] in document["text"]
    assert document["metadata"]["category"] == "cafes"

    export(["jsonl", str(output), "--hotel-id", "another-hotel"])
    assert output.read_text(encoding="utf-8") == ""


def test_parse_skips_malformed_and_keeps_values_on_one_line():
    items = parse_recommendations({"guest_recommendations": [
        "text", {"category": "cafes"}, {"name": "  "},
        {"name": "A\n---\nB", "category": "invented", "details": "x\n---\ny"},
    ]})
    assert [(i.name, i.category, i.details) for i in items] == [("A --- B", "other", "x --- y")]
    assert parse_recommendations({}) == []
    assert parse_recommendations({"guest_recommendations": None}) == []


REPLY = {"text": "Thanks!", "found_in_kb": True, "guest_recommendations": [CAFE]}


def test_adapters_return_recommendations():
    openai = make_openai_adapter(json.dumps(REPLY))
    claude = make_claude_adapter([SimpleNamespace(type="tool_use", input=REPLY)])
    for adapter in (openai, claude):
        assert adapter.ask("sys", "ctx", "q").guest_recommendations[0].name == CAFE["name"]
        assert adapter.extract_recommendations("n", "q", "a")[0].name == CAFE["name"]


def test_openai_search_nudge_does_not_lose_recommendations():
    def response(data, id):
        text = SimpleNamespace(type="output_text", text=json.dumps(data))
        return SimpleNamespace(
            id=id, output=[SimpleNamespace(type="message", content=[text])], model_dump=dict
        )

    adapter = make_openai_adapter(None)
    client = mock_client(adapter)
    client.responses.create.side_effect = [
        response({**REPLY, "found_in_kb": False}, "1"),
        response({"text": "found", "found_in_kb": False, "guest_recommendations": []}, "2"),
    ]
    result = adapter.ask("sys", "ctx", "q")
    assert result.text == "found"
    assert len(result.guest_recommendations) == 1
