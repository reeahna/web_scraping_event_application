# Bulletin

A college-town events site. It imports event listings from local sources
(venue sites, university calendars, tourism boards, Eventbrite pages), keeps
them up to date on a schedule, and shows them town by town. Built with
FastAPI, SQLAlchemy/Alembic, Jinja2 and SQLite, with Playwright for sources that
need a real browser.

The HTML templates, CSS and JavaScript live in [`../frontend/`](../frontend/).
For deploying, see [`../docs/deploy-render.md`](../docs/deploy-render.md).

## Running it locally

```bash
cd backend
python -m venv venv
venv\Scripts\activate            # Windows; on macOS/Linux: source venv/bin/activate
pip install -e ".[dev]"
python -m playwright install chromium
python -m alembic upgrade head
uvicorn app.main:app --reload --port 8100
```

The site is then at http://localhost:8100 and the admin at `/admin`. To sign in
locally, set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `SUPERADMIN_EMAIL` in
`.env`, with `http://localhost:8100/auth/oauth/google/callback` as an authorized
redirect URI on the Google OAuth client.

To try the site as an ordinary signed-in person without any of that, set
`TEST_LOGIN_ENABLED=true`: the sign-in page then has a "Sign in as the test user"
button for a Registered User account (`TEST_USER_EMAIL`), created on first use.
It is for development and staging; the app refuses to start with it on when
`APP_ENV=production`. On the live site the test account signs in with an email
code instead; see `docs/test-user.md`.

### Browser tests

`tests/test_responsive_layout.py` (every page fits phone, tablet and desktop
screens) and `tests/test_browser_interactions.py` (menus, filters, town search,
share buttons, sign-in, sign-out and forms) drive real browsers against the app
on a local port with seeded test data. They run in Chromium by default:

```bash
python -m pytest tests/test_responsive_layout.py tests/test_browser_interactions.py -q
LAYOUT_BROWSERS=chromium,firefox,webkit python -m pytest tests/test_browser_interactions.py -q
```

Firefox and WebKit need `python -m playwright install firefox webkit`; a
browser that is not installed is skipped. Where Playwright cannot download a
browser, `PLAYWRIGHT_CHROMIUM_EXECUTABLE=/path/to/chrome` uses one already on
the machine. CI runs each engine in its own `browsers (...)` job.

Scraping runs in a separate process, never inside the web server. To have
imports run on their schedule locally, start it in a second terminal:

```bash
python -m app.scheduler
```

In production (`start.sh`) both run in one container, and the scheduler is
restarted on its own if it ever exits.

## How it fits together

**Public site.** `/` is a town chooser with type-ahead (by town, state or
university); there is deliberately no all-towns feed. `/city/{slug}` lists a
town's upcoming events with search, category/source/date filters, "Today" and
"This weekend" presets, a list/map toggle, and a "Hide categories or sources"
panel for leaving things out. `/events/{id}` is the event page. Events without
their own image get a category-matched Unsplash photo.

**For search engines and AI tools.** Pages are server-rendered, event and town
pages carry schema.org JSON-LD (an `Event` per event, an `ItemList` per town),
and `/sitemap.xml` lists every public page. `/robots.txt` names the main AI
crawlers (GPTBot, ClaudeBot, Google-Extended, ...) in the same group as `*`, so
they get the public pages and the same private-area rules. `/llms.txt` is a
plain-text guide to the site, and each town has an iCalendar feed at
`/city/{slug}/events.ics` that calendar apps can subscribe to. Each public event
page also has an "Add to calendar" link to `/events/{id}/event.ics`, a file holding
just that event (the same entry the town feed has for it).

**Accounts.** There are no passwords. People sign in at `/auth/login` with
Google, Microsoft, Facebook, X or Yahoo (each switches on when its client ID and secret are
set), or with a 6-digit code emailed to them (on when `EMAIL_SIGN_IN_ENABLED` is
true and an email backend is set up, see "Email" below), and the first sign-in
creates the account. A new account gets only the
**Registered User** role, which has no admin permissions. The address in
`SUPERADMIN_EMAIL` becomes Super Administrator when it signs in through a provider
that has verified it (Google) or with a code sent to it. Signed-in users can save events
(`/account/saved`), follow towns, set alert preferences (`/account/alerts`), and
delete their account from `/account`. Signing in lands on the homepage (admins
land in `/admin`) unless the person was on their way to a particular page.
Deleting an account really removes it, so the same email address can sign up
again later and gets a fresh, empty account. Starting a sign-in is limited to 30 per
address in 15 minutes.

