import json
import logging
import re
from collections.abc import Sequence
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.auth import require_admin
from app.ai_limits import ChatLimitExceeded, limit_message, reserve_chat, web_visitor_key
from app.conversation_memory import load_history, remember_turn
from app.db import get_db
from app.engines import factory
from app.engines.base import AIEngine, ChatTurn, EngineResponse
from app.engines.factory import UnknownHotelError
from app.guardrails import MAX_QUESTION_LENGTH, guard_reply, is_hebrew, review_reply
from app.knowledge.base import KnowledgeSource
from app.knowledge.hotel_skill import read_hotel_skill
from app.knowledge.markdown_source import MarkdownFileSource
from app.messaging import factory as messaging_factory
from app.messaging.flow import HELP_QUESTION
from app.messaging.templates import DEFAULT_GREETING
from app.models.conversation_log import ConversationLog
from app.models.guest_session import GuestFlowState, GuestSession
from app.models.hotel_settings import AIEngineType, HotelSettings, PresentationMode
from app.models.hotel_web_page import SUPPORTED_LANGUAGES, HotelWebPage
from app.models.user_note import UserNote, UserNoteStatus
from app.prompts import build_system_prompt
from app.recommendations import store_recommendations
from app.security.crypto import encrypt_key


logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)

router = APIRouter()

_markdown_source = MarkdownFileSource()


def get_knowledge_source() -> KnowledgeSource:
    return _markdown_source


def get_engine_factory():
    return factory.get_engine


class ChatRequest(BaseModel):
    hotel_id: str = Field(min_length=1)
    region: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)
    # From a previous ChatResponse, to continue that conversation; omit to
    # start a new one.
    session_id: UUID | None = None


class ChatResponse(BaseModel):
    # Deliberately excludes raw_provider_response — that field is internal
    # debug data and must never reach clients.
    text: str
    found_in_kb: bool
    # Lets the caller submit a UserNote (like/dislike/free-text) against
    # this specific exchange later — see app/user_notes.py.
    conversation_id: int
    # Send back with the next question to continue the conversation — see
    # app/conversation_memory.py.
    session_id: UUID


# --- Closed-business safety net (backs up system-prompt rule 9) -----------
#
# Matches one MarkdownFileSource._format_entry()-rendered entry's heading +
# details line: "### {name}\n{category: closed | region: ... | ...}".
_CLOSED_ENTRY_RE = re.compile(
    r"^### (?P<name>.+?)\n[^\n]*\bcategory:\s*closed\b", re.MULTILINE | re.IGNORECASE
)


def _name_variants(name: str) -> list[str]:
    """"Sogo (Kosher Bistro Bar)" pairs a proper name with a parenthetical
    description — a reply is far more likely to say just "Sogo" than repeat
    the whole parenthetical, so both the full name and the part before any
    " (" are checked. " / " separates spellings of one name, as in
    "קרלטון / Carlton (מלון)"."""
    base, sep, _ = name.partition(" (")
    names = [part.strip() for part in base.split(" / ") if part.strip()]
    return [name, *names] if sep or len(names) > 1 else [name]


def _name_start(variant: str) -> str:
    """Hebrew attaches words such as "in" and "and" to the name: בקרלטון."""
    return r"\b[ובהלמשכ]{0,3}" if is_hebrew(variant[:1]) else r"\b"


def _closed_business_patterns(context: str) -> list[tuple[str, re.Pattern]]:
    """(display_name, compiled whole-word pattern) pairs for every
    category:closed entry present in `context` — exactly the knowledge-base
    text the model was shown, so this stays correct without duplicating
    gather_context()'s region-merge/landmark-scrub logic."""
    found: list[tuple[str, str]] = []
    for match in _CLOSED_ENTRY_RE.finditer(context):
        name = match.group("name").strip()
        for variant in _name_variants(name):
            found.append((name, variant))
    found.sort(key=lambda item: len(item[1]), reverse=True)
    return [
        (name, re.compile(_name_start(variant) + re.escape(variant) + r"\b", re.IGNORECASE))
        for name, variant in found
    ]


def _find_closed_mention(text: str, patterns: list[tuple[str, re.Pattern]]) -> str | None:
    for name, pattern in patterns:
        if pattern.search(text):
            return name
    return None


