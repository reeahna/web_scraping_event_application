# Database disk recovery and event retention

Runbook for the production SQLite database (`/data/app.db` on Render's 1 GB
disk) when it is full or close to it. Written for the Dec 18, 2026 incident:
every write failed with "database or disk is full" from 16:01 UTC.

Every production step below needs the owner's explicit approval of that step.
A review, a recommendation or this document is not an approval.

## What filled the disk (measured Dec 18, 2026, read-only)

| Store | Rows | Size |
|---|---|---|
| `event_provenance` and its 4 indexes | 782,230 | 825 MiB |
| `events` and its indexes | 70,632 | about 105 MiB |
| everything else | | about 25 MiB |

Every import wrote one provenance row per event it saw, even when nothing
changed: about 19,000 rows (20 MiB) a day. Only 261,741 of the rows were
distinct versions of a record. `record_import_provenance` now writes a row
only when the record differs from the event's previous import row.

## Retention policy (owner decision, Dec 18, 2026)

Counted from the day the event actually ended, in the event's own timezone
(`app/services/retention.py`):

| Ended | Rule |
|---|---|
| Not yet (upcoming or running) | never deleted |
| Under 30 days ago | kept |
| 30 to 60 days ago | eligible, but kept; deleting it needs its own approval |
| Over 60 days ago | deleted when no protection applies |

- The effective end is `end_date`; with none, `start_date` only for a timed
  one-day event. No end date and no start time, an all-day listing with no
  end date, or an end before the start: no reliable end, always kept.
- Each recurring occurrence is judged by its own dates. Recurrence parents,
  and every occurrence of a series that still has an occurrence not yet over
  60 days ended (or with no reliable end), are kept.
- Always kept: saved events; admin category overrides, location corrections,
  visibility set by an admin, and events not created by an import; events
  waiting for review; any duplicate relationship (possible or confirmed
  duplicate, a preferred copy, or the copy pointing at it); events named in
  an open suggestion or bug report; events with an audit log entry; events
  used by AI label reuse; events the source listed in the last 60 days.
- Protections are sets of ids, never a SQL `NOT (a OR b ...)`: one NULL there
  hides every row (this happened in the Dec 18 read-only count).

### Tables that point at events

Deletion never relies on `ON DELETE CASCADE`. Per batch, in one transaction:

| Table | Database rule | What the cleanup does |
|---|---|---|
| `saved_events` | cascade | protected; the batch stops if any row points at it |
| `ai_label_reuses`, `ai_reuse_checks` | cascade | protected; the batch stops if any row points at it |
| `events.duplicate_preferred_event_id` | set null | protected; the batch stops if any row points at it |
| `alert_deliveries` | set null | set to null explicitly; the alert history stays |
| `event_provenance` | cascade | deleted explicitly, count checked |
| `events` | | deleted, count checked, then commit and a WAL checkpoint |

Each batch is checked again against the whole policy just before it is
deleted, so an event saved or corrected after the plan was approved is kept.

### Provenance pruning

For each event and lineage (one website's imports, or its rechecks), keep the
first row, every row whose content differs from the row before it, and the
latest row. Only exact repeats go. "Content" is the record hash, page,
pattern and version, field paths and transformations; the run id, time and
whole-page hash are not. Each row is checked again before it is deleted.

## Procedure

### 0. Measure (read-only)

`df -h /data /tmp`, `ls -la /data`, and the measurement scripts in the
project files. They open the database with `mode=ro`.

### 1. Code first

Deploy the write-on-change change before or with any cleanup, or the space
refills in about three weeks. No migration: deploying writes nothing to
`/data`.

### 2. Backup off the disk (go/no-go: integrity_check ok, sha256 recorded)

```bash
python scripts/db_backup.py backup --source /data/app.db --to /tmp/app-backup.db
```

Uses SQLite's online backup API in one read transaction (a consistent copy
while the app runs), writes only to `/tmp` (59 GB free on Dec 18), then runs
`PRAGMA integrity_check` and prints the size, sha256 and counts. Then copy it
off the server and check the sha256 matches:

```bash
ssh <service>@ssh.<region>.render.com "cat /tmp/app-backup.db" > app-backup.db
python scripts/db_backup.py verify --path app-backup.db
```

Note the time of Render's latest automatic disk snapshot too (daily, kept 7
days). Render advises against disk restores for databases, so the copy above
is the primary backup.

