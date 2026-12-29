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

### 2. Pause imports (go/no-go: pause file present, no scheduler process, no heartbeat for 5 minutes)

Before the backup, so nothing the scheduler writes can fall between the backup
and the swap (the swap also proves that, see step 6).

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

### 3. Backup off the disk (go/no-go: integrity_check ok, sha256 and digest recorded, off-server copy verified)

```bash
python scripts/db_backup.py backup --source /data/app.db --to /tmp/app-backup.db
python scripts/db_swap.py digest --db /tmp/app-backup.db
```

The backup uses SQLite's online backup API in one read transaction (a
consistent copy), writes only to `/tmp` (59 GB free on Dec 18), then runs
`PRAGMA integrity_check` and prints the size, sha256 and counts. `digest` is a
sha256 over the schema and every row of every table: two databases with the
same digest hold the same data. Then copy the backup off the server and check
it there (the restore drill: the copy must be usable on its own):

```bash
ssh <service>@ssh.<region>.render.com "cat /tmp/app-backup.db" > app-backup.db
python scripts/db_backup.py verify --path app-backup.db      # same sha256, integrity ok
python scripts/db_swap.py digest --db app-backup.db          # same digest
```

Note the time of Render's latest automatic disk snapshot too (daily, kept 7
days). Render advises against disk restores for databases, so the copy above
is the primary backup. Uploading it back over SSH (if `/tmp` were lost) is
the one path not yet tried on Render: rehearse it on a scratch file in `/tmp`
before step 6.

### 4. Plan (read-only; go/no-go: owner approves the plan sha256)

```bash
cp /tmp/app-backup.db /tmp/work.db
DATABASE_URL=sqlite:////tmp/work.db python scripts/retention.py plan --out /tmp/retention-plan
```

