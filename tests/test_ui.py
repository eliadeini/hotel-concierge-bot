import pytest

from app.config import UIMode, settings
from app.models.conversation_log import ConversationLog
from app.models.hotel_region_tag import HotelRegionTag
from app.models.hotel_settings import AIEngineType, HotelSettings, PresentationMode
from app.security.crypto import encrypt_key
from app.ui import routes as ui_routes
from tests.conftest import FakeEngine


def add_hotel(db, hotel_id, tags=(), presentation_mode=PresentationMode.hotel_demo):
    hotel = HotelSettings(
        hotel_id=hotel_id,
        ai_engine=AIEngineType.openai,
        api_key_encrypted=encrypt_key("k"),
        presentation_mode=presentation_mode,
    )
    db.add(hotel)
    db.commit()
    for tag in tags:
        db.add(HotelRegionTag(hotel_settings_id=hotel.id, tag=tag))
    db.commit()
    return hotel


def patch_fake_engine(monkeypatch, found_in_kb=True):
    fake_engine = FakeEngine(found_in_kb=found_in_kb)
    monkeypatch.setattr(ui_routes.engine_factory, "get_engine", lambda hotel_id, db: fake_engine)
    return fake_engine


def test_demo_page_serves_html(client):
    response = client.get("/demo")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Hotel Demo" in response.text


def test_demo_page_links_to_about(client):
    response = client.get("/demo")
    assert '/about?lang=he' in response.text


def test_demo_page_has_favicon_and_logo(client):
    response = client.get("/demo")
    assert '/static/favicon.png' in response.text
    assert '/static/logo.png' in response.text


def test_nahariya_chatbot_page_serves_html(client):
    response = client.get("/chatbot/nahariya")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "חלון לצפון" in response.text
    assert 'lang="he"' in response.text
    # Not the hotel-lookalike look leaking through on the wrong route.
    assert "Hotel Demo" not in response.text


def test_nahariya_chatbot_page_lang_en(client):
    response = client.get("/chatbot/nahariya?lang=en")
    assert response.status_code == 200
    assert "Window to the North" in response.text
    assert 'lang="en"' in response.text
    assert "חלון לצפון" not in response.text


@pytest.mark.parametrize(
    "path, notice",
    [
        ("/demo", "השיחה נשמרת. אל תכתבו פרטים אישיים"),
        ("/chatbot/nahariya", "השיחה נשמרת. אל תכתבו פרטים אישיים"),
        ("/chatbot/nahariya?lang=en", "This chat is saved."),
    ],
)
def test_chat_pages_say_the_chat_is_saved(client, path, notice):
    page = client.get(path).text
    assert notice in page
    assert "__CHAT_NOTICE__" not in page


def test_nahariya_chatbot_page_links_to_about(client):
    response = client.get("/chatbot/nahariya")
    assert '/about?lang=he' in response.text


def test_nahariya_chatbot_page_has_favicon_and_logo(client):
    response = client.get("/chatbot/nahariya")
    assert '/static/favicon.png' in response.text
    assert '/static/logo.png' in response.text


def test_about_page_serves_html(client):
    response = client.get("/about")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_about_page_defaults_to_english(client):
    response = client.get("/about")
    assert 'lang="en"' in response.text


def test_about_page_lang_he(client):
    response = client.get("/about?lang=he")
    assert 'lang="he"' in response.text


def test_about_page_unrecognized_lang_falls_back_to_english(client):
    response = client.get("/about?lang=fr")
    assert response.status_code == 200
    assert 'lang="en"' in response.text


def test_about_page_has_favicon_and_logo(client):
    response = client.get("/about")
    assert '/static/favicon.png' in response.text
    assert '/static/logo.png' in response.text


@pytest.mark.parametrize("lang,label", [("he", "חזרה לאתר"), ("en", "Back to site")])
def test_about_page_has_close_button(client, lang, label):
    response = client.get(f"/about?lang={lang}")
    assert (
        f'<a class="close-button" href="/chatbot/nahariya?lang={lang}" aria-label="{label}"'
        in response.text
    )