# "It has closed", but not "closed on Saturdays", "not closed" or "סגור בשבת".
_SAYS_CLOSED_RE = re.compile(
    r"(?<!לא )\bנסגר(?:ה|ו)?\b(?! (?:בשעה|בשבת|ב-?\d))|\b(?:לא|אינו|אינה) (?:פעיל|פועל|קיי)"
    r"|\b(?:has|have) (?:since |now |permanently )?closed\b(?! (?:on|at|for)\b)"
    r"|\bclosed down\b|\bpermanently closed\b|\bno longer (?:open|operat|in business|exist)",
    re.IGNORECASE,
)


def _without_closure_answers(
    text: str, asked: str, patterns: list[tuple[str, re.Pattern]]
) -> str:
    """`text` without the sentences that tell the guest that a place they
    asked about has closed: the only mentions of a closed place that are
    allowed. A sentence that also names another closed place stays in."""
    asked_names = {name for name, pattern in patterns if pattern.search(asked)}
    if not asked_names:
        return text

    def is_allowed(sentence: str) -> bool:
        named = {name for name, pattern in patterns if pattern.search(sentence)}
        return bool(named) and named <= asked_names and bool(_SAYS_CLOSED_RE.search(sentence))

    return " ".join(s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if not is_allowed(s))


_WHITESPACE_RUN_RE = re.compile(r"[ \t]{2,}")


def _redact_closed_mentions(text: str, patterns: list[tuple[str, re.Pattern]]) -> str:
    """Absolute last resort — an em dash reads as an intentional elision in
    most languages without needing guest-language detection."""
    for _, pattern in patterns:
        text = pattern.sub("—", text)
    return _WHITESPACE_RUN_RE.sub(" ", text)


_CLOSED_BUSINESS_CORRECTION = (
    "\n\n<deterministic_correction>\n"
    'Your draft reply violated rule 9: it named "{name}", which the knowledge '
    'base explicitly marks as closed. Write your complete reply again from '
    'scratch without mentioning "{name}" anywhere — if another place '
    "genuinely fits what the guest asked, recommend that instead; otherwise "
    "simply leave it out and answer per rule 3 as normal. The one exception: "
    'if the guest asked about "{name}", say in one plain sentence that to the '
    "best of your knowledge it has closed. Do not refer to "
    "this correction, or to a previous answer having been changed, anywhere "
    "in your reply. This instruction is in English, but your reply itself "
    "must still be in the same language as the guest's original question "
    "(per rule 1).\n"
    "</deterministic_correction>"
)


def _guard_against_closed_business(
    engine,
    system_prompt: str,
    context: str,
    question: str,
    result: EngineResponse,
    hotel_id: str,
    history: Sequence[ChatTurn] = (),
) -> EngineResponse:
    """Deterministic safety net behind system-prompt rule 9: the prompt asks
    the model to never recommend a business the knowledge base marks
    `category: closed`, but it doesn't always comply (confirmed: a guest
    asking for a meat restaurant in Nahariya was once pointed to "Crazy
    Bar", which closed.md explicitly forbids). Re-checks the model's draft
    against every closed-business name actually present in `context` and,
    if one leaked through, retries once with an explicit correction before
    falling back to redaction. Telling a guest who asked about the place that
    it has closed is not a leak."""
    patterns = _closed_business_patterns(context)
    if not patterns:
        return result

    # Earlier questions too, for a follow-up such as "are you sure?".
    asked = "\n".join([*(turn.question for turn in history), question])
    leaked = _find_closed_mention(_without_closure_answers(result.text, asked, patterns), patterns)
    if leaked is None:
        return result

    logger.warning(
        "Closed business %r leaked into hotel_id=%s engine=%s reply; retrying once",
        leaked, hotel_id, engine.provider_name,
    )
    corrected_prompt = system_prompt + _CLOSED_BUSINESS_CORRECTION.format(name=leaked)
    result = engine.ask(
        system_prompt=corrected_prompt, context=context, question=question, history=history
    )

    leaked_again = _find_closed_mention(
        _without_closure_answers(result.text, asked, patterns), patterns
    )
    if leaked_again is None:
        return result

    logger.error(
        "Closed business %r still present in hotel_id=%s engine=%s reply after retry; redacting text",
        leaked_again, hotel_id, engine.provider_name,
    )
    return result.model_copy(update={"text": _redact_closed_mentions(result.text, patterns)})