### 3. Plan (read-only; go/no-go: owner approves the plan sha256)

```bash
cp /tmp/app-backup.db /tmp/work.db
DATABASE_URL=sqlite:////tmp/work.db python scripts/retention.py plan --out /tmp/retention-plan
```

The plan is written from the working copy (step 5 cleans that same copy), so
the database it describes is exactly the one it is applied to. It writes `events.txt`, `provenance.txt` and `summary.json` (counts per class
and per protection, list sizes, each list's sha256) and prints the plan's
sha256. The owner approves that exact hash and which parts (events,
provenance).

### 4. Pause imports (go/no-go: pause file present, no scheduler process, no heartbeat for 5 minutes)

In the Render Shell, with no restart and no setting change:

```bash
touch /tmp/bulletin-scheduler.pause
```

At its next heartbeat (within 30 seconds) the scheduler stops taking new
work, lets in-flight imports finish, releases the leader row and exits;
`start.sh` does not start it again while the file exists (the logs say
`scheduler paused`). A draining scheduler keeps renewing its heartbeat until
its last import ends, however long that takes. `execute` refuses unless the
file exists, no `python -m app.scheduler` process is running in the container
and no heartbeat arrived in the last 5 minutes (it fails closed if it cannot
read the process list). For its whole run it holds an exclusive lock file,
`/tmp/bulletin-maintenance.lock`, which keeps the scheduler paused even if the
pause file is removed and stops a second cleanup from starting. Each batch
first takes the database's write lock, so no other connection (a scheduler,
the web app, a shell) can write until that batch commits, then checks all of
the above again under the lock and stops before writing if any no longer
holds. If a run is killed, its lock file stays until a container restart or
until you remove it after checking no cleanup is still running. `rm /tmp/bulletin-scheduler.pause`
resumes imports within seconds, and a container restart clears `/tmp`, so
imports never stay paused by accident. `SCHEDULER_PAUSE_FILE` moves the file;
empty turns the switch off.

### 5. Clean and compact a copy in /tmp (go/no-go: plan sha256 approved, copy verified)

With 0 bytes free on `/data` nothing can be deleted there, and the owner
ruled out growing the disk (Dec 19, 2026: no added hosting cost). So the
cleanup runs on a copy in `/tmp`, which has plenty of room, and nothing on
`/data` changes in this step. A full disk refuses every write, so the step 2
backup is already current; the fingerprint below proves it stayed that way.

```bash
python scripts/db_swap.py fingerprint --db /data/app.db --out /tmp/fp.json
export DATABASE_URL=sqlite:////tmp/work.db                      # the step 3 copy
python scripts/retention.py execute --out /tmp/retention-plan --confirm <sha> --part events
python scripts/retention.py execute --out /tmp/retention-plan --confirm <sha> --part provenance
python -c "import sqlite3; sqlite3.connect('/tmp/work.db').execute(\"VACUUM INTO '/tmp/compact.db'\")"
unset DATABASE_URL
python scripts/db_backup.py verify --path /tmp/compact.db       # integrity ok, prints sha256
python scripts/db_swap.py compare --before /tmp/app-backup.db --after /tmp/compact.db \
    --plan /tmp/retention-plan
```

`compare` is read-only and exits 0 only if both files pass
`integrity_check`, the copy has no foreign key problem the original lacked,
every table other than `events` and `event_provenance` is unchanged (row
count and highest rowid), every removed event is in `events.txt` (so every
kept or protected event is still there) and every removed provenance row is
in `provenance.txt` or belonged to a removed event. It prints both sizes.

`execute` still requires imports paused (step 4) and at least 16 MiB free on
the database's filesystem, here `/tmp`. Each part prints rows deleted, rows
skipped because they are now protected, and batches; a count mismatch rolls
the batch back and stops. The owner approves the compacted file's sha256 and
size before step 6. Measured Dec 18: about 954 MiB before, about 395 MiB
after (estimate 350 to 450) with both parts.

`python scripts/wal_check.py /data/app.db` (read-only) reports whether a
checkpoint could finish without growing the file. Information only.

### 6. Swap in the compacted copy (offline window, a few minutes; go/no-go: owner approves the sha256)

A restart clears `/tmp`, so the swap happens without one, in database
offline mode (`app/core/maintenance.py`):

