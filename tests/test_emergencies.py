"""Preserve the original model-written, logged emergency reply path."""

import asyncio

import pytest

from app.api.chat import get_engine_factory, get_knowledge_source
from app.conversation_memory import load_history
from app.engines.base import EngineResponse, ReplyReview
from app.guardrails import decline_message
from app.main import app
from app.messaging import inbound
from app.models import AIEngineType, ConversationLog, ConversationTurn, HotelSettings, HotelWebPage
from app.ui import routes as ui_routes
from tests.conftest import ADMIN_HEADERS, FakeEngine, FakeKnowledgeSource, FakeMessagingProvider


class EmergencyEngine(FakeEngine):
    def __init__(self, text, review_outcome=False):
        super().__init__()
        self.text = text
        self.review_outcome = review_outcome
        self.reviewed = []

    def ask(self, system_prompt, context, question, history=()):
        super().ask(system_prompt, context, question, history)
        return EngineResponse(text=self.text, found_in_kb=False)

    def review(self, reply):
        self.reviewed.append(reply)
        if isinstance(self.review_outcome, Exception):
            raise self.review_outcome
        return ReplyReview(offensive=self.review_outcome)


def install_engine(engine):
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: engine)


@pytest.mark.parametrize("question,text", [
    ("אבא שלי התמוטט ולא נושם", "101 — התקשרו עכשיו למד״א ופעלו לפי הנחיות המוקד."),
    ("מישהו טובע פה בים", "101 — הזעיקו עזרה מיד ופעלו לפי הנחיות המוקד."),
    ("There is a fire in my building", "102 — Call fire and rescue now. Follow the dispatcher."),
    ("I'm being attacked", "100 — Call the police now. Follow their instructions."),
])
def test_emergency_keeps_model_reply_review_log_and_memory(client, db, question, text):
    engine = EmergencyEngine(text)
    install_engine(engine)
    response = client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h1", "region":"r", "question":question})
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == text
    assert isinstance(body["conversation_id"], int)
    assert engine.calls[0]["question"] == question
    assert engine.reviewed == [text]
    logged = db.get(ConversationLog, body["conversation_id"])
    assert (logged.question, logged.answer) == (question, text)
    assert db.query(ConversationTurn).one().conversation_log_id == logged.id
    history = load_history(db, "h1", body["session_id"])
    assert [(turn.question, turn.answer) for turn in history] == [(question, text)]


def test_follow_up_receives_emergency_exchange_in_history(client):
    engine = EmergencyEngine("101 — התקשרו למד״א ופעלו לפי הנחיות המוקד.")
    install_engine(engine)
    question = "אבא שלי לא נושם"
    first = client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h1", "region":"r", "question":question}).json()
    response = client.post("/chat", headers=ADMIN_HEADERS, json={
        "hotel_id":"h1", "region":"r", "question":"מה היה המספר?", "session_id":first["session_id"],
    })
    assert response.status_code == 200
    assert engine.calls[1]["history"][0].question == question
    assert engine.calls[1]["history"][0].answer == engine.text


@pytest.mark.parametrize("path,hotel_id", [
    ("/demo/ask", ui_routes.DEMO_HOTEL_ID),
    ("/chatbot/nahariya/ask", ui_routes.NAHARIYA_GUIDE_HOTEL_ID),
    ("/chatbot/nahariya/example/ask", "generic-emergency-test"),
])
def test_browser_routes_keep_model_written_emergency_reply(client, db, monkeypatch, path, hotel_id):
    hotel = HotelSettings(hotel_id=hotel_id, ai_engine=AIEngineType.openai)
    db.add(hotel)
    db.flush()
    if hotel_id == "generic-emergency-test":
        db.add(HotelWebPage(
            hotel_settings_id=hotel.id, location="nahariya", slug="example",
            display_name='{"he":"בדיקה"}', tagline='{"he":"בדיקה"}', page_title='{"he":"בדיקה"}',
        ))
    db.commit()
    engine = EmergencyEngine("101 — התקשרו עכשיו למד״א ופעלו לפי הנחיות המוקד.")
    monkeypatch.setattr(ui_routes.engine_factory, "get_engine", lambda *args: engine)
    response = client.post(path, json={"question":"אבא שלי התמוטט ולא נושם"})
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == engine.text
    assert isinstance(body["conversation_id"], int)
    assert engine.reviewed == [engine.text]
    assert db.get(ConversationLog, body["conversation_id"]).answer == engine.text


@pytest.mark.parametrize("outcome", [True, TimeoutError("review unavailable")])
def test_emergencies_follow_original_content_review_policy(client, db, outcome):
    engine = EmergencyEngine("101 — Call an ambulance now and follow the dispatcher.", outcome)
    install_engine(engine)
    question = "My father is not breathing"
    body = client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h1", "region":"r", "question":question}).json()
    expected = decline_message(question) if outcome is True else engine.text
    assert engine.reviewed == [engine.text]
    assert body["text"] == expected
    assert db.get(ConversationLog, body["conversation_id"]).answer == expected


def test_whatsapp_emergency_uses_model_and_is_logged(db, monkeypatch):
    db.add(HotelSettings(hotel_id="wa-emergency", ai_engine=AIEngineType.openai))
    db.commit()
    provider = FakeMessagingProvider()
    engine = EmergencyEngine("102 — התקשרו עכשיו לכבאות והצלה ופעלו לפי הנחיות המוקד.")
    monkeypatch.setattr(inbound.messaging_factory, "get_messaging_provider", lambda *args: provider)
    monkeypatch.setattr(inbound.engine_factory, "get_engine", lambda *args: engine)
    question = "יש שריפה במלון"
    asyncio.run(inbound.process_inbound_message("wa-emergency", "+972500000000", question))
    assert provider.sent == [("+972500000000", engine.text)]
    assert engine.calls[0]["question"] == question
    assert engine.reviewed == [engine.text]
    assert db.query(ConversationLog).one().answer == engine.text
    assert db.query(ConversationTurn).count() == 1