def answer_question(
    hotel_id: str,
    region: str,
    question: str,
    context: str,
    db: Session,
    engine_factory,
    session_key: str | None = None,
    visitor_key: str | None = None,
) -> tuple[EngineResponse, int]:
    """Core chat logic — shared by the /chat endpoint, the WhatsApp webhook
    handlers, and the browser demo (app/ui/routes.py). Callers build
    `context` themselves (a single region's knowledge for /chat, merged
    multi-tag knowledge for WhatsApp/demo — see
    app/messaging/inbound.py::gather_context) so this function doesn't need
    to know how context was gathered. `session_key` identifies the
    conversation whose earlier turns the model should see; without one the
    question is answered on its own. `region` is stored on the log entry
    only. Returns the engine's response alongside the new ConversationLog
    row's id.

    Raises UnknownHotelError for an unknown hotel_id, before any quota is
    used, and HTTPException 429/503 with a message for the visitor when a
    limit in app/ai_limits.py is reached."""
    engine = engine_factory(hotel_id, db)
    # Gives the DB connection back to the pool; the next query takes one again.
    # reserve_chat needs a connection of its own, so when many questions arrive
    # together, holding this one can leave all of them waiting for each other.
    db.commit()
    try:
        visitor = visitor_key or session_key or "internal"
        with reserve_chat(db.get_bind(), hotel_id, visitor, session_key):
            return _answer_question(
                hotel_id, region, question, context, db, engine, session_key
            )
    except ChatLimitExceeded as exc:
        logger.warning("Chat request for hotel_id=%s refused: %s", hotel_id, exc.detail)
        raise HTTPException(
            status_code=exc.status_code,
            detail=limit_message(question, exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from None


def _answer_question(
    hotel_id: str,
    region: str,
    question: str,
    context: str,
    db: Session,
    engine: AIEngine,
    session_key: str | None = None,
) -> tuple[EngineResponse, int]:
    """answer_question() once capacity has been reserved."""
    hotel = db.query(HotelSettings).filter_by(hotel_id=hotel_id).one_or_none()
    presentation_mode = hotel.presentation_mode if hotel else PresentationMode.website
    base_prompt = build_system_prompt(presentation_mode)
    system_prompt = base_prompt
    # hotel_skill_path is generic per-tenant tone/greeting content, not
    # inherently hotel-specific — the public website tenant has its own skill
    # file too (app/knowledge/hotel_skills/nahariya-guide.md), written to
    # avoid hotel-specific framing. Gating this out for presentation_mode ==
    # website would silently break that file instead of catching anything;
    # the actual hotel-identity leak guard is the H34 landmark
    # neutralization in app/messaging/inbound.py::gather_context, which
    # scrubs the shared knowledge-base content itself, not this per-tenant
    # opt-in file an admin writes deliberately for each tenant.
    skill = read_hotel_skill(hotel.hotel_skill_path) if hotel else None
    if skill:
        system_prompt = f"{system_prompt}\n\n<hotel_instructions>\n{skill}\n</hotel_instructions>"

    history = load_history(db, hotel_id, session_key) if session_key else []

    # Only emitted when LOG_LEVEL=DEBUG (see app/config.py) — the exact
    # request sent to the AI engine, for prompt-tuning/debugging. Never
    # returned in any API response.
    logger.debug(
        "AI request hotel_id=%s\n--- system_prompt ---\n%s\n--- context ---\n%s\n"
        "--- history ---\n%s\n--- question ---\n%s",
        hotel_id,
        system_prompt,
        context,
        history,
        question,
    )

    db.commit()  # as above: no connection is held during the slow AI calls
    result = engine.ask(
        system_prompt=system_prompt,
        context=context,
        question=question,
        history=history,
    )
    result = _guard_against_closed_business(
        engine, system_prompt, context, question, result, hotel_id, history
    )
    guarded = guard_reply(result, question, base_prompt, hotel_id)
    if guarded is result:  # a fixed decline needs no review
        guarded = review_reply(engine, result, question, hotel_id)
    result = guarded

    # Anonymous log: question, answer, found_in_kb — no guest identifiers.
    conversation = ConversationLog(
        hotel_id=hotel_id,
        region=region,
        question=question,
        answer=result.text,
        found_in_kb=result.found_in_kb,
        ai_engine=engine.provider_name,
    )
    db.add(conversation)
    db.flush()  # populates conversation.id
    if session_key:
        remember_turn(db, hotel_id, session_key, conversation)
    if not result.out_of_scope:
        store_recommendations(db, conversation, result.guest_recommendations)
    db.commit()
    return result, conversation.id


# Admin only: the caller picks any hotel_id, and so whose knowledge and API key
# are used. Guests go through the per-page /ask routes in app/ui/routes.py.
@router.post("/chat", response_model=ChatResponse, dependencies=[Depends(require_admin)])
def chat(
    req: ChatRequest,
    request: Request,
    db: Session = Depends(get_db),
    source: KnowledgeSource = Depends(get_knowledge_source),
    engine_factory=Depends(get_engine_factory),
) -> ChatResponse:
    context = source.get_context(req.hotel_id, req.region)
    session_id = req.session_id or uuid4()
    try:
        result, conversation_id = answer_question(
            req.hotel_id,
            req.region,
            req.question,
            context,
            db,
            engine_factory,
            session_key=str(session_id),
            # Use the server-resolved peer, never arbitrary X-Forwarded-For.
            visitor_key=web_visitor_key(request.client.host if request.client else None),
        )
    except UnknownHotelError:
        raise HTTPException(status_code=404, detail="Unknown hotel_id")

    return ChatResponse(
        text=result.text,
        found_in_kb=result.found_in_kb,
        conversation_id=conversation_id,
        session_id=session_id,
    )


# Lowercase, URL-safe only — these two values form the public URL
# /chatbot/<location>/<slug>. Same allowlist-regex approach as
# markdown_source.py's _REGION_RE: no "/", "\", or ".." can ever match.
_SLUG_RE = re.compile(r"^[a-z0-9-]+$")

# Plain file names only — no path separators, can't start with "." (so a
# bare ".." can never match either) — resolved at render time to
# /hotel-assets/<hotel_id>/<file>, see app/ui/hotel_assets/README.md.
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# http(s) only — this is rendered directly as an <a href> on the hotel's
# generic page (see app/ui/routes.py::hotel_web_page()), so it must be an
# absolute, fetchable URL, not a relative path or another scheme.
_WEBSITE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class HotelWebPageData(BaseModel):
    location: str = Field(min_length=1, max_length=64)
    slug: str = Field(min_length=1, max_length=64)
    # Each a map of language code -> text, e.g. {"he": "...", "en": "..."}
    # — "he" is required (checked below), "en" is optional; a hotel with no
    # "en" entry just always shows Hebrew for that field, even if
    # ?lang=en is requested (see HotelWebPage.pick_language). Only "he"/
    # "en" keys are accepted for now — see SUPPORTED_LANGUAGES.
    display_name: dict[str, str]
    tagline: dict[str, str]
    page_title: dict[str, str]
    logo_file: str | None = None
    background_file: str | None = None
    # The hotel's own real-world site — when set, the page's logo links
    # there instead of being a plain image. See app/ui/routes.py.
    website_url: str | None = None
    enabled: bool = True

    @field_validator("display_name", "tagline", "page_title")
    @classmethod
    def _require_hebrew_and_known_languages(cls, value: dict[str, str]) -> dict[str, str]:
        if not value.get("he"):
            raise ValueError("must include a non-empty 'he' value")
        unknown = set(value) - SUPPORTED_LANGUAGES
        if unknown:
            raise ValueError(f"unsupported language key(s): {sorted(unknown)}")
        return value

    @field_validator("website_url")
    @classmethod
    def _require_http_scheme(cls, value: str | None) -> str | None:
        if value is not None and not _WEBSITE_URL_RE.match(value):
            raise ValueError("website_url must start with http:// or https://")
        return value


class HotelUpsertRequest(BaseModel):
    hotel_id: str = Field(min_length=1, max_length=64)
    ai_engine: AIEngineType
    # Optional — omit to fall back to the key that backs the public
    # nahariya website (see DEFAULT_API_KEY_HOTEL_ID in
    # app/engines/factory.py) instead of supplying this hotel's own.
    api_key: str | None = None
    is_test: bool = False
    hotel_skill_path: str | None = None
    # Optional — when provided, the hotel's browser chat page (see
    # app/ui/routes.py's /chatbot/{location}/{slug}) is created/updated in
    # the same call, so a hotel doesn't need a separate registration step
    # to get a page. Can also be set/changed later via PUT
    # /admin/hotels/{hotel_id}/web-page without resupplying api_key.
    web_page: HotelWebPageData | None = None


def _upsert_web_page(db: Session, hotel: HotelSettings, data: HotelWebPageData) -> dict:
    """Shared by upsert_hotel (optional nested web_page) and the standalone
    PUT /admin/hotels/{hotel_id}/web-page endpoint. Assumes hotel.id is
    already populated (caller must db.flush() first if hotel was just
    created in this same transaction)."""
    if not _SLUG_RE.match(data.location) or not _SLUG_RE.match(data.slug):
        raise HTTPException(
            status_code=422, detail="location and slug must be lowercase a-z0-9- only"
        )
    for file_field in (data.logo_file, data.background_file):
        if file_field is not None and not _FILENAME_RE.match(file_field):
            raise HTTPException(
                status_code=422,
                detail="File names must be plain names (no slashes, no '..')",
            )

    conflict = (
        db.query(HotelWebPage)
        .filter_by(location=data.location, slug=data.slug)
        .filter(HotelWebPage.hotel_settings_id != hotel.id)
        .one_or_none()
    )
    if conflict is not None:
        raise HTTPException(
            status_code=409, detail="location+slug already in use by another hotel"
        )

    row = db.query(HotelWebPage).filter_by(hotel_settings_id=hotel.id).one_or_none()
    if row is None:
        row = HotelWebPage(hotel_settings_id=hotel.id)
        db.add(row)
    row.location = data.location
    row.slug = data.slug
    # Stored as JSON — see HotelWebPage's field docstrings and pick_language().
    row.display_name = json.dumps(data.display_name, ensure_ascii=False)
    row.tagline = json.dumps(data.tagline, ensure_ascii=False)
    row.page_title = json.dumps(data.page_title, ensure_ascii=False)
    row.logo_file = data.logo_file
    row.background_file = data.background_file
    row.website_url = data.website_url
    row.enabled = data.enabled

    return {
        "location": row.location,
        "slug": row.slug,
        # Parsed back out of JSON for the response, so API consumers get
        # structured data, not a string they'd have to parse themselves.
        "display_name": json.loads(row.display_name),
        "tagline": json.loads(row.tagline),
        "page_title": json.loads(row.page_title),
        "logo_file": row.logo_file,
        "background_file": row.background_file,
        "website_url": row.website_url,
        "enabled": row.enabled,
        "url": f"/chatbot/{row.location}/{row.slug}",
    }


@router.post("/admin/hotels", dependencies=[Depends(require_admin)])
def upsert_hotel(
    req: HotelUpsertRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Minimal admin endpoint (no UI in phase 1): create/update a hotel's
    engine choice and API key. The key is encrypted at rest and never
    echoed. Optionally also creates/updates its browser chat page in the
    same call — see HotelUpsertRequest.web_page."""
    row = db.query(HotelSettings).filter_by(hotel_id=req.hotel_id).one_or_none()
    if row is None:
        row = HotelSettings(hotel_id=req.hotel_id)
        db.add(row)
    row.ai_engine = req.ai_engine
    row.api_key_encrypted = encrypt_key(req.api_key) if req.api_key else None
    row.is_test = req.is_test
    row.hotel_skill_path = req.hotel_skill_path
    # Populates row.id for a brand-new hotel, needed below for the
    # web page's FK, before we've committed the overall transaction.
    db.flush()

    web_page_result = _upsert_web_page(db, row, req.web_page) if req.web_page else None
    db.commit()

    result = {
        "hotel_id": row.hotel_id,
        "ai_engine": row.ai_engine.value,
        "is_test": row.is_test,
        "hotel_skill_path": row.hotel_skill_path,
    }
    if web_page_result is not None:
        result["web_page"] = web_page_result
    return result


def get_messaging_provider_factory():
    return messaging_factory.get_messaging_provider


class GuestCheckinRequest(BaseModel):
    phone: str = Field(min_length=1, max_length=32)
    check_in: date | None = None
    check_out: date | None = None


@router.post("/admin/hotels/{hotel_id}/guests", dependencies=[Depends(require_admin)])
async def checkin_guest(
    hotel_id: str,
    req: GuestCheckinRequest,
    db: Session = Depends(get_db),
    provider_factory=Depends(get_messaging_provider_factory),
) -> dict:
    """Registers a guest's stay and immediately sends the WhatsApp
    onboarding greeting (see app/messaging/flow.py), starting the scripted
    yes/no + trip-type flow that app/api/whatsapp_webhook.py continues when
    the guest replies."""
    hotel = db.query(HotelSettings).filter_by(hotel_id=hotel_id).one_or_none()
    if hotel is None:
        raise HTTPException(status_code=404, detail="Unknown hotel_id")

    row = (
        db.query(GuestSession)
        .filter_by(hotel_settings_id=hotel.id, phone=req.phone)
        .one_or_none()
    )
    if row is None:
        row = GuestSession(hotel_settings_id=hotel.id, phone=req.phone)
        db.add(row)
    row.check_in = req.check_in or date.today()
    row.check_out = req.check_out
    # Reset in case this is a returning guest reusing an old row.
    row.welcome_sent_at = None
    row.flow_state = None
    row.trip_type = None

    greeting = read_hotel_skill(hotel.hotel_skill_path) or DEFAULT_GREETING
    message = f"{greeting}\n\n{HELP_QUESTION}"

    provider = provider_factory(hotel_id, db)
    sent = await provider.send_message(req.phone, message)
    if sent:
        row.welcome_sent_at = _utcnow()
        row.flow_state = GuestFlowState.awaiting_help_confirmation
    db.commit()

    return {
        "hotel_id": hotel_id,
        "phone": row.phone,
        "check_in": row.check_in.isoformat(),
        "check_out": row.check_out.isoformat() if row.check_out else None,
        "welcome_sent": sent,
    }


@router.put("/admin/hotels/{hotel_id}/web-page", dependencies=[Depends(require_admin)])
def upsert_hotel_web_page_endpoint(
    hotel_id: str,
    req: HotelWebPageData,
    db: Session = Depends(get_db),
) -> dict:
    """Updates a hotel's browser chat page branding on its own, without
    resupplying api_key — most hotels will instead get their page created
    in the same call as POST /admin/hotels (see HotelUpsertRequest.web_page);
    this exists for editing it afterward."""
    hotel = db.query(HotelSettings).filter_by(hotel_id=hotel_id).one_or_none()
    if hotel is None:
        raise HTTPException(status_code=404, detail="Unknown hotel_id")

    result = _upsert_web_page(db, hotel, req)
    db.commit()
    return {"hotel_id": hotel_id, **result}


@router.get("/admin/notes", dependencies=[Depends(require_admin)])
def list_notes(
    db: Session = Depends(get_db),
) -> list[dict]:
    """Guest like/dislike/free-text reactions, newest first, each shown
    alongside the question+answer it's about — see app/user_notes.py."""
    notes = db.query(UserNote).order_by(UserNote.created_at.desc()).all()
    return [
        {
            "id": note.id,
            "status": note.status.value,
            "channel": note.channel,
            "sentiment": note.sentiment.value if note.sentiment else None,
            "message": note.message,
            "created_at": note.created_at.isoformat(),
            "conversation": {
                "hotel_id": note.conversation.hotel_id,
                "region": note.conversation.region,
                "question": note.conversation.question,
                "answer": note.conversation.answer,
                "found_in_kb": note.conversation.found_in_kb,
            },
        }
        for note in notes
    ]


@router.post("/admin/notes/{note_id}/resolve", dependencies=[Depends(require_admin)])
def resolve_note(
    note_id: int,
    db: Session = Depends(get_db),
) -> dict:
    note = db.query(UserNote).filter_by(id=note_id).one_or_none()
    if note is None:
        raise HTTPException(status_code=404, detail="Unknown note id")
    note.status = UserNoteStatus.reviewed
    db.commit()

    return {"id": note.id, "status": note.status.value}
