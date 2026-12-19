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
python scripts/retention.py plan --out /tmp/retention-plan
```

Writes `events.txt`, `provenance.txt` and `summary.json` (counts per class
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

### 5. Room for the first deletes (go/no-go: some free space, or a reusable WAL)

On a disk with 0 bytes free a delete fails unless it fits in the existing WAL
file, and SQLite reuses that file only after a checkpoint has copied every
committed frame back into the database (tested Dec 19: with a reusable WAL,
batches of 200 deletes each followed by a passive checkpoint ran to the end;
without it the first delete failed). Check, reading only:

```bash
python scripts/wal_check.py /data/app.db
```

Exit 0 is an estimate that a checkpoint needs no new space, so small batches
could run in the existing WAL (4.3 MB on Dec 18). It is not an authorization:
`execute` runs the real checkpoint first, prints its result (busy, log and
checkpointed frames) and the free bytes, and with under 16 MiB free it refuses,
or stops after a batch, unless that checkpoint finished.

A finished checkpoint still does not guarantee the next batch reuses the WAL
(a new reader can pin it, and a batch can outgrow it). So below 16 MiB free,
batches are budgeted from measurements: the first holds one id, each committed
batch's WAL frames give the cost of one id, and the next batch is sized to use
at most half of the existing WAL file. If no single id fits, the run stops. A
batch that runs out of space anyway is rolled back whole by SQLite; the run
stops and prints what earlier batches committed (they stay deleted). A
checkpoint that fails after a commit is reported the same way, with that
batch counted as committed. Exit 1 means the checkpoint needs the file to
grow (it prints how much), so space must come from elsewhere first. Growing the
disk ($0.25 per GB per month, no downtime, cannot shrink) is the dependable
option; it is a paid change and needs the owner's approval.

### 6. Delete (go/no-go per part)

```bash
python scripts/retention.py execute --out /tmp/retention-plan --confirm <sha> \
    --part events --limit 200       # one trial batch first
python scripts/retention.py execute --out /tmp/retention-plan --confirm <sha> --part events
python scripts/retention.py execute --out /tmp/retention-plan --confirm <sha> --part provenance
```

Each prints rows deleted, rows skipped because they are now protected, and
batches. A count mismatch rolls the batch back and stops.

### 7. Verify, then resume imports

- `PRAGMA quick_check` is `ok`; `PRAGMA freelist_count` shows the freed
  pages; counts before and after match the plan.
- Resume the scheduler; `/health/ready` shows a fresh leader; one import
  succeeds; public pages load; memory steady; no errors in the logs.
- Spot-check that protected events (saved, corrected, duplicates) still exist.

### Rollback

Before step 6 nothing has changed. After it, restore from the step 2 copy:
stop every writer, replace `/data/app.db` with the verified copy, remove
`app.db-wal` and `app.db-shm`, start the app and run `verify`. Stopping
writers on Render restarts the container and clears `/tmp`, so the copy must
come back from the off-server download; how to upload it safely is an open
item to settle before step 6.

## Freed space and the file size

Deleting rows does not shrink `app.db`. SQLite puts fully emptied pages on
its free list and reuses them, which is enough for imports. A plain `VACUUM`
needs about the database's size free on `/data` and must not be run on a full
disk. `VACUUM INTO` a file in `/tmp` and swapping it in needs every writer
stopped and a tested swap; it is a separate, later decision, as is growing
the disk (paid; Render disks cannot shrink).
