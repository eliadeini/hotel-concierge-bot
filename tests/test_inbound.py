import pytest

from app.messaging import inbound
from app.models.hotel_region_tag import HotelRegionTag
from app.models.hotel_settings import AIEngineType, HotelSettings, PresentationMode
from app.security.crypto import encrypt_key
from tests.conftest import FakeKnowledgeSource


def add_hotel(db, hotel_id, presentation_mode=PresentationMode.hotel, tags=("nahariya",)):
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


def test_neutralize_landmarks_strips_h34_variants():
    text = "מסעדה כ-2 דקות הליכה ממלון H34 וגם ליד H34 עצמו."
    result = inbound._neutralize_landmarks(text)
    assert "H34" not in result
    assert "מלון H34" not in result


def test_gather_context_neutralizes_for_website_mode(db, monkeypatch):
    hotel = add_hotel(db, "test-website-hotel", presentation_mode=PresentationMode.website)
    monkeypatch.setattr(
        inbound, "_markdown_source", FakeKnowledgeSource(context="כ-2 דקות הליכה ממלון H34")
    )

    _, context = inbound.gather_context(hotel)

    assert "H34" not in context


def test_gather_context_leaves_hotel_mode_untouched(db, monkeypatch):
    hotel = add_hotel(db, "test-hotel-hotel", presentation_mode=PresentationMode.hotel)
    monkeypatch.setattr(
        inbound, "_markdown_source", FakeKnowledgeSource(context="כ-2 דקות הליכה ממלון H34")
    )

    _, context = inbound.gather_context(hotel)

    assert "ממלון H34" in context


def test_gather_context_leaves_hotel_demo_mode_untouched(db, monkeypatch):
    hotel = add_hotel(db, "test-hotel-demo-hotel", presentation_mode=PresentationMode.hotel_demo)
    monkeypatch.setattr(
        inbound, "_markdown_source", FakeKnowledgeSource(context="כ-2 דקות הליכה ממלון H34")
    )

    _, context = inbound.gather_context(hotel)

    assert "ממלון H34" in context


HOTELS_CONTEXT = (
    "### סושי\ncategory: restaurants | region: נהריה\nכ-2 דקות ממלון H34\n\n"
    "### H34 (מלון בוטיק)\ncategory: hotels | region: נהריה\nמלון H34 מול הים\n\n"
    "### Sea Life\ncategory: hotels | region: נהריה\nמלון ספא\n\n"
    "### ארומה\ncategory: cafes | region: נהריה\nבית קפה"
)


def test_public_site_lists_hotels_by_their_real_names(db, monkeypatch):
    hotel = add_hotel(db, "public", presentation_mode=PresentationMode.website)
    monkeypatch.setattr(inbound, "_markdown_source", FakeKnowledgeSource(context=HOTELS_CONTEXT))

    _, context = inbound.gather_context(hotel)

    assert "מלון H34 מול הים" in context and "Sea Life" in context
    assert "כ-2 דקות ממרכז העיר" in context


@pytest.mark.parametrize("mode", [PresentationMode.hotel, PresentationMode.hotel_demo])
def test_hotel_bot_never_sees_other_hotels(db, monkeypatch, mode):
    hotel = add_hotel(db, "some-hotel", presentation_mode=mode)
    monkeypatch.setattr(inbound, "_markdown_source", FakeKnowledgeSource(context=HOTELS_CONTEXT))

    _, context = inbound.gather_context(hotel)

    assert "category: hotels" not in context and "Sea Life" not in context
    assert "ממלון H34" in context and "ארומה" in context
