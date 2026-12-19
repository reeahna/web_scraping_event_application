"""scripts/wal_check.py: tells from the WAL file alone whether a checkpoint can
finish without growing the database (so deletes on a full disk can reuse it)."""

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "wal_check", Path(__file__).resolve().parents[1] / "scripts" / "wal_check.py"
)
wal_check = importlib.util.module_from_spec(_SPEC)
sys.modules["wal_check"] = wal_check  # dataclasses look the module up
_SPEC.loader.exec_module(wal_check)


def _open(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x BLOB)")
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return con


def test_new_pages_only_in_the_wal_need_growth(tmp_path, capsys):
    db = tmp_path / "app.db"
    con = _open(db)
    con.executemany("INSERT INTO t (x) VALUES (?)", [(os.urandom(500),) for _ in range(2000)])
    con.commit()
    try:
        report = wal_check.read_wal(str(db))
        assert report.committed_frames > 0
        assert report.checkpoint_needs_growth
        assert report.growth_bytes == (
            (report.committed_db_pages - report.db_file_pages) * report.page_size
        )
        assert wal_check.main([str(db)]) == 1
        assert "needs the database to grow" in capsys.readouterr().out
    finally:
        con.close()


def test_changes_inside_the_file_need_no_growth(tmp_path, capsys):
    db = tmp_path / "app.db"
    con = _open(db)
    con.executemany("INSERT INTO t (x) VALUES (?)", [(os.urandom(500),) for _ in range(2000)])
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("UPDATE t SET x = ? WHERE id < 1500", (os.urandom(500),))
    con.execute("DELETE FROM t WHERE id > 1800")
    con.commit()
    try:
        report = wal_check.read_wal(str(db))
        assert report.committed_frames > 0
        assert not report.checkpoint_needs_growth
        assert wal_check.main([str(db)]) == 0
        assert "needs no growth" in capsys.readouterr().out
    finally:
        con.close()


def test_uncommitted_and_stale_frames_are_ignored(tmp_path):
    db = tmp_path / "app.db"
    con = _open(db)
    con.execute("INSERT INTO t (x) VALUES (?)", (b"a" * 100,))
    con.commit()
    try:
        before = wal_check.read_wal(str(db))
        # Bytes past the last valid frame (a torn write) end the log.
        with open(str(db) + "-wal", "ab") as wal:
            wal.write(b"\x00" * (wal_check.FRAME_HEADER + before.page_size))
        after = wal_check.read_wal(str(db))
        assert after.frames == before.frames
        assert after.committed_frames == before.committed_frames
    finally:
        con.close()


def test_reads_only(tmp_path):
    db = tmp_path / "app.db"
    con = _open(db)
    con.execute("INSERT INTO t (x) VALUES (?)", (b"a",))
    con.commit()
    try:
        paths = [db, Path(str(db) + "-wal"), Path(str(db) + "-shm")]
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in paths}
        wal_check.read_wal(str(db))
        assert {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in paths} == before
    finally:
        con.close()


def test_missing_wal_is_reported(tmp_path, capsys):
    db = tmp_path / "app.db"
    sqlite3.connect(db).close()
    assert wal_check.main([str(db)]) == 2
    assert "cannot read the WAL" in capsys.readouterr().out
