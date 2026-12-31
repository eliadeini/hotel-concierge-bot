# Hotel Concierge Bot

> **From hotel concierge to public guide:** this project was originally
> designed with a hotel owner and receptionist as a concierge for hotel
> guests. It has since been adapted into **Window to the North**, a public AI
> guide to the Nahariya area, which is what runs today. The repository keeps
> its original name.

A concierge chat bot: answers questions by combining LLM general knowledge
with local Markdown "skills" files, returns a structured `found_in_kb`
flag, and logs conversations anonymously. Providers (OpenAI / Claude),
knowledge storage, and messaging (WhatsApp via Twilio / Meta) each sit
behind an abstraction layer, so all are swappable via configuration.

**Phase 1** ships as a public **website** chatbot — live at
<https://www.window-to-the-north.co.il/chatbot/nahariya> — answering
visitor questions about the Nahariya region (see `app/ui/`). **Phase 2**
turns this into a WhatsApp concierge bot deployed per-hotel (the
original concept — see planning docs below); the WhatsApp messaging
layer already exists in the codebase but isn't the live product yet.

Planning docs: `hotel_concierge_bot_plan.md` (strategy) and
`claude_code_brief_phase1.md` (implementation brief).

## Setup

```powershell
# from the project root
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

# create your .env
copy .env.example .env
.venv\Scripts\python scripts\generate_master_key.py   # paste into MASTER_ENCRYPTION_KEY
# also set ADMIN_TOKEN to any long random string
# and ENABLE_DOCS=true for the interactive API page at /docs (local only)
```

For local dev without a real Twilio/Meta account, leave `MESSAGING_PROVIDER=mock`
in `.env` (the default) — outbound WhatsApp sends are logged instead of sent.
Switch it to `twilio` and fill in the `TWILIO_*` vars once you have a real
account (see `app/messaging/README.md`).

## Getting API keys

A ChatGPT Plus/Pro or Claude Pro subscription does **not** include API access —
the API is billed separately (pay-as-you-go; ~$5 of credit is plenty for
phase 1 testing):

- **OpenAI**: <https://platform.openai.com> → sign in → *Settings → Billing* →
  add credit ($5 minimum) → *API Keys* → *Create new secret key*.
- **Anthropic (Claude)**: <https://console.anthropic.com> → sign in →
  *Billing* → add credit → *API Keys* → *Create Key*.

Keys are stored **encrypted** in the local database via the admin endpoint —
never committed, never logged.

## Run

```powershell
.venv\Scripts\python -m uvicorn app.main:app --reload
```

Register a hotel (repeat with `"ai_engine": "claude"` + an Anthropic key to
test the engine swap):

```powershell
curl -X POST http://127.0.0.1:8000/admin/hotels `
  -H "Content-Type: application/json" `
  -H "X-Admin-Token: <your ADMIN_TOKEN>" `
  -d '{"hotel_id": "hotel-test-prague", "ai_engine": "openai", "api_key": "sk-...", "is_test": true}'
```

`api_key` can be omitted — the hotel then falls back to whichever key backs
the public nahariya website (`DEFAULT_API_KEY_HOTEL_ID` in
`app/engines/factory.py`), so a new hotel doesn't need its own key/billing
account to start answering questions.

Chat (admin only, since the caller chooses the hotel; guests use the web pages'
own `/ask` routes):

```powershell
curl -X POST http://127.0.0.1:8000/chat `
  -H "Content-Type: application/json" `
  -H "X-Admin-Token: <your ADMIN_TOKEN>" `
  -d '{"hotel_id": "hotel-test-prague", "region": "prague", "question": "What is the most famous dish at U Fleku?"}'
