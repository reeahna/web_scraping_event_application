# Security

## Transport & headers

- TLS terminated upstream; set `BEHIND_HTTPS=true`. `SecurityHeadersMiddleware`
  then adds HSTS plus, always: a Content-Security-Policy, `X-Frame-Options:
  DENY` (clickjacking), `X-Content-Type-Options: nosniff`, and a referrer
  policy. The CSP (`CONTENT_SECURITY_POLICY`) restricts scripts/styles to self
  plus the pinned Leaflet CDN and forbids framing (`frame-ancestors 'none'`).
- `TRUSTED_HOSTS` enables Host-header validation (`TrustedHostMiddleware`).
- `MaxBodySizeMiddleware` rejects oversized requests (413) by Content-Length.

## Sessions & auth

- Session tokens are random; only their hash is stored (`UserSession`). A new
  token is minted on every login — session-fixation safe.
- Cookies: `HttpOnly`, `SameSite=Lax`, `Secure` in production (`COOKIE_SECURE`).
- CSRF: double-submit token on every state-changing form/POST (`app/core/csrf`).
- Sign-in is social (Google, Microsoft, Facebook, X, Yahoo) or a one-time code sent
  by email. There is no password login, so no password or reset token is ever stored.
- Email codes: 6 random digits (`secrets`), valid 10 minutes, single use, stored only
  as an HMAC-SHA256 keyed with `EMAIL_CODE_SECRET`, which is not in the database, so
  a database-only copy cannot be brute-forced back to live codes. A new request
  invalidates every earlier code for the address. A correct code is claimed with a
  single conditional UPDATE (unused, not invalidated, unexpired, guesses left) that
  must change exactly one row; wrong guesses are counted with an atomic increment.
  5 wrong guesses end a code. Requests are limited per address (5/hour) and for
  the whole site (`EMAIL_CODES_SITE_PER_HOUR`, 60/hour, and
  `EMAIL_CODES_SITE_PER_DAY`, 400 per UTC day, under the sender's daily
  quota). Per-IP limits (10
  requests/hour, 30 wrong codes per 15 minutes) are behind
  `EMAIL_CODE_IP_LIMITS_ENABLED`, off by default: behind Render's proxy
  `request.client.host` is the proxy, and `X-Forwarded-For` is visitor-supplied
  (uvicorn only trusts it from 127.0.0.1), so there is no trustworthy per-visitor
  key yet. They will be turned on once the shared trusted client IP helper exists
  and Render's header chain has been confirmed in production. These are fixed windows in
  `sign_in_rate_counters` (keys hold a SHA-256 of the IP or email address), taken
  with one conditional `UPDATE ... SET count = count + 1 WHERE count < limit`, so
  they are shared across workers, survive restarts and cannot be exceeded by
  simultaneous requests (no dependence on the process-local rate limiter). A code
  check takes its slot before the code is examined and a correct code returns it.
  Creating an account on a correct code is one transaction with its role; if the
  same address is created at the same moment by another sign-in, the unique email
  rejects the duplicate and the existing account is used. The reply, and its timing (the email is sent after
  the response), are the same whether the address has an account, is disabled, is
  over its hourly limit or is new while registration is closed. A correct code
  counts as a verified address: it marks the email verified and unlinks unverified
  social sign-ins on the account.
- `SUPERADMIN_EMAIL` grants Super Administrator, but only on a sign-in that proves
  the address: a provider that verifies it (Google) or an emailed code. Microsoft,
  Facebook, X and Yahoo sign-ins can't claim it.
- The test account (`TEST_USER_EMAIL`, see `docs/test-user.md`) is marked only by
  the server after a correct email code for that address, signs in only by email
  code (social providers are refused for it), and is refused at sign-in if it
  holds any role but Registered User. Admins cannot give it another role, and
  `SUPERADMIN_EMAIL` can never be the same address. Its sign-ins stay in the
  sign-in history and audit log.
- Registered users hold **zero** administrative permissions by default.

## OAuth (Phase 14)

Authlib-based; providers are credential-gated (disabled without id+secret).
State is one-time and expiring; OIDC nonce is carried through; account linking
happens only on a provider-**verified** email; an unverified email never
hijacks an existing account, and when a verified sign-in joins an account any
unverified sign-in already on it is unlinked; disabled users are rejected; redirects are
allowlisted to local paths. No third-party password or provider token is stored.

## SSRF & outbound safety

Every outbound fetch (HTTP and the browser strategy) is SSRF-validated —
private/loopback/non-http(s) targets are refused, and the browser re-validates
every subrequest. Challenge/login walls are reported blocked, never solved.

## Secrets

- Never in `SiteConfiguration` (schema rejects env-var references and raw
  secrets). API keys reach outbound headers only via `secret_header_refs`
  (`env:NAME`), resolved at request time and never stored, logged, or audited.
- Provide secrets via environment/secret manager; never commit `.env`.
- **Rotation**: change the value in the secret store and restart the affected
  processes; nothing caches secrets on disk.

## Admin access key

An automated job (the daily source-maintenance task) can use the admin pages
without an OAuth sign-in by sending `Authorization: Bearer <ADMIN_API_KEY>`.

- Off unless both `ADMIN_API_KEY` (at least 32 characters; a shorter value is
  ignored) and `ADMIN_API_KEY_USER_EMAIL` are set.
- The request acts as that existing, active account: its roles decide what is
  allowed, and its audit trail records what was done. Use an account with only
  the permissions the job needs.
- It replaces only the session cookie. Forms still need the CSRF token, which
  the job reads from the cookie a page load sets, like a browser.
- The key is compared in constant time and never logged. A wrong key, or a
  missing or disabled account, is refused like a signed-out request.
- Keep it in Render's environment settings and the job's own secret store, never
  in the repository or a chat. Rotate by changing it in both places.

## Redaction

- Logs and the operational dashboard surface counts and safe fields only —
  never secrets, cookies, auth headers, tokens, credentials, raw source
  content, audit before/after payloads, or another user's preferences.
- Error responses are generic; correlation IDs tie a user-visible error to
  server logs without leaking internals.

## Rate limiting

Development uses an in-process limiter (not production-grade). Production must
use a shared backend (`RATE_LIMIT_BACKEND=redis`, `REDIS_URL`); `/health/ready`
flags the in-process limiter as a blocker.

## Compliance

- **robots.txt / source terms**: onboarding is per-source and admin-reviewed;
  review each source's terms and robots directives before approving. Respect
  configured rate limits (`FetchConfig.rate_limit_delay_seconds`, the schedule
  interval floor of 15 minutes).
- **Nominatim**: geocoding is disabled by default; when enabled it sends a
  descriptive User-Agent and rate-limits to ≤1 request/second per Nominatim's
  usage policy, and caches by address hash to minimise requests.
- **Provider terms**: OAuth and any AI provider are used only under their
  terms and only when explicitly configured.
- **Privacy / deletion / retention**: see `docs/operations.md`.
