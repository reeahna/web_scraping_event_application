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
import hashlib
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
RESERVE_SUFFIX = ".rollback-reserve"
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


class _LeaseLost(Exception):
    pass


def _write_over(fd: int, source: Path, check) -> int:
    """Write source's bytes over the file at fd from offset 0, cut it to the
    same length and sync it, calling check() before every chunk and before
    the cut and the sync. Returns the new length."""
    offset = 0
    with open(source, "rb") as src:
        while True:
            check()
            block = src.read(CHUNK)
            if not block:
                break
            view = memoryview(block)
            while view:
                check()
                written = os.pwrite(fd, view, offset)
                offset += written
                view = view[written:]
    check()
    os.ftruncate(fd, offset)
    os.fsync(fd)
    check()
    return offset


# --- the marker's record ------------------------------------------------------------

MARKER_BYTES = 2048


def _checksum(state: dict) -> str:
    body = json.dumps({k: v for k, v in state.items() if k != "check"}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _seal(state: dict) -> bytes:
    sealed = dict(state, check=_checksum(state))
    data = (json.dumps(sealed, sort_keys=True) + "\n").encode()
    if len(data) > MARKER_BYTES:
        raise ValueError("the marker record is too long")
    return data.ljust(MARKER_BYTES, b" ")


def _unseal(text: str) -> dict | None:
    """The record if it is whole and its checksum matches, else None (empty,
    torn by an interrupted write, or written by another tool)."""
    try:
        state = json.loads(text)
    except ValueError:
        return None
    if not isinstance(state, dict) or state.get("check") != _checksum(state):
        return None
    return state


def _put_marker(marker: Path, state: dict) -> None:
    """Write the record into the marker in place, always the same fixed size
    from offset 0 (so a later update needs no new block), sync it and read it
    back. A torn write leaves a record whose checksum fails, never a wrong one."""
    data = _seal(state)
    fd = os.open(marker, os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if os.pwrite(fd, data, 0) != len(data):
            raise OSError("short write")
        os.fsync(fd)
    finally:
        os.close(fd)
    if _unseal(marker.read_text()) != dict(state, check=_checksum(state)):
        raise OSError(f"{marker} does not read back as written")


def _create_marker(marker: Path) -> None:
    """Create the marker empty (an empty file needs no data block, so this
    works on a full disk) and make its name durable."""
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o644)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    db_swap._fsync_dir(marker.parent)


def _save_state(ids_path: Path, target: Path, state: dict) -> None:
    extra = {k: v for k, v in state.items() if k not in ("target", "ids")}
    db_swap._save_ids(ids_path, target, db_swap._decode_ids(state["old_ids"]), **extra)


def _state(marker: Path, target: Path, ids_path: Path) -> dict | None:
    """This tool's newest valid record of target's overwrite, from the marker
    and the /tmp record (whichever has the higher seq), or None. Either may be
    missing or torn; a valid record for another file or tool refuses."""
    found = []
    with contextlib.suppress(OSError):
        state = _unseal(marker.read_text())
        if state is not None:
            found.append(state)
    if ids_path.exists():
        try:
            record = json.loads(ids_path.read_text())
        except (OSError, ValueError):
            record = None
        if isinstance(record, dict) and record.get("mode") == MODE:
            if record.get("target") != str(target):
                raise SwapRefused(f"{ids_path} is for {record.get('target')!r}, not {target}")
            found.append(record)
    for state in found:
        if state.get("mode") != MODE or state.get("target") != str(target):
            raise SwapRefused(f"the overwrite record is not for {target}")
        if type(state.get("seq")) is not int:
            raise SwapRefused("the overwrite record has no sequence number")
    return max(found, key=lambda st: st["seq"]) if found else None


_NO_ACCESS_CAPS = 0  # no capability at all: none may bypass file permissions


def _status(pid: str, proc_root: str) -> dict[str, str]:
    fields = {}
    for line in (Path(proc_root) / pid / "status").read_text().splitlines():
        key, _, value = line.partition(":")
        fields[key] = value.strip()
    return fields


def require_cannot_open(allow_opaque: tuple[str, str] | None, files: list[Path],
                        proc_root: str = "/proc") -> None:
    """For the one process whose open files cannot be read: show that the
    kernel would refuse it any open of the database's files, by any path or
    handle, including reopening a path-only reference. Opening checks the
    inode's own permissions, so it suffices that the process holds no
    capability (effective, permitted, ambient) and cannot gain one (no new
    privileges), that none of its user ids owns the files, and that the files
    grant nothing to group or others and carry no ACL. Then it cannot read a
    partly written database, whatever it holds. Refuses otherwise."""
    if allow_opaque is None:
        return
    pid = allow_opaque[0]
    try:
        status = _status(pid, proc_root)
        uids = {int(u) for u in status["Uid"].split()}
        caps = [int(status[k], 16) for k in ("CapEff", "CapPrm", "CapAmb")]
        no_new = status.get("NoNewPrivs")
        own_map = (Path(proc_root) / "self" / "uid_map").read_text().split()
        their_map = (Path(proc_root) / pid / "uid_map").read_text().split()
    except (OSError, KeyError, ValueError) as exc:
        raise SwapRefused(f"cannot read the user and capabilities of process {pid}: "
                          f"{exc}") from exc
    problems = []
    if their_map != own_map:
        problems.append(f"process {pid} is in another user namespace")
    if any(c != _NO_ACCESS_CAPS for c in caps):
        problems.append(f"process {pid} holds capabilities")
    if no_new != "1":
        problems.append(f"process {pid} could gain privileges (NoNewPrivs is {no_new!r})")
    for path in files:
        st = os.stat(path)
        if st.st_uid in uids:
            problems.append(f"process {pid} owns {path}")
        if st.st_mode & 0o077:
            problems.append(f"{path} is open to group or others (mode "
                            f"{oct(st.st_mode & 0o777)}; chmod 600)")
        with contextlib.suppress(OSError):
            if os.getxattr(path, "system.posix_acl_access"):
                problems.append(f"{path} has an ACL")
    if problems:
        raise SwapRefused("; ".join(problems) + "; it could open the database while it is "
                          "written, so nothing was changed")
    print(f"process {pid} cannot open the database's files (no capabilities, not the "
          "owner, mode 600)", file=sys.stderr)


def _lease_break_time() -> int | None:
    with contextlib.suppress(OSError, ValueError):
        return int(Path("/proc/sys/fs/lease-break-time").read_text())
    return None


# --- overwrite, rollback, finish ------------------------------------------------------


def _apply(*, fds: dict[Path, int], target: Path, source: Path, size: int,
           expected_sha: str, identities: dict, marker: Path, ids_path: Path,
           state: dict, created_marker: bool) -> int:
    """The changing part, holding the leases: record, empty -shm and -wal,
    write, verify, record the end. Returns the bytes written."""
    shm, wal = Path(str(target) + "-shm"), Path(str(target) + "-wal")
    reserve = Path(str(target) + RESERVE_SUFFIX)

    def check():
        broken = db_swap.leases_broken(fds)
        if broken:
            raise _LeaseLost("; ".join(broken))

    # The shared-memory index holds nothing durable (the next open rebuilds it
    # from the WAL), so emptying it changes no data; on a full disk it gives
    # the marker's record a block.
    if shm in fds:
        os.ftruncate(fds[shm], 0)
        os.fsync(fds[shm])
    try:
        _put_marker(marker, state)
    except (OSError, ValueError) as exc:
        if created_marker:
            marker.unlink()
            db_swap._fsync_dir(marker.parent)
        raise SwapRefused(f"cannot record the overwrite in {marker}: {exc}; no data was "
                          "changed") from exc
    try:
        check()
        # The WAL's frames belong to the old database: emptied before the
        # write, so no later open can replay them onto the new one.
        if wal in fds:
            os.ftruncate(fds[wal], 0)
            os.fsync(fds[wal])
        if state["rollback"] and reserve.exists():
            _cut(reserve)  # the space kept for exactly this write
        written = _write_over(fds[target], source, check)
    except _LeaseLost as exc:
        raise SwapFailed(f"a process opened the database during the write (lease broken on "
                         f"{exc}); the write was stopped. Keep the site offline and roll "
                         "back") from exc
    except OSError as exc:
        raise SwapFailed(f"writing over {target} failed: {exc}. Keep the site offline and "
                         "roll back") from exc
    problems = []
    if written != size:
        problems.append(f"wrote {written} bytes, not {size}")
    if db_swap._fd_sha256(fds[target]) != expected_sha:
        problems.append(f"{target} does not read back as the approved copy")
    problems += db_swap._same_files(identities, [target, *(
        Path(str(target) + s) for s in db_swap.SIDE_FILES)])
    problems += [f"lease broken on {b}" for b in db_swap.leases_broken(fds)]
    if problems:
        raise SwapFailed("; ".join(problems) + ". Keep the site offline and roll back")
    if not state["rollback"]:
        # Keep the room a rollback needs, so nothing else can take it before
        # finish: a file holding the difference, cut (not removed) when used.
        need = Path(state["backup"]).stat().st_size - os.fstat(fds[target]).st_blocks * 512
        if need > 0:
            try:
                fd = os.open(reserve, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o600)
                try:
                    os.posix_fallocate(fd, 0, need)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                db_swap._fsync_dir(reserve.parent)
            except OSError as exc:
                raise SwapFailed(f"cannot reserve {need} bytes for a rollback in {reserve}: "
                                 f"{exc}. Keep the site offline and roll back") from exc
            state["reserve_bytes"] = need
    state.update(phase="written", seq=state["seq"] + 1)
    saved = []
    for put in (lambda: _put_marker(marker, state),
                lambda: _save_state(ids_path, target, state)):
        try:
            put()
            saved.append(True)
        except (OSError, ValueError):
            saved.append(False)
    if not any(saved):
        raise SwapFailed("the write is complete but could not be recorded; keep the site "
                         "offline and run the rollback")
    return written


def _cut(path: Path) -> None:
    """Free a file's blocks without removing it (whoever holds it)."""
    fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        os.ftruncate(fd, 0)
        os.fsync(fd)
    finally:
        os.close(fd)


def _common_checks(source: Path, expected_sha: str, target: Path) -> None:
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


def _room(target: Path, files: list[Path]) -> int:
    """Bytes a write over target can use: free space plus the files' blocks."""
    room = os.statvfs(target.parent)
    return room.f_bavail * room.f_frsize + sum(os.stat(p).st_blocks * 512 for p in files)


def overwrite(*, source: Path, expected_sha: str, target: Path, report: dict | None,
              rollback: bool = False, proc_root: str = "/proc",
              lock_path: str | None = None,
              allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """Write source over target in place.

    Forward (report given): the compare report must approve source, the
    backup it compared must still be there with its sha256, the live database
    must still have the backup's digest, and there must be room to write the
    backup back. Rollback: only over this tool's own unfinished overwrite of
    the same file, and only with the backup that overwrite recorded."""
    marker = Path(str(target) + MARKER_SUFFIX)
    ids_path = db_swap._ids_file(lock_path)
    with db_swap.swap_lock(lock_path), db_swap.connection_barrier():
        _common_checks(source, expected_sha, target)
        size = source.stat().st_size
        prior = None
        if rollback:
            if not marker.exists():
                raise SwapRefused(f"{marker} does not exist: there is no overwrite to roll back")
            prior = _state(marker, target, ids_path)
            if prior is None:
                raise SwapRefused(f"no valid record of this tool's overwrite of {target} (the "
                                  "marker is empty, torn or another tool's, and the /tmp record "
                                  "is gone); see docs/disk-recovery.md, Rollback")
            if prior.get("backup_sha256") != expected_sha:
                raise SwapRefused(f"the overwrite recorded the backup {prior.get('backup')} with "
                                  f"sha256 {prior.get('backup_sha256')}, not {expected_sha}")
            if list(db_swap._identity(os.stat(target))) != prior.get("target_id"):
                raise SwapRefused(f"{target} is not the file that was written over")
            backup, backup_sha = source, expected_sha
        else:
            if marker.exists():
                raise SwapRefused(f"{marker} exists: an earlier swap or overwrite was not "
                                  "finished")
            if report is None:
                raise SwapRefused("a compare report is required")
            if not report.get("ok"):
                raise SwapRefused("the compare report is not ok")
            if report.get("after_sha256") != expected_sha:
                raise SwapRefused("the compare report is for a different copy")
            backup, backup_sha = Path(report["before"]), report["before_sha256"]
            if not backup.exists() or db_swap.stable_sha256(backup) != backup_sha:
                raise SwapRefused(f"the backup {backup} is not there with sha256 {backup_sha}; "
                                  "a rollback would have nothing to write back")
            if backup.resolve().parent == target.resolve().parent:
                raise SwapRefused("the backup must not be in the target's folder")

        ids = db_swap.file_ids(target)
        db_swap._require_no_holders(target, proc_root, allow_opaque, ids)
        lock = None if rollback else db_swap.exclusive_lock(target)
        try:
            if lock is not None:
                live = db_swap.digest_connection(lock)
                if live != report["before_digest"]:
                    raise SwapRefused("the live database differs from the backup (written "
                                      "since?); nothing was changed")
            # Listed after the lock is taken: opening the database adds -wal and -shm.
            files = [p for p in (target, Path(str(target) + "-wal"),
                                 Path(str(target) + "-shm")) if p.exists()]
            need = max(size, backup.stat().st_size)  # this write, and a rollback after it
            reserve = Path(str(target) + RESERVE_SUFFIX)
            if not rollback and reserve.exists():
                raise SwapRefused(f"{reserve} exists: an earlier overwrite was not finished")
            if need > _room(target, files + ([reserve] if reserve.exists() else [])):
                raise SwapRefused(f"{need} bytes do not fit in the files' blocks plus the free "
                                  "space; nothing was changed")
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
            require_cannot_open(allow_opaque, files, proc_root)
            if prior is None:
                state = {"mode": MODE, "target": str(target), "seq": 1,
                         "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                         "target_id": list(identities[target]),
                         "old_ids": db_swap._encode_ids(ids),
                         "backup": str(backup), "backup_sha256": backup_sha}
            else:
                state = dict(prior)
                state.pop("check", None)
                state.pop("ids", None)
                state["seq"] = prior["seq"] + 1
            state.update(phase="writing", rollback=rollback, source=str(source),
                         sha256=expected_sha)
            try:
                _save_state(ids_path, target, state)
            except (OSError, ValueError) as exc:
                raise SwapRefused(f"cannot record the overwrite in {ids_path}: {exc}; "
                                  "nothing was changed") from exc
            created_marker = not marker.exists()
            if created_marker:
                try:
                    _create_marker(marker)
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
            _apply(fds=fds, target=target, source=source, size=size,
                   expected_sha=expected_sha, identities=identities, marker=marker,
                   ids_path=ids_path, state=state, created_marker=created_marker)
        room = os.statvfs(target.parent)
        return {"target": str(target), "sha256": expected_sha, "bytes": size,
                "free_bytes": room.f_bavail * room.f_frsize, "rollback": rollback,
                "lease_break_seconds": _lease_break_time()}


def finish(*, target: Path, expected_sha: str, proc_root: str = "/proc",
           lock_path: str | None = None,
           allow_opaque: tuple[str, str] | None = None) -> dict[str, object]:
    """After an overwrite is verified: db_swap's finish checks (sha256, no WAL
    content, integrity_check, nobody holding the files, leases held while the
    marker is removed). Inside the same locks it first requires this tool's
    record of a completed write of exactly expected_sha into the very file
    that was written over, taken from the marker or /tmp (whichever is valid
    and newer), and if the marker has to be put back it is put back with that
    checksummed record. Then the rollback reserve is freed."""
    marker = Path(str(target) + MARKER_SUFFIX)
    ids_path = db_swap._ids_file(lock_path)
    found: dict = {}

    def verify() -> dict:
        if not marker.exists():
            raise SwapRefused(f"{marker} does not exist; there is nothing to finish")
        state = _state(marker, target, ids_path)
        if state is None:
            raise SwapRefused(f"no valid record of this tool's overwrite of {target}; use "
                              "db_swap.py if it left the marker, see docs/disk-recovery.md")
        if state.get("phase") != "written":
            raise SwapRefused("the last write did not complete; roll back")
        if state.get("sha256") != expected_sha:
            raise SwapRefused(f"the last write put {state.get('sha256')} in place, not "
                              f"{expected_sha}")
        if not target.exists() or list(db_swap._identity(os.stat(target))) != \
                state.get("target_id"):
            raise SwapRefused(f"{target} is not the file that was written over")
        files = [p for p in (target, *(Path(str(target) + x) for x in db_swap.SIDE_FILES))
                 if p.exists()]
        require_cannot_open(allow_opaque, files, proc_root)
        found["state"] = {k: v for k, v in state.items() if k not in ("check", "ids")}
        return {"ids": db_swap._decode_ids(state["old_ids"]), "released": False}

    def put_back() -> None:
        state = dict(found["state"], seq=found["state"]["seq"] + 1, finish_interrupted=True)
        _create_marker(marker)
        _put_marker(marker, state)
        with contextlib.suppress(OSError, ValueError):
            _save_state(ids_path, target, state)

    result = db_swap._finish_checks(target=target, expected_sha=expected_sha,
                                    proc_root=proc_root, lock_path=lock_path,
                                    allow_opaque=allow_opaque, mode=MODE, verify=verify,
                                    put_back=put_back)
    reserve = Path(str(target) + RESERVE_SUFFIX)
    if reserve.exists():
        _cut(reserve)
        reserve.unlink()
        db_swap._fsync_dir(reserve.parent)
    return result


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