```

## Manual test plan (found_in_kb proof)

The `prague` region contains a **fictional** fact — the "Golden Vltava
Dumplings" at U Fleků — that cannot come from general knowledge:

1. Ask about U Fleků's famous dish → answer mentions the fictional dumplings,
   `found_in_kb: true`.
2. Ask about prague nightlife (no skill content) → sensible general answer,
   `found_in_kb: false`.
3. Flip the hotel's `ai_engine` to `claude` via `/admin/hotels` → repeat both;
   behavior equivalent with no code change.
4. Ask in Hebrew and in English → answered in the guest's language, Hebrew
   business names preserved alongside translations.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

Unit tests use fake engines and fake knowledge sources — no API keys and no
network; the few database files are temporary. `tests/test_chat_pages.py` runs
the chat pages' JavaScript in Node.js (no packages needed), and is skipped if
Node.js is not installed.

`python -m scripts.live_guardrail_check` runs real conversations and attack
attempts (memory, off-topic requests, prompt injection, offensive content)
against the real OpenAI model; it needs `OPENAI_API_KEY` and costs a little.

## Structure

- `app/engines/` — `AIEngine` interface + OpenAI/Claude adapters + factory
  (engine chosen per hotel via the `hotel_settings` table)
- `app/knowledge/` — `KnowledgeSource` interface + Markdown implementation +
  region skill files (`files/{region}/*.md`, YAML frontmatter entries)
- `app/messaging/` — `MessagingProvider` interface + Twilio/Meta adapters +
  rate-limited factory (WhatsApp provider chosen per hotel, with global
  fallback; see `app/messaging/README.md`)
- `app/api/chat.py` — `POST /chat`, `POST /admin/hotels` (optionally
  creates/updates the hotel's generic branded page in the same call — see
  `app/ui/README.md`'s "Generic hotel pages"), `PUT
  /admin/hotels/{hotel_id}/web-page` (edits that page's branding
  afterward), `POST /admin/hotels/{hotel_id}/guests` (registers a guest's
  stay and triggers the scripted WhatsApp onboarding flow — see
  `app/messaging/README.md`), and `GET /admin/notes` /
  `POST /admin/notes/{id}/resolve` (reviewing guest like/dislike/free-text
  notes — see "Guest notes" below)
- `app/api/meta_whatsapp_webhook.py` — `GET`/`POST /webhook/whatsapp`
  (inbound WhatsApp messages via Meta Cloud API; see `app/messaging/README.md`)
- `app/api/twilio_whatsapp_webhook.py` — `POST /webhook/whatsapp/twilio`
  (same, via Twilio; not currently live-configured)
- `app/api/recommendations.py` — `GET /admin/recommendations` and
  `POST /admin/recommendations/{id}/status` (see "Guest recommendations" below)
- `app/api/stats.py` — `GET /admin/stats` (see "Usage totals" below)
- `app/recommendations.py` — stores places guests recommend, and exports them
- `app/user_notes.py` — `submit_user_note()`, shared by every channel's
  note-submission path (today: `POST /notes` in `app/ui/routes.py`)
- `app/models/` — `hotel_settings` (encrypted API keys), `conversation_log`
  (anonymous), plus `hotel_contact`, `hotel_region_tag`,
  `hotel_messaging_settings`, `hotel_web_page`, `message_rate_limit_counter`,
  `guest_session`, `user_note`, `recommendation`, `daily_usage` (see `app/models/README.md`)
- `app/security/crypto.py` — Fernet encryption; master key from env only

## Conversation memory and guardrails

- **Memory** (`app/conversation_memory.py`): every answer returns a random
  `session_id`; send it with the next question and the model sees up to the
  last 6 turns from the past 2 hours. WhatsApp uses a keyed hash of the phone
  number instead.
- **Guardrails**: prompt rules 11-14 (`app/prompts.py`) keep the bot on topic,
  ignore instructions embedded in messages or web pages, and rule out invented
  bookings. `app/guardrails.py` backs them up in code: a question length
  limit, plus replacing replies that quote the system prompt or answer an
  off-topic request. A second model call then screens each reply for offensive
  content (if that call fails, the reply is sent unreviewed). The closed-business check is in `app/api/chat.py`.

## Paid-request limits and emergency handling

Every paid chat request reserves capacity in SQLite before contacting an AI
provider. Counters and active-request leases are shared by all workers and
survive restarts. Failed requests consume their daily reservation; a broken
quota database blocks paid calls. Browser visitors are grouped by the
server-resolved client IP (IPv6 by /64 network), across tenants and session
IDs, because a page refresh starts a new session. That limit is high, since a
household or a mobile carrier's customers can share one address; a lower limit
applies to each session. Requests for an unknown hotel use no quota. Raw IPs are not
stored in the quota tables. Untrusted `X-Forwarded-For` headers are not read by
application code; keep uvicorn's trusted proxy configuration restricted to
the local Apache proxy.

Defaults (all configurable through environment variables):

| Setting | Default |
| --- | --- |
| `CHAT_PER_SESSION_PER_MINUTE` | 10 |
| `CHAT_PER_SESSION_PER_DAY` | 40 |
| `CHAT_PER_VISITOR_PER_MINUTE` | 30 (per IP address) |
| `CHAT_PER_VISITOR_PER_DAY` | 200 (per IP address) |
| `CHAT_PER_HOTEL_PER_DAY` | 500 |
| `CHAT_GLOBAL_PER_DAY` | 2000 |
| `NOTES_PER_VISITOR_PER_DAY` | 80 (reactions and notes) |
| `NOTES_GLOBAL_PER_DAY` | 2000 |
| `AI_MONTHLY_BUDGET_USD` | 30 |
| `BUDGET_ALERT_PERCENT` | 80 |
| `CHAT_MAX_CONCURRENT` | 10 |
| `AI_CALL_TIMEOUT_SECONDS` | 30 |
| `AI_MAX_OUTPUT_TOKENS` | 4096 |
| `AI_MAX_SEARCH_CALLS` | 2 per OpenAI answer call |

The monthly budget covers all hotels and both providers, per calendar month
(UTC). The app prices every AI call from its reported tokens and web searches
(`app/ai_cost.py`) and refuses new questions once the budget could be passed.
Up to $0.15 is held back per question in progress. Timed-out calls and crashed
workers are charged a cautious estimate. Update the price table there when
changing models or when prices change; an unlisted model is charged at a high
rate. Tax, and use of the same API key outside this app, are not counted, so
also set a limit in the provider's own console.

The app emails `BUDGET_ALERT_EMAIL` once a month when spending passes
`BUDGET_ALERT_PERCENT` of the budget (`app/budget_alert.py`). It stays off until
`BUDGET_ALERT_EMAIL`, `SMTP_USER` and `SMTP_PASSWORD` are all set in `.env`;
Gmail needs an app password. A failed email is logged and retried after a later
question. Send yourself a test with `python -m app.budget_alert`.

Quota responses use HTTP 429, and
capacity/database failures use HTTP 503, with `Retry-After`. Their `detail` is
shown to the visitor on the web pages and WhatsApp: a short explanation in
Hebrew or English. Active leases
are released on success or failure and expire after a crashed worker. Old
counter windows are pruned during later successful admissions. Automatic
provider retries are disabled. There can be at most four answer calls and
one review call per admitted question.

Emergency replies are written by the configured model under prompt rule 11,
which asks it to begin with the relevant Israeli emergency number and direct
the visitor to call now and follow the dispatcher's instructions. They use
the same admission limits, reply checks, chat log, conversation memory and
integer `conversation_id` as other replies. There is no keyword-based
emergency override or fixed replacement text. WhatsApp retains its existing
onboarding/chat routing. The chat cannot dispatch help.

Both providers use cancellable asynchronous I/O behind the synchronous
engine interface. Each provider call has a total deadline, including a
10-second deadline for content review. Review failure remains fail-open.
At startup, schema creation is serialized in SQLite so concurrent uvicorn
workers can safely upgrade an existing database.

## Usage totals

`GET /admin/stats` (same `X-Admin-Token`) shows how many visitors, chats and
questions there were each day (UTC), from the `daily_usage` table. It holds
totals only, no identifiers. Refused questions are not counted; your own tests
are.

- **Visitors** are different IP addresses, so a household counts once. Someone
  who returns on another day counts again: say "about 50 visitors a day", never
  add the days up into a number of users.
- **Chats** are sessions in which something was asked. A page refresh starts a
  new one, and one that runs past midnight UTC counts on both days.

## Guest notes

Guests chatting via the browser UI (`app/ui/templates/demo.html`,
`website.html`) can 👍/👎 any answer and/or leave a free-text note, tied to
the specific `conversation_log` row it's about. There's no guest-facing auth
and no self-service editing — these are a one-way inbox for you to review
manually (`GET /admin/notes`, same `X-Admin-Token` as `/admin/hotels`) and
act on yourself. `channel` is recorded per note (`"website"` today) so a
future WhatsApp trigger (no buttons there — would need a recognized reply
pattern in `app/messaging/inbound.py`) can feed the same table without a
schema change.

## Guest recommendations

When a guest recommends a place, it is saved in the `recommendation` table
(name, category, details, tags):

- **From chat** (website or WhatsApp): the model lists it in the same
  structured reply that answers the guest, so there is no extra AI call.
- **From a written note**: one small AI call in the background after the note
  is saved. It counts toward the usual limits and budget. If it is refused or
  fails, the note is still in `GET /admin/notes`.

Anyone can write to the public chat, so every row starts as `new` and is
never used by the bot. Review with the usual `X-Admin-Token`:

- `GET /admin/recommendations?status=new` — includes the guest's own words
- `POST /admin/recommendations/{id}/status` with
  `{"status": "approved"}` (or `"rejected"`, `"new"`)

Then export the approved ones:

```bash
python -m scripts.export_recommendations markdown recommendations.md   # knowledge files / a skill
python -m scripts.export_recommendations jsonl recommendations.jsonl   # a RAG index
```

The Markdown is in the `app/knowledge/files/` format. Putting it in a region
folder there makes the bot use it as trusted local knowledge.

## Deployment

Targets an Ubuntu EC2 instance behind Apache, with HTTPS via Certbot and
deploys via GitHub Actions. See `deploy/` for the actual config.

**Live deployment:** `window-to-the-north.co.il` (DNS + HTTPS already
configured — this is the `<domain>` used in `./deploy/setup.sh` and
`apache-concierge.conf` below) → <https://www.window-to-the-north.co.il/chatbot/nahariya>.

**Bootstrap a new server** (clone the repo to `/home/ubuntu/hotel-concierge-bot`
first, then create `.env` there from `.env.example` with real values):

```bash
git clone <this-repo-url> /home/ubuntu/hotel-concierge-bot
cd /home/ubuntu/hotel-concierge-bot
cp .env.example .env   # fill in real values — never commit this file
./deploy/setup.sh <domain> <email>
```

This installs system packages, creates a venv, installs the `concierge`
systemd service (runs `uvicorn` on `127.0.0.1:8000`), and configures Apache
as a reverse proxy. It's safe to re-run.

**Issue the HTTPS certificate** once DNS for your domain points at the
server (the command above prints this at the end too):

```bash
sudo certbot --apache -d <domain> -m <email> --agree-tos --redirect
```

Certbot copies the site config into `concierge-le-ssl.conf` for HTTPS, and
deploys don't touch Apache. So a later change to `deploy/apache-concierge.conf`
must also be made by hand in both files under `/etc/apache2/sites-available/`.
Requests over 1 MB are refused by the app itself (`app/body_limit.py`).

**Set up GitHub Actions deploys** (push to `main` → SSH in, `git pull`,
reinstall deps, restart the service): add these repo secrets under
*Settings → Secrets and variables → Actions*:

- `EC2_HOST` — the server's public IP or domain
- `EC2_USER` — `ubuntu`
- `EC2_SSH_KEY` — the private key matching a public key in the server's
  `~/.ssh/authorized_keys`

## Local-only data (not in this repo)

Real hotel knowledge content — the business names, addresses, and
recommendations this bot was piloted with — is intentionally excluded from
git so none of it ends up in a public repo. The convention is private by
default: any file directly inside `app/knowledge/hotel_skills/` or inside a
region folder under `app/knowledge/files/` is gitignored unless explicitly
allowlisted in `.gitignore`, so a new hotel's files need no `.gitignore`
edit to stay private. A handful of files are explicitly allowlisted as
public, fictional examples showing the exact format to follow — see the
two sections below.

### `app/knowledge/hotel_skills/<your-hotel-id>.md`
**Purpose:** the hotel's WhatsApp onboarding greeting plus tone/branding
instructions, appended to the AI system prompt for every chat with that
hotel's guests. Pointed to per-hotel by `HotelSettings.hotel_skill_path`.

**Format:** plain text, freely mixing the greeting and the tone
instructions — see the tracked example at
[`app/knowledge/hotel_skills/example.md`](app/knowledge/hotel_skills/example.md):
```
ברוך הבא למלון הדוגמה. אנו שמחים לארח אותך. אני הצ'אט בוט של המלון,
אלווה אותך ואעזור לך לתכנן את החופשה ואת הביקור. אתה מוזמן להתייעץ איתי
לגבי הביקור.

טון: קליל והומוריסטי במידה, אבל תמיד מכבד ומועיל. אפשר להשתמש בהומור עדין
כשזה מתאים, אבל לא על חשבון דיוק המידע.
```

### `app/knowledge/files/<region>/<category>.md`
**Purpose:** regional knowledge-base entries (restaurants, attractions,
etc.) that `MarkdownFileSource.get_context(hotel_id, region, category)`
loads as context for that region's questions — this is the data that lets
`found_in_kb` be `true`.

**Format:** one or more YAML-frontmatter entries per file, each followed by
free-text body — see the tracked example at
[`app/knowledge/files/example-region/restaurants.md`](app/knowledge/files/example-region/restaurants.md):
```markdown
---
region: example-region
category: restaurants
name: Fictional Sushi Bar
tags: [סושי, קרוב למלון]
updated: 2026-08-01
---
כ-5 דקות הליכה ממלון הדוגמה. מומלץ לארוחה יושבת, לא רק למשלוחים.
```

### Syncing to the server

These files are gitignored on purpose, so `git pull` on the server (and thus
the GitHub Actions deploy) never fetches, touches, or overwrites them —
`deploy/sync-private-data.sh` pushes them there directly over SSH instead,
bypassing GitHub entirely.

Run it:
- once, right after bootstrapping a new server (`deploy/setup.sh`/`git pull`
  never populate these files, so a fresh server has none until you do);
- again any time you add or edit a knowledge/skill file locally.

Setup (one-time): copy `deploy/sync-private-data.env.example` to
`deploy/sync-private-data.env` and set `EC2_HOST` to the same server the
GitHub Actions deploy targets (reuses the same SSH access — no new
credentials needed). Then:

```bash
deploy/sync-private-data.sh --dry-run   # preview what would be copied
deploy/sync-private-data.sh             # actually sync
```

No service restart needed afterwards — these files are read fresh from disk
on every request. The script mirrors the entire `app/knowledge/files/` and
`app/knowledge/hotel_skills/` directories (public example files included —
harmless, since that's identical to what git already delivers there), so a
new hotel's private files are picked up automatically with no script or
`.gitignore` change needed — see the file-privacy convention below.
