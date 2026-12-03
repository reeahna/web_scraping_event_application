# Operations

## Environment variables

All configuration is environment-driven (`app/config.py`, pydantic-settings);
see `.env.example` for the full annotated list. Key groups: core
(`APP_ENV`, `DATABASE_URL`), security (`COOKIE_SECURE`, `BEHIND_HTTPS`,
`TRUSTED_HOSTS`, `MAX_REQUEST_BYTES`), rate limiting (`RATE_LIMIT_BACKEND`,
`REDIS_URL`), OAuth (`*_CLIENT_ID/SECRET`, `OAUTH_REDIRECT_BASE_URL`), geocoding
(`GEOCODING_*`), email (`EMAIL_*`), and AI (`AI_*`). Optional subsystems are all
disabled by default.

## Migrations, backup, restore, rollback

- Apply: `python -m alembic upgrade head`. Show: `alembic current`.
- **Backup** (Postgres): `pg_dump "$DATABASE_URL" > backup.sql` on a schedule;
  store off-box. **Restore**: `psql "$DATABASE_URL" < backup.sql` into an empty
  DB, then `alembic current` to confirm the revision.
- **Rollback**: redeploy the previous image; undo a migration only with a
  backup in hand: `alembic downgrade <previous_revision>`.

## Running the processes

Web and exactly one scheduler — see `docs/deploy-render.md`
and `docs/scheduler.md`. The scheduler is the single owner of all background work
(refresh, onboarding drain, geocoding drain, alert reminders/digests).

## Observability

- **Health**: `/health` (+ `/health/live`), **readiness**: `/health/ready`
  (DB, scheduler leader freshness, AI provider health, production blockers).
- **Operational dashboard**: `/admin/reports` (`reports.view`) — sources by
  status, onboarding queue, runs, validation errors, unsupported reports, drift
  proposals, geocoding failures, duplicate queue, recurrence truncations,
  geography exclusions, scheduler/AI health, and a paginated audit log. Safe
  fields only.
- **Structured logging + correlation IDs**: every request carries an
  `X-Correlation-ID`; audit rows and logs reference it. Configure log shipping
  at the platform level.
- **Error reporting (Sentry)**: unhandled exceptions return a redacted response
  and log with the correlation id. When `SENTRY_DSN` is set
  (`app/core/monitoring.py`), both processes also report to Sentry: crashes in
  web requests, anything logged at ERROR, and every failure a scheduler job
  catches (tagged `job`, e.g. `categorization`, `scheduled_run`, `heartbeat`).
  The scheduler leader checks in to the `bulletin-scheduler` cron monitor about
  once a minute, so Sentry alerts when the scheduler stops altogether. To stay
  in the free plan, tracing samples 2% of requests (`SENTRY_TRACES_SAMPLE_RATE`,
  never health checks or static files) and the same error from the same place is
  sent at most once every 30 minutes per process. No IP addresses, cookies or
  user details are sent. Unset `SENTRY_DSN` and nothing is sent anywhere. Setup
  steps are in `docs/deploy-render.md`.
- **Zero-event diagnostics**: when a preview or import reads no events, the run
  records what the source sent (`app/extraction/diagnostics.py`): status, final
  URL and redirects, content type and size, a verdict (`blocked`, `empty`,
  `different_page`, `listing_found_but_not_read`, `error_status`, `unclear`),
  how many elements each configured selector matched, and an outline of the
  page's elements and classes. It is shown on the run page under "What the
  source sent" and logged as one `zero events for website ...` line. Structure
  only: no page text but the title, an allowlist of headers (never cookies or
  authorization), no query-string values, and JSON keys without values.
- **Metrics**: derive from `/admin/reports` counts and `/health/ready`; none
  expose secrets.

## Retention policies

- **Events**: deactivated/archived events are retained (never auto-deleted);
  archiving is a prerequisite to deleting a city. Cancelled recurrence
  occurrences are hidden, not deleted.
- **Extraction runs / provenance / errors**: retain per your compliance window;
  prune with a scheduled `DELETE` on `extraction_runs`/`extraction_errors`/
  `event_provenance` older than the window (evidence retention).
- **Audit log**: retain for the compliance-required period; audits are
  append-only and never rewritten. Prune only by explicit, documented policy.
- **Geocode cache / alert deliveries**: retain; both are deduplication ledgers.
- **Visitor log** (`site_visitor_days`, `site_page_days`): deleted automatically
  after `VISIT_RETENTION_DAYS` (default 180) by the web process itself, once a day.
- **Sign-in history** (`sign_in_history`), **email sign-in codes** and **their
  limit counters**: deleted automatically by the scheduler's hourly
  `sign_in_retention` job (history after `SIGN_IN_HISTORY_RETENTION_DAYS`,
  default 180; codes and counters after a day), whether or not anyone asks for
  a code. Deleting an account deletes its codes and history at once.

## Privacy & deletion

- Personal data is limited to registered-user accounts and their saved
  events / follows / alert preferences, each scoped strictly to the owner.
- **User deletion**: deleting a `users` row cascades to sessions, saved events,
  follows, alert preferences, and external identities (FK `ON DELETE CASCADE`).
- **Email unsubscribe**: token-based, no login required (`/alerts/unsubscribe`).
- **Visitor log** (`/admin/visitors`, needs `reports.view`): counts public page
  views and which towns are looked at. It sets no cookie and stores no IP
  address. An anonymous visitor is a hash of (that day's random salt, IP, user
  agent, browser language); a signed-in visitor is a hash of the salt and their
  account, so their signed-out visits stay separate and anonymous. The
  salt is deleted when the day ends, so a hash can't be traced back to an IP and
  the same person can't be followed from day to day. A signed-in visitor's row
  names their account (`user_id`, set to null if the account is deleted). Bots,
  scripts, prefetches, HEAD requests, `/static`, `/health` and `/admin` are not
  counted. Counts are batched in memory and written every `VISIT_FLUSH_SECONDS`
  (default 60). Turn it off with `VISIT_TRACKING_ENABLED=false`.

## Secret rotation & incident recovery

See `docs/security.md` for rotating secrets.
