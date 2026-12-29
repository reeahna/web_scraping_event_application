"""Put a verified database copy in place by writing it over the live file.

db_swap.py removes the old database file and links the new one in. That is
safe only if no process can reach the removed file again, which cannot be
shown while some process's open files cannot be read (see
docs/disk-recovery.md). This tool never removes the database: it writes the
approved copy into the live file's own inode and shrinks it to size. The
freed blocks go back to the filesystem at once, whoever still holds a
reference to the file, and there is no old file left for anyone to reach.

What it relies on instead is that nothing has the files open while it writes.
It holds a kernel write lease on the database and its WAL and shared-memory
files for the whole write. A lease is only granted while no other process
anywhere has the file open or mapped, and any later open of it, by any name
and from any process (one whose open files cannot be read included),
breaks it. A path-only (O_PATH) reference blocks no lease, but it cannot read
or write the file without opening it again, which breaks the lease. If a
lease is refused nothing changes; if one breaks during the write the
overwrite fails and the site stays offline for a rollback.

Usage (from backend/, the site offline and imports paused; see
docs/disk-recovery.md):

  python scripts/db_overwrite.py overwrite --source /tmp/app-compact.db \\
      --sha <copy sha256> --target /data/app.db --report /tmp/compare.json
  python scripts/db_overwrite.py overwrite --rollback \\
      --source /tmp/app-backup.db --sha <backup sha256> --target /data/app.db
  python scripts/db_overwrite.py finish --target /data/app.db --sha <sha256>

Each takes --allow-opaque-process PID:STARTTIME for one process whose open
files the scan cannot read; it is checked on every scan exactly as in
db_swap.py.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_swap  # noqa: E402
from db_swap import (  # noqa: E402
    MARKER_SUFFIX,
    STAGING_SUFFIX,
    SwapFailed,
    SwapRefused,
)

MODE = "overwrite"
CHUNK = 1 << 20


@contextlib.contextmanager
def writable_leases(paths: list[Path]):
    """Like db_swap.exclusive_leases, but each lease is on a read-write
    descriptor so the file can be written through it while the lease is
    held. The kernel grants a write lease only while that descriptor is the
    only open one of the inode, so no second descriptor of our own is opened
    for the write. Yields {path: fd}."""
    previous = signal.signal(signal.SIGIO, signal.SIG_IGN)
    fds: dict[Path, int] = {}
    try:
        for path in paths:
            try:
                fds[path] = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
            except OSError as exc:
                raise SwapRefused(f"cannot open {path} for writing: {exc}") from exc
            try:
                fcntl.fcntl(fds[path], fcntl.F_SETLEASE, fcntl.F_WRLCK)
            except OSError as exc:
                raise SwapRefused(
                    f"another process has {path} open, or leases are not available "
                    f"(the kernel refused an exclusive lease: {exc}); nothing was changed"
                ) from exc
        yield fds
    finally:
        for fd in fds.values():
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
            os.close(fd)
        signal.signal(signal.SIGIO, previous)


def _write_over(fd: int, source: Path) -> int:
    """Write source's bytes over the file at fd from offset 0, cut it to the
    same length and sync it. Returns the new length."""
    offset = 0
    with open(source, "rb") as src:
        while block := src.read(CHUNK):
            view = memoryview(block)
            while view:
                written = os.pwrite(fd, view, offset)
                offset += written
                view = view[written:]
    os.ftruncate(fd, offset)
    os.fsync(fd)
    return offset


def _record(target: Path, lock_path: str | None) -> dict | None:
    """This tool's record of an unfinished overwrite of target, or None."""
    path = db_swap._ids_file(lock_path)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise SwapRefused(f"{path} is not a valid record: {exc}") from exc
    if record.get("target") != str(target):
        raise SwapRefused(f"{path} is for {record.get('target')!r}, not {target}")
    return record


def _marker_mode(marker: Path, target: Path, lock_path: str | None) -> str | None:
    """Which tool left the marker: "overwrite", "swap", or None if neither
    record says (an empty marker and no /tmp record)."""
    text = marker.read_text()
    if text.strip():
        try:
            state = json.loads(text)
        except ValueError as exc:
            raise SwapRefused(f"{marker} is not valid: {exc}") from exc
        return state.get("mode", "swap")
    record = _record(target, lock_path)
    if record is not None:
        return record.get("mode", "swap")
    return None


def overwrite(*, source: Path, expected_sha: str, target: Path, report: dict | None,
              rollback: bool = False, proc_root: str = "/proc",
              lock_path: str | None = None,
              allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """Write source over target in place. Forward (report given): the compare
    report must approve source and the live database must still have the
    backup's digest. Rollback: write the original back over whatever is
    there now (also over a failed overwrite); it must fit in the space the
    file has now plus the free space."""
    marker = Path(str(target) + MARKER_SUFFIX)
    ids_path = db_swap._ids_file(lock_path)
    with db_swap.swap_lock(lock_path), db_swap.connection_barrier():
        problems = db_swap._switches_on()
        if problems:
            raise SwapRefused("; ".join(problems))
        if source.resolve().parent == target.resolve().parent:
            raise SwapRefused("the source must not be in the target's folder")
        actual = db_swap.stable_sha256(source)
        if actual != expected_sha:
            raise SwapRefused(f"source sha256 {actual} is not the approved {expected_sha}")
        check = db_swap.integrity_ok(source)
        if check != "ok":
            raise SwapRefused(f"source integrity_check: {check}")
        if db_swap.stable_sha256(source) != expected_sha:
            raise SwapRefused("the source changed while it was being checked")
        if not target.exists():
            raise SwapRefused(f"{target} is missing; this tool only writes over an existing "
                              "file (see docs/disk-recovery.md, Rollback)")
        if Path(str(target) + STAGING_SUFFIX).exists():
            raise SwapRefused(f"{target}{STAGING_SUFFIX} exists: a swap left a partial copy")
        journal = Path(str(target) + "-journal")
        if journal.exists():
            raise SwapRefused(f"{journal} exists: the database is mid-transaction")
        if marker.exists():
            if not rollback:
                raise SwapRefused(f"{marker} exists: an earlier swap or overwrite was not "
                                  "finished")
            if _marker_mode(marker, target, lock_path) != MODE:
                raise SwapRefused(f"{marker} was not left by this tool (or its record is "
                                  "missing); see docs/disk-recovery.md, Rollback")
        elif not rollback:
            if report is None:
                raise SwapRefused("a compare report is required")
            if not report.get("ok"):
                raise SwapRefused("the compare report is not ok")
            if report.get("after_sha256") != expected_sha:
                raise SwapRefused("the compare report is for a different copy")

        ids = db_swap.file_ids(target)
        db_swap._require_no_holders(target, proc_root, allow_opaque, ids)
        size = source.stat().st_size
        lock = None
        if not rollback:
            lock = db_swap.exclusive_lock(target)
        try:
            if lock is not None:
                live = db_swap.digest_connection(lock)
                if live != report["before_digest"]:
                    raise SwapRefused("the live database differs from the backup (written "
                                      "since?); nothing was changed")
            # Listed after the lock is taken: opening the database adds -wal and -shm.
            files = [p for p in (target, Path(str(target) + "-wal"),
                                 Path(str(target) + "-shm")) if p.exists()]
            room = os.statvfs(target.parent)
            free = room.f_bavail * room.f_frsize
            have = sum(os.stat(p).st_blocks * 512 for p in files)
            if size > free + have:
                raise SwapRefused(f"{size} bytes do not fit: {have} bytes in the files now "
                                  f"plus {free} free; nothing was changed")
            hashed = {p: db_swap._hash_bound(p) for p in files}  # under the SQLite lock
            ids = db_swap.file_ids(target)
        finally:
            if lock is not None:
                lock.close()  # set not to checkpoint or remove the WAL on close
        identities = {p: ident for p, (ident, _) in hashed.items()}

        with writable_leases(files) as fds:
            problems = [f"{p} is not the file that was checked" for p, fd in fds.items()
                        if db_swap._identity(os.fstat(fd)) != identities[p]]
            problems += [f"{p} changed" for p, fd in fds.items()
                         if db_swap._fd_sha256(fd) != hashed[p][1]]
            problems += db_swap._same_files(identities, [target, *(
                Path(str(target) + s) for s in db_swap.SIDE_FILES)])
            if problems:
                raise SwapRefused("after the checks: " + "; ".join(problems)
                                  + "; nothing was changed")
            state = {"mode": MODE, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "source": str(source), "sha256": expected_sha, "rollback": rollback,
                     "old_ids": db_swap._encode_ids(ids)}
            try:
                db_swap._save_ids(ids_path, target, ids, mode=MODE, sha256=expected_sha)
            except (OSError, ValueError) as exc:
                raise SwapRefused(f"cannot record the overwrite in {ids_path}: {exc}; "
                                  "nothing was changed") from exc
            created_marker = not marker.exists()
            if created_marker:
                try:
                    db_swap._write_marker(marker, state)
                except OSError as exc:
                    raise SwapRefused(f"cannot create {marker}: {exc}; nothing was "
                                      "changed") from exc
            broken = db_swap.leases_broken(fds)
            if broken:
                if created_marker:
                    marker.unlink()
                    db_swap._fsync_dir(marker.parent)
                raise SwapRefused("a process opened " + ", ".join(broken)
                                  + " before the write; nothing was changed")
            # From here on the marker keeps the app offline, also across a restart.
            try:
                # The WAL's frames belong to the old database: emptied first, so
                # no later open can replay them onto the new one. The shared
                # memory index is rebuilt by the next open.
                for path in files[1:]:
                    os.ftruncate(fds[path], 0)
                    os.fsync(fds[path])
                written = _write_over(fds[target], source)
            except OSError as exc:
                raise SwapFailed(f"writing over {target} failed: {exc}. Keep the site "
                                 "offline and roll back") from exc
            problems = []
            if written != size:
                problems.append(f"wrote {written} bytes, not {size}")
            if db_swap._fd_sha256(fds[target]) != expected_sha:
                problems.append(f"{target} does not read back as the approved copy")
            problems += [f"lease broken on {b}" for b in db_swap.leases_broken(fds)]
            if problems:
                raise SwapFailed("; ".join(problems) + ". Keep the site offline and roll back")
        state["written"] = True
        with contextlib.suppress(OSError):  # there is room now; best effort
            marker.write_text(json.dumps(state) + "\n")
        room = os.statvfs(target.parent)
        return {"target": str(target), "sha256": expected_sha, "bytes": size,
                "free_bytes": room.f_bavail * room.f_frsize, "rollback": rollback}


def finish(*, target: Path, expected_sha: str, proc_root: str = "/proc",
           lock_path: str | None = None,
           allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """After an overwrite is verified: the same checks as db_swap's finish
    (sha256, no WAL content, integrity_check, nobody holding the files, leases
    held while the marker is removed), for a marker this tool left. The
    database's inode is the one recorded before the write."""
    marker = Path(str(target) + MARKER_SUFFIX)
    if not marker.exists():
        raise SwapRefused(f"{marker} does not exist; there is nothing to finish")
    if _marker_mode(marker, target, lock_path) != MODE:
        raise SwapRefused(f"{marker} was not left by this tool (or its record is missing); "
                          "use db_swap.py, see docs/disk-recovery.md")
    recorded = db_swap._recorded_ids(target, marker, db_swap._ids_file(lock_path))
    if target.exists() and db_swap.file_ids(target) - recorded:
        raise SwapRefused(f"{target} is not the file that was written over")
    return db_swap._finish_checks(target=target, expected_sha=expected_sha,
                                  proc_root=proc_root, lock_path=lock_path,
                                  allow_opaque=allow_opaque, mode=MODE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    over = sub.add_parser("overwrite", help="write a verified copy over the live database")
    over.add_argument("--source", type=Path, required=True)
    over.add_argument("--sha", required=True)
    over.add_argument("--target", type=Path, required=True)
    over.add_argument("--report", type=Path)
    over.add_argument("--rollback", action="store_true")
    over.add_argument("--allow-opaque-process", type=db_swap.parse_opaque)
    fin = sub.add_parser("finish", help="remove the marker after a verified overwrite")
    fin.add_argument("--target", type=Path, required=True)
    fin.add_argument("--sha", required=True)
    fin.add_argument("--allow-opaque-process", type=db_swap.parse_opaque)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "overwrite":
            if args.rollback == (args.report is not None):
                parser.error("give --report for an overwrite or --rollback, not both")
            report = json.loads(args.report.read_text()) if args.report else None
            result = overwrite(source=args.source, expected_sha=args.sha, target=args.target,
                               report=report, rollback=args.rollback,
                               allow_opaque=args.allow_opaque_process)
        else:
            result = finish(target=args.target, expected_sha=args.sha,
                            allow_opaque=args.allow_opaque_process)
    except SwapRefused as exc:
        print(f"REFUSED: {exc}")
        return 2
    except SwapFailed as exc:
        print(f"FAILED: {exc}")
        print("Do not remove the offline file. Roll back: python scripts/db_overwrite.py "
              "overwrite --rollback --source <backup> --sha <backup sha256> --target "
              f"{args.target}" + (" --allow-opaque-process PID:STARTTIME"
                                  if getattr(args, "allow_opaque_process", None) else ""))
        return 3
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
