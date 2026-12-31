import enum

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class UIMode(str, enum.Enum):
    website = "website"
    hotel = "hotel"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Master key for encrypting hotel API keys at rest. Loaded from the
    # environment only — never hardcoded, never stored in the DB.
    master_encryption_key: str = ""

    database_url: str = "sqlite:///./data/app.db"

    # "app" logger level (see app/main.py). Set to DEBUG to log the full
    # system_prompt/context/question sent to the AI engine on every
    # request — see app/api/chat.py::answer_question. Off (INFO) by
    # default; never shown in any API response, logs only.
    log_level: str = "INFO"

    # Shared secret guarding /admin/hotels. Empty means the endpoint is disabled.
    admin_token: str = ""

    # Serves the interactive API page at /docs. For local use only.
    enable_docs: bool = False

    # Which template GET / serves (see app/ui/routes.py): "website" is the
    # general public site (app/ui/templates/website.html); "hotel" serves
    # the same WhatsApp-lookalike look used for hotel demos. GET /demo
    # always serves the hotel look regardless of this setting, so it stays
    # available for demoing to prospective hotel clients either way.
    ui_mode: UIMode = UIMode.website

    openai_model: str = "gpt-5.6-luna"
    claude_model: str = "claude-haiku-4-5-20251001"

    # Shared admission limits for every paid channel, counted before AI I/O.
    # A session is one chat; refreshing the page starts a new one, so this
    # limit alone would stop nobody.
    chat_per_session_per_minute: int = Field(default=10, ge=1)
    chat_per_session_per_day: int = Field(default=40, ge=1)
    # Visitors are keyed by the server-resolved peer IP on public web routes
    # (IPv6 by /64 network), see app/ai_limits.py::web_visitor_key. Higher than
    # the session limits because a household, or many customers of a mobile
    # carrier, share one address.
    chat_per_visitor_per_minute: int = Field(default=30, ge=1)
    chat_per_visitor_per_day: int = Field(default=200, ge=1)
    chat_per_hotel_per_day: int = Field(default=500, ge=1)
    chat_global_per_day: int = Field(default=2000, ge=1)
    # Reactions and notes together. Keeps them from filling the disk.
    notes_per_visitor_per_day: int = Field(default=80, ge=1)
    notes_global_per_day: int = Field(default=2000, ge=1)
    # Real cost of all AI calls per calendar month (UTC); see app/ai_cost.py.
    ai_monthly_budget_usd: float = Field(default=30, gt=0, le=2000)
    # Emails budget_alert_email once a month when spending passes this share of
    # the budget (app/budget_alert.py). Off until budget_alert_email, smtp_user
    # and smtp_password are set.
    budget_alert_percent: int = Field(default=80, ge=1, le=99)
    budget_alert_email: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    chat_max_concurrent: int = Field(default=10, ge=1, le=32)
    ai_call_timeout_seconds: float = Field(default=30, gt=0, le=120)
    ai_max_output_tokens: int = Field(default=4096, ge=512, le=8192)
    ai_max_search_calls: int = Field(default=2, ge=1, le=5)

    # Global WhatsApp messaging defaults — used when a hotel has no
    # HotelMessagingSettings override. "mock" logs instead of sending, for
    # local dev.
    messaging_provider: str = "twilio"
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_number: str = ""
    meta_phone_number_id: str = ""
    meta_access_token: str = ""
    # Signs inbound Meta webhook payloads (X-Hub-Signature-256) — the App
    # Secret from App Dashboard > App Settings > Basic, NOT the access token.
    meta_app_secret: str = ""

    # Verifies inbound webhook setup calls (Meta-style hub.verify_token handshake).
    whatsapp_webhook_verify_token: str = ""

    # Daily send caps, to avoid an unexpectedly large WhatsApp bill.
    whatsapp_daily_limit_per_phone: int = 50
    whatsapp_daily_limit_per_hotel: int = 200
    whatsapp_daily_limit_global: int = 500


settings = Settings()