The plan is written from the working copy (step 5 cleans that same copy), so
the database it describes is exactly the one it is applied to. It writes
`events.txt`, `provenance.txt` and `summary.json` (counts per class and per
protection, list sizes, each list's sha256) and prints the plan's sha256. The
owner approves that exact hash and which parts (events, provenance).

### 5. Clean, compact and compare the copy in /tmp (go/no-go: compare ok; owner approves the compacted sha256 and size)

With 0 bytes free on `/data` nothing can be deleted there, and the owner
ruled out growing the disk (Dec 19, 2026: no added hosting cost). So the
cleanup runs on the copy in `/tmp`; nothing on `/data` changes in this step.

```bash
export DATABASE_URL=sqlite:////tmp/work.db
python scripts/retention.py execute --out /tmp/retention-plan --confirm <plan sha> --part events
python scripts/retention.py execute --out /tmp/retention-plan --confirm <plan sha> --part provenance
python -c "import sqlite3; sqlite3.connect('/tmp/work.db').execute(\"VACUUM INTO '/tmp/compact.db'\")"
unset DATABASE_URL
python scripts/db_backup.py verify --path /tmp/compact.db
python scripts/db_swap.py compare --before /tmp/app-backup.db --after /tmp/compact.db \
    --plan /tmp/retention-plan --confirm <plan sha> --out /tmp/compare.json
```

`execute` requires imports paused and at least 16 MiB free on the database's
filesystem, here `/tmp`. `compare` is read-only and refuses files with a non-empty WAL or a journal
beside them; it hashes each file before and after all its reads and fails if
either changed. It exits 0 only if both files pass `integrity_check`, the schema is the same, every table other than
`events`, `event_provenance` and `alert_deliveries` is identical row for row,
no event or provenance row was added or changed, every removed event is in
`events.txt` (so every kept and protected event is still there, unchanged),
every removed provenance row is in `provenance.txt` or belonged to a removed
event, `alert_deliveries` differ only by `event_id` set to NULL for removed
events, and there is no new foreign key problem. Its report records both
files' sha256, the plan's sha256 and the backup's digest; `swap` accepts the
copy only with this report. Measured Dec 18: about 954 MiB before, about
395 MiB after (estimate 350 to 450) with both parts.

### 6. Swap in the compacted copy (offline window, a few minutes; go/no-go: owner approves)

A restart clears `/tmp`, so the swap happens without one:

```bash
touch /tmp/bulletin-db-offline         # maintenance page; no new database connections
curl -s -o /dev/null https://<site>/   # the web worker closes its pooled connections
sleep 10                               # swap refuses within 10 s of offline mode starting
python scripts/db_swap.py swap --source /tmp/compact.db --sha <approved sha256> \
    --target /data/app.db --report /tmp/compare.json
# verify (step 7's first list), then:
python scripts/db_swap.py finish --target /data/app.db --sha <approved sha256>
rm /tmp/bulletin-db-offline            # site back on the new file
```

While the offline file exists every request except `/health/live` (Render's
health check) and static files gets the maintenance page, no route or other
middleware runs, the app refuses to open any new database connection (web
worker, background tasks, scripts using the app's engine), visit counts are
not written and the scheduler stays paused.

The barrier: every database connection the app opens (web worker,
background tasks, scheduler, scripts using the app's engine, and migrations,
whose own engine in `migrations/env.py` gets the same guard) holds a shared
lock on `/tmp/bulletin-db.barrier` from before its offline check until the
file is actually closed. No other code in the app opens the database
directly. The operator's own tools, which do (`db_backup.py`, `wal_check.py`,
`db_swap.py digest` and `compare`), hold the same lock shared for their whole
run, so none of them can run during a swap and a swap cannot start while one
runs; they do not refuse in offline mode, so the result can be checked before
`finish`. Processes outside the app and these tools (a shell `sqlite3`, a one-off
script) are not fenced by the barrier. The open-files scans and the exclusive
SQLite lock catch one that is open when they run, and the swap never
overwrites a file that appears at the target path (it links the new file in,
which fails if the path exists, and stops with the marker kept), but they
cannot stop such a process from starting. So this is a go/no-go of its own:
before `swap`, check `ps` in the Render Shell shows nothing but the web
server, the paused start.sh loop and the shell itself, and open no other
database tool until `finish`. `swap` takes that lock exclusively before any check and keeps it until
the new file is in place; `finish` takes it too. So the swap cannot start
while any app process has a connection open or is part way through opening
one (it says so; send another request to the offline site and retry), and no
app process can start opening one while the file is replaced, so none can
hold the old file or create an empty new one. A process that tries after the
swap releases the lock sees the marker and refuses, until `finish`.

`swap` refuses, changing nothing, unless: it gets the barrier; the offline and pause files exist,
the offline file for at least 10 seconds (a margin only; the barrier is what
stops connections);
no other swap is running (`/tmp/bulletin-db-swap.lock`); the copy has no non-empty WAL or journal beside it (their data
would not be covered by its sha256), matches the approved sha256 before and
after `integrity_check`, and is the copy the compare report approved; no process has `app.db` or its `-wal`, `-shm` or `-journal` open (a
scan of every process's open files, matched by path and by device and inode,
failing closed if any cannot be read unless the owner approved that one
process as described below);
and it can take an exclusive SQLite lock on the live database. That lock
cannot be taken while another SQLite connection holds a lock on the database
(in WAL mode an open connection keeps a shared lock on the `-shm` file), and
while it is held no SQLite connection can read or write it. It says nothing
about an idle descriptor opened without SQLite's locks; only the open-files
scan covers those. Under the lock it computes the live database's digest and refuses
unless it equals the backup's: any write since the backup (an update, a
delete and re-insert, anything still in the WAL) stops the swap.

Then it creates `/data/app.db.swap-in-progress` and syncs the file and the
directory; if that fails the marker is removed and the swap stops with
nothing changed. Still holding the lock it removes the old database,
WAL and shared-memory files and checks open files again: a process that
opened the database in between (it could not read it while the lock was
held) stops the swap there, with the marker in place, before anything new is
copied in. Otherwise it copies the new file in as `app.db.swap`, syncs
it, checks its sha256 again, links it into place (never over an existing
file), syncs the directory, checks open files once more and runs
`integrity_check`. The marker stays until `finish`. While it exists the
site stays offline even if the container restarts (which clears `/tmp` and
the offline file): `start.sh` sees the marker, skips migrations (which would
otherwise create a new, empty database) and the scheduler, and the app serves
only the maintenance page and opens no connection. `finish` takes the same
lock (it never runs alongside a swap or rollback) and removes the marker only
with offline mode still on, nobody holding the database, and the file in
place exactly the approved one: the given sha256, before and after
`integrity_check` ok, and no WAL or journal data beside it.

If `swap` prints `FAILED`, the marker is in place and the partial copy has
been removed: do not remove the offline file; roll back (below).

#### The process Render's shell cannot read

The read-only checks of Dec 22 found that the Render Shell (root) can read
every process's open files except one: pid 11, `/portdetectorv2`, Render's own
port watcher (uid 1000, parent pid 0, so it was started from outside the
container). Reading its `/proc/11/fd` entries is refused with permission
denied, and its mount table has no `/data` mount.

The scan refuses on it, and the swap does not run with it at all. Not seeing
a mount is not proof of no reference to the database: a descriptor opened
elsewhere can be inherited, passed over a socket or kept after a mount is
gone. Worse, a path-only descriptor (`O_PATH`) blocks no lease and adds no
name, and after the file's last name is removed it can still reopen the
inode through `/proc/self/fd`. A test reproduces this on Linux. Nothing the
swap can check from outside that process rules it out.

The `--allow-opaque-process PID:STARTTIME` option is still accepted, so
that a read-only scan can name the process and run the checks below, but
`swap`, any rollback and `finish` refuse whenever it is given, changing
nothing (the marker stays as it was, so the site stays offline). `finish`
refuses too because it lets the app back onto the result, and the swap's
release record is not proof that the old files are out of reach; this also
holds for records written by older versions of the tool. So on Render, as
found on Dec 22, the remove-and-replace swap cannot run. The
option's checks, kept for the scan:

1. On every scan the tool checks again that this pid
   still has that start time, that its mount table parses in the kernel's full
   format and has no mount of the database's filesystem (`major:minor`), and
   that this `major:minor` is in the swap process's own mount table. Only that
   process's descriptors that fail with permission denied are skipped; every
   one of its descriptors that can be read is still checked. Any other
   unreadable process, any other error, a restarted process or a malformed
   table refuses. It names the process on stderr each time.

The scan also matches open files by device and inode, not just by path, so a
readable descriptor of the database whose path reads differently (from another
mount namespace) still blocks the swap. The swap records the old files'
device and inode before removing them and keeps checking for those after the
removal and after the new file is in place, and records them durably for a
later rollback or `finish` (see Rollback). Tests reproduce the path alias
with a real namespace, and an interrupted swap followed by a separate
rollback and `finish` with a retained alias.

#### The kernel lease check

The open-files scan can only see what `/proc` shows. So the swap also asks
the kernel directly. A write lease (`fcntl(F_SETLEASE, F_WRLCK)`) is granted
only when the caller's own descriptor is the only open one of that file,
counted by the kernel for the inode itself. It therefore covers every
process on the machine, in any namespace, by any name, open or mapped,
including the port watcher and anything `/proc` hides. While a lease is held,
any other open of the file by any name breaks it (the opener waits) and that
shows when the swap checks. A lease is about one inode and only while it is
held, so the swap binds everything to inodes:

1. Holding the connection barrier and the exclusive SQLite lock, it checks
   the digest, then hashes each old file through a descriptor and records
   that descriptor's inode with the hash.
2. It closes its SQLite connection (set not to checkpoint or remove the WAL
   on close) and takes a lease on each of those files. A refused lease means
   another holder somewhere: it refuses, nothing changed. Leases not
   available also refuse.
3. Holding the leases, it checks that each leased descriptor is the inode
   that was hashed, hashes it again, and checks that the set of files at the
   database's paths is unchanged: no file replaced (identical bytes in a new
   inode count as replaced), removed or added (a new `-journal`, say).
4. It records the old files in `/tmp` and in the marker, then checks the set
   of files and the leases once more, and that each file has exactly one
   name on its filesystem (its link count is 1). It refuses, removing the
   marker it created, if anything differs.
5. It removes exactly the leased files, runs the open-files scan, checks
   that each removed file now has no name at all (link count 0), and checks
   the leases again right before letting go. Any break or leftover name
   fails the swap before anything new is copied in.

#### What the release checks show, and what they do not

Before removing the old files the swap requires each to have exactly one
name (link count 1); after removing them, no name (link count 0), with the
leases intact up to the instant it lets go. The link count is kept by the
filesystem itself, so it counts names in directories the swap cannot read
and in mounts it cannot see. These checks, with the leases, show that no
process opened or mapped the files during the swap and that no name is left
to open them by. They are recorded as `released` in `/tmp` and in the
marker. They do not use free or used space.

They are not an absolute proof that nothing can reach the files again. A
path-only (`O_PATH`) descriptor held by another process survives all of them
and can reopen the file, and a bind mount adds no name. There is also a short
gap between the last check and the release. That is why the swap only runs
when the open-files scan sees every process (no `--allow-opaque-process`).
With the full scan, the recorded inode ids are checked again after the
removal, after the new file is in place, in a later rollback and in
`finish`.

#### What finish proves

`finish` first runs the open-files scan and a quick lease check. It then
hashes the database through a descriptor, records its inode, and runs
`integrity_check`, which opens the file and so must come before any lease.
Then it takes leases on the database and its side files. It checks that they
are the same inodes, hashes the database again under the lease, removes the
marker while holding the leases, and checks that the leases were not broken
before letting go. If one was, it puts the marker back and refuses. The
checks before the leases are bound to the file by inode and by the second
hash. Exclusivity is only claimed from the leases to the marker's removal.

Tests cover holders that the open-files scan cannot see: an open descriptor,
a memory map, a side file, and a process in another mount namespace holding
the database through a mount that is gone there. They also cover:

- a late opener, both before and after the old files are removed (through
  another name);
- the database replaced by identical bytes;
- a side file appearing after the checks;
- leases not available;
- a second name for the database, also in a directory nobody can read,
  which refuses before anything is removed;
- a name added during the removal, which fails the swap before the copy;
- the swap, rollback and `finish` refusing with the port watcher exception,
  with the marker unchanged, also after a completed swap and over an
  interrupted swap's older-format record;
- an `O_PATH` descriptor that survives a granted lease and a link count of 0
  and reopens the removed file (real Linux);
- an interrupted swap recovered with a full scan;
- a malformed release record;
- a broken lease in `finish`.

### 6 on Render: write the copy over the live file (offline window; go/no-go: owner approves)

On Render the swap above refuses (Render's port watcher, pid 11, is a process
whose open files cannot be read). `scripts/db_overwrite.py` puts the same
approved copy in place without removing anything:

```bash
chmod 600 /data/app.db /data/app.db-wal /data/app.db-shm   # owner only (owner approves)
touch /tmp/bulletin-db-offline
curl -s -o /dev/null https://<site>/
sleep 10
python scripts/db_overwrite.py overwrite --source /tmp/compact.db --sha <approved sha256> \
    --target /data/app.db --report /tmp/compare.json \
    --allow-opaque-process 11:$(cut -d' ' -f22 /proc/11/stat)
# verify (step 7's first list), then:
python scripts/db_overwrite.py finish --target /data/app.db --sha <approved sha256> \
    --allow-opaque-process 11:<same start time>
rm /tmp/bulletin-db-offline
```

It writes the copy into the live file's own inode from the start, then cuts
the file to the copy's length. Cutting a file frees its blocks at once, no
matter who holds a reference to it, and no file is ever removed, so there is
no old file left for any process to reach. The overwrite needs no free space,
since the copy is smaller than the file.

A process that could open the database while it is being written could see a
partly written file. So with `--allow-opaque-process` the tool requires proof
that the kernel would refuse that process any open of the database's files,
by any path or handle (reopening a path-only reference checks the file's
permissions too). It reads the process's `/proc/<pid>/status` and
`uid_map`, which stay readable when its open files do not, and requires all
of the following:

- no capability, effective, permitted or ambient (so none that bypasses file
  permissions);
- `NoNewPrivs: 1` (it cannot gain one, for example through a setuid program);
- the same user namespace as the tool;
- none of its user ids owns the files;
- the database, `-wal` and `-shm` grant nothing to group or others (mode
  600, set with `chmod` before the window) and have no ACL.

The tool checks this before any change and again in `finish`, and refuses
otherwise. A test shows the kernel side with a real process: after dropping
to another user, it cannot reopen a mode 600 file through a path-only handle
it opened before. `measure_readonly_part7.sh` records these fields for pid 11
on Render. Every other process is visible to the open-files scan. The app is
held off by the connection barrier and the offline marker, and the `ps`
go/no-go above covers anything else.

What it does rely on is that nothing has the files open while it writes:

1. It runs every check `swap` runs before changing anything: the barrier, the
   offline and pause files, the swap lock, the copy's sha256 and
   `integrity_check`, the compare report, the open-files scan, and the live
   digest equal to the backup's under an exclusive SQLite lock. It also
   requires the backup the report compared to still be in `/tmp` with its
   sha256, and room to write that backup back (the files' blocks plus the
   free space), so a rollback is possible before anything changes.
2. It closes its SQLite connection (set not to checkpoint or remove the
   WAL) and takes a kernel write lease on `app.db`, `-wal` and `-shm`, each
   through the one read-write descriptor it writes with. A lease is granted
   only while no other process anywhere has the file open or mapped. A
   refused lease means a holder: it refuses, nothing changed.
3. Under the leases it checks that the files are the inodes it hashed under
   the SQLite lock, with the same bytes, and that no file appeared (a
   `-journal`, say). It records the overwrite in `/tmp`, creates the marker
   empty (which needs no data block on a full disk) and checks the leases
   again.
4. It empties `-shm`, which holds nothing durable (the next open rebuilds it
   from the WAL), and writes the record into the marker in the block that
   frees. The record is a fixed 2 KiB with a checksum, so it is rewritten in
   place later without needing a new block, and a torn write shows as invalid
   rather than wrong. If the record cannot be written, it removes the marker
   and refuses: no data was changed.
5. It empties `-wal`, whose frames belong to the old database, so no later
   open can replay them onto the new file. Then it writes the copy over
   `app.db` in 1 MiB chunks, cuts it to length and syncs.
6. It reads the file back and checks the approved sha256, that no side file
   appeared, and that no lease was broken, then records the write as
   complete in the marker and in `/tmp`.

The leases add detection on top of that. When another process opens a
leased file, the opener waits and the lease shows as broken. If the holder
does not let go, the kernel takes the lease away after
`/proc/sys/fs/lease-break-time` seconds (45 by default) and lets the opener
in. So the overwrite checks its leases before every `pwrite`, before the cut
and after the sync. An open at any point stops the write, and the overwrite
fails with the marker in place, the site offline and the write not accepted.
The leases detect an open; they do not keep a reader away from a partly
written file. That exclusion comes from the permissions above for the
unreadable process, and from the barrier and the scan for everything else.
Every later step (rollback, `finish`) takes fresh leases and refuses while
anything still has the files open. A test shortens the break time, stalls
the write, and checks that the write stops.

After a completed forward write the tool keeps the room a rollback needs in
`app.db.rollback-reserve`: a file of the difference between the backup and
the new file, allocated with `fallocate`. Nothing else can take that room
before `finish`. A rollback cuts the reserve to 0 bytes (freeing its blocks
even if something holds it) right before writing the backup back. `finish`
removes it.

If it fails or is interrupted part way, keep the site offline and write the
original back:
`python scripts/db_overwrite.py overwrite --rollback --source /tmp/app-backup.db
--sha <backup sha256> --target /data/app.db` (with the same
`--allow-opaque-process`), then `finish --sha <backup sha256>`. The rollback
runs only over this tool's own marker, only with the backup sha256 that the
overwrite recorded, and only when `app.db` is still the inode that was
written over. It needs no SQLite lock (the file may not open), takes the same
leases, refuses unless the backup fits, and can be run again if it is
interrupted itself. It reads its record from the marker or from `/tmp`,
whichever is valid and newer. With both gone or torn (a restart after a crash
before the record was written), or a marker that `db_swap.py` left, it
refuses: keep the site offline and ask the owner. `finish` runs the same
checks as `db_swap.py finish`. Inside the same lock it first requires this
tool's record of a completed write of exactly the given sha256 into the same
inode, read from the marker or `/tmp` (a torn marker or a lost `/tmp` is
fine while the other is valid). If its last lease check fails after removing
the marker, it puts the marker back with the same checksummed record. After a
restart has emptied `/tmp`, a rollback needs the backup uploaded again from
the off-server copy (step 3). The marker's record checks it by sha256.

### 7. Verify, then resume imports (owner approval)

Before `finish`, with the site still offline:

- `df -B1 /data` shows the freed space; `python scripts/db_backup.py verify
  --path /data/app.db` shows the approved sha256 and `integrity_check` ok.

After `finish` and removing the offline file:

- Public pages and `/admin` load; `/health/ready` is ready; no errors in the
  logs; memory steady.
- Spot-check that protected events (saved, corrected, duplicates) still exist.
- On the owner's approval, `rm /tmp/bulletin-scheduler.pause`; then a fresh
  leader appears and one import succeeds.

### Rollback

- Before step 6 nothing on `/data` has changed: remove the offline and pause
  files.
- If `swap` refuses, nothing was changed (every check runs before the marker
  and the first delete).
- If it fails part way, or the result looks wrong, keep the site offline and
  put the original back with the same tool:
  `python scripts/db_swap.py swap --rollback --source /tmp/app-backup.db --sha
  <backup sha256> --target /data/app.db`, then `finish --sha <backup sha256>`. Rollback works with
  the marker of an interrupted swap and with `app.db` missing, removes a
  leftover `app.db.swap` and counts its space, and needs no spare room: the
  original only has to fit where it was (the disk is then full again, exactly
  as before the recovery).
- If `/tmp` was lost (a restart), the marker keeps the site offline; restore
  from the off-server copy (step 3): upload it to `/tmp` over SSH, check its
  sha256 and digest, then the rollback command above.
- Before removing the old files, `swap` records their device and inode in
  `/tmp/bulletin-db-swap.lock.ids.json` (synced and read back; the swap
  refuses, changing nothing, if it cannot) and in the marker (filled in once
  the removal frees space on a full disk). A later rollback or `finish` reads
  both, combines them and keeps checking for a descriptor of the old files,
  whatever its path reads as. Either record alone is enough. If both are
  missing, or either is corrupt or for another database, rollback and
  `finish` refuse: keep the site offline and ask the owner how to proceed;
  do not edit or remove the marker or the record by hand.
- The swap, rollback and `finish` refuse with `--allow-opaque-process` (see "The
  process Render's shell cannot read").

### Rehearsal (Dec 20, 2026, revised tools, synthetic data on a full disk)

Same setup as below (a 256 MiB tmpfs as `/data`, a database built with the
app's migrations, filled until writes failed), steps 2 to 7 as written, with
the real app running:

- backup, digest (1.2 s for 265 MB here), an "off-server" copy with the same
  digest; plan; cleanup on the copy; `VACUUM INTO` 265 MB to 53 MB; `compare`
  ok (2,940 events and 146,380 provenance rows removed, all planned).
- `swap` refused with offline mode off, and with offline mode on while the
  app still held its pool (naming the process). One offline request later the
  app held no file.
- An injected copy failure on the full disk, after the old files were gone:
  `FAILED`, marker left (empty, as the disk was full), partial copy removed.
  The app was then restarted with `/tmp`'s offline file gone: it served only
  the maintenance page, opened no connection and created no new database.
- Rollback from the "off-server" copy with `app.db` missing: digest equal to
  the backup's, disk full again as before; `finish`; site back.
- The real swap: exclusive lock and digest check passed on the full disk;
  sha256 verified before `finish`; 0 bytes free became 215 MB free; site back
  after `finish` and removing the offline file.
- Full test suite: 4,604 passed (SQLite).

Still not covered: Render's disk and CPU speed (digest of about 950 MiB plus
copying and two sha256 reads of about 400 MiB: estimated a few minutes of
offline time), whether the Render Shell can read every process's open files
(checked Dec 22: all but Render's port watcher, so on Render the swap
refuses, see step 6), and uploading the off-server copy back over SSH.

### Rehearsal (Dec 19, 2026, synthetic data on a full disk; tools since revised)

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
