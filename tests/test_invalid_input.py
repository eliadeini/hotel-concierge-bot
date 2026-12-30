"""Input that no real page sends must get a clean refusal, never a 500."""

import pytest

from app.models.user_note import UserNote
from tests.conftest import ADMIN_HEADERS

JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("path", ["/demo/ask", "/chatbot/nahariya/ask", "/chatbot/a/b/ask"])
def test_question_with_broken_character(client, path):
    response = client.post(path, content=rb'{"question": "\ud800"}', headers=JSON)
    assert response.status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        rb'{"conversation_id": 1, "message": "\ud800"}',
        b'{"conversation_id": NaN, "sentiment": "like"}',
        b'{"conversation_id": 0, "sentiment": "like"}',
        b'{"conversation_id": 9223372036854775808, "sentiment": "like"}',
        b'{"conversation_id": 1' + b"0" * 5000 + b', "sentiment": "like"}',
    ],
    ids=["broken-character", "nan", "zero", "too-big", "5000-digits"],
)
def test_note_with_odd_input(client, db, body):
    response = client.post("/notes", content=body, headers=JSON)
    # 400 when the JSON itself can't be read, as with the 5000 digits.
    assert response.status_code in (400, 422)
    assert db.query(UserNote).count() == 0


def test_largest_storable_id_is_just_unknown(client):
    response = client.post("/notes", json={"conversation_id": 2**63 - 1, "sentiment": "like"})
    assert response.status_code == 404


def test_error_names_the_field_but_not_the_input(client):
    response = client.post(
        "/admin/hotels",
        headers=ADMIN_HEADERS,
        json={"hotel_id": "h1", "ai_engine": "unknown", "api_key": ["sk-secret"]},
    )
    assert response.status_code == 422
    assert ["body", "api_key"] in [error["loc"] for error in response.json()["detail"]]
    assert "sk-secret" not in response.text