```bash
touch /tmp/bulletin-db-offline         # site shows "back in a few minutes" (503)
curl -s -o /dev/null https://<site>/   # each offline request closes the web worker's connections
python scripts/db_swap.py swap --source /tmp/compact.db --sha <approved sha256> \
    --target /data/app.db --fingerprint /tmp/fp.json
rm /tmp/bulletin-db-offline            # site back on the new file
```

While the offline file exists every request except `/health/live` (Render's
health check) and static files gets the maintenance page, no route or other
middleware runs, visit counts are not written, and the scheduler stays paused.
`swap` refuses, changing nothing, unless:

- the offline file and the pause file both exist;
- no process has `app.db`, `app.db-wal`, `app.db-shm` or `app.db-journal` open
  (it reads every process's open files under `/proc` and fails closed if it
  cannot; if the web worker still holds one, send another request and retry);
- the copy is outside `/data`, matches the approved sha256 and passes
  `integrity_check`;
- `/data/app.db` still has the fingerprint taken in step 5 (row count and
  highest rowid of every table), so nothing written since the backup is lost;
- the space freed by removing the old files covers the copy plus 16 MiB.

Then it removes the old database, WAL and shared-memory files, copies the
file in as `app.db.swap`, syncs it, checks the sha256 again, renames it into
place, syncs the directory and runs `integrity_check` (exit 0 when `ok`).

### 7. Verify, then resume imports (owner approval)

- `df -B1 /data` shows the freed space; `PRAGMA quick_check` is `ok`; counts
  match the plan.
- Public pages and `/admin` load; `/health/ready` is ready; no errors in the
  logs; memory steady.
- Spot-check that protected events (saved, corrected, duplicates) still exist.
- On the owner's approval, `rm /tmp/bulletin-scheduler.pause`; then a fresh
  leader appears and one import succeeds.

### Rollback

- Before step 6 nothing on `/data` has changed: remove the offline and pause
  files.
- If `swap` refuses, nothing was changed (every check runs before the first
  delete).
- If it fails after removing the old files, or the result looks wrong, keep
  the site offline and put the original back from `/tmp` with the same tool:
  `python scripts/db_swap.py swap --source /tmp/app-backup.db --sha <backup
  sha256> --target /data/app.db --rollback`. With `--rollback` no spare room
  is required: the original only has to fit where it was, and the disk is
  then full again, exactly as before the recovery.
- If `/tmp` was lost (a restart), the off-server download from step 2 and
  Render's daily snapshot remain. Uploading over SSH needs the site offline
  and the same checks; settle that path before step 6 if it might be needed.

### Rehearsal (Dec 19, 2026, synthetic data on a full disk)

A 256 MiB tmpfs stood in for `/data`, holding a database built with the
app's migrations and filled with synthetic events and repeated provenance
until writes failed with "database or disk is full" (0 bytes free). The
steps above then ran as written:

- backup to another filesystem, integrity `ok`; fingerprint recorded;
- plan, events and provenance cleanup on the copy: 2,940 of 3,000 old events
  removed (60 kept by an audit log entry), 122,854 repeated provenance rows
  removed; `VACUUM INTO` gave 53 MB from 265 MB; `compare` passed;
- `swap` refused with offline mode off, refused while another process (and
  then the running app, before its first offline request) had the database
  open, naming the process, and refused a wrong sha256;
- with the real app running in offline mode, one request closed its
  connections and `swap` succeeded (under 1 second on tmpfs); 0 bytes free
  became 215 MB free; `quick_check` ok; a write succeeded; the site answered
  200 as soon as the offline file was removed;
- rollback put the original back on the shrunk disk (`--rollback`, sha256
  identical to the backup, disk full again) with the app running; the site
  came back and reopened it.

Not covered: Render's disk speed (the copy and two sha256 reads of about
400 MiB take tens of seconds there, so the offline window is a few minutes),
and whether the Render Shell can read every process's open files (it runs
as root in the same container, so it should; the sandbox used here could not
read its own init process, which was left out of the scan). The read-only
measurement before step 2 checks that.

## Freed space and the file size

Deleting rows does not shrink a database file: SQLite puts emptied pages on
its free list. `VACUUM` writes a new, smaller file, and in place it needs
about the database's size free on the same disk, which `/data` does not
have. That is why the copy is vacuumed in `/tmp` (`VACUUM INTO`) and swapped
in. Write-on-change provenance (step 1) keeps the file from refilling: with
it, unchanged events add no rows.
