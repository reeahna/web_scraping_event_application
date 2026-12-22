"""Replace the SQLite database file with a verified copy, without a restart.

Used by the disk recovery (docs/disk-recovery.md) to put a cleaned, compacted
copy in place of the full database, and to put the original back.

    python scripts/db_swap.py digest --db /tmp/app-backup.db
    python scripts/db_swap.py compare --before /tmp/app-backup.db \\
        --after /tmp/compact.db --plan /tmp/retention-plan --confirm <plan sha> \\
        --out /tmp/compare.json
    python scripts/db_swap.py swap --source /tmp/compact.db --sha <approved sha> \\
        --target /data/app.db --report /tmp/compare.json
    python scripts/db_swap.py finish --target /data/app.db --sha <same sha>
    python scripts/db_swap.py swap --rollback --source /tmp/app-backup.db \\
        --sha <backup sha> --target /data/app.db

``digest`` is a sha256 over the schema and every row of every table, read
through SQLite (so changes still in the WAL count). Two databases with the same
digest hold the same data, whatever their file layout.

``compare`` (read-only) checks the cleaned copy against the backup it was made
from and writes a report bound to both files' sha256, the backup's digest and
the approved plan: same schema; every table other than events,
event_provenance and alert_deliveries identical; no event or provenance row
added or changed, and every removed one in the plan (removed events' own
provenance rows included); alert_deliveries identical except event_id set to
NULL for removed events; no new foreign key problem.

``swap`` holds the app's connection barrier exclusively from its first check
until the new file is in place (every app database connection holds that
file's lock shared, from before its offline check until it closes; see
app.core.maintenance), so no app process can be opening, or have open, a
connection meanwhile. It refuses, changing nothing, unless it gets the
barrier, offline mode and the import pause are on, no other swap is running,
the copy matches the approved sha256, passes integrity_check and is the one
the report approved, no process has the database or its side files open,
and an exclusive SQLite lock on the live
database can be taken. Holding that lock (no other connection can open the
database while it is held) it checks that the live database's digest equals
the backup's, so nothing written since the backup is lost, then writes a
lasting marker next to the database (the app stays offline and start.sh skips
migrations while it exists, also across a restart) and only then removes the
old files and copies the new one in (temporary name, fsync, sha256 again,
link into place, never over a file that appeared meanwhile, directory fsync,
open-files recheck, integrity_check). The marker stays until ``finish``,
run after the result is verified. Any failure after the marker leaves it in
place and prints how to roll back.

Before removing anything it also takes a kernel write lease on the database
and each side file (granted only when no other process anywhere has the file
open or mapped, whatever /proc shows) and keeps them until the old files are
gone; see exclusive_leases().
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SIDE_FILES = ("-wal", "-shm", "-journal")
MARKER_SUFFIX = ".swap-in-progress"
STAGING_SUFFIX = ".swap"
# Room left after the copy for the new WAL and shared-memory file.
SPARE_BYTES = 16 * 1024 * 1024
SWAP_LOCK_FILE = "/tmp/bulletin-db-swap.lock"
# Offline mode must have been on this long before a swap, so any connection
# attempt that passed the app's offline check just before it began has long
# since opened (and shows up in the open-files check and blocks the lock).
SETTLE_SECONDS = 10
# Tables the cleanup changes; compare() checks each one's allowed change.
EVENTS, PROVENANCE, ALERTS = "events", "event_provenance", "alert_deliveries"


class SwapRefused(RuntimeError):
    pass


class SwapFailed(RuntimeError):
    """Something failed after the old files were touched."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(con: sqlite3.Connection, schema: str = "main") -> list[str]:
    return [
        name for (name,) in con.execute(
            f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _schema(con: sqlite3.Connection, schema: str = "main") -> list[tuple]:
    return con.execute(
        f"SELECT type, name, tbl_name, sql FROM {schema}.sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()


def _feed(h, row: tuple) -> None:
    for value in row:
        if value is None:
            h.update(b"N;")
        elif isinstance(value, bytes):
            h.update(b"B%d:" % len(value) + value)
        else:
            text = repr(value).encode() if isinstance(value, float) else str(value).encode()
            h.update(type(value).__name__[0].encode() + b"%d:" % len(text) + text)
    h.update(b"\n")


def _table_digest(con: sqlite3.Connection, table: str, schema: str = "main") -> str:
    h = hashlib.sha256()
    name = f"{schema}.{_quote(table)}"
    try:
        # rowid order survives VACUUM (it copies rows in that order), so no sort.
        rows = con.execute(f"SELECT * FROM {name} ORDER BY rowid")
    except sqlite3.OperationalError:  # a WITHOUT ROWID table
        cols = [r[1] for r in con.execute(f"PRAGMA {schema}.table_info({_quote(table)})")]
        rows = con.execute(f"SELECT * FROM {name} ORDER BY {', '.join(map(_quote, cols))}")
    for row in rows:
        _feed(h, row)
    return h.hexdigest()


def digest_connection(con: sqlite3.Connection, schema: str = "main") -> str:
    """sha256 of the schema and every row of every table, rows in rowid order
    (rowid values themselves are not hashed, so VACUUM renumbering of tables
    without an integer primary key does not matter)."""
    h = hashlib.sha256()
    for row in _schema(con, schema):
        _feed(h, row)
    for table in _tables(con, schema):
        h.update(f"table {table} {_table_digest(con, table, schema)}\n".encode())
    return h.hexdigest()


def digest(db: Path) -> str:
    con = _ro(db)
    try:
        con.execute("BEGIN")  # one consistent snapshot
        return digest_connection(con)
    finally:
        con.close()


def integrity_ok(db: Path) -> str:
    try:
        con = _ro(db)
        try:
            return str(con.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        return f"unreadable: {exc}"


def require_standalone(path: Path) -> None:
    """A database file to hash must hold all its data itself: no WAL with
    frames in it and no rollback journal next to it (their contents would be
    read by SQLite but not covered by the file's sha256)."""
    wal, journal = Path(str(path) + "-wal"), Path(str(path) + "-journal")
    if wal.exists() and wal.stat().st_size > 0:
        raise SwapRefused(f"{wal} is not empty: checkpoint it (or recopy the file) first")
    if journal.exists():
        raise SwapRefused(f"{journal} exists: the file is mid-transaction")


def stable_sha256(path: Path) -> str:
    require_standalone(path)
    return sha256(path)


_MOUNTINFO_ID = re.compile(r"[0-9]+")
_MOUNTINFO_DEV = re.compile(r"[0-9]+:[0-9]+")


def _mount_devices(mountinfo: Path) -> set[str]:
    """The ``major:minor`` of every filesystem mounted in a mount namespace,
    from its ``/proc/<pid>/mountinfo``. Every line must have the kernel's full
    format (mount id, parent id, major:minor, root, absolute mount point, options,
    optional fields, ``-``, type, source, super options); anything else, or
    an empty table, raises ValueError. Unreadable raises OSError."""
    devices = set()
    for line in mountinfo.read_text().splitlines():
        fields = line.split(" ")
        try:
            sep = fields.index("-", 6)
        except ValueError:
            raise ValueError(f"no separator in {mountinfo}: {line[:80]!r}") from None
        if (len(fields) != sep + 4
                or not _MOUNTINFO_ID.fullmatch(fields[0])
                or not _MOUNTINFO_ID.fullmatch(fields[1])
                or not _MOUNTINFO_DEV.fullmatch(fields[2])
                or not fields[3]  # usually a path; nsfs mounts show e.g. net:[4026532218]
                or not fields[4].startswith("/")
                or not all(fields[5:sep])
                or not all(fields[sep + 1:sep + 4])):
            raise ValueError(f"unexpected line in {mountinfo}: {line[:80]!r}")
        devices.add(fields[2])
    if not devices:
        raise ValueError(f"{mountinfo} lists no mounts")
    return devices


def _start_time(pid: str, proc_root: str) -> str:
    """Field 22 of /proc/<pid>/stat: when the process started, in clock
    ticks since boot. With the pid it names one process for good."""
    raw = (Path(proc_root) / pid / "stat").read_text()
    value = raw[raw.rindex(")") + 2:].split()[19]
    if not value.isdigit():
        raise ValueError(f"unexpected /proc/{pid}/stat")
    return value


def _process_name(pid: str, proc_root: str) -> str:
    try:
        raw = (Path(proc_root) / pid / "cmdline").read_bytes()
    except OSError:
        return "?"
    return raw.replace(b"\0", b" ").decode(errors="replace").strip()[:60] or "?"


def parse_opaque(value: str) -> tuple[str, str]:
    """``PID:STARTTIME`` for --allow-opaque-process."""
    pid, sep, started = value.partition(":")
    if not (sep and pid.isdigit() and started.isdigit()):
        raise argparse.ArgumentTypeError("expected PID:STARTTIME, both numbers")
    return pid, started


def _check_opaque(pid: str, allowed: tuple[str, str], target: Path, proc_root: str) -> None:
    """Rechecked on every scan for the one owner-approved process whose open
    files the shell may not read (on Render: the platform's /portdetectorv2).
    It must still be the same process (pid and start time), and its mount
    table must have no mount of the database's filesystem, which must itself
    be in this process's own mount table. Raises SwapRefused otherwise."""
    try:
        started = _start_time(pid, proc_root)
    except (OSError, ValueError, IndexError) as exc:
        raise SwapRefused(f"cannot confirm the start time of process {pid}: {exc}") from exc
    if started != allowed[1]:
        raise SwapRefused(f"process {pid} started at {started}, not the approved {allowed[1]}")
    st = os.stat(target.parent)
    device = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    try:
        own = _mount_devices(Path(proc_root) / "self" / "mountinfo")
        theirs = _mount_devices(Path(proc_root) / pid / "mountinfo")
    except (OSError, ValueError) as exc:
        raise SwapRefused(f"cannot check the mounts of process {pid}: {exc}") from exc
    if device not in own:
        raise SwapRefused(f"cannot confirm the database's filesystem ({device} is not in "
                          "this process's mount table)")
    if device in theirs:
        raise SwapRefused(f"process {pid} can see the database's filesystem ({device})")
    print(f"allowed process {pid} ({_process_name(pid, proc_root)}, started {started}): "
          f"open files unreadable; its mounts do not include {device}", file=sys.stderr)


def file_ids(target: Path) -> frozenset[tuple[int, int]]:
    """Device and inode of the database and each side file that exists now.
    The swap records them before removing the old files, so later scans still
    recognise a descriptor of the old files whatever its path reads as."""
    ids = set()
    for path in (target, *(Path(str(target) + s) for s in SIDE_FILES)):
        with contextlib.suppress(FileNotFoundError):
            st = os.stat(path)
            ids.add((st.st_dev, st.st_ino))
    return frozenset(ids)


def open_handles(target: Path, proc_root: str = "/proc",
                 allow_opaque: tuple[str, str] | None = None,
                 known_ids: frozenset[tuple[int, int]] = frozenset()) -> list[str]:
    """Every other process with the database or one of its side files open,
    matched by path and by device and inode (so a descriptor whose path reads
    differently, for example from another mount namespace, still counts).
    Fails closed when the process list or a process's open files cannot be
    read (a process that exits mid-scan is skipped). The one exception is
    ``allow_opaque`` (pid, start time), given by the operator from the owner's
    approval: that process alone may be unreadable (permission denied only)
    while _check_opaque passes, rechecked on every scan; only its unreadable
    descriptors are skipped, every readable one is still checked.
    ``known_ids`` adds files no longer at the path (the old database after
    the swap removed it)."""
    watched = {str(target)} | {str(target) + suffix for suffix in SIDE_FILES}
    watched_ids = file_ids(target) | known_ids
    checked_opaque = False

    def unreadable(pid: str, what: str, exc: OSError) -> None:
        nonlocal checked_opaque
        if (allow_opaque is not None and pid == allow_opaque[0]
                and isinstance(exc, PermissionError)):
            if not checked_opaque:
                _check_opaque(pid, allow_opaque, target, proc_root)
                checked_opaque = True
            return
        raise SwapRefused(f"cannot read {what} of process {pid}: {exc}") from exc

    try:
        pids = [entry for entry in os.listdir(proc_root) if entry.isdigit()]
    except OSError as exc:
        raise SwapRefused(f"cannot list processes in {proc_root}: {exc}") from exc
    if not pids:
        raise SwapRefused(f"no processes visible in {proc_root}")
    holders: list[str] = []
    for pid in pids:
        if int(pid) == os.getpid():
            continue
        fd_dir = os.path.join(proc_root, pid, "fd")
        try:
            fds = os.listdir(fd_dir)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            unreadable(pid, "open files", exc)
            continue
        for fd in fds:
            fd_path = os.path.join(fd_dir, fd)
            try:
                link = os.readlink(fd_path)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                unreadable(pid, f"fd {fd}", exc)
                continue
            if link.removesuffix(" (deleted)") in watched:
                holders.append(f"pid {pid} has {link} open")
                continue
            try:
                st = os.stat(fd_path)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                unreadable(pid, f"fd {fd}", exc)
                continue
            if (st.st_dev, st.st_ino) in watched_ids:
                holders.append(f"pid {pid} has {link} open (same file as the database)")
    return holders


# --- compare ---------------------------------------------------------------------


def _read_plan(plan_dir: Path, confirm: str) -> dict:
    summary_path = plan_dir / "summary.json"
    if sha256(summary_path) != confirm:
        raise SwapRefused("summary.json does not match the approved plan sha256")
    summary = json.loads(summary_path.read_text())
    for part in ("events", "provenance"):
        if part in summary and sha256(plan_dir / summary[part]["file"]) != summary[part]["sha256"]:
            raise SwapRefused(f"{summary[part]['file']} does not match summary.json")
    return summary


def compare(*, before: Path, after: Path, plan_dir: Path, confirm: str) -> dict[str, object]:
    """Read-only check of a cleaned copy against the database it came from.
    See the module docstring for what must hold."""
    summary = _read_plan(plan_dir, confirm)
    problems: list[str] = []
    result: dict[str, object] = {
        "before": str(before), "after": str(after),
        "before_sha256": stable_sha256(before), "after_sha256": stable_sha256(after),
        "plan_sha256": confirm,
    }
    for label, path in (("before", before), ("after", after)):
        check = integrity_ok(path)
        result[f"integrity_check_{label}"] = check
        if check != "ok":
            problems.append(f"{label} integrity_check: {check}")
    if problems:
        return {**result, "ok": False, "problems": problems}
    con = _ro(after)
    try:
        con.execute("ATTACH DATABASE ? AS b", (f"file:{before}?mode=ro",))
        if _schema(con, "main") != _schema(con, "b"):
            problems.append("the schema differs")
        tables = _tables(con, "b")
        changed = [
            t for t in tables
            if t not in (EVENTS, PROVENANCE, ALERTS)
            and _table_digest(con, t, "main") != _table_digest(con, t, "b")
        ]
        if changed:
            problems.append(f"tables that must be identical differ: {changed}")
        fk_new = set(con.execute("PRAGMA main.foreign_key_check").fetchall()) - set(
            con.execute("PRAGMA b.foreign_key_check").fetchall()
        )
        result["foreign_key_problems_new"] = len(fk_new)
        if fk_new:
            problems.append(f"{len(fk_new)} new foreign key problems, e.g. {sorted(fk_new)[:5]}")

        con.execute("CREATE TEMP TABLE plan_events (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TEMP TABLE plan_prov (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TEMP TABLE gone_events (id INTEGER PRIMARY KEY)")
        for table, part in (("plan_events", "events"), ("plan_prov", "provenance")):
            if part in summary:
                with open(plan_dir / summary[part]["file"]) as fh:
                    con.executemany(
                        f"INSERT OR IGNORE INTO {table} VALUES (?)",
                        ((int(line),) for line in fh if line.strip()),
                    )
        con.execute(
            "INSERT INTO gone_events SELECT id FROM b.events EXCEPT SELECT id FROM main.events"
        )

        def one(sql: str) -> int:
            return int(con.execute(sql).fetchone()[0])

        checks = {
            # Rows in the copy that are not exactly a row of the original:
            # an added or changed event or provenance row.
            "events_added_or_changed": one(
                "SELECT count(*) FROM (SELECT * FROM main.events EXCEPT SELECT * FROM b.events)"
            ),
            "provenance_added_or_changed": one(
                "SELECT count(*) FROM (SELECT * FROM main.event_provenance "
                "EXCEPT SELECT * FROM b.event_provenance)"
            ),
            "events_removed_not_in_plan": one(
                "SELECT count(*) FROM gone_events WHERE id NOT IN (SELECT id FROM plan_events)"
            ),
            "provenance_removed_not_in_plan": one(
                "SELECT count(*) FROM b.event_provenance p "
                "WHERE p.id NOT IN (SELECT id FROM main.event_provenance) "
                "AND p.id NOT IN (SELECT id FROM plan_prov) "
                "AND p.event_id NOT IN (SELECT id FROM gone_events)"
            ),
        }
        if ALERTS in tables:
            cols = [r[1] for r in con.execute(f"PRAGMA b.table_info({ALERTS})")]
            expected = ", ".join(
                "CASE WHEN event_id IN (SELECT id FROM gone_events) THEN NULL ELSE event_id END"
                if c == "event_id" else _quote(c)
                for c in cols
            )
            listed = ", ".join(_quote(c) for c in cols)
            expected_rows = f"SELECT {expected} FROM b.{ALERTS}"
            actual_rows = f"SELECT {listed} FROM main.{ALERTS}"
            checks["alert_deliveries_unexpected"] = one(
                f"SELECT count(*) FROM ({actual_rows} EXCEPT {expected_rows})"
            ) + one(f"SELECT count(*) FROM ({expected_rows} EXCEPT {actual_rows})") + abs(
                one(f"SELECT count(*) FROM main.{ALERTS}") - one(f"SELECT count(*) FROM b.{ALERTS}")
            )
        result.update(checks)
        for name, count in checks.items():
            if count:
                problems.append(f"{name}: {count}")
        result["events_removed"] = one("SELECT count(*) FROM gone_events")
        result["provenance_removed"] = one(
            f"SELECT (SELECT count(*) FROM b.{PROVENANCE}) "
            f"- (SELECT count(*) FROM main.{PROVENANCE})"
        )
    finally:
        con.close()
    result["before_digest"] = digest(before)
    result["after_digest"] = digest(after)
    # The hashes and every read above describe one unchanging pair of files.
    for label, path in (("before", before), ("after", after)):
        if stable_sha256(path) != result[f"{label}_sha256"]:
            problems.append(f"{label} changed while it was being compared")
    result["bytes_before"] = before.stat().st_size
    result["bytes_after"] = after.stat().st_size
    return {**result, "ok": not problems, "problems": problems}


# --- swap ------------------------------------------------------------------------


@contextlib.contextmanager
def swap_lock(path: str | None = None):
    """Only one swap or rollback at a time."""
    path = path or SWAP_LOCK_FILE
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError as exc:
        raise SwapRefused(
            f"{path} exists: another swap is running, or one was killed (remove it only "
            "after checking no db_swap process is running)"
        ) from exc
    with os.fdopen(fd, "w") as fh:
        fh.write(f"{os.getpid()}\n")
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


@contextlib.contextmanager
def connection_barrier():
    """The app's connection barrier (app.core.maintenance), held exclusively.
    It cannot be taken while any app process has a database connection open
    or is in the middle of opening one, and while it is held no app process
    can start opening one. Released when the block ends (or the process
    exits)."""
    import fcntl

    from app.config import get_settings

    path = get_settings().db_barrier_file
    if not path:
        raise SwapRefused("no connection barrier file is configured (DB_BARRIER_FILE)")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SwapRefused(
                "an app process still has a database connection open (or is opening one); "
                "send another request to the offline site and retry"
            ) from exc
        yield
    finally:
        os.close(fd)


def _switches_on(*, settle: bool = True) -> list[str]:
    from app.config import get_settings

    settings = get_settings()
    problems = []
    if not settings.db_offline_file or not os.path.exists(settings.db_offline_file):
        problems.append(f"database offline mode is off ({settings.db_offline_file or 'unset'})")
    elif settle and time.time() - os.stat(settings.db_offline_file).st_mtime < SETTLE_SECONDS:
        problems.append(f"offline mode began under {SETTLE_SECONDS} seconds ago; wait and retry")
    if not settings.scheduler_pause_file or not os.path.exists(settings.scheduler_pause_file):
        problems.append(f"imports are not paused ({settings.scheduler_pause_file or 'unset'})")
    return problems


def _require_no_holders(target: Path, proc_root: str,
                        allow_opaque: tuple[str, str] | None = None,
                        known_ids: frozenset[tuple[int, int]] = frozenset()) -> None:
    holders = open_handles(target, proc_root, allow_opaque, known_ids)
    if holders:
        raise SwapRefused("; ".join(holders))


def exclusive_lock(target: Path) -> sqlite3.Connection:
    """An exclusive SQLite lock on the live database. It cannot be taken while
    any other connection has the database open, and while it is held no other
    connection can open it."""
    con = sqlite3.connect(str(target), timeout=0.5, isolation_level=None)
    try:
        # Closing it must not checkpoint or remove the WAL: the swap closes it
        # before taking the kernel leases and checks the files are unchanged.
        con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        con.execute("PRAGMA locking_mode=EXCLUSIVE")
        con.execute("BEGIN EXCLUSIVE")
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as exc:
        con.close()
        raise SwapRefused(f"cannot lock {target} exclusively: {exc}") from exc
    return con


# --- kernel leases: no other open descriptor anywhere ---------------------------


def _identity(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


def _hash_bound(path: Path) -> tuple[tuple[int, int], str]:
    """sha256 of a file together with the identity of the very inode read."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        return _identity(os.fstat(fd)), _fd_sha256(fd)
    finally:
        os.close(fd)


def _same_files(expected: dict[Path, tuple[int, int]], candidates: list[Path]) -> list[str]:
    """Differences between the files now at the candidate paths and the
    expected {path: identity}: a file replaced (even by identical bytes, as a
    new inode), removed, or added."""
    problems = []
    for path in candidates:
        try:
            now = _identity(os.lstat(path))
        except FileNotFoundError:
            if path in expected:
                problems.append(f"{path} disappeared")
            continue
        if path not in expected:
            problems.append(f"{path} appeared")
        elif now != expected[path]:
            problems.append(f"{path} was replaced")
    return problems


def _fd_sha256(fd: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while block := os.pread(fd, 1 << 20, offset):
        digest.update(block)
        offset += len(block)
    return digest.hexdigest()


@contextlib.contextmanager
def exclusive_leases(paths: list[Path]):
    """Hold a kernel write lease (fcntl F_SETLEASE F_WRLCK) on each file.

    The kernel grants one only when the caller's own descriptor is the only
    open one of that inode, counted by the kernel itself, so it proves no
    other process anywhere has the file open or mapped: in any namespace,
    by any name, including processes whose open files /proc does not let us
    read. While a lease is held any other open of the file, by any name,
    breaks it (the opener waits) and that shows in F_GETLEASE; see
    leases_broken(). Refuses, holding nothing, if any lease is not granted
    (another holder, or leases not available). Yields {path: fd}."""
    previous = signal.signal(signal.SIGIO, signal.SIG_IGN)  # a break signals us
    fds: dict[Path, int] = {}
    try:
        for path in paths:
            try:
                fds[path] = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            except OSError as exc:
                raise SwapRefused(f"cannot open {path} for the lease check: {exc}") from exc
            try:
                fcntl.fcntl(fds[path], fcntl.F_SETLEASE, fcntl.F_WRLCK)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EBUSY):
                    raise SwapRefused(f"another process has {path} open (the kernel refused "
                                      "an exclusive lease)") from exc
                raise SwapRefused(f"cannot take a kernel lease on {path}: {exc}; "
                                  "the swap needs one") from exc
        yield fds
    finally:
        for fd in fds.values():
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
            os.close(fd)
        signal.signal(signal.SIGIO, previous)


def leases_broken(fds: dict[Path, int]) -> list[str]:
    """Files whose lease another open has broken (or that lost it)."""
    broken = []
    for path, fd in fds.items():
        try:
            state = fcntl.fcntl(fd, fcntl.F_GETLEASE)
        except OSError as exc:
            broken.append(f"{path} ({exc})")
            continue
        if state != fcntl.F_WRLCK:
            broken.append(str(path))
    return broken


def _require_unopened(paths: list[Path]) -> None:
    """A quick lease check: take and release, for files nothing may hold."""
    with exclusive_leases(paths) as fds:
        broken = leases_broken(fds)
    if broken:
        raise SwapRefused("a process opened " + ", ".join(broken) + " during the lease check")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_marker(marker: Path, state: dict) -> None:
    """Create the marker (refusing if one exists) and make it durable: the
    file and its directory entry are synced, and if either sync fails the
    marker is removed again and the error raised, so the swap stops before
    touching anything. Only its content is best effort (on a full disk the
    empty file is still created; the swap fills it in once there is room)."""
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        try:
            with contextlib.suppress(OSError):
                os.write(fd, (json.dumps(state) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(marker.parent)
    except OSError:
        with contextlib.suppress(OSError):
            marker.unlink()
        raise


def _ids_file(lock_path: str | None) -> Path:
    """Where the old files' device and inode are recorded during a swap: next
    to the swap lock in /tmp, a different filesystem from the database, so it
    can be written when the database's disk is full."""
    return Path((lock_path or SWAP_LOCK_FILE) + ".ids.json")


def _encode_ids(ids: frozenset[tuple[int, int]]) -> list[list[int]]:
    return sorted([dev, ino] for dev, ino in ids)


def _decode_ids(raw: object) -> frozenset[tuple[int, int]]:
    if not isinstance(raw, list):
        raise ValueError("no list of inodes")
    ids = set()
    for item in raw:
        if (not isinstance(item, list) or len(item) != 2
                or not all(type(n) is int and n >= 0 for n in item)):
            raise ValueError(f"bad inode record {item!r}")
        ids.add((item[0], item[1]))
    return frozenset(ids)


def _save_ids(path: Path, target: Path, ids: frozenset[tuple[int, int]],
              **extra: object) -> None:
    """Durably record the old files' ids for ``target`` (write, fsync, rename,
    directory fsync), then read the record back and compare. ``extra`` adds
    the space proof fields (hidden_before, released)."""
    record = {"target": str(target), "ids": _encode_ids(ids), **extra}
    staging = path.with_name(path.name + ".new")
    with open(staging, "w") as fh:
        fh.write(json.dumps(record) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(staging, path)
    _fsync_dir(path.parent)
    if _decode_ids(json.loads(path.read_text()).get("ids")) != ids:
        raise OSError(f"{path} does not read back as written")


def _recorded_ids(target: Path, marker: Path, ids_path: Path) -> frozenset[tuple[int, int]]:
    return _recorded(target, marker, ids_path)["ids"]


def _proof_fields(source: dict, where: str, into: dict) -> None:
    hidden = source.get("hidden_before")
    if hidden is not None:
        if type(hidden) is not int:
            raise ValueError(f"bad hidden_before in {where}")
        if into["hidden_before"] is not None and into["hidden_before"] != hidden:
            raise ValueError("the marker and the /tmp record disagree on hidden_before")
        into["hidden_before"] = hidden
    released = source.get("released", False)
    if type(released) is not bool:
        raise ValueError(f"bad released in {where}")
    into["released"] = into["released"] or released


def _recorded(target: Path, marker: Path, ids_path: Path) -> dict:
    """What an unfinished swap or rollback of ``target`` recorded, from the
    marker and the /tmp record combined: the old files' ids, the filesystem's
    hidden usage before they were removed, and whether their release was
    proven. Either source may be missing (the marker can be left empty on a
    full disk; /tmp is cleared by a restart), but not both, and neither may
    be unreadable, corrupt or for another database. Refuses otherwise, so a
    later rollback or finish never runs without them."""
    found: set[tuple[int, int]] = set()
    proof: dict = {"hidden_before": None, "released": False}
    sources = []
    try:
        text = marker.read_text()
    except OSError as exc:
        raise SwapRefused(f"cannot read {marker}: {exc}") from exc
    if text.strip():
        try:
            state = json.loads(text)
            found |= _decode_ids(state["old_ids"])
            _proof_fields(state, str(marker), proof)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SwapRefused(f"{marker} has no valid record of the old files: {exc}") from exc
        sources.append(str(marker))
    if ids_path.exists():
        try:
            record = json.loads(ids_path.read_text())
            if record.get("target") != str(target):
                raise ValueError(f"it is for {record.get('target')!r}")
            found |= _decode_ids(record.get("ids"))
            _proof_fields(record, str(ids_path), proof)
        except (OSError, ValueError, AttributeError) as exc:
            raise SwapRefused(f"{ids_path} is not a valid record for {target}: {exc}") from exc
        sources.append(str(ids_path))
    if not sources:
        raise SwapRefused(
            f"the unfinished swap's record of the old files is missing ({marker} is empty "
            f"and {ids_path} is gone); see docs/disk-recovery.md, Rollback")
    return {"ids": frozenset(found), **proof}


# --- space proof: nothing anywhere still holds the removed files -------------------

HIDDEN_TOLERANCE = 8 * 1024
SPACE_WAIT_SECONDS = 20


def _unescape_mount(path: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def fs_root(target: Path, proc_root: str = "/proc") -> Path:
    """The mount point of the filesystem holding the database (from this
    process's mount table; the deepest one with the same device)."""
    st = os.stat(target.parent)
    device = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    best = None
    for line in (Path(proc_root) / "self" / "mountinfo").read_text().splitlines():
        fields = line.split(" ")
        if len(fields) > 4 and fields[2] == device:
            point = Path(_unescape_mount(fields[4]))
            inside = target.parent.resolve() == point or point in target.parent.resolve().parents
            if inside and (best is None or len(str(point)) > len(str(best))):
                best = point
    if best is None:
        raise SwapRefused(f"cannot find the mount point of {target.parent} ({device})")
    return best


def hidden_bytes(root: Path) -> int:
    """Space the filesystem uses beyond every file and directory that has a
    name on it: (blocks - free blocks) minus the allocated size of everything
    reachable from its root, hard links counted once. Its own metadata keeps
    this steady; a removed file that some process (any process, in any
    namespace) still holds open or mapped keeps its blocks allocated with no
    name, so it shows up here until that process lets go."""
    st = os.statvfs(root)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    device = os.lstat(root).st_dev
    seen: set[int] = set()
    visible = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if os.lstat(os.path.join(dirpath, d)).st_dev == device]
        for name in (".", *dirnames, *filenames):
            try:
                entry = os.lstat(os.path.join(dirpath, name))
            except FileNotFoundError:
                continue
            if entry.st_dev == device and entry.st_ino not in seen:
                seen.add(entry.st_ino)
                visible += entry.st_blocks * 512
    return used - visible


def _space_released(root: Path, hidden_before: int) -> int:
    """0 once the hidden usage is back to what it was before the old files
    were removed (after syncing, waiting up to SPACE_WAIT_SECONDS for the
    filesystem to free their blocks); otherwise the bytes still held."""
    deadline = time.monotonic() + SPACE_WAIT_SECONDS
    while True:
        os.sync()
        held = hidden_bytes(root) - hidden_before
        if held <= HIDDEN_TOLERANCE:
            return 0
        if time.monotonic() >= deadline:
            return held
        time.sleep(0.5)


def _require_released(target: Path, record: dict, proc_root: str) -> None:
    """For a rollback over an unfinished swap, and for finish: the files that
    swap removed must provably be held by nobody. Either the swap proved it
    when it let go of them (released), or the filesystem's hidden usage is
    back to what it was before they were removed. A lease cannot prove this
    any more: the removed files have no name to take one on."""
    if record["released"]:
        return
    if record["hidden_before"] is None:
        raise SwapRefused("the unfinished swap recorded no space proof; the removed files "
                          "may still be held; see docs/disk-recovery.md, Rollback")
    held = _space_released(fs_root(target, proc_root), record["hidden_before"])
    if held:
        raise SwapRefused(f"{held} bytes of the removed files are still held by some "
                          "process; wait for it to let go, then retry")


def _unexpected_files(target: Path) -> list[str]:
    return [str(p) for p in (Path(str(target) + s) for s in ("", *SIDE_FILES)) if p.exists()]


def _install(source: Path, expected_sha: str, target: Path, proc_root: str,
             allow_opaque: tuple[str, str] | None = None,
             known_ids: frozenset[tuple[int, int]] = frozenset()) -> None:
    """Copy the new file in under a temporary name and link it into place.
    Linking (not renaming) never overwrites: if anything has created the
    target, or a WAL or journal for it, since the old files were removed (a
    process outside the app's barrier opening the path creates an empty
    database), the swap stops and leaves that file alone for inspection."""
    staging = Path(str(target) + STAGING_SUFFIX)
    try:
        if _unexpected_files(target):
            raise SwapFailed(f"files appeared after the old ones were removed: "
                             f"{_unexpected_files(target)}")
        shutil.copyfile(source, staging)
        with open(staging, "rb+") as fh:
            os.fsync(fh.fileno())
        if sha256(staging) != expected_sha:
            raise SwapFailed("the copy on the target disk does not match the approved sha256")
        if _unexpected_files(target):
            raise SwapFailed(f"files appeared during the copy: {_unexpected_files(target)}")
        try:
            os.link(staging, target)
        except FileExistsError as exc:
            raise SwapFailed(f"{target} appeared during the copy; left in place") from exc
        staging.unlink()
        _fsync_dir(target.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            staging.unlink()
        raise
    try:
        late = open_handles(target, proc_root, allow_opaque, known_ids)
    except SwapRefused as exc:
        raise SwapFailed(f"cannot recheck open files after the swap: {exc}") from exc
    if late:
        raise SwapFailed("a process opened the database during the swap: " + "; ".join(late))
    try:
        _require_unopened([target])
    except SwapRefused as exc:
        raise SwapFailed(f"after the swap: {exc}") from exc


def swap(*, source: Path, expected_sha: str, target: Path, report: dict | None,
         rollback: bool = False, proc_root: str = "/proc",
         lock_path: str | None = None,
         allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """Put source in place of target. Forward (report given): the report
    from compare() must approve source and the live database must still have
    the backup's digest. Rollback: put the original back; no digest check,
    no spare room (it only has to fit where it was), works with the marker
    of an interrupted swap and with the target missing."""
    marker = Path(str(target) + MARKER_SUFFIX)
    staging = Path(str(target) + STAGING_SUFFIX)
    ids_path = _ids_file(lock_path)
    with swap_lock(lock_path), connection_barrier():
        problems = _switches_on()
        if problems:
            raise SwapRefused("; ".join(problems))
        if source.resolve().parent == target.resolve().parent:
            raise SwapRefused("the source must not be in the target's folder")
        actual = stable_sha256(source)
        if actual != expected_sha:
            raise SwapRefused(f"source sha256 {actual} is not the approved {expected_sha}")
        check = integrity_ok(source)
        if check != "ok":
            raise SwapRefused(f"source integrity_check: {check}")
        if stable_sha256(source) != expected_sha:
            raise SwapRefused("the source changed while it was being checked")
        if not rollback:
            if report is None:
                raise SwapRefused("a compare report is required")
            if not report.get("ok"):
                raise SwapRefused("the compare report is not ok")
            if report.get("after_sha256") != expected_sha:
                raise SwapRefused("the compare report is for a different copy")
            if marker.exists():
                raise SwapRefused(f"{marker} exists: an earlier swap was not finished")
            if staging.exists():
                raise SwapRefused(f"{staging} exists: an earlier swap left a partial copy")
            if not target.exists():
                raise SwapRefused(f"{target} is missing")
        # A rollback over an unfinished swap keeps checking for the files
        # that swap removed.
        prior = frozenset()
        if marker.exists():
            record = _recorded(target, marker, ids_path)
            _require_released(target, record, proc_root)
            prior = record["ids"]
        _require_no_holders(target, proc_root, allow_opaque, prior)

        lock = exclusive_lock(target) if target.exists() else None
        try:
            if lock is not None and not rollback:
                live = digest_connection(lock)
                if live != report["before_digest"]:
                    raise SwapRefused(
                        "the live database differs from the backup (written since?); "
                        "nothing was changed"
                    )
            size = source.stat().st_size
            old_files = [Path(str(target) + s) for s in ("", *SIDE_FILES, STAGING_SUFFIX)]
            old_bytes = sum(p.stat().st_size for p in old_files if p.exists())
            free_after = shutil.disk_usage(target.parent).free + old_bytes
            spare = 0 if rollback else SPARE_BYTES
            if free_after < size + spare:
                raise SwapRefused(
                    f"after removing the old files {free_after} bytes would be free, not "
                    f"enough for a {size}-byte database plus {spare} spare; nothing was changed"
                )
            old_ids = file_ids(target) | prior
            _require_no_holders(target, proc_root, allow_opaque, old_ids)
            present = [path for path in old_files if path.exists()]
            hashed = {path: _hash_bound(path) for path in present}  # under the SQLite lock
            if lock is not None:
                lock.close()  # our own descriptors would block the leases
                lock = None
            leases = contextlib.ExitStack()
            fds = leases.enter_context(exclusive_leases(present))
        except BaseException:
            if lock is not None:
                lock.close()
            raise
        identities = {path: ident for path, (ident, _) in hashed.items()}
        with leases:
            # Nothing else has these files open anywhere, and any open from now
            # on breaks a lease. The leased inodes must be the very ones hashed
            # under the lock, with the same bytes, and the set of files the same.
            problems = [f"{p} is not the file that was checked" for p, fd in fds.items()
                        if _identity(os.fstat(fd)) != identities[p]]
            problems += [f"{p} changed" for p, fd in fds.items() if _fd_sha256(fd) != hashed[p][1]]
            problems += _same_files(identities, old_files)
            if problems:
                raise SwapRefused("after the checks: " + "; ".join(problems)
                                  + "; nothing was changed")
            root = fs_root(target, proc_root)
            hidden_before = hidden_bytes(root)
            state = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "source": str(source), "sha256": expected_sha, "rollback": rollback,
                     "old_ids": _encode_ids(old_ids), "hidden_before": hidden_before,
                     "released": False}
            try:
                _save_ids(ids_path, target, old_ids, hidden_before=hidden_before,
                          released=False)
            except (OSError, ValueError) as exc:
                raise SwapRefused(
                    f"cannot record the old files in {ids_path}: {exc}; nothing was changed"
                ) from exc
            created_marker = not marker.exists()
            if created_marker:
                try:
                    _write_marker(marker, state)
                except OSError as exc:
                    raise SwapRefused(
                        f"cannot create {marker}: {exc}; nothing was changed"
                    ) from exc
            # Last look before removing anything: same files, same inodes.
            problems = _same_files(identities, old_files) + [
                f"lease broken on {b}" for b in leases_broken(fds)]
            if problems:
                if created_marker:
                    marker.unlink()
                    _fsync_dir(marker.parent)
                raise SwapRefused("just before removing the old files: " + "; ".join(problems)
                                  + "; nothing was changed")
            # From here on the marker keeps the app offline, also across a restart.
            try:
                for path in present:
                    path.unlink()
            except OSError as exc:
                raise SwapFailed(f"removing the old files failed: {exc}") from exc
            # Still holding the leases: an open of the old files by any name
            # since they were taken shows as a broken lease.
            broken = leases_broken(fds)
            try:
                late = open_handles(target, proc_root, allow_opaque, old_ids)
            except SwapRefused as exc:
                raise SwapFailed(f"cannot recheck open files: {exc}") from exc
            broken += [b for b in leases_broken(fds) if b not in broken]  # right before release
            if broken or late:
                raise SwapFailed(
                    "a process opened the database during the swap: "
                    + "; ".join([*(f"lease broken on {b}" for b in broken), *late])
                    + ". Nothing new was copied in; stop that process, then roll back"
                )
        # The leases are gone and so are the names. Whatever might have opened
        # the files in the last instant would now keep their blocks allocated.
        held = _space_released(root, hidden_before)
        if held:
            raise SwapFailed(
                f"{held} bytes of the removed files are still held by some process. "
                "Nothing new was copied in; once it lets go, roll back")
        state["released"] = True
        try:
            _save_ids(ids_path, target, old_ids, hidden_before=hidden_before, released=True)
        except (OSError, ValueError) as exc:
            raise SwapFailed(f"cannot record the release in {ids_path}: {exc}") from exc
        with contextlib.suppress(OSError):  # on a full disk the marker was left empty
            marker.write_text(json.dumps(state) + "\n")
        try:
            _install(source, expected_sha, target, proc_root, allow_opaque, old_ids)
        except SwapFailed:
            raise
        except OSError as exc:
            raise SwapFailed(f"copying the new database failed: {exc}") from exc
        result = integrity_ok(target)
        if result != "ok":
            raise SwapFailed(f"integrity_check after the swap: {result}")
        return {"target": str(target), "sha256": expected_sha, "bytes": size,
                "integrity_check": result, "marker": str(marker),
                "free_bytes": shutil.disk_usage(target.parent).free}


def finish(*, target: Path, expected_sha: str, proc_root: str = "/proc",
           lock_path: str | None = None,
           allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """After the swapped-in database is verified: remove the marker so the
    app can open it again once offline mode is switched off. Under the swap
    lock (never alongside a swap or rollback), and only if the file in place
    is exactly the approved one: same sha256, nothing in a WAL or journal
    beside it, integrity_check ok, nobody holding it."""
    marker = Path(str(target) + MARKER_SUFFIX)
    ids_path = _ids_file(lock_path)
    with swap_lock(lock_path), connection_barrier():
        if not marker.exists():
            raise SwapRefused(f"{marker} does not exist; there is nothing to finish")
        record = _recorded(target, marker, ids_path)
        recorded = record["ids"]
        problems = _switches_on(settle=False)[:1]  # offline mode must still be on
        if problems:
            raise SwapRefused(problems[0])
        if not target.exists():
            raise SwapRefused(f"{target} is missing; roll back instead")
        _require_released(target, record, proc_root)
        _require_no_holders(target, proc_root, allow_opaque, recorded)
        side = [Path(str(target) + x) for x in SIDE_FILES]
        _require_unopened([p for p in (target, *side) if p.exists()])
        require_standalone(target)  # data in a WAL or journal is not covered by the sha256
        ident, actual = _hash_bound(target)
        if actual != expected_sha:
            raise SwapRefused(f"{target} has sha256 {actual}, not the approved {expected_sha}")
        check = integrity_ok(target)  # opens the file, so before the leases below
        if check != "ok":
            raise SwapRefused(f"integrity_check: {check}; roll back instead")
        require_standalone(target)
        files = [p for p in (target, *side) if p.exists()]  # integrity_check may add -shm
        identities = {p: _identity(os.lstat(p)) for p in files}
        if identities[target] != ident:
            raise SwapRefused(f"{target} was replaced while it was being checked")
        with exclusive_leases(files) as fds:
            # From here until the marker is gone nothing else may open them.
            problems = _same_files(identities, [target, *side])
            problems += [f"{p} is not the file that was checked" for p, fd in fds.items()
                         if _identity(os.fstat(fd)) != identities[p]]
            if _fd_sha256(fds[target]) != expected_sha:
                problems.append(f"{target} changed while it was being checked")
            if problems:
                raise SwapRefused("; ".join(problems))
            marker.unlink()
            _fsync_dir(target.parent)
            broken = leases_broken(fds)  # right before release
            if broken:
                _write_marker(marker, {"finish_interrupted": True,
                                       "old_ids": _encode_ids(recorded),
                                       "hidden_before": record["hidden_before"],
                                       "released": record["released"]})
                raise SwapRefused("a process opened " + ", ".join(broken)
                                  + " while finishing; the marker was put back")
        with contextlib.suppress(FileNotFoundError):
            ids_path.unlink()
        return {"target": str(target), "integrity_check": check, "sha256": actual}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("digest", help="content digest of a database (read-only)")
    d.add_argument("--db", type=Path, required=True)
    c = sub.add_parser("compare", help="check a cleaned copy against the original (read-only)")
    c.add_argument("--before", type=Path, required=True)
    c.add_argument("--after", type=Path, required=True)
    c.add_argument("--plan", type=Path, required=True, help="the approved plan folder")
    c.add_argument("--confirm", required=True, help="the approved plan sha256")
    c.add_argument("--out", type=Path, required=True, help="where to write the report")
    s = sub.add_parser("swap", help="replace the database with a verified copy")
    s.add_argument("--source", type=Path, required=True)
    s.add_argument("--sha", required=True, help="approved sha256 of the source")
    s.add_argument("--target", type=Path, required=True)
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--report", type=Path, help="the compare report approving the source")
    group.add_argument("--rollback", action="store_true", help="put the original backup back")
    f = sub.add_parser("finish", help="end the swap after verifying the result")
    f.add_argument("--target", type=Path, required=True)
    f.add_argument("--sha", required=True, help="sha256 of the file that should be in place")
    for cmd in (s, f):
        cmd.add_argument(
            "--allow-opaque-process", type=parse_opaque, metavar="PID:STARTTIME",
            help="the one owner-approved process whose open files cannot be read "
                 "(Render's /portdetectorv2); rechecked on every scan, see docs/disk-recovery.md")
    args = parser.parse_args(argv)
    from app.core.maintenance import operator_barrier

    try:
        if args.command == "digest":
            with operator_barrier():  # never alongside a swap
                print(digest(args.db))
            return 0
        if args.command == "compare":
            if args.out.exists():
                print(f"refused: {args.out} exists")
                return 2
            with operator_barrier():
                report = compare(before=args.before, after=args.after, plan_dir=args.plan,
                                 confirm=args.confirm)
            args.out.write_text(json.dumps(report, indent=2) + "\n")
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 3
        if args.command == "finish":
            print(json.dumps(finish(target=args.target, expected_sha=args.sha,
                                    allow_opaque=args.allow_opaque_process), indent=2))
            return 0
        report = None if args.rollback else json.loads(args.report.read_text())
        result = swap(source=args.source, expected_sha=args.sha, target=args.target,
                      report=report, rollback=args.rollback,
                      allow_opaque=args.allow_opaque_process)
    except SwapRefused as exc:
        print(f"refused: {exc}")
        return 2
    except SwapFailed as exc:
        print(f"FAILED: {exc}")
        print("The marker keeps the site offline. Do not remove the offline file. Roll back:")
        opaque = getattr(args, "allow_opaque_process", None)
        extra = f" --allow-opaque-process {opaque[0]}:{opaque[1]}" if opaque else ""
        print("  python scripts/db_swap.py swap --rollback --source <backup> "
              f"--sha <backup sha256> --target {args.target}{extra}")
        return 3
    print(json.dumps(result, indent=2))
    opaque = getattr(args, "allow_opaque_process", None)
    extra = f" --allow-opaque-process {opaque[0]}:{opaque[1]}" if opaque else ""
    print(f"Verify, then: python scripts/db_swap.py finish --target {args.target} "
          f"--sha {args.sha}{extra}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
