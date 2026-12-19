"""Replace the SQLite database file with a verified copy, without a restart.

Used by the disk recovery (docs/disk-recovery.md) to put a compacted copy in
place of the full database, and to roll back to the original backup. It
refuses unless every check holds:

* database offline mode is on (``settings.db_offline_file`` exists) and
  imports are paused (``settings.scheduler_pause_file`` exists);
* no process has the database, its WAL or its shared-memory file open (every
  process's open files are read from /proc; anything unreadable fails closed);
* the new file passes ``PRAGMA integrity_check`` and matches the sha256 the
  operator approved;
* the database in place still has the fingerprint recorded when the backup
  was taken (row count and highest rowid of every table), so nothing written
  since the backup is lost.

Then it removes the old database, WAL and shared-memory files, copies the new
file in under a temporary name, checks its sha256, renames it into place,
syncs the directory and runs ``integrity_check`` on the result.

    python scripts/db_swap.py fingerprint --db /data/app.db --out /tmp/fp.json
    python scripts/db_swap.py compare --before /tmp/app-backup.db \
        --after /tmp/compact.db --plan /tmp/retention-plan
    python scripts/db_swap.py swap --source /tmp/compact.db --sha <sha256> \
        --target /data/app.db --fingerprint /tmp/fp.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SIDE_FILES = ("-wal", "-shm", "-journal")
# Room left after the copy for the new WAL and shared-memory file.
SPARE_BYTES = 16 * 1024 * 1024


class SwapRefused(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fingerprint(db: Path) -> dict[str, list[int]]:
    """Row count and highest rowid per table, read through SQLite (so pages
    still in the WAL count), from a read-only connection."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        tables = [
            name for (name,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        result: dict[str, list[int]] = {}
        for name in tables:
            quoted = '"' + name.replace('"', '""') + '"'
            try:
                count, top = con.execute(
                    f"SELECT count(*), coalesce(max(rowid), 0) FROM {quoted}"
                ).fetchone()
            except sqlite3.OperationalError:  # a WITHOUT ROWID table
                count = con.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                top = -1
            result[name] = [int(count), int(top)]
        return result
    finally:
        con.close()


def integrity_ok(db: Path) -> str:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return str(con.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        return f"unreadable: {exc}"


def open_handles(target: Path, proc_root: str = "/proc") -> list[str]:
    """Every process with the database or one of its side files open.
    Fails closed when the process list or a process's open files cannot be
    read (a process that exits mid-scan is skipped)."""
    watched = {str(target)} | {str(target) + suffix for suffix in SIDE_FILES}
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
            raise SwapRefused(f"cannot read open files of process {pid}: {exc}") from exc
        for fd in fds:
            try:
                link = os.readlink(os.path.join(fd_dir, fd))
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                raise SwapRefused(f"cannot read fd {fd} of process {pid}: {exc}") from exc
            if link.removesuffix(" (deleted)") in watched:
                holders.append(f"pid {pid} has {link} open")
    return holders


def preconditions(*, target: Path, proc_root: str) -> list[str]:
    from app.config import get_settings

    settings = get_settings()
    problems = []
    if not settings.db_offline_file or not os.path.exists(settings.db_offline_file):
        problems.append(f"database offline mode is off ({settings.db_offline_file or 'unset'})")
    if not settings.scheduler_pause_file or not os.path.exists(settings.scheduler_pause_file):
        problems.append(f"imports are not paused ({settings.scheduler_pause_file or 'unset'})")
    try:
        problems.extend(open_handles(target, proc_root))
    except SwapRefused as exc:
        problems.append(str(exc))
    return problems


def swap(*, source: Path, expected_sha: str, target: Path, recorded: dict | None,
         proc_root: str = "/proc", spare: int | None = None) -> dict[str, object]:
    """Replace target with source. `spare` is the room that must be left
    after the copy (SPARE_BYTES by default; 0 when putting the original back,
    which only has to fit where it was)."""
    spare = SPARE_BYTES if spare is None else spare
    problems = preconditions(target=target, proc_root=proc_root)
    if problems:
        raise SwapRefused("; ".join(problems))
    if source.resolve().parent == target.resolve().parent:
        raise SwapRefused("the source must not be in the target's folder")
    actual = sha256(source)
    if actual != expected_sha:
        raise SwapRefused(f"source sha256 {actual} is not the approved {expected_sha}")
    check = integrity_ok(source)
    if check != "ok":
        raise SwapRefused(f"source integrity_check: {check}")
    if recorded is not None:
        if not target.exists():
            raise SwapRefused(f"{target} is missing; it cannot be compared with the backup")
        now = fingerprint(target)
        if now != recorded:
            changed = sorted(k for k in set(now) | set(recorded) if now.get(k) != recorded.get(k))
            raise SwapRefused(f"the database changed since the backup: {changed}")
    size = source.stat().st_size
    old_files = [Path(str(target) + suffix) for suffix in ("", *SIDE_FILES)]
    old_bytes = sum(p.stat().st_size for p in old_files if p.exists())
    free_after = shutil.disk_usage(target.parent).free + old_bytes
    if free_after < size + spare:
        raise SwapRefused(
            f"after removing the old files {free_after} bytes would be free, not enough for "
            f"a {size}-byte database plus {spare} spare; nothing was changed"
        )
    for path in old_files:
        if path.exists():
            path.unlink()
    staging = Path(str(target) + ".swap")
    shutil.copyfile(source, staging)
    with open(staging, "rb+") as fh:
        os.fsync(fh.fileno())
    if sha256(staging) != expected_sha:
        staging.unlink()
        raise SwapRefused("the copy on the target disk does not match; restore the original")
    os.replace(staging, target)
    dir_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    result = integrity_ok(target)
    return {"target": str(target), "sha256": expected_sha, "bytes": size,
            "integrity_check": result, "free_bytes": shutil.disk_usage(target.parent).free}


# Tables the cleanup may change, and how: events and event_provenance lose
# the planned rows; alert_deliveries keep their rows (event_id set to NULL).
CHANGED_TABLES = {"events", "event_provenance"}


def compare(*, before: Path, after: Path, plan_dir: Path) -> dict[str, object]:
    """Check a cleaned copy against the database it came from, read-only:
    both pass integrity_check, the copy has no foreign key problem the
    original did not have, every other table is unchanged (count and highest
    rowid), every removed event is in the plan's events.txt (so every kept and
    protected event is still there) and every removed provenance row is in
    provenance.txt or belonged to a removed event."""
    problems: list[str] = []
    result: dict[str, object] = {}
    for label, path in (("before", before), ("after", after)):
        check = integrity_ok(path)
        result[f"integrity_check_{label}"] = check
        if check != "ok":
            problems.append(f"{label} integrity_check: {check}")
    if problems:
        return {**result, "ok": False, "problems": problems}
    con = sqlite3.connect(f"file:{after}?mode=ro", uri=True)
    try:
        con.execute("ATTACH DATABASE ? AS b", (f"file:{before}?mode=ro",))
        fk_after = set(con.execute("PRAGMA main.foreign_key_check").fetchall())
        fk_before = set(con.execute("PRAGMA b.foreign_key_check").fetchall())
        new_fk = fk_after - fk_before
        result["foreign_key_problems_new"] = len(new_fk)
        if new_fk:
            problems.append(f"{len(new_fk)} new foreign key problems, e.g. {sorted(new_fk)[:5]}")
        fp_before, fp_after = fingerprint(before), fingerprint(after)
        changed = sorted(
            name for name in set(fp_before) | set(fp_after)
            if name not in CHANGED_TABLES and fp_before.get(name) != fp_after.get(name)
        )
        if changed:
            problems.append(f"tables that should be unchanged changed: {changed}")
        result["rows"] = {
            name: {"before": fp_before.get(name, [0])[0], "after": fp_after.get(name, [0])[0]}
            for name in sorted(CHANGED_TABLES)
        }
        con.execute("CREATE TEMP TABLE plan_events (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TEMP TABLE plan_prov (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TEMP TABLE gone_events (id INTEGER PRIMARY KEY)")
        for table, name in (("plan_events", "events.txt"), ("plan_prov", "provenance.txt")):
            path = plan_dir / name
            if path.exists():
                with open(path) as fh:
                    con.executemany(
                        f"INSERT OR IGNORE INTO {table} VALUES (?)",
                        ((int(line),) for line in fh if line.strip()),
                    )
        con.execute(
            "INSERT INTO gone_events SELECT id FROM b.events EXCEPT SELECT id FROM main.events"
        )
        unplanned_events = con.execute(
            "SELECT count(*) FROM gone_events WHERE id NOT IN (SELECT id FROM plan_events)"
        ).fetchone()[0]
        unplanned_prov = con.execute(
            "SELECT count(*) FROM b.event_provenance p "
            "WHERE p.id NOT IN (SELECT id FROM main.event_provenance) "
            "AND p.id NOT IN (SELECT id FROM plan_prov) "
            "AND p.event_id NOT IN (SELECT id FROM gone_events)"
        ).fetchone()[0]
        result["events_removed"] = con.execute("SELECT count(*) FROM gone_events").fetchone()[0]
        result["events_removed_not_in_plan"] = unplanned_events
        result["provenance_removed_not_in_plan"] = unplanned_prov
        if unplanned_events:
            problems.append(f"{unplanned_events} removed events are not in the plan")
        if unplanned_prov:
            problems.append(f"{unplanned_prov} removed provenance rows are not in the plan")
    finally:
        con.close()
    result["bytes_before"] = before.stat().st_size
    result["bytes_after"] = after.stat().st_size
    return {**result, "ok": not problems, "problems": problems}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fingerprint", help="record per-table counts (read-only)")
    f.add_argument("--db", type=Path, required=True)
    f.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("compare", help="check a cleaned copy against the original (read-only)")
    c.add_argument("--before", type=Path, required=True)
    c.add_argument("--after", type=Path, required=True)
    c.add_argument("--plan", type=Path, required=True, help="the approved plan folder")
    s = sub.add_parser("swap", help="replace the database with a verified copy")
    s.add_argument("--source", type=Path, required=True)
    s.add_argument("--sha", required=True, help="approved sha256 of the source")
    s.add_argument("--target", type=Path, required=True)
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--fingerprint", type=Path,
                       help="fingerprint recorded at backup time; the target must still match")
    group.add_argument("--rollback", action="store_true",
                       help="restoring the original backup: skip the fingerprint comparison")
    args = parser.parse_args(argv)
    if args.command == "fingerprint":
        if args.out.exists():
            print(f"refused: {args.out} exists")
            return 2
        data = fingerprint(args.db)
        args.out.write_text(json.dumps(data, indent=2, sort_keys=True))
        print(f"{len(data)} tables recorded in {args.out}")
        return 0
    if args.command == "compare":
        report = compare(before=args.before, after=args.after, plan_dir=args.plan)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 3
    recorded = None if args.rollback else json.loads(args.fingerprint.read_text())
    try:
        result = swap(source=args.source, expected_sha=args.sha, target=args.target,
                      recorded=recorded, spare=0 if args.rollback else None)
    except SwapRefused as exc:
        print(f"refused: {exc}")
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["integrity_check"] == "ok" else 3


if __name__ == "__main__":
    sys.exit(main())
