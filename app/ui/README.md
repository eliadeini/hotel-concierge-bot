# `app/ui/` — browser front ends (hotel demo + public website + per-hotel pages)

## Why this exists
WhatsApp Business display-name approval has been persistently stuck on Meta's side (see the project's WhatsApp-integration notes), but the bot's actual answering logic works today. These pages let the bot be used in a browser — either demoed to a prospective hotel client, or used as a real public site — with **zero dependency on Meta/Twilio being configured or working**. Every page calls the exact same `gather_context()` (`app/messaging/inbound.py`) and `answer_question()` (`app/api/chat.py`) functions the real WhatsApp path uses, so none of them are a separate/divergent implementation — whatever they show is what a real WhatsApp message would get.

There are two fixed front ends, plus a generic, DB-configured one any hotel
can get (each backed by its own tenant, so shared knowledge content can be
neutralized for the public site without affecting the hotel demo — see
`app/messaging/inbound.py::gather_context`):
- **`GET /demo`** (`templates/demo.html`, `POST /demo/ask`) — the WhatsApp-lookalike look, for demoing to hotel clients, backed by `DEMO_HOTEL_ID` (`"hotel-demo"`). Always reachable at this fixed path.
- **`GET /chatbot/nahariya`** (`templates/website.html`, `POST /chatbot/nahariya/ask`) — the general public site look ("חלון לצפון" / "Window to the North"), a plain reskin (no WhatsApp chrome) of the same chat mechanics, backed by its own separate tenant `NAHARIYA_GUIDE_HOTEL_ID` (`"nahariya-guide"`). Content is hardcoded on purpose (`NAHARIYA_STRINGS`, `app/ui/strings.py`) — the first, fixed public site, not DB-driven like the generic pages below — but still supports `?lang=he`/`?lang=en` like them; unlike them, this route's own default/fallback is Hebrew (not the site-wide `DEFAULT_LANGUAGE`), since it was Hebrew-only before `?lang=` existed here and a bare `/chatbot/nahariya` must keep showing Hebrew for existing visitors/bookmarks.
- **`GET /chatbot/{location}/{slug}`** (`POST /chatbot/{location}/{slug}/ask`) — a **generic**, per-hotel branded page: any hotel in `hotel_settings` can get one, fully configured from data (see "Generic hotel pages" below), no code change needed per hotel. Supports `?lang=he`/`?lang=en` (see below); any other value, or no param at all, falls back to English.
- **`GET /`** redirects to the demo or the fixed nahariya page based on `settings.ui_mode` (`UIMode.website` → `/chatbot/nahariya`, `UIMode.hotel` → `/demo`; see `app/config.py`) — it only picks the default front door; every page above stays directly reachable either way.
- **`GET /about`** — a personal, site-wide page about the developer/project, not tied to any hotel's data (see "About page" below). Linked via a small button from `/demo` and `/chatbot/nahariya` only.

