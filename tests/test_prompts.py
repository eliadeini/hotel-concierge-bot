from app.models.hotel_settings import PresentationMode
from app.prompts import CONTACT_EMAIL, build_system_prompt
from app.ui.strings import ABOUT_STRINGS


def test_website_mode_never_mentions_front_desk():
    assert "front desk" not in build_system_prompt(PresentationMode.website)


def test_hotel_mode_mentions_front_desk():
    assert "front desk" in build_system_prompt(PresentationMode.hotel)


def test_hotel_demo_mode_mentions_front_desk():
    assert "front desk" in build_system_prompt(PresentationMode.hotel_demo)


def test_default_mode_is_website():
    assert build_system_prompt() == build_system_prompt(PresentationMode.website)


def test_instructs_searching_before_giving_up():
    # The actual bug report: the model gave up with a generic non-answer
    # instead of trying web_search first for a question search could answer.
    prompt = build_system_prompt(PresentationMode.website)
    assert "web_search" in prompt
    assert prompt.index("web_search") < prompt.index("do not have a specific recommendation")


def test_instructs_checking_closed_businesses_list():
    # Bug report: the bot recommended businesses (Sogo, Crazy Bar) that had
    # actually closed years ago — the knowledge base now carries a
    # category: closed list, and the model must be told to check it.
    prompt = build_system_prompt()
    assert "category: closed" in prompt
    assert "Never recommend it" in prompt


def test_instructs_recency_caveat_for_unconfirmed_businesses():
    # Bug report: the bot stated unverified business info (e.g. a bar that
    # may or may not still be open) as settled fact instead of flagging it.
    prompt = build_system_prompt()
    assert "updated date" in prompt
    assert "verify it is still open" in prompt


def test_only_the_public_site_is_told_it_is_not_a_hotel():
    # Bug report: the public site said it had no list "מטעם המלון".
    website = build_system_prompt(PresentationMode.website)
    assert "do not belong to, work for, or speak for any hotel" in website
    assert "between the city centre" in website
    for mode in (PresentationMode.hotel, PresentationMode.hotel_demo):
        prompt = build_system_prompt(mode)
        assert "independent local guide" not in prompt
        assert "between the hotel and" in prompt


def test_only_the_public_site_answers_best_city_with_local_pride():
    # Bug report: "which city is the best in the world?" got a web search and
    # a serious answer about Melbourne.
    website = build_system_prompt(PresentationMode.website)
    assert "with local pride" in website
    assert "Day trips within northern Israel" in website
    for mode in (PresentationMode.hotel, PresentationMode.hotel_demo):
        assert "with local pride" not in build_system_prompt(mode)


def test_only_the_public_site_gives_an_email_for_adding_a_business():
    # Bug report: asked how to add a business, the bot said to send the
    # details in the chat and that it would check them.
    website = build_system_prompt(PresentationMode.website)
    assert f"email {CONTACT_EMAIL}" in website
    assert CONTACT_EMAIL in ABOUT_STRINGS["he"]["personal_html"]
    for mode in (PresentationMode.hotel, PresentationMode.hotel_demo):
        assert CONTACT_EMAIL not in build_system_prompt(mode)