**Email code sign-in.** The person types their address and gets a code that
works once, for 10 minutes. Asking again invalidates every earlier code, so only
the newest works. Only an HMAC-SHA256 of each code is stored
(`email_sign_in_codes`), keyed with `EMAIL_CODE_SECRET` (32+ characters, never in
the database; email sign-in stays off without it). A correct code is claimed with
one conditional database update, so two requests racing with the same code
cannot both sign in. Limits: 5 codes per address per hour, 60 codes for the
whole site per hour (`EMAIL_CODES_SITE_PER_HOUR`) and 400 per UTC day
(`EMAIL_CODES_SITE_PER_DAY`, set it under the sender's daily quota), 5 wrong
guesses per code.
Per-IP limits (10 code requests per IP address per hour, 30 wrong codes per IP
address per 15 minutes) exist but stay off (`EMAIL_CODE_IP_LIMITS_ENABLED=false`)
until the app has one shared, verified way to find a visitor's real IP behind
Render's proxy: today every request appears to come from the proxy, and
`X-Forwarded-For` can be forged. They are fixed windows counted in the database (`sign_in_rate_counters`,
keyed by a hash of the address, never the address itself), and each request takes
its slot with one conditional update (`count < limit`), so they hold across
workers, instances, restarts and simultaneous requests without Redis. The page looks the same, and the email is
sent after the response, whether the address has an account, is disabled, has
hit its hourly limit or (with `REGISTRATION_ENABLED=false`) is new. Every sign-in
(any method), code request and code rejected goes in `sign_in_history`, which is
deleted with the account and after `SIGN_IN_HISTORY_RETENTION_DAYS` (180). The
scheduler deletes expired history, codes and counters every hour, so this holds
even when nobody asks for a code.

**Email.** `EMAIL_BACKEND=smtp` sends through any SMTP server, always over TLS.
A free option is a Gmail account with 2-step verification and an
[app password](https://myaccount.google.com/apppasswords): `SMTP_HOST=smtp.gmail.com`,
`SMTP_PORT=587`, `SMTP_USERNAME` and `EMAIL_FROM` = the Gmail address,
`SMTP_PASSWORD` = the app password (Gmail allows about 500 messages a day).
`EMAIL_SIGN_IN_ENABLED` and `EMAIL_ENABLED` (alerts) switch the two uses on
separately. `EMAIL_BACKEND=console` logs messages, codes included, for local
development; it is refused for sign-in codes in production.

The privacy policy and terms are at `/privacy` and `/terms`.

**Admin** (`/admin`). Roles are Super Administrator, Administrator, Editor and
Registered User, and every admin action is permission-checked and audited.
Only a Super Administrator can grant the two administrator roles, and the last
active Super Administrator cannot be removed.

- *Towns* (`/admin/cities`): towns, their universities, and whether they are
  shown.
- *Sources* (`/admin/websites`): each website scraped for a town. Adding one
  runs detection (which known listing format is it?), proposes a configuration,
  previews the events it would import, and waits for approval before anything is
  stored. Bulk onboarding accepts many URLs or a CSV at once, and
  auto-onboarding policies decide how much of that runs without a person.
- *Events* (`/admin/events`): review, archive, fix a category or a location,
  and resolve possible duplicates. Scraped fields (title, dates, URL and so on)
  are never edited by hand; corrections are stored alongside them.
- *Categories and rules*: 14 seeded categories and keyword/venue/source rules
  that assign them. With a Groq or Gemini key, the scheduler also labels new
  events with AI; *AI labeling* (`/admin/ai-labeling`) shows the queue, events
  the AI could not label, and the tokens and rate limits of recent requests.
- *Scheduler*, *Reports*, *Notifications*: run status, failures, and the health
  of each source.

**Importing.** Every source is described by data, not code: one of 13 listing
formats (JSON-LD, WordPress, The Events Calendar, LiveWhale, Simpleview, ICS,
RSS, generic HTML cards, and others) plus selectors and settings. The pipeline
is fetch → detect → extract → normalize → validate → de-duplicate → store. A
source that only renders in a browser falls back to a restricted headless
Chromium. Sources that fail repeatedly are flagged for review.

**What counts as an event.** Imports leave out anything a person cannot
actually go to: online-only sessions, conferences, certification courses,
internal staff/faculty business ("faculty meeting", "employees only", "by
invitation"), and calendar entries that are deadlines or reminders ("Last day
to drop", "Registration closes", "Fall Break"). The rules are in
`app/services/attendability.py`. The site is for college students, so imports
also leave out what is aimed at someone else (business networking, finance and
real-estate masterclasses, research seminars, toddler story times, class reunions), room
bookings and class sections a campus calendar publishes, and listings marked
cancelled. Each import run records how many it left out
(`not_attendable_excluded:N`), and an event imported before the filter existed
is taken down the next time its source lists it.

**Only the source's own town.** An event whose address names another town
(an Eventbrite Bloomington page lists Indianapolis events too) is left out and
counted as `outside_home_town_excluded:N`. Events with no town in their address
are kept. IU's calendar has no addresses, so events filed under another
campus's calendar (`events.iu.edu/indianapolis/...`, `/southbend/...`) are left
out by their link. A school team's away game ("Women's Soccer at Ohio") or a
tournament named for another host ("Men's Golf Purdue Fall Invitational") is
left out too. A source with its own geographic filter is left to that filter.
The scheduler takes down anything already imported that these rules now leave
out when it starts and once a day after. See `app/services/home_town.py`.

**Listed once.** When several sources list the same title on the same day in
the same town, the public listings, counts, map and sitemap show it once. The
other copies keep their own page and still show under their own source's
filter.

## Configuration

Settings come from environment variables or `backend/.env`. Copy
`.env.example` to start. Everything optional is off by default, and the app runs
without any of it.

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_URL` | `sqlite:///backend/app.db` | Database |
| `APP_ENV` | `development` | `production` turns on the readiness checks at `/health/ready` and hides the API docs |
| `APP_NAME` | `Bulletin` | Site name shown everywhere |
| `PUBLIC_BASE_URL` | `http://localhost:8100` | Used for canonical links and the sitemap. On Render it is picked up automatically |
| `APP_TIMEZONE` | `UTC` | Decides what "today" means for the listings |
| `REGISTRATION_ENABLED` | `true` | Whether a first sign-in creates a new account |
| `SUPERADMIN_EMAIL` | unset | Google address that becomes Super Administrator on sign-in |
| `TEST_LOGIN_ENABLED` | `false` | "Sign in as the test user" button for development/staging; refused with `APP_ENV=production` |
| `TEST_USER_EMAIL` | `test-user@bulletin.invalid` | The test account's address. On the live site, an email-code sign-in to it marks the account as the test account (`docs/test-user.md`). Must differ from `SUPERADMIN_EMAIL` |
| `BROWSER_EXTRACTION_ENABLED` | `false` | Headless-browser fallback for sources that need it |
| `BROWSER_MAX_CONCURRENT` | `1` | Headless browsers one process runs at once (a few hundred MB each) |
| `ATTENDABILITY_FILTER_ENABLED` | `true` | Leave out non-events (see above) |
| `UNSPLASH_ACCESS_KEY` | unset | Placeholder photos for imageless events |
| `GROQ_API_KEY` | unset | AI categorization of new events with Groq (used instead of Gemini when set) |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model for categorization |
| `AI_DESCRIPTION_CHARS` | `600` | How much of each event's description the AI labeler reads |
| `GROQ_PROMPT_LAYOUT` | `single` | `split` sends the fixed instructions as their own message so Groq can cache them |
| `GROQ_BATCH_SIZE` | `25` | Events per labeling request (trimmed further when `GROQ_MAX_PROMPT_TOKENS` is set) |
| `GROQ_MAX_PROMPT_TOKENS` | `0` (off) | Estimated prompt size a labeling request is cut down to (`6500` suits an 8K tokens-per-minute limit) |
| `GROQ_EVAL_CANDIDATE_MODEL` | `openai/gpt-oss-20b` | Model the AI labeling page's evaluation compares with `GROQ_MODEL` |
| `GROQ_FALLBACK_MODEL` | unset (off) | Backup Groq model (its own free quota) used only while `GROQ_MODEL` is rate limited. It gives provisional categories to events `GROQ_MODEL` has never labeled, never hides an event or replaces a label or override, and every event it labels stays queued for `GROQ_MODEL` to verify |
| `AI_LABEL_REUSE_MODE` | `off` | Category reuse for repeated events: `off`, `shadow` (records what reuse would do, changes no event, still sends every event to the model) or `on`. Only the category is reused, never keep/hide. See `../docs/ai-label-reuse.md` |
| `GEMINI_API_KEY` | unset | AI categorization with Gemini, when no Groq key is set |
| `GEMINI_FALLBACK_MODEL` | unset | Second Gemini model to try when the main one answers 503 "overloaded" |
| `GEOCODING_ENABLED`, `GEOCODING_PROVIDER` | off | Fill in map coordinates from addresses |
| `EMAIL_ENABLED`, `EMAIL_BACKEND` | off, `noop` | Alert emails; backend `noop`, `console` or `smtp` |
| `EMAIL_SIGN_IN_ENABLED` | `false` | Sign in with a code sent by email (needs a backend that sends and `EMAIL_CODE_SECRET`) |
| `EMAIL_CODE_SECRET` | unset | Key the codes are hashed with, 32+ characters; keep it out of the database and backups |
| `EMAIL_CODES_SITE_PER_HOUR` | `60` | Sign-in codes the whole site may send per hour |
| `EMAIL_CODES_SITE_PER_DAY` | `400` | Sign-in codes the whole site may send per UTC day; keep it under the sender's daily quota (Gmail about 500) |
| `EMAIL_CODE_IP_LIMITS_ENABLED` | `false` | Per-IP code limits; keep off until visitor IPs can be trusted behind the proxy |
| `SIGN_IN_HISTORY_RETENTION_DAYS` | `180` | How long sign-in history rows are kept (the scheduler cleans up hourly) |
| `EMAIL_FROM` | `alerts@example.com` | Sender address (with Gmail SMTP, the Gmail address) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` | unset, `587` | SMTP server for `EMAIL_BACKEND=smtp` |
| `CONTACT_EMAIL` | unset | Shown on the privacy policy and terms |
| `GOOGLE_/MICROSOFT_/FACEBOOK_/X_/YAHOO_CLIENT_ID` and `_SECRET` | unset | Sign-in providers; set at least one (Google for the admin) |
| `OAUTH_REDIRECT_BASE_URL` | `PUBLIC_BASE_URL` | Base of the provider callback URLs, if different from the site's address |
| `COOKIE_SECURE`, `BEHIND_HTTPS`, `TRUSTED_HOSTS` | off | Set in production (already in `render.yaml`) |
| `RATE_LIMIT_BACKEND`, `REDIS_URL` | `memory` | Use `redis` to share rate limits across processes |
| `SENTRY_DSN` | unset | Report errors (web, scheduler jobs, a stopped scheduler) to Sentry; nothing is sent when unset |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.02` | Share of web requests traced for performance; `0` turns tracing off |
| `SENTRY_ENVIRONMENT` | `APP_ENV` | Environment name shown in Sentry |

## Scripts

Run from `backend/` with the venv active.

| Script | Use |
|---|---|
| `scripts/create_superadmin.py` | Make an email a Super Administrator ahead of its first sign-in (`SUPERADMIN_EMAIL` does this too) |
| `scripts/hide_unattendable_events.py` | List (or with `--apply`, deactivate) existing events the import filters would now leave out, including out-of-town ones |
| `scripts/categorize_events.py` | Seed the starter category rules and re-run them over every event |
| `scripts/categorize_events_ai.py` | Label events with Gemini (`--only-other`, `--force`, `--limit N`) |
| `scripts/fetch_category_photos.py` | Refill the placeholder photo pool now (the scheduler also does this when it is small) |
| `scripts/check_links.py` | Crawl the whole site for broken links and dead form targets |
| `scripts/release.py` | Cut a release: turn `CHANGELOG.md`'s Unreleased notes into the next version (`minor`, `patch` or `major`, optional `--name`) and bump `pyproject.toml` |

## Tests and checks

```bash
python -m ruff check .
python -m pytest            # about 2-3 minutes
```

Tests use their own database (`tests/test_app.db`). CI
(`.github/workflows/ci.yml`) runs Ruff, a migration round trip, and the suite on
every pull request and every push to `main`, plus the migrations against
PostgreSQL.

After changing a model, add a migration (`python -m alembic revision -m "..."`)
and check it both ways:

```bash
python -m alembic upgrade head
python -m alembic downgrade -1
python -m alembic upgrade head
```