def test_accessibility_page_serves_html(client):
    response = client.get("/accessibility")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "הצהרת נגישות" in response.text


def test_privacy_page_serves_html(client):
    response = client.get("/privacy")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "מדיניות פרטיות" in response.text


@pytest.mark.parametrize("path", ["/privacy", "/terms", "/accessibility"])
def test_hebrew_info_pages_read_right_to_left(client, path):
    assert '<html lang="he" dir="rtl">' in client.get(path).text


def test_terms_page_serves_html(client):
    response = client.get("/terms")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "תנאי שימוש" in response.text


def test_index_redirects_to_chatbot_in_website_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "ui_mode", UIMode.website)
    response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/chatbot/nahariya"


def test_index_redirects_to_demo_in_hotel_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "ui_mode", UIMode.hotel)
    response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/demo"


def test_demo_ask_happy_path(client, db, monkeypatch):
    add_hotel(db, ui_routes.DEMO_HOTEL_ID, tags=["nahariya"])
    fake_engine = patch_fake_engine(monkeypatch, found_in_kb=True)

    response = client.post("/demo/ask", json={"question": "Where should I eat?"})

    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "echo: Where should I eat?"
    assert body["found_in_kb"] is True
    assert isinstance(body["conversation_id"], int)
    assert len(fake_engine.calls) == 1
    # Merged multi-tag context, same as the real WhatsApp path — proves
    # gather_context() is actually being used, not a separate/simpler lookup.
    assert "## Region: nahariya" in fake_engine.calls[0]["context"]


def test_demo_ask_logs_conversation(client, db, monkeypatch):
    add_hotel(db, ui_routes.DEMO_HOTEL_ID, tags=["nahariya"])
    patch_fake_engine(monkeypatch, found_in_kb=False)

    client.post("/demo/ask", json={"question": "hi"})

    logs = db.query(ConversationLog).all()
    assert len(logs) == 1
    assert logs[0].hotel_id == ui_routes.DEMO_HOTEL_ID
    assert logs[0].question == "hi"
    assert logs[0].found_in_kb is False
    assert logs[0].ai_engine == "fake"


def test_demo_ask_never_leaks_raw_provider_response(client, db, monkeypatch):
    add_hotel(db, ui_routes.DEMO_HOTEL_ID, tags=["nahariya"])
    patch_fake_engine(monkeypatch)

    response = client.post("/demo/ask", json={"question": "hi"})

    assert "raw_provider_response" not in response.json()
    assert "must-never-leak" not in response.text


def test_demo_ask_hotel_not_seeded_returns_503(client):
    # No add_hotel() call — DEMO_HOTEL_ID doesn't exist in the (empty) test DB.
    response = client.post("/demo/ask", json={"question": "hi"})
    assert response.status_code == 503


def test_nahariya_chatbot_ask_happy_path(client, db, monkeypatch):
    add_hotel(
        db,
        ui_routes.NAHARIYA_GUIDE_HOTEL_ID,
        tags=["nahariya"],
        presentation_mode=PresentationMode.website,
    )
    fake_engine = patch_fake_engine(monkeypatch, found_in_kb=True)

    response = client.post("/chatbot/nahariya/ask", json={"question": "Where should I eat?"})

    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "echo: Where should I eat?"
    assert body["found_in_kb"] is True
    assert isinstance(body["conversation_id"], int)
    assert len(fake_engine.calls) == 1


def test_nahariya_chatbot_ask_uses_separate_tenant_from_demo(client, db, monkeypatch):
    # Only the hotel-demo tenant is seeded — the website tenant is
    # deliberately absent, proving the two ask endpoints don't secretly
    # share one tenant (the bug this split fixed).
    add_hotel(db, ui_routes.DEMO_HOTEL_ID, tags=["nahariya"])
    patch_fake_engine(monkeypatch)

    response = client.post("/chatbot/nahariya/ask", json={"question": "hi"})

    assert response.status_code == 503


def test_nahariya_chatbot_ask_not_seeded_returns_503(client):
    response = client.post("/chatbot/nahariya/ask", json={"question": "hi"})
    assert response.status_code == 503