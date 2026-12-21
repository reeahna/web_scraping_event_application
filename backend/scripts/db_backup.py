"""Consistent SQLite backups that never write to the database's own disk.

`backup` copies the live database with SQLite's online backup API, which
gives one consistent snapshot even while the app writes in WAL mode, into a
file on another disk (in production: the container's /tmp, which had 59 GB
free on Dec 18, 2026; /data is full). It then runs PRAGMA integrity_check on
the copy and prints its size, sha256 and table counts. It opens the source
read-only.

`verify` checks any copy the same way, for example after it was downloaded
off the server.

Usage (from backend/; production: in the Render Shell):

    python scripts/db_backup.py backup --source /data/app.db --to /tmp/app-backup.db
    python scripts/db_backup.py verify --path /tmp/app-backup.db

Off the server (from a computer with Render SSH set up), stream the copy:

    ssh <service>@ssh.<region>.render.com "cat /tmp/app-backup.db" > app-backup.db
    python scripts/db_backup.py verify --path app-backup.db   # same sha256
"""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

COUNTED = ("events", "event_provenance", "extraction_runs", "saved_events", "users", "websites")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    counts: dict[str, int | None] = {}
    try:
        check = [r[0] for r in con.execute("PRAGMA integrity_check")]
        for table in COUNTED:
            try:
                counts[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.OperationalError:
                counts[table] = None
    except sqlite3.DatabaseError as exc:  # not a database, or too damaged to read
        check = [f"unreadable: {exc}"]
    finally:
        con.close()
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
        "integrity_check": check[0] if check == ["ok"] else check[:20],
        "counts": counts,
    }


def backup(source: Path, target: Path, *, _allow_same_device: bool = False) -> dict:
    """`_allow_same_device` exists for tests only (their temp folders share
    one filesystem); the command line never sets it."""
    if target.exists():
        raise SystemExit(f"refused: {target} exists")
    if not target.parent.is_dir():
        raise SystemExit(f"refused: {target.parent} is not a folder")
    if os.stat(source).st_dev == os.stat(target.parent).st_dev and not _allow_same_device:
        raise SystemExit(
            "refused: the backup must go to another filesystem than the database "
            f"({target.parent} and {source} are on the same device)"
        )
    need = source.stat().st_size
    free = shutil.disk_usage(target.parent).free
    if free < need * 1.1:
        raise SystemExit(f"refused: {free} bytes free at {target.parent}, need {need}")
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        # One step: a single read transaction, so the copy is one consistent
        # snapshot and is not restarted by writes made while it runs.
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return verify(target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--source", type=Path, required=True)
    b.add_argument("--to", type=Path, required=True)
    v = sub.add_parser("verify")
    v.add_argument("--path", type=Path, required=True)
    args = parser.parse_args()
    from app.core.maintenance import operator_barrier

    with operator_barrier():  # never alongside a database swap
        result = backup(args.source, args.to) if args.command == "backup" else verify(args.path)
    print(json.dumps(result, indent=2))
    return 0 if result["integrity_check"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