## Layout
- **`routes.py`** — `demo_page()`/`nahariya_chatbot_page()`/`hotel_web_page()` each serve HTML; `index_page()` is the `settings.ui_mode`-driven redirect. `demo.html` is served as-is (cached raw string, read once at import). `website.html` is instead a **template** with `__TOKEN__` placeholders (`_WEBSITE_TEMPLATE`, also read once at import) — `_render_website_page(...)` fills it via plain `str.replace()` calls (not `str.format()`, since the CSS is full of literal `{}`). Both `nahariya_chatbot_page()` (hardcoded literal values) and `hotel_web_page()` (DB-sourced, `html.escape()`'d — see below) call the same renderer, so there's exactly one template to keep in sync, not two. The shared `_ask()` helper returns `{"text": str, "found_in_kb": bool, "conversation_id": int}` (reuses `app.api.chat.ChatResponse` directly, so the "never leak `raw_provider_response`" guarantee can't drift). `POST /notes` (shared by every page, not tenant-scoped — `conversation_id` already identifies the hotel) accepts a guest's like/dislike and/or free-text note against a specific `conversation_id` — see "Guest notes" below.
- **`templates/demo.html`** / **`templates/website.html`** — same structure (header/bubbles/input bar), different chrome: WhatsApp green/bubble styling vs. a neutral site palette, and different header copy. Plain HTML/CSS/vanilla JS deliberately in both — no framework, no CDN scripts, no build step, matching the fact that this repo has zero JS tooling anywhere else. Both `fetch()` their respective `/ask` endpoint; a `found_in_kb` caption and a 👍/👎/"leave a note" row render under each bot bubble (a deliberate departure from real WhatsApp visuals — it's the actual teaching aid these pages exist to provide, since real WhatsApp can't show either). `website.html`'s caption copy avoids "the hotel" framing, since it isn't tied to one.

## Generic hotel pages
Any hotel can get its own branded page at `/chatbot/{location}/{slug}` —
**no hotel-specific name/text/image is ever committed to this public
repo**; everything comes from a `HotelWebPage` row (`app/models/hotel_web_page.py`,
one-to-one with `HotelSettings`) plus gitignored image files.

**End-to-end, using made-up example data** (never real hotel data in
docs/commits — substitute your actual values when you run this for real):

1. Register the hotel and its page together — `web_page` is optional on
   `POST /admin/hotels`, so one call creates both. `display_name`/
   `tagline`/`page_title` are each an object keyed by language
   (`"he"`/`"en"`) rather than a plain string — `"he"` is required on
   every one of the three, `"en"` is optional per field (missing it just
   means `?lang=en` falls back to the Hebrew text for that field):
   ```bash
   curl -X POST http://127.0.0.1:8000/admin/hotels \
     -H "Content-Type: application/json" \
     -H "X-Admin-Token: <ADMIN_TOKEN>" \
     -d '{
       "hotel_id": "hotel-example",
       "ai_engine": "openai",
       "api_key": "sk-...",
       "web_page": {
         "location": "beachtown",
         "slug": "demo",
         "display_name": {"he": "מלון לדוגמה", "en": "Example Hotel"},
         "tagline": {"he": "שאלו אותי כל דבר על הביקור", "en": "Ask me anything about your stay"},
         "page_title": {"he": "מלון לדוגמה — הקונסיירז הדיגיטלי", "en": "Example Hotel — Digital Concierge"},
         "logo_file": "logo.png",
         "background_file": "background.jpg"
       }
     }'
   ```
   `location`/`slug` must be lowercase `a-z0-9-` (they form the URL);
   `logo_file`/`background_file` must be plain file names, no path. 404 for
   an unknown `hotel_id`, 409 if another hotel already owns that
   `location`+`slug`, 422 for invalid input — including a missing `"he"`
   key or an unsupported language key (only `SUPPORTED_LANGUAGES` from
   `app/models/hotel_web_page.py`, currently `{"he", "en"}`) on any of the
   three fields. To edit branding later without resupplying `api_key`, use
   `PUT /admin/hotels/{hotel_id}/web-page` with the same
   `location`/`slug`/`display_name`/`tagline`/`page_title`/
   `logo_file`/`background_file`/`enabled` fields directly (not nested).
2. Drop the actual image files locally at
   `app/ui/hotel_assets/hotel-example/logo.png` and `.../background.jpg`
   (see that folder's `README.md` — everything in there is gitignored by
   convention, nothing to commit).
3. Push them to the server: `deploy/sync-private-data.sh` (now also syncs
   `app/ui/hotel_assets/`, binary-safe — see that script's own comments).
4. Visit `/chatbot/beachtown/demo` (English, the default) or
   `/chatbot/beachtown/demo?lang=he` (Hebrew). Set `enabled: false` (same
   PUT endpoint) to take a page down without deleting its data.

**Language switching**: the generic page's `<html lang="...">`, the
hotel's own `display_name`/`tagline`/`page_title`, and all of the
template's shared chrome text (input placeholder, send button,
accessibility label, error messages, footer links — `UI_STRINGS` in
`app/ui/strings.py`) follow `?lang=he`/`?lang=en` — any other value, or
no param, falls back to English (`DEFAULT_LANGUAGE`). There's no
RTL/LTR-specific CSS in this template to flip either way — both
languages render in the same layout. `/chatbot/nahariya` also takes
`?lang=he`/`?lang=en`, but defaults/falls back to Hebrew, not the
site-wide default (see above). `/demo` doesn't take this param at all —
it's hardcoded to Hebrew exactly as before.

A hotel with `is_test=True` (`HotelSettings.is_test`) never gets served
here — same 404 as a missing or disabled page, so a prober can't tell
those three cases apart from the outside.

**Clickable logo**: if `HotelWebPage.website_url` is set (must start with
`http://`/`https://`, enforced in `app/api/chat.py`), the page's logo
links out to that hotel's own real-world site in a new tab. With no
`website_url`, the logo stays a plain, non-clickable image — unchanged
from before this field existed. The header's separate About-button slot
(see "About page" below) is always empty on a generic hotel page — only
`/demo`/`/chatbot/nahariya` populate it, with their own site logo in the
logo slot.

## About page
`GET /about?lang=he|en` (`templates/about.html`, same `?lang=` convention
as the generic hotel pages, defaulting to English) is a standalone,
bilingual page about the developer/project — a stable, linkable URL (e.g.
for a CV), deliberately not tied to any hotel's data. Content comes from
`ABOUT_STRINGS` in `app/ui/strings.py` (`heading`/`bio_html`/etc., per
language) — edit that dict to change the page's text, no template/route
change needed.

The photo is served from a new, entirely gitignored `app/ui/private_assets/`
directory (flat, not per-hotel, unlike `app/ui/hotel_assets/`) via a
dedicated `/private-assets` static mount in `app/main.py` — "private" here
means "not committed to git", not "access-controlled"; like `/hotel-assets`,
anyone with the URL can fetch the file. Drop the photo locally at
`app/ui/private_assets/about-photo.<ext>` and push it to the server with
`deploy/sync-private-data.sh` (now also syncs this directory).

The About button linking here appears only on `/demo` and
`/chatbot/nahariya`'s headers (`_render_website_page`'s
`about_button_html` param) — **never** on generic hotel pages, which
instead use the header's logo slot for the hotel's own clickable logo
(see "Generic hotel pages" above).

The X in the corner of `/about` and the link at its bottom both return to
the chat. A visitor who came from the chat goes back in browser history, so
the conversation is still there; anyone else follows a normal link.

## Site branding (logo + favicon)
Two site-wide image files, both public/tracked at `app/ui/static/`:
- **`logo.png`** — "Window to the North"'s own brand mark. Appears in the
  header on `/chatbot/nahariya` (the `__LOGO__` slot, same mechanism as a
  hotel's own logo) and `/demo` (replaces the avatar's "HD" initials), and
  as a small image above the photo on `/about`. Generic hotel pages
  (`/chatbot/{location}/{slug}`) never show this — they use their own
  `HotelWebPage.logo_file` instead, or nothing.
- **`favicon.png`** — the browser-tab icon, linked via `<link rel="icon">`
  in every page's `<head>` (all six templates, including the generic
  hotel pages and the three legal pages) — one shared site-wide icon, not
  configurable per hotel.

## Guest notes
Each bot reply gets a 👍/👎 pair (fires immediately, no text required) and a
"leave a note" link (opens an inline textarea) — see `appendNoteActions()`/
`openNoteBox()` in either template's `<script>`. Both post to `POST /notes`
with the `conversation_id` from that reply's `/ask` response, handled by
`app/user_notes.py::submit_user_note()`. A written note is then checked in
the background for recommended places (`app/recommendations.py`). No guest auth — same trust level as
the `/ask` endpoints, with a length limit and daily limits per visitor and in
total (`app/ai_limits.py::reserve_note`). A guest who hits a daily limit is told to try
again tomorrow. Review them via `GET /admin/notes` (see root
`README.md`'s "Guest notes" section and `app/models/README.md`'s
`user_note.py` entry) — there's no self-service editing yet, you apply any
resulting content change yourself.

## What this deliberately does NOT do
- No `GuestSession`/scripted-onboarding-flow routing (`app/messaging/flow.py`) — every message goes straight to the AI-engine path. There's no "guest checked in via WhatsApp" concept for a browser page.
- `/demo` and `/chatbot/nahariya` still hit their own hardcoded tenant constants (`DEMO_HOTEL_ID`, `NAHARIYA_GUIDE_HOTEL_ID`) on purpose — they're the fixed/original front ends, not meant to become DB-driven. Generic, data-driven hotels use `/chatbot/{location}/{slug}` instead (see above), not a `?hotel_id=`-style query param on these fixed paths.
- No persistent identity — the pages remember a conversation only until reload. Each `/ask` response returns a random `session_id`, which the page keeps in a JS variable (no cookie/storage) and sends with the next question; see `app/conversation_memory.py`.
- No auth beyond "runs locally" on any of these pages — not intended to be exposed publicly as-is. The `/notes` endpoint matches this same trust level. (The admin endpoints that configure `HotelWebPage` rows *are* token-protected — see `app/api/chat.py`.)

## Extending it
- **New generic hotel page**: no code change needed — see "Generic hotel pages" above.
- **Styling/behavior changes**: everything lives in each template's inline `<style>`/`<script>` — no separate asset pipeline to touch. A change to `website.html` affects nahariya and every generic hotel page at once (one shared template); a change to `demo.html` affects only `/demo`.
- **New provider parity**: if `app/messaging/inbound.py`'s real-WhatsApp sequence changes (e.g. a new step is added before the AI-engine call), mirror it in both templates — the whole point of these pages is staying a faithful reflection of that path, not a fork of it.