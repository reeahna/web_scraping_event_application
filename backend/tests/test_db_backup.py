"""scripts/db_backup.py: a consistent copy of a busy WAL database, verified,
and restorable."""

import importlib.util
import sqlite3
import threading
import time
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "db_backup", Path(__file__).resolve().parents[1] / "scripts" / "db_backup.py"
)
db_backup = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(db_backup)


def _make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT)")
    con.execute("CREATE TABLE event_provenance (id INTEGER PRIMARY KEY, event_id INTEGER)")
    con.executemany("INSERT INTO events (title) VALUES (?)", [(f"e{i}",) for i in range(2000)])
    con.commit()
    con.close()


def test_backup_of_a_busy_wal_database_is_consistent_and_restorable(tmp_path):
    live_dir, backup_dir = tmp_path / "data", tmp_path / "tmp"
    live_dir.mkdir()
    backup_dir.mkdir()
    live = live_dir / "app.db"
    _make_db(live)

    stop = threading.Event()

    def writer():
        con = sqlite3.connect(live, timeout=5)
        n = 0
        while not stop.is_set():
            # Each transaction adds an event and its history row together,
            # so a consistent copy always has equal counts.
            with con:
                cur = con.execute("INSERT INTO events (title) VALUES ('w')")
                con.execute("INSERT INTO event_provenance (event_id) VALUES (?)", (cur.lastrowid,))
            n += 1
        con.close()

    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.1)
    try:
        result = db_backup.backup(live, backup_dir / "app-backup.db", _allow_same_device=True)
    finally:
        stop.set()
        thread.join()

    assert result["integrity_check"] == "ok"
    copy = sqlite3.connect(backup_dir / "app-backup.db")
    events, history = copy.execute(
        "SELECT (SELECT COUNT(*) FROM events) - 2000, (SELECT COUNT(*) FROM event_provenance)"
    ).fetchone()
    copy.close()
    assert events == history  # one snapshot, never half a transaction

    # Restore: the copy replaces the database (writers stopped) and opens.
    restored = tmp_path / "restored" / "app.db"
    restored.parent.mkdir()
    restored.write_bytes((backup_dir / "app-backup.db").read_bytes())
    check = db_backup.verify(restored)
    assert check["integrity_check"] == "ok"
    assert check["sha256"] == result["sha256"]
    assert check["counts"]["events"] == 2000 + events


def test_backup_refuses_the_same_filesystem_and_an_existing_file(tmp_path):
    live = tmp_path / "data" / "app.db"
    live.parent.mkdir()
    _make_db(live)
    # A different folder on the same filesystem is still the same full disk.
    other = tmp_path / "elsewhere"
    other.mkdir()
    with pytest.raises(SystemExit, match="same device"):
        db_backup.backup(live, other / "copy.db")
    with pytest.raises(SystemExit, match="same device"):
        db_backup.backup(live, live.parent / "copy.db")
    assert not (other / "copy.db").exists()
    (other / "taken.db").write_bytes(b"")
    with pytest.raises(SystemExit, match="exists"):
        db_backup.backup(live, other / "taken.db", _allow_same_device=True)


def test_verify_reports_a_damaged_copy(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    live = tmp_path / "app.db"
    _make_db(live)
    result = db_backup.backup(live, other / "copy.db", _allow_same_device=True)
    assert result["integrity_check"] == "ok"
    damaged = other / "damaged.db"
    data = bytearray((other / "copy.db").read_bytes())
    data[4096: 4096 + 64] = b"\xff" * 64  # the first table page header
    damaged.write_bytes(bytes(data))
    assert db_backup.verify(damaged)["integrity_check"] != "ok"
