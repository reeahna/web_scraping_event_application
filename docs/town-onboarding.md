# Town onboarding runbook

How a new college town goes from "requested" to "routine monitoring" in
Bulletin. It is written for whoever runs onboarding (an administrator or Claude)
and ties together the pieces that already exist:

- the daily college town routine in the "Find event sites with Bright Data"
  project thread, which researches one town a day;
- the research workspace in the project files (`event-sites/`: the spreadsheet,
  `requested-towns.md`, `brightdata-handoff.md`, `daily/progress.md` and
  `tools/day.py`);
- the repository import (`backend/data/college_towns/`, see its `README.md`);
- the app's onboarding pipeline (`docs/automatic-onboarding.md`) and scheduler
  (`docs/scheduler.md`).

This runbook does not replace the routine. The routine owns the research and
the town CSV; this document is the checklist around it and the definition of
what each approval covers.

## Ground rules

These hold at every stage. When a stage below seems to say otherwise, these win.

1. **The owner approves each town once.** A push to `main` deploys (Render
   auto-deploys every push) and queues onboarding, so no town is pushed until
   the owner approves its research package. That one approval also authorizes
   the whole source pipeline for the sources in that package: drafts,
   configuration, previews, ordinary fixes, approval, activation, imports,
   schedules and first-run checks, within the limits below (see
   [Delegated source onboarding](#delegated-source-onboarding)). Only the
   [exceptions](#exceptions-that-go-back-to-the-owner) come back to the owner.
   Anything outside the approved package (a source not in it, an existing
   approved source, another town) is not covered.
2. **No new paid services or unexpected costs.** Bright Data is used only by the existing research
   routine, for search and for opening candidate listing pages. It is never used
   to import events, never to get past a site that refuses Bulletin (403,
   Cloudflare, a bot wall), and never added to a source's configuration.
3. **Never bypass a block.** A new source whose first fetch is refused goes to
   Blocked with its reason kept. An existing source that fails three runs in a
   row becomes Failing (imports paused), not Blocked; changing its status is a
   separate approval (see stage 8). One normal, read-only visit in a person's browser is the
   furthest a check goes, and only when the owner approves it.
4. **Browser extraction stays off.** Production runs with
   `BROWSER_EXTRACTION_ENABLED=false` on a 512 MB instance; Chromium launches
   caused the Nov 24 out-of-memory restarts. A source whose detected
   configuration needs the browser is never previewed or activated; it waits for
   a feed or a plain-HTTP alternative.
5. **Never delete or archive events, and never weaken extraction safeguards**
   to make a source pass. Keep administrator corrections, overrides and
   confirmed duplicate links.
6. **One deploy at a time.** Merge or push one change, let the deploy and both
   delayed startup sweeps finish, and verify production before the next.
7. **Commits use the owner's Git identity**, with no AI attribution, and no
   em dashes anywhere (see `CLAUDE.md`).

## Stages at a glance

| Stage | Who acts | Production change? | Approval needed before |
|---|---|---|---|
| 0. Pick the town | Routine | No | Nothing |
| 1. Research sources | Routine (Bright Data search and page reads) | No | Nothing |
| 2. Research package | Routine | No | Nothing; the package is the request |
| 3. Deployment gate and push | Routine | Yes: deploy, town created, sources queued | **Owner approves the package** (this is the one approval) |
| 4. Review the onboarding batch | Routine | No | Nothing: covered by the package approval |
| 5. Fix, approve, activate | Routine | Yes | Nothing, unless a source hits an exception |
| 6. One manual import each, then schedules | Routine | Yes | Nothing, within the resource limits |
| 7. First runs and the onboarding report | Routine | No | Nothing; the report lists any exceptions |
| 8. Routine monitoring | Daily checks and inbox review | Only as their own rules allow | Per change |

The daily routine in the Bright Data thread researches one town a day, posts its
research package and stops. Once the owner approves a package, the routine
pushes the town (one per deploy, after the deployment gate) and then carries
every source in the package through stages 4 to 7 on its own. The owner gets
one consolidated onboarding report per town instead of a request per source.
The routine's prompt is kept in the project files under `town-onboarding/`
(the newest `routine-prompt-<date>.md`), and towns are tracked in
`event-sites/pending-towns.md` (see [Approval tracking](#approval-tracking)).

This restores how onboarding worked in November, when a pushed town's sources
were reviewed, approved, activated and scheduled by the daily "Daily source
approvals and config fixes" run without a request per source, and keeps the
package approval and safeguards added since then.

## Stage 0: pick the town

1. Read `event-sites/requested-towns.md`. If anything is under "Waiting", take
   the first line. It gets the next unused Day number, added as a new row on the
   Towns tab of `event-sites/college-town-event-sites.xlsx`.
2. Otherwise take the lowest Day number on the Towns tab not yet logged in
   `event-sites/daily/progress.md`.
3. Decide the town's record (one line each, all needed later):
   - **City name**: the municipality the events are in, unique among towns.
   - **State**: two-letter code.
   - **Slug**: `<town>-<state>` in lower case, for example `auburn-al`.
   - **Universities**: full names, several separated by `;`.
   - **Timezone**: an IANA zone such as `America/Chicago` or
     `America/Indiana/Indianapolis`. Never `EST`, `CST` or another
     abbreviation.
4. Town rules (from `brightdata-handoff.md`):
   - A campus that is not its own city uses the municipality around it
     (Chestnut Hill is Newton, SMU is Dallas).
   - No county-wide or regional visitor bureaus. A bureau's town-only
     sub-calendar is fine (Raleigh uses Visit Raleigh's Raleigh-only one).
   - Skip athletics calendars: they list away games.
5. Check the town is new: search Admin > Cities for the name and slug. If it
   exists, this is an expansion of an existing town; say so in the package and
   don't add a `cities.csv` row.

## Stage 1: research sources

Target: **at least 8 sources, at least 3 on campus and at least 3 in town**, up
to about 12. Fewer is acceptable only with a written reason (stage 2).

Where to look:

- **Campus**: the main events calendar, the student organization platform
  (CampusGroups, Presence, Engage), the student union or activities board, the
  performing arts center, campus museums, the music school.
- **Town** (that town only): the downtown district, the city calendar, the
  public library, music and arts venues and theaters, the arts council, the
  local newspaper's calendar.

Every source must be:

- the listing page itself, public, with upcoming events dated from today on
  (open it and confirm real dates);
- not Facebook, Instagram, X, Eventbrite, Meetup, a ticket seller, AllEvents or
  a PDF;
- **not already in Bulletin.** Search Admin > Websites for the source's host
  before adding it, and check the spreadsheet's All sources tab. The onboarding
  queue refuses exact duplicate URLs, but a different path on the same calendar
  (a venue page that is a filter of the main calendar) still overlaps. List any
  overlap in the package instead of silently adding it.

Prefer, in this order: an ICS or other published feed, a page with structured
data (Localist, LiveWhale, The Events Calendar, JSON-LD), then plain HTML with
dates. Note anything that will likely need a browser (content that only appears
after scripts run): it will not be activated.

If Bright Data refuses a page (an `X-Brd-Error`, .gov KYC, robots or
similar), mark the source needs-check. Don't retry it, in the built-in browser
or any other way; list it in the package and ask the owner before any further
visit.

Record the research with `tools/day.py <spec.json>` from `backend/`: it updates
the spreadsheet, writes `event-sites/daily/<day>-<slug>.csv`, validates it with
the app's `parse_csv`, and appends the day to `progress.md`. The CSV format is
`url,name,source_display_name,city_slug,timezone`.

## Stage 2: research package

Nothing is pushed yet. Compute the CSV's SHA-256
(`sha256sum event-sites/daily/<day>-<slug>.csv`), post the package in the Bright
Data thread with the CSV attached, add a row to `event-sites/pending-towns.md`
with status "Waiting on ahna", and add the town to the Project Workboard under
Waiting on Me. Use the template in [Package templates](#package-templates). Then
stop.

The package answers: which town record will be created, which sources will be
queued, why each is a real listing for this town, what overlaps, and what is
likely to fail. The owner approves, rejects or defers it. A rejected or
deferred town keeps its research files in the project files and is never
pushed; the routine moves on to the next town by its usual rules.

### Approval tracking

`event-sites/pending-towns.md` has one row per town: Day, town and slug, package
date and link, CSV file, CSV SHA-256, the `cities.csv` row for a new town,
status, approval date and link to the owner's message, the approval's scope,
and the commit SHA once pushed. Statuses: Waiting on ahna, Approved, Pushing, Pushed, Onboarding,
Monitoring, Needs re-approval, Rejected, Deferred. Pushed means the commit is
on `main`; Onboarding means stages 4 to 7 are under way; Monitoring means the
onboarding report has been posted and the town is in routine monitoring.

- An approval covers only the exact package and CSV version reviewed (its
  checksum). If the CSV changes afterwards, the row goes to Needs re-approval
  and a new package is posted.
- An approval authorizes adding that town to the repository, pushing it, and
  onboarding the sources in that exact CSV under
  [Delegated source onboarding](#delegated-source-onboarding). It never covers
  a source that is not in the CSV, an existing approved source, or any of the
  [exceptions](#exceptions-that-go-back-to-the-owner).
- **Scope** is either Full pipeline or Push only. Every approval given after
  delegated onboarding took effect is Full pipeline. Approvals given before it
  (Columbia, SC, approved 2026-12-03) are Push only, unless the owner extends
  one, which changes that row to Full pipeline with a link to the owner's
  message.
- A Push only town's sources follow the earlier per-source process: after the
  push the routine posts an onboarding results package (the stage 4 review,
  read-only) and acts on each source only as the owner names it. Nothing about
  it is delegated.
- **One owner per town.** Every town in the tracker, whatever its scope or
  status, is handled only by this routine. The "Daily source approvals and
  config fixes" run never approves, activates, schedules or reconfigures a
  source from a town listed in `pending-towns.md`, so the two runs never act on
  the same town and a Push only town is never approved by default.
- Never expand an approved package. A replacement or extra source found later
  goes into a new package (for an existing town, an expansion package) and
  needs its own approval.

## Stage 3: deployment gate and push

Only for a town whose row is Approved, and only one town per run. A town still
waiting for approval is never pushed. Before pushing, recompute the CSV's
SHA-256; if it no longer matches the approved one, don't push (back to stage 2).

**Deployment gate** (all five must hold, checked on Render right before the
push; the owner's rule since Nov 24):

1. Memory has room: the web instance is well under 512 MB (record the number).
   Onboarding runs as soon as the new scheduler leader takes over, with no
   delay and before the sweeps, so the first minute after takeover is the
   moment of highest risk.
2. No out-of-memory restarts recently (none since the last deploy settled).
3. Exactly one healthy scheduler leader. `/health/ready` returning 200 only
   shows that a leader is present and fresh, so also check that Admin >
   Scheduler's "Held by" line names a single holder and that the Render logs
   show one "took over as leader".
4. Both delayed startup sweeps of the last deploy have finished. A sweep that
   hides 0 events logs nothing, so confirm this from timing (about 2 and 7
   minutes after leader takeover) and from the memory steps, not from log
   lines.
5. No other deploy is running or queued, and the coordinator confirms the
   deploy slot is free.

If any check fails, don't push. Report it and keep the CSV local.

**Push** (one approved town at a time):

1. `git fetch origin main` and work from an up-to-date `main`. Run
   `git status --porcelain`: if there are changes not made for this town, stop
   and report them. Never commit them.
2. Check `main` first. If `backend/data/college_towns/<day>-<slug>.csv` is
   already there with the same SHA-256 (and, for a new town, the slug is already
   in `cities.csv`), the push already happened: record that commit
   (`git log -1 --format=%H origin/main -- <file>`), mark the row Pushed and
   don't commit again. If the file is there with a different checksum, stop and
   ask the owner.
3. Mark the row Pushing. Copy the CSV to `backend/data/college_towns/`, and
   append the approved row to `backend/data/college_towns/cities.csv` only if the
   slug is not there yet (`name,slug,state_or_region,universities,timezone`).
4. From `backend/`: `python -m pytest tests/test_college_towns.py -q` and
   `python -m ruff check .`.
5. Commit only those files, under the owner's Git identity with no AI
   attribution, and push. Record the commit SHA and mark the row Pushed.
6. Stop pushing: watch the deploy until both sweeps finish, and record peak
   memory, restarts and the onboarding batch number. No other town is pushed
   until this deploy has settled.

**Interrupted push.** A row left at Pushing is resolved before anything else:
if `main` has both the exact CSV (same checksum) and the city row, record the
commit and mark it Pushed; if it has neither and the working tree is clean,
retry from the gate; if it has only part, or anything is unclear, stop and ask
the owner. Never create a duplicate commit, city or onboarding batch.

What the push does: on scheduler start the import creates the town (an existing
town is never changed) and queues the file once as an onboarding batch
(correlation id `college-towns:<file name>`, so a redeploy never queues it
twice). Each job fetches the page, detects the pattern, drafts a configuration
and previews it without saving events. Automatic approval and activation are
off in the app, so every source waits in Detected, Needs review, Unsupported,
Blocked or Draft until the routine works through it in stages 4 to 6. A source
whose first fetch is refused still gets a Website, in Blocked or Draft,
inactive and unscheduled, with the reason kept.

## Delegated source onboarding

The owner's approval of a town package covers every source in that package from
draft to first imports. The routine works through stages 4 to 7 without asking
again, and asks only about the [exceptions](#exceptions-that-go-back-to-the-owner).
It never asks for per-source approval of a source that meets the criteria below.

### Criteria for approving a source

The routine approves and activates a source on its own only when all of these
hold, judged from its preview and the source page:

1. **Legitimate and public.** It is the organization's own public listing, with
   no sign-in, paywall or access restriction.
2. **Serves the approved town.** Its events are in the approved town or on its
   university's campus there. The out-of-town filter may drop a few events (a
   touring concert), but the source as a whole belongs to the town.
3. **Upcoming, relevant events.** The preview shows real events dated from
   today on, not news or blog posts, past-year or 1900 dates, or listings that
   are mostly closures, deadlines or staff-only items.
4. **Preview quality.** The preview passes the conservative default policy's
   thresholds (at least 3 valid events, at least 60% valid, date parsing at
   least 60%, event links at least 80%), and a spot check of two or three events
   against the source page matches on day, time, timezone and all-day.
5. **Duplicate check.** It does not mostly repeat a source already in the town or
   another source in the same batch.
6. **No bypass.** It works over plain HTTP from Render, with no bot-protection
   workaround, no browser extraction and no Bright Data in its configuration.
7. **Fits the resource limits** in stage 6.

A source that meets all seven is approved, activated and scheduled. A source
that fails one and can't be fixed by an ordinary fix is not approved: it stays
inactive and is reported under Not approved, with the reason. It comes back to
the owner only when the routine wants to propose an exception.

### Source audit record

For every source in the package, the routine keeps an entry in
`town-onboarding/audit/<day>-<slug>.md` in the project files: Website id, name,
URL, detected pattern, each preview's found, valid and rejected counts, the spot
checks, every fix made (with the configuration version), the decision
(Approved, Not approved, Blocked, Unsupported, Exception), the criterion or
reason behind it, the schedule time, the first import's counts, and the date and
time of each step. The app keeps its own record too: the onboarding decision,
the frozen configuration snapshot and the audit log entry for each approval and
status change.

## Stage 4: review the onboarding batch

For a Full pipeline town, as soon as the push's batch has run
(`/admin/onboarding/batches/<id>`), the routine marks the town's row Onboarding
and reads each Website it created (`/admin/websites/<id>`). A Push only town
gets the same read-only review as a results package instead (see
[Approval tracking](#approval-tracking)). For each source record:

- its status (Detected, Needs review, Blocked by site, Unsupported, Draft);
- the detected type and format, and whether it needs the browser;
- the preview: found, valid, rejected, with the reason for rejects;
- duplicates, geography, attendability, dates and times, and venues, as in the
  criteria above.

Watch for:

- **Self-duplicates.** A job killed mid-run starts over and can match the
  Website it already created (Jule Collins Smith Museum, Nov 24). Don't retry
  the job; report it as an exception.
- **Browser strategy detected.** Never preview it. Look for a feed instead
  (stage 5); if there is none, it is Unsupported.
- **Page or event caps.** A run that stopped at the limit shows "Listing read
  to the end: No" and sends a notification. Record the count.

## Stage 5: fix, approve, activate

For each source in the package:

1. **Ordinary fixes.** If the preview falls short for an ordinary reason, fix it
   and preview again (previews save nothing). Ordinary fixes are: selectors,
   field mappings and transformations, date and time formats, timezone, pagination
   and page budgets within the limits, switching to the same organization's own
   public feed (ICS, RSS, JSON, a Localist, LiveWhale, Trumba or The Events
   Calendar feed), a moved URL on the same site, and a hand-built
   `generic_html_cards` configuration. The configuration playbook is the one in
   the "Daily source approvals and config fixes" run's stored instructions.
   Never set `execution_strategy` to `browser`, and never weaken extraction
   safeguards to make a source pass.
2. **Approve and activate** a source that meets every criterion: approve the
   configuration (this freezes the snapshot), set the status to Active, and
   pause its automatic imports until its schedule slot (stage 6). A corrected
   draft may be approved once a fresh preview of that exact version passes.
3. **Blocked.** A source whose site refuses Bulletin (HTTP 403, Cloudflare or
   another challenge page, a 202 bot check, a captcha) goes to Blocked with its
   reason kept, inactive and unscheduled. Nothing further is tried: no retries,
   no other access route, no extra visit. It is listed as an exception.
4. **Unsupported.** A source no pattern can read without the browser or a
   workaround (events built by JavaScript with no feed, dates without a year, a
   feed over about 1,500 events) stays Unsupported with a note saying why.
5. **Not approved.** A readable source that fails a criterion (wrong town, no
   upcoming events, mostly duplicates, poor quality after fixes) stays inactive
   in Needs review with a note. It is not archived, and nothing about it is
   deleted.

After acting, re-read each Website and confirm its status matches the decision,
then write the audit entry.

## Stage 6: one manual import each, then schedules

Within the resource limits:

- **Memory.** Before each import or schedule change, production memory must have
  the same headroom as the deployment gate, with no out-of-memory restarts since
  the last deploy settled. If not, hold the rest and continue on a later run;
  the town stays Onboarding.
- **Batch size.** Turn on at most 5 schedules per run. A source with more than
  500 events goes in a run of its own, and memory is checked the next day before
  more are added. A feed over about 1,500 events is not activated.
- **One at a time.** One import at a time (the app's `MAX_CONCURRENT_RUNS=1`),
  and no imports while a deploy or its startup sweeps are running.

Steps:

1. Run one manual import per active source (`/admin/websites/<id>`, run now)
   and record found, rejected, new, updated, duplicates skipped, out of town and
   not attendable. A partial run is recorded, not retried. A source whose manual
   import fails or comes back with no valid events gets no schedule: if the site
   refused Bulletin, it goes straight to Blocked and the exception list (stage
   5, step 3); otherwise it goes back to stage 5 and is scheduled only after a
   fresh preview and a successful import show it meets every criterion again.
2. Pick a daily slot for each source, staggered about 20 minutes apart and away
   from the evening window where most existing daily runs sit, and turn its
   schedule on at that time (24-hour interval, `interval_minutes: 1440`). **A
   daily slot is fixed by the moment the schedule is turned on.** The scheduler
   runs a fixed interval in UTC, so local run times shift by an hour at daylight
   saving changes; record the next change date on the source follow-up list.
3. Confirm each source has **exactly one** enabled scheduler job.

## Stage 7: first runs and the onboarding report

The day after the schedules start, the routine checks:

- every run's status and counts, with any failure or page-cap warning;
- Render memory through the runs and any restarts;
- public check: the town appears on the home page (towns with no upcoming
  events are hidden), its page lists the events, the "Listings checked" line is
  current, and each duplicate shows once;
- new duplicates (for example a feed that publishes each date twice): list the
  exact pairs in the report; marking them `confirmed_duplicate` stays with the
  owner;
- the AI labeling backlog: report the added count; don't change labeling
  settings.

If a first scheduled run fails:

- **Refused by the site** (HTTP 403, a captcha, Cloudflare or another
  challenge page, a 202 bot check): pause its schedule at once and move it to
  Blocked with the reason kept. No retry, no fix and no other access route; it
  goes straight to the report's exception list.
- **Ordinary extraction failure** (a changed selector or date format, a moved
  URL on the same site, a parse error): one ordinary fix and one more import.
  If it still fails, or the fix leaves it short of the criteria, pause its
  schedule and report it.

Then the routine posts **one onboarding report** for the town in the Bright Data
thread (template below), with Approved, Not approved, Blocked and Unsupported
sources in separate lists and every exception in one "Waiting on you" list,
marks the town's row Monitoring, and updates the Workboard row: Completed if
nothing waits on the owner, otherwise Waiting on Me with only the exceptions.

## Exceptions that go back to the owner

A source goes into the report's "Waiting on you" list, stays inactive, and gets
no further action until the owner decides, when:

- its geographic coverage is ambiguous (a county or regional calendar, a venue
  just outside the town, a campus in another city);
- it has questionable or sensitive content;
- its site blocks Bulletin or making it work would need any workaround;
- it would need a new paid service or any unexpected cost;
- its extraction would need a new safety exception (the browser, a raised cap,
  a weaker safeguard, a new secret);
- it fails the quality criteria and the routine wants to propose an exception;
- something unexpected happens that the runbook does not cover (a self-duplicate,
  a 500 from the app, a deploy or memory problem).

Each exception names the source, what was found and the specific decision
needed. The rest of the town's sources carry on; one exception never holds the
whole town.

## Stage 8: routine monitoring

- Every active, approved source is checked at least every 24 hours
  (`/admin/websites/daily-checks` and Admin > Websites freshness columns).
- New problems arrive as admin notifications and are reviewed in the evening
  inbox review.
- A source that fails three runs in a row becomes Failing: its automatic
  imports pause and reviewers are notified, but its events stay public. The
  town's freshness line names it, and after 24 hours without a successful check
  its events are marked "May be out of date". Report it; resuming imports is
  the owner's call.
- Paused sources with a known reason and a recheck date go on
  `source-review/follow-ups.md` in the project files.

## What needs approval

| Action | Who decides |
|---|---|
| Research with Bright Data search and page reads, inside the routine | Routine |
| Write CSVs, spreadsheet rows, progress logs and audit records in the project files | Routine |
| Read admin pages, batches, runs, Render metrics and logs | Routine |
| Push a town to `main` | **Owner**: approval of that exact package (checksum), then the deployment gate |
| For a source in an approved package: draft, configure, preview, make ordinary fixes | Routine (delegated) |
| For a source in an approved package: approve and activate when it meets every criterion | Routine (delegated) |
| For a source in an approved package: one manual import, schedule on at a staggered slot, first-run checks | Routine (delegated), within the resource limits |
| For a source in an approved package: one ordinary fix and retry after a first run that failed for an ordinary extraction reason | Routine (delegated); never after a refusal or bot challenge, which pauses the schedule and becomes an exception |
| For a source in an approved package: record Blocked or Unsupported, or leave Not approved, with the reason | Routine (delegated); Blocked ones are reported as exceptions |
| Any source with an [exception](#exceptions-that-go-back-to-the-owner) | **Owner** |
| Any source not in the approved CSV, or adding sources to an approved package | **Owner**: a new package |
| Change, pause, deactivate, block or archive an existing approved source outside its town's onboarding | **Owner**, unless another routine's own approved rules cover it |
| Archive a source, mark duplicates, change or hide events | **Owner**, with the exact ids |
| Any extra visit to a site that blocks Bulletin or that Bright Data refused | **Owner**, one visit at a time |
| Change environment variables, production settings or the routine itself | **Owner** |
| Any new paid service, paid Bright Data use or unexpected cost | **Owner** |

## Where things are recorded

- Research: `event-sites/college-town-event-sites.xlsx`, `event-sites/daily/`,
  `event-sites/daily/progress.md`, `event-sites/requested-towns.md` (moved to
  Done with the date).
- Repository: `backend/data/college_towns/`.
- Approvals: `event-sites/pending-towns.md` (one row per town, with checksum,
  approval link, commit and status).
- Source decisions: `town-onboarding/audit/<day>-<slug>.md`, one entry per
  source (see [Source audit record](#source-audit-record)), plus the app's own
  onboarding decisions and configuration snapshots.
- Packages, onboarding reports and exceptions: the Bright Data thread, plus one
  Project Workboard row per town.
- The routine's current prompt: the newest `town-onboarding/routine-prompt-<date>.md`.
- Open items and recheck dates: `source-review/follow-ups.md`.

## Package templates

Copy these into the thread. Keep numbers exact and say when something was not
checked.

### Research package (stage 2)

```markdown
**Town package: <City>, <ST> (Day <N>)**

City name: <City>
State: <ST>
Slug: <slug>
Universities: <University one>; <University two>
Timezone: <IANA zone>
New town: yes | no (existing town <id>, adding sources)
cities.csv row: <name,slug,state_or_region,universities,timezone> (new town only)
CSV: <day>-<slug>.csv, SHA-256 <checksum>

| # | Source | Campus or town | URL | Format | Upcoming dates confirmed | Overlap or note |
|---|---|---|---|---|---|---|
| 1 | <name> | Campus | <url> | ICS / Localist / JSON-LD / HTML | yes, <first two dates> | <none, or overlaps #n> |

Counts: <n> sources, <c> campus, <t> town.
Likely to fail: <source and why, for example a Cloudflare page, needs a browser>.
Left out: <source and why, for example athletics, county bureau, Facebook only>.
Fewer than 8: <only if it applies: why, and what was tried>.
Already in Bulletin: <none, or Website ids checked>.
Needs-check (Bright Data refused, not retried): <source and the refusal>.

Asking for: approval to add this exact CSV (checksum above) to the repository, push it once the deployment gate passes, and onboard these sources under the runbook's delegated source onboarding (drafts through first imports). Only the runbook's exceptions come back to you, in the onboarding report.
```

### Onboarding report (stage 7)

```markdown
**Onboarding report: <City>, <ST>** (batch <id>, deploy <commit>, peak memory <MB>, restarts <n>)

Approved and importing (<n>):
| Website | Source | Type | Fixes made | First import: found / new / duplicates / out of town / not attendable | Daily at (ET, local) |
|---|---|---|---|---|---|
| <id> | <name> | Localist | none | 31 / 29 / 2 / 0 / 1 | 6:20 AM (5:20 AM) |

Not approved (<n>): <Website id, name, criterion it fails, what was tried>.
Blocked (<n>): <Website id, name, response (for example HTTP 403, Cloudflare "Just a moment...")>. Nothing further tried.
Unsupported (<n>): <Website id, name, why, what would fix it (feed, plain-HTTP page)>.

First scheduled runs: <all OK, or which failed and what was done>.
Duplicates found: <exact pairs, or none>. Memory: <peak MB>, restarts <n>.
Audit record: town-onboarding/audit/<day>-<slug>.md

Waiting on you: <only exceptions, one line each with the decision needed, or "nothing">.
```

## Related

- `docs/automatic-onboarding.md`: the pipeline, policies and bulk onboarding.
- `docs/scheduler.md`: schedules, the daily check baseline and freshness.
- `docs/extraction-patterns.md`: what each detected pattern reads.
- `backend/data/college_towns/README.md`: the file format the push uses.
- `docs/town-expansion-plan.md`: proposed order and gates for the waiting town packages.
