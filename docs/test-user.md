# The test account

Bulletin has one test account for trying the live site as an ordinary
signed-in visitor: saving events, following towns, setting alerts, sending a
suggestion or a bug report. It behaves exactly like a Registered User, but
what it does stays out of the admin queues and the visitor log.

## How access is protected

- **Only an email code opens it on the live site.** `TEST_USER_EMAIL` names
  the account. Its holder signs in with the 6-digit code sent to that inbox,
  the same as any visitor. Holding the inbox is the only credential, and it is
  never written down in this repository, in screenshots or in PR text.
- **Marked only by the server.** The account becomes the test account
  (`users.is_test_account`) only after a correct email code for that address.
  No form, page, admin screen or API field can set or clear the flag.
- **Never more than a Registered User.** Sign-in is refused if the account
  holds any other role, admins cannot assign it another role or take away
  Registered User, `SUPERADMIN_EMAIL` is never granted to it, and the app
  refuses to start if `TEST_USER_EMAIL` equals `SUPERADMIN_EMAIL`.
- **No social sign-in.** Google, Microsoft and the other providers are
  refused for the test address and for any account already marked as the test
  account, even if `TEST_USER_EMAIL` later changes.
- **No button on the live site.** "Sign in as the test user"
  (`TEST_LOGIN_ENABLED`) needs no credentials, so it exists only for
  development and staging, and the app refuses to start with it on when
  `APP_ENV=production`.
- **An admin can switch it off.** Deactivating the account on the admin Users
  page stops it signing in, like any other account.

Sign-in history and the audit log record every test-account sign-in in full
(marked "test account"), along with when the account was marked and every
reset.

## What is kept apart

| | Real accounts | The test account |
|---|---|---|
| Suggestions and bug reports | Listed, admins notified | Same checks and storage, marked Test, no notification, hidden from the admin list unless **Show test submissions** is ticked |
| Visitor log | Counted | Not counted while signed in. Views before signing in are anonymous and may still be counted |
| Saved events, follows, alerts | Work normally | Work normally |

## Turning it on (live site)

1. Email-code sign-in must be on (`EMAIL_SIGN_IN_ENABLED`, SMTP settings).
2. Set `TEST_USER_EMAIL` in the host's environment to an inbox you hold, for
   example a plus-address of your own mailbox. It must not be
   `SUPERADMIN_EMAIL`.
3. Sign in on `/auth/login` with that address and the code from the inbox.
   The account is created as a Registered User and marked as the test account.
   The admin Users list shows it with a Test label.

## Resetting it

Signed in as the test account, open **My Account**, then **Reset the test
account**. The page lists what is cleared (saved events, follows, alert
settings and inbox, its submissions, its other sessions) and what is kept (the
account, its test status and role, its sign-in and audit history). Type
`RESET` to confirm. Only the test account sees this, and the server refuses it
for any other account.

## Development and staging

Set `TEST_LOGIN_ENABLED=true` for the one-click button. It signs in to
`TEST_USER_EMAIL` (default `test-user@bulletin.invalid`, which has no inbox)
and follows the same rules as above.
