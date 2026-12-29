"""scripts/db_swap.py: compare a cleaned copy with its original, and put it
in place of the live SQLite database only when nothing can be lost."""

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import get_settings

_SPEC = importlib.util.spec_from_file_location(
    "db_swap", Path(__file__).resolve().parents[1] / "scripts" / "db_swap.py"
)
db_swap = importlib.util.module_from_spec(_SPEC)
sys.modules["db_swap"] = db_swap
_SPEC.loader.exec_module(db_swap)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _app_like(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE event_provenance (id INTEGER PRIMARY KEY,
            event_id INTEGER REFERENCES events(id), payload TEXT);
        CREATE TABLE saved_events (id INTEGER PRIMARY KEY,
            event_id INTEGER REFERENCES events(id));
        CREATE TABLE alert_deliveries (id INTEGER PRIMARY KEY,
            event_id INTEGER REFERENCES events(id), sent TEXT);
        CREATE TABLE notes (body TEXT);
    """)
    con.executemany("INSERT INTO events VALUES (?, ?)", [(i, f"e{i}") for i in range(1, 11)])
    # Event i has history rows 10*i .. 10*i+2.
    con.executemany("INSERT INTO event_provenance VALUES (?, ?, 'p')",
                    [(10 * i + k, i) for i in range(1, 11) for k in range(3)])
    con.execute("INSERT INTO saved_events VALUES (1, 5)")
    con.executemany("INSERT INTO alert_deliveries VALUES (?, ?, 'x')", [(1, 1), (2, 6)])
    con.executemany("INSERT INTO notes VALUES (?)", [("a",), ("b",)])
    con.commit()
    con.close()


def _write_plan(plan: Path, events: str, provenance: str) -> str:
    plan.mkdir()
    (plan / "events.txt").write_text(events)
    (plan / "provenance.txt").write_text(provenance)
    summary = {
        "events": {"file": "events.txt", "sha256": _sha(plan / "events.txt")},
        "provenance": {"file": "provenance.txt", "sha256": _sha(plan / "provenance.txt")},
    }
    (plan / "summary.json").write_text(json.dumps(summary))
    return _sha(plan / "summary.json")


def _sql(path: Path, *statements: str) -> None:
    con = sqlite3.connect(path, isolation_level=None)  # autocommit, so VACUUM works
    for statement in statements:
        con.execute(statement)
    con.close()


def _clean(src: Path, dest: Path) -> None:
    """What the cleanup does: planned rows go, alert deliveries detach."""
    con = sqlite3.connect(src)
    con.execute("VACUUM INTO ?", (str(dest),))
    con.close()
    _sql(dest,
         "UPDATE alert_deliveries SET event_id = NULL WHERE event_id IN (1, 2)",
         "DELETE FROM event_provenance WHERE event_id IN (1, 2) OR id IN (31, 41)",
         "DELETE FROM events WHERE id IN (1, 2)",
         "VACUUM")


@pytest.fixture
def world(tmp_path, monkeypatch):
    data, scratch = tmp_path / "data", tmp_path / "tmp"
    data.mkdir()
    scratch.mkdir()
    live, backup, compact = data / "app.db", scratch / "backup.db", scratch / "compact.db"
    _app_like(live)
    shutil.copyfile(live, backup)
    _clean(backup, compact)
    plan = scratch / "plan"
    confirm = _write_plan(plan, "1\n2\n", "31\n41\n")
    offline, pause = scratch / "offline", scratch / "pause"
    offline.touch()
    pause.touch()
    settings = get_settings()
    monkeypatch.setattr(settings, "db_offline_file", str(offline))
    monkeypatch.setattr(settings, "scheduler_pause_file", str(pause))
    monkeypatch.setattr(db_swap, "SETTLE_SECONDS", 0)
    barrier = scratch / "barrier"
    monkeypatch.setattr(settings, "db_barrier_file", str(barrier))
    proc = tmp_path / "proc"
    (proc / "1" / "fd").mkdir(parents=True)
    return {"live": live, "backup": backup, "compact": compact, "plan": plan,
            "confirm": confirm, "offline": offline, "pause": pause, "proc": str(proc),
            "lock": str(scratch / "swap.lock"), "barrier": str(barrier), "tmp": tmp_path}


def _compare(w, after=None):
    return db_swap.compare(before=w["backup"], after=after or w["compact"], plan_dir=w["plan"],
                           confirm=w["confirm"])


def _swap(w, **overrides):
    kwargs = {"source": w["compact"], "expected_sha": _sha(w["compact"]), "target": w["live"],
              "report": _compare(w), "proc_root": w["proc"], "lock_path": w["lock"],
              **overrides}
    return db_swap.swap(**kwargs)


def _rollback(w, **overrides):
    kwargs = {"source": w["backup"], "expected_sha": _sha(w["backup"]), "target": w["live"],
              "report": None, "rollback": True, "proc_root": w["proc"], "lock_path": w["lock"],
              **overrides}
    return db_swap.swap(**kwargs)


def _finish(w, sha=None):
    return db_swap.finish(target=w["live"], expected_sha=sha or _sha(w["compact"]),
                          proc_root=w["proc"], lock_path=w["lock"])


def _count(db: Path, table: str = "events") -> int:
    con = sqlite3.connect(db)
    try:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def _marker(w) -> Path:
    return Path(str(w["live"]) + db_swap.MARKER_SUFFIX)


# --- digest ----------------------------------------------------------------------


def test_digest_ignores_file_layout(world):
    vacuumed = world["tmp"] / "v.db"
    _sql(world["backup"], f"VACUUM INTO '{vacuumed}'")
    assert db_swap.digest(vacuumed) == db_swap.digest(world["backup"])


@pytest.mark.parametrize("change", [
    "UPDATE events SET title = 'edited' WHERE id = 3",  # same row count
    "UPDATE notes SET body = 'z' WHERE body = 'a'",  # table without an integer key
])
def test_digest_sees_same_count_edits(world, change):
    before = db_swap.digest(world["live"])
    _sql(world["live"], change)
    assert db_swap.digest(world["live"]) != before


def test_digest_sees_a_delete_and_insert_with_the_same_ids(world):
    before = db_swap.digest(world["live"])
    _sql(world["live"], "DELETE FROM events WHERE id = 10",
         "INSERT INTO events VALUES (10, 'substitute')")
    assert db_swap.digest(world["live"]) != before


def test_digest_reads_changes_still_in_the_wal(world):
    before = db_swap.digest(world["live"])
    writer = sqlite3.connect(world["live"])
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("UPDATE events SET title = 'in wal' WHERE id = 4")
    writer.commit()
    try:
        assert Path(str(world["live"]) + "-wal").stat().st_size > 0
        assert db_swap.digest(world["live"]) != before
    finally:
        writer.close()


# --- compare ---------------------------------------------------------------------


def test_compare_accepts_the_planned_cleanup_and_binds_both_files(world):
    report = _compare(world)
    assert report["ok"], report["problems"]
    assert report["events_removed"] == 2
    assert report["provenance_removed"] == 8
    assert report["after_sha256"] == _sha(world["compact"])
    assert report["before_sha256"] == _sha(world["backup"])
    assert report["before_digest"] == db_swap.digest(world["backup"])


@pytest.mark.parametrize(("change", "problem"), [
    ("DELETE FROM events WHERE id = 7", "events_removed_not_in_plan"),
    ("DELETE FROM event_provenance WHERE id = 90", "provenance_removed_not_in_plan"),
    ("UPDATE events SET title = 'changed' WHERE id = 5", "events_added_or_changed"),
    ("INSERT INTO events VALUES (99, 'new')", "events_added_or_changed"),
    ("UPDATE event_provenance SET payload = 'q' WHERE id = 50", "provenance_added_or_changed"),
    ("UPDATE alert_deliveries SET event_id = NULL WHERE id = 2", "alert_deliveries_unexpected"),
    ("UPDATE alert_deliveries SET sent = 'y' WHERE id = 1", "alert_deliveries_unexpected"),
    ("UPDATE notes SET body = 'c' WHERE body = 'a'", "must be identical"),
    ("UPDATE saved_events SET event_id = 6", "must be identical"),
    ("CREATE INDEX extra ON notes (body)", "schema differs"),
    ("UPDATE saved_events SET event_id = 1", "foreign key"),
])
def test_compare_catches_every_unplanned_change(world, change, problem):
    _sql(world["compact"], change)
    report = _compare(world)
    assert not report["ok"]
    assert any(problem in p for p in report["problems"]), report["problems"]


def test_compare_refuses_an_unapproved_plan(world):
    with pytest.raises(db_swap.SwapRefused, match="approved plan"):
        db_swap.compare(before=world["backup"], after=world["compact"], plan_dir=world["plan"],
                        confirm="0" * 64)
    (world["plan"] / "events.txt").write_text("1\n2\n7\n")
    with pytest.raises(db_swap.SwapRefused, match="does not match summary"):
        _compare(world)


# --- swap ------------------------------------------------------------------------


def test_swap_then_finish(world):
    result = _swap(world)
    assert result["integrity_check"] == "ok"
    assert _count(world["live"]) == 8
    assert _marker(world).exists(), "the marker stays until the result is verified"
    assert not Path(str(world["live"]) + ".swap").exists()
    assert not Path(world["lock"]).exists()
    _finish(world)
    assert not _marker(world).exists()


@pytest.mark.parametrize("missing", ["offline", "pause"])
def test_refuses_without_offline_mode_and_pause(world, missing):
    report = _compare(world)
    world[missing].unlink()
    with pytest.raises(db_swap.SwapRefused):
        _swap(world, report=report)
    assert _count(world["live"]) == 10
    assert not _marker(world).exists()


@pytest.mark.parametrize("change", [
    "UPDATE events SET title = 'edited after backup' WHERE id = 3",
    "DELETE FROM events WHERE id = 10",
])
def test_refuses_when_the_live_database_changed_since_the_backup(world, change):
    report = _compare(world)
    _sql(world["live"], change)
    with pytest.raises(db_swap.SwapRefused, match="differs from the backup"):
        _swap(world, report=report)
    assert not _marker(world).exists()
    assert world["live"].exists()


def test_refuses_an_unapproved_or_mismatched_copy(world):
    report = _compare(world)
    with pytest.raises(db_swap.SwapRefused, match="not the approved"):
        _swap(world, report=report, expected_sha="0" * 64)
    with pytest.raises(db_swap.SwapRefused, match="not ok"):
        _swap(world, report={**report, "ok": False})
    with pytest.raises(db_swap.SwapRefused, match="different copy"):
        _swap(world, report={**report, "after_sha256": "f" * 64})
    with pytest.raises(db_swap.SwapRefused, match="report is required"):
        _swap(world, report=None)


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_refuses_while_another_process_has_the_database_open(world, suffix):
    (Path(world["proc"]) / "77" / "fd").mkdir(parents=True)
    os.symlink(str(world["live"]) + suffix, Path(world["proc"]) / "77" / "fd" / "3")
    with pytest.raises(db_swap.SwapRefused, match="pid 77"):
        _swap(world)
    assert _count(world["live"]) == 10


def test_fails_closed_when_processes_cannot_be_read(world):
    with pytest.raises(db_swap.SwapRefused, match="cannot list"):
        _swap(world, proc_root=str(world["tmp"] / "no-proc"))
    empty = world["tmp"] / "empty-proc"
    empty.mkdir()
    with pytest.raises(db_swap.SwapRefused, match="no processes"):
        _swap(world, proc_root=str(empty))


def test_an_open_connection_blocks_the_exclusive_lock(world):
    """The /proc scan is a moment; the lock is the barrier. Any connection
    still open (here one in this process, which the scan skips) stops it."""
    report = _compare(world)
    other = sqlite3.connect(world["live"])
    other.execute("SELECT 1 FROM events").fetchall()
    try:
        with pytest.raises(db_swap.SwapRefused, match="cannot lock"):
            _swap(world, report=report)
    finally:
        other.close()
    assert not _marker(world).exists()


def test_nothing_can_open_the_database_while_the_lock_is_held(world):
    lock = db_swap.exclusive_lock(world["live"])
    try:
        late = sqlite3.connect(world["live"], timeout=0.2)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            late.execute("SELECT count(*) FROM events").fetchone()
        late.close()
    finally:
        lock.close()


def test_one_swap_at_a_time(world):
    Path(world["lock"]).write_text("123\n")
    with pytest.raises(db_swap.SwapRefused, match="another swap"):
        _swap(world)
    assert Path(world["lock"]).read_text() == "123\n"


def test_refuses_over_an_unfinished_swap_or_a_partial_copy(world):
    report = _compare(world)
    _marker(world).touch()
    with pytest.raises(db_swap.SwapRefused, match="not finished"):
        _swap(world, report=report)
    _marker(world).unlink()
    Path(str(world["live"]) + ".swap").write_bytes(b"partial")
    with pytest.raises(db_swap.SwapRefused, match="partial copy"):
        _swap(world, report=report)


def test_refuses_before_deleting_anything_when_space_is_short(world, monkeypatch):
    from collections import namedtuple

    report = _compare(world)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage(10**9, 10**9, 0))
    monkeypatch.setattr(db_swap, "SPARE_BYTES", 10**9)
    with pytest.raises(db_swap.SwapRefused, match="nothing was changed"):
        _swap(world, report=report)
    assert _count(world["live"]) == 10
    assert not _marker(world).exists()


# --- failures part way, and rollback ----------------------------------------------


def _boom(*_a, **_k):
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("where", ["copy", "fsync", "rename", "checksum"])
def test_a_failure_after_the_old_files_go_leaves_the_marker_and_rollback_works(
    world, monkeypatch, where
):
    report = _compare(world)
    with monkeypatch.context() as m:
        if where == "copy":
            m.setattr(shutil, "copyfile", _boom)
        elif where == "fsync":
            real = os.fsync
            m.setattr(os, "fsync", lambda fd: _boom() if os.fstat(fd).st_size > 4096 else real(fd))
        elif where == "rename":
            m.setattr(os, "link", _boom)
        else:
            real_sha = db_swap.sha256
            m.setattr(db_swap, "sha256",
                      lambda p: "0" * 64 if str(p).endswith(".swap") else real_sha(p))
        with pytest.raises(db_swap.SwapFailed):
            _swap(world, report=report)
    assert _marker(world).exists(), "the site must stay offline"
    assert not Path(str(world["live"]) + ".swap").exists(), "the partial copy is cleaned up"
    assert not Path(world["lock"]).exists()
    with pytest.raises(db_swap.SwapRefused, match="not finished"):
        _swap(world, report=report)

    _rollback(world)
    assert _sha(world["live"]) == _sha(world["backup"])
    _finish(world, _sha(world["backup"]))
    assert db_swap.digest(world["live"]) == report["before_digest"]


def test_rollback_counts_a_leftover_partial_copy_and_needs_no_spare_room(world, monkeypatch):
    from collections import namedtuple

    _swap(world)
    staging = Path(str(world["live"]) + ".swap")
    staging.write_bytes(b"x" * 100_000)
    usage = namedtuple("usage", "total used free")
    size = world["backup"].stat().st_size
    present = world["live"].stat().st_size + staging.stat().st_size
    for suffix in ("-wal", "-shm"):
        side = Path(str(world["live"]) + suffix)
        present += side.stat().st_size if side.exists() else 0
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage(10**9, 10**9, size - present))
    _rollback(world)
    assert not staging.exists()
    assert _sha(world["live"]) == _sha(world["backup"])


def test_finish_requires_offline_mode_and_exactly_the_approved_file(world):
    with pytest.raises(db_swap.SwapRefused, match="nothing to finish"):
        _finish(world)
    _swap(world)
    world["offline"].unlink()
    with pytest.raises(db_swap.SwapRefused, match="offline mode is off"):
        _finish(world)
    world["offline"].touch()
    # An intact database, but not the approved one.
    with pytest.raises(db_swap.SwapRefused, match="not the approved"):
        _finish(world, _sha(world["backup"]))
    # Data waiting in a WAL is not covered by the file's sha256.
    wal = Path(str(world["live"]) + "-wal")
    wal.write_bytes(b"frames")
    with pytest.raises(db_swap.SwapRefused, match="not empty"):
        _finish(world)
    wal.unlink()
    _finish(world)
    assert not _marker(world).exists()


def test_finish_never_runs_alongside_a_swap_or_rollback(world):
    _swap(world)
    Path(world["lock"]).write_text("999\n")
    with pytest.raises(db_swap.SwapRefused, match="another swap"):
        _finish(world)
    assert _marker(world).exists()


def test_refuses_files_with_data_beside_them(world):
    report = _compare(world)
    wal = Path(str(world["compact"]) + "-wal")
    wal.write_bytes(b"frames")
    with pytest.raises(db_swap.SwapRefused, match="not empty"):
        _swap(world, report=report)
    with pytest.raises(db_swap.SwapRefused, match="not empty"):
        _compare(world)
    wal.unlink()
    Path(str(world["backup"]) + "-journal").write_bytes(b"j")
    with pytest.raises(db_swap.SwapRefused, match="mid-transaction"):
        _rollback(world)


def test_compare_notices_a_file_changing_underneath_it(world, monkeypatch):
    real = db_swap.digest
    calls = []

    def digest_then_change(path):
        calls.append(path)
        if len(calls) == 1:
            _sql(world["compact"], "UPDATE notes SET body = 'x'")
        return real(path)

    monkeypatch.setattr(db_swap, "digest", digest_then_change)
    report = _compare(world)
    assert not report["ok"]
    assert any("changed while" in p for p in report["problems"])


def test_refuses_right_after_offline_mode_begins(world, monkeypatch):
    report = _compare(world)
    monkeypatch.setattr(db_swap, "SETTLE_SECONDS", 3600)
    with pytest.raises(db_swap.SwapRefused, match="wait and retry"):
        _swap(world, report=report)


@pytest.mark.parametrize("step", ["create", "fsync", "dirsync"])
def test_marker_that_cannot_be_made_durable_stops_the_swap(world, monkeypatch, step):
    report = _compare(world)
    marker = str(_marker(world))
    real_open, real_fsync, real_dir = os.open, os.fsync, db_swap._fsync_dir

    def fake_open(path, flags, *a):
        if str(path) == marker and step == "create":
            raise OSError(28, "No space left on device")
        return real_open(path, flags, *a)

    def fake_fsync(fd):
        if step == "fsync" and os.path.realpath(f"/proc/self/fd/{fd}") == marker:
            raise OSError(5, "Input/output error")
        return real_fsync(fd)

    def fake_dir(path):
        if step == "dirsync" and Path(path) == world["live"].parent:
            raise OSError(5, "Input/output error")
        return real_dir(path)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "fsync", fake_fsync)
    monkeypatch.setattr(db_swap, "_fsync_dir", fake_dir)
    with pytest.raises(db_swap.SwapRefused, match="nothing was changed"):
        _swap(world, report=report)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


def test_a_connection_opened_during_the_swap_is_caught(world, monkeypatch):
    """A connection that slipped past the app's offline check opens the file
    after the first open-files check. Its open breaks the swap's kernel lease
    (and waits until the swap lets go), the check after the old files go
    finds that, and the swap stops with the marker in place instead of
    copying the new file in."""
    import subprocess
    import time

    report = _compare(world)
    real_marker = db_swap._write_marker
    started = {}

    def marker_then_late_connection(marker, state):
        real_marker(marker, state)
        target = world["live"]
        proc = subprocess.Popen([sys.executable, "-c", (
            "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1], timeout=30); "
            "c.execute('SELECT 1 FROM events').fetchall(); "
            "print('open', flush=True); time.sleep(30)"), str(target)],
            stdout=subprocess.PIPE, text=True)
        started["proc"] = proc
        deadline = time.monotonic() + 10
        while not db_swap.leases_broken(held["fds"]) and time.monotonic() < deadline:
            time.sleep(0.05)  # until its open reaches the kernel
        os.symlink(f"/proc/{proc.pid}", Path(world["proc"]) / str(proc.pid))

    held = {}
    real_leases = db_swap.exclusive_leases

    @contextlib.contextmanager
    def recording_leases(paths):
        with real_leases(paths) as fds:
            held["fds"] = fds
            yield fds

    monkeypatch.setattr(db_swap, "exclusive_leases", recording_leases)
    monkeypatch.setattr(db_swap, "_write_marker", marker_then_late_connection)
    try:
        with pytest.raises(db_swap.SwapRefused, match="just before removing .*lease broken"):
            _swap(world, report=report)
    finally:
        started["proc"].kill()
        started["proc"].wait()
        os.unlink(Path(world["proc"]) / str(started["proc"].pid))
        time.sleep(0.1)
    assert not _marker(world).exists()  # refused before removing anything
    assert db_swap.digest(world["live"]) == report["before_digest"]


def test_an_open_of_the_old_file_after_its_removal_is_caught(world, monkeypatch):
    """Through another name for the same inode, after the old files are gone:
    the open breaks the lease, the swap fails before copying anything in."""
    import time

    alias = _alias(world, monkeypatch)
    real_scan = db_swap.open_handles
    held, started = {}, {}
    real_leases = db_swap.exclusive_leases

    @contextlib.contextmanager
    def recording_leases(paths):
        with real_leases(paths) as fds:
            held["fds"] = fds
            yield fds

    def scan(target, proc_root="/proc", allow_opaque=None, known_ids=frozenset()):
        if not target.exists() and "proc" not in started:
            started["proc"] = subprocess.Popen(
                [sys.executable, "-c", "import os, sys, time; os.open(sys.argv[1], os.O_RDONLY); "
                 "time.sleep(30)", str(alias)])
            deadline = time.monotonic() + 10
            while not db_swap.leases_broken(held["fds"]) and time.monotonic() < deadline:
                time.sleep(0.05)
        return real_scan(target, proc_root, allow_opaque, known_ids)

    monkeypatch.setattr(db_swap, "exclusive_leases", recording_leases)
    monkeypatch.setattr(db_swap, "open_handles", scan)
    try:
        with pytest.raises(db_swap.SwapFailed, match="lease broken on .*app.db"):
            _swap(world)
    finally:
        started["proc"].kill()
        started["proc"].wait()
    assert _marker(world).exists() and not world["live"].exists()


def test_cli(world, monkeypatch, capsys):
    out = world["tmp"] / "tmp" / "compare.json"
    base = ["compare", "--before", str(world["backup"]), "--after", str(world["compact"]),
            "--plan", str(world["plan"]), "--confirm", world["confirm"], "--out", str(out)]
    assert db_swap.main(base) == 0
    assert db_swap.main(base) == 2  # never overwrites a report
    seen = []

    def no_holders(target, proc_root="/proc", allow_opaque=None, known_ids=frozenset()):
        seen.append(allow_opaque)
        return []

    monkeypatch.setattr(db_swap, "open_handles", no_holders)
    monkeypatch.setattr(db_swap, "SWAP_LOCK_FILE", world["lock"])
    args = ["swap", "--source", str(world["compact"]), "--sha", _sha(world["compact"]),
            "--target", str(world["live"]), "--report", str(out)]
    assert db_swap.main(args) == 0
    assert db_swap.main(["finish", "--target", str(world["live"]),
                         "--sha", _sha(world["compact"]),
                         "--allow-opaque-process", "11:4242"]) == 2  # always refused
    assert db_swap.main(["finish", "--target", str(world["live"]),
                         "--sha", _sha(world["compact"])]) == 0
    assert seen and all(a is None for a in seen)
    with pytest.raises(SystemExit):
        db_swap.main(["finish", "--target", str(world["live"]), "--sha", "x",
                      "--allow-opaque-process", "11"])
    assert db_swap.main(["digest", "--db", str(world["live"])]) == 0
    with monkeypatch.context() as m:
        m.setattr(shutil, "copyfile", _boom)
        assert db_swap.main(["swap", "--rollback", "--source", str(world["backup"]), "--sha",
                             _sha(world["backup"]), "--target", str(world["live"])]) == 3
    assert "Do not remove the offline file" in capsys.readouterr().out


# --- the connection barrier ---------------------------------------------------------

_BACKEND = Path(__file__).resolve().parents[1]


def _app_process(w, code: str, *, offline_file: str | None = None):
    """A separate process using the app's own engine on the live database."""
    import subprocess

    env = {**os.environ, "DATABASE_URL": f"sqlite:///{w['live']}",
           "DB_BARRIER_FILE": w["barrier"],
           "DB_OFFLINE_FILE": offline_file or str(w["tmp"] / "no-offline-file"),
           "SCHEDULER_PAUSE_FILE": str(w["pause"])}
    return subprocess.Popen([sys.executable, "-c", code], cwd=_BACKEND, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


_CONNECT = (
    "from app.database import engine\n"
    "try:\n"
    "    with engine.connect() as c:\n"
    "        c.exec_driver_sql('SELECT 1').scalar()\n"
    "    print('connected')\n"
    "except Exception as exc:\n"
    "    print('refused:', exc)\n"
)


def test_app_connections_hold_the_barrier_for_their_whole_life(world, monkeypatch):
    import fcntl

    from app.database import _is_sqlite, engine

    if not _is_sqlite:
        pytest.skip("the barrier guards the app's SQLite engine")

    def exclusive_possible() -> bool:
        fd = os.open(world["barrier"], os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    monkeypatch.setattr(get_settings(), "db_offline_file", str(world["tmp"] / "none"))
    engine.dispose()
    con = engine.connect()
    try:
        assert not exclusive_possible(), "an open connection must block a swap"
    finally:
        con.close()
    assert not exclusive_possible(), "a pooled (idle) connection still blocks it"
    engine.dispose()
    assert exclusive_possible(), "closing the pool releases it"


def test_a_paused_opener_blocks_the_swap(world):
    """A process that took the barrier and passed the offline check, then
    stalled before opening the file: the swap cannot begin."""
    report = _compare(world)
    holder = _app_process(world, (
        "import time\nfrom app.core.maintenance import acquire_shared_barrier\n"
        "fd = acquire_shared_barrier(); print('holding', flush=True); time.sleep(30)"
    ))
    try:
        assert holder.stdout.readline().strip() == "holding"
        with pytest.raises(db_swap.SwapRefused, match="still has a database connection"):
            _swap(world, report=report)
    finally:
        holder.kill()
        holder.wait()
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10
    _swap(world, report=report)  # once it is gone


def test_no_app_process_can_open_or_create_the_file_during_the_swap(world, monkeypatch):
    """While the old file is gone and the new one not yet in place, an app
    process trying to connect (even with no offline file in its view) is
    refused by the barrier, and so creates no empty database."""
    report = _compare(world)
    real_install = db_swap._install
    seen = {}

    def install_after_an_attempt(source, sha, target, proc_root, *rest):
        assert not target.exists()
        attempt = _app_process(world, _CONNECT)
        seen["out"] = attempt.communicate(timeout=60)[0]
        seen["created"] = target.exists()
        real_install(source, sha, target, proc_root, *rest)

    monkeypatch.setattr(db_swap, "_install", install_after_an_attempt)
    _swap(world, report=report)
    assert "refused: " in seen["out"] and "swap running" in seen["out"], seen["out"]
    assert seen["created"] is False


def test_after_the_swap_the_marker_refuses_connections_until_finish(world):
    """Between swap and finish (and after any restart then) the barrier is
    free, but every app process sees the marker and stays out."""
    _swap(world)
    attempt = _app_process(world, _CONNECT)
    out = attempt.communicate(timeout=60)[0]
    assert "offline for maintenance" in out, out
    _finish(world)
    attempt = _app_process(world, _CONNECT)
    assert attempt.communicate(timeout=60)[0].strip() == "connected"


def _alembic(w):
    """`alembic upgrade head` on the live database, as start.sh runs it."""
    import subprocess

    env = {**os.environ, "DATABASE_URL": f"sqlite:///{w['live']}",
           "DB_BARRIER_FILE": w["barrier"],
           "DB_OFFLINE_FILE": str(w["tmp"] / "no-offline-file")}
    return subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=_BACKEND,
                          env=env, capture_output=True, text=True, timeout=120)


def test_a_migration_cannot_open_or_create_the_file_during_the_swap(world, monkeypatch):
    report = _compare(world)
    real_install = db_swap._install
    seen = {}

    def install_after_a_migration(source, sha, target, proc_root, *rest):
        seen["run"] = _alembic(world)
        seen["created"] = target.exists()
        real_install(source, sha, target, proc_root, *rest)

    monkeypatch.setattr(db_swap, "_install", install_after_a_migration)
    _swap(world, report=report)
    assert seen["run"].returncode != 0
    assert "swap running" in seen["run"].stdout + seen["run"].stderr
    assert seen["created"] is False


def test_migrations_stay_out_until_finish(world):
    _swap(world)
    run = _alembic(world)
    assert run.returncode != 0
    assert "offline for maintenance" in run.stdout + run.stderr


def test_a_migration_already_connected_blocks_the_swap(world):
    """A startup whose migration passed start.sh's marker check before the
    swap began, and still has its connection open: the swap cannot begin."""
    report = _compare(world)
    holder = _app_process(world, (
        "import time\n"
        "from sqlalchemy import engine_from_config, pool\n"
        "from app.database import install_connection_barrier\n"
        f"url = 'sqlite:///{world['live']}'\n"
        "eng = engine_from_config({'sqlalchemy.url': url}, poolclass=pool.NullPool)\n"
        "install_connection_barrier(eng, url)\n"
        "c = eng.connect(); print('migrating', flush=True); time.sleep(30)\n"
    ))
    try:
        assert holder.stdout.readline().strip() == "migrating"
        with pytest.raises(db_swap.SwapRefused, match="still has a database connection"):
            _swap(world, report=report)
    finally:
        holder.kill()
        holder.wait()
    assert not _marker(world).exists()


def test_the_barrier_is_released_only_after_the_file_is_closed(world, monkeypatch):
    from sqlalchemy import create_engine, event

    from app.database import install_connection_barrier

    monkeypatch.setattr(get_settings(), "db_offline_file", str(world["tmp"] / "none"))
    url = f"sqlite:///{world['live']}"
    eng = create_engine(url)
    install_connection_barrier(eng, url)
    raw = []
    event.listen(eng, "connect", lambda dbapi_con, rec: raw.append(dbapi_con))
    with eng.connect() as con:
        con.exec_driver_sql("SELECT 1")
    states = []
    real_close = os.close

    def close_spy(fd):
        if raw:
            try:
                raw[0].execute("SELECT 1")
                states.append("open")
            except sqlite3.ProgrammingError:
                states.append("closed")
        return real_close(fd)

    monkeypatch.setattr(os, "close", close_spy)
    eng.dispose()
    monkeypatch.setattr(os, "close", real_close)
    assert states and set(states) == {"closed"}, states


def _tool(w, *args):
    import subprocess

    env = {**os.environ, "DB_BARRIER_FILE": w["barrier"]}
    return subprocess.run([sys.executable, *args], cwd=_BACKEND, env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("tool", ["backup", "verify", "wal", "digest"])
def test_operator_tools_do_not_run_during_a_swap(world, tool):
    """The operator's own tools open database files directly, outside the
    app's engine; they take the same shared lock, so none can run while a
    swap holds it."""
    commands = {
        "backup": ["scripts/db_backup.py", "backup", "--source", str(world["live"]),
                   "--to", str(world["tmp"] / "tmp" / "b2.db")],
        "verify": ["scripts/db_backup.py", "verify", "--path", str(world["live"])],
        "wal": ["scripts/wal_check.py", str(world["live"])],
        "digest": ["scripts/db_swap.py", "digest", "--db", str(world["live"])],
    }
    with db_swap.connection_barrier():
        run = _tool(world, *commands[tool])
    assert run.returncode != 0
    assert "a database swap is running" in run.stdout + run.stderr
    assert not (world["tmp"] / "tmp" / "b2.db").exists()


def test_a_running_operator_tool_blocks_the_swap(world):
    report = _compare(world)
    holder = _app_process(world, (
        "import time\nfrom app.core.maintenance import operator_barrier\n"
        "with operator_barrier():\n    print('backing up', flush=True); time.sleep(30)\n"
    ))
    try:
        assert holder.stdout.readline().strip() == "backing up"
        with pytest.raises(db_swap.SwapRefused, match="still has a database connection"):
            _swap(world, report=report)
    finally:
        holder.kill()
        holder.wait()
    assert not _marker(world).exists()


# --- processes outside the barrier ------------------------------------------------


def _raw_open(path: Path):
    """A process outside the app's barrier (a shell sqlite3, say) opening
    the database path: SQLite creates the file if it is missing."""
    import subprocess

    proc = subprocess.Popen([sys.executable, "-c", (
        "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA user_version').fetchone(); print('open', flush=True); "
        "time.sleep(30)"), str(path)], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "open"
    return proc


@pytest.mark.parametrize("when", ["before_copy", "during_copy"])
def test_a_raw_opener_creating_the_target_stops_the_swap(world, monkeypatch, when):
    """After the old files are gone and the last scan is done, a process
    outside the barrier opens the path and so creates an empty database.
    The swap never overwrites it: it stops, keeps the marker and leaves
    that file for inspection (a rollback then refuses while the process
    still has it open)."""
    report = _compare(world)
    procs = []
    if when == "before_copy":
        real = db_swap._unexpected_files
        calls = []

        def first_check_after_raw_open(target):
            if not calls:
                procs.append(_raw_open(target))
            calls.append(1)
            return real(target)

        monkeypatch.setattr(db_swap, "_unexpected_files", first_check_after_raw_open)
    else:
        real_copy = shutil.copyfile

        def copy_then_raw_open(src, dst):
            real_copy(src, dst)
            procs.append(_raw_open(world["live"]))

        monkeypatch.setattr(shutil, "copyfile", copy_then_raw_open)
    try:
        with pytest.raises(db_swap.SwapFailed, match="appeared"):
            _swap(world, report=report)
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
    assert _marker(world).exists()
    assert world["live"].exists() and _sha(world["live"]) != _sha(world["compact"])
    assert not Path(str(world["live"]) + ".swap").exists()


def test_a_raw_opener_after_install_is_reported(world, monkeypatch):
    """Opened just after the new file is linked in: the recheck finds it and
    the swap reports failure, marker kept, instead of claiming success."""
    report = _compare(world)
    real_link = os.link
    procs = []

    def link_then_raw_open(src, dst):
        real_link(src, dst)
        proc = _raw_open(Path(dst))
        procs.append(proc)
        os.symlink(f"/proc/{proc.pid}", Path(world["proc"]) / str(proc.pid))

    monkeypatch.setattr(os, "link", link_then_raw_open)
    try:
        with pytest.raises(db_swap.SwapFailed, match="opened the database during the swap"):
            _swap(world, report=report)
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
            os.unlink(Path(world["proc"]) / str(proc.pid))
    assert _marker(world).exists()


def test_finish_refuses_while_a_raw_opener_holds_the_database(world):
    _swap(world)
    proc = _raw_open(world["live"])
    os.symlink(f"/proc/{proc.pid}", Path(world["proc"]) / str(proc.pid))
    try:
        with pytest.raises(db_swap.SwapRefused, match=f"pid {proc.pid}"):
            _finish(world)
    finally:
        proc.kill()
        proc.wait()
        os.unlink(Path(world["proc"]) / str(proc.pid))
    assert _marker(world).exists()
    _finish(world)



# --- a process whose open files cannot be read (Render's /portdetectorv2) --------

STARTED = "4242"


def _device(path: Path) -> str:
    st = os.stat(path)
    return f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"


def _mountinfo(*devices: str) -> str:
    return "".join(f"{20 + n} 1 {dev} / /m{n} rw,relatime shared:{n} - ext4 /dev/x{n} rw\n"
                   for n, dev in enumerate(devices))


def _stat_line(started: str) -> str:
    rest = ["S", "0"] + ["0"] * 17 + [started, "0", "0"]
    return "11 (portdetector v2) " + " ".join(rest) + "\n"


@pytest.fixture
def opaque(world, monkeypatch):
    """pid 11 exists but reading its open files is refused, as on Render."""
    proc = Path(world["proc"])
    (proc / "self").mkdir()
    (proc / "self" / "mountinfo").write_text(_mountinfo("0:1", _device(world["live"].parent)))
    (proc / "11" / "fd").mkdir(parents=True)
    os.symlink("/dev/null", proc / "11" / "fd" / "0")
    (proc / "11" / "cmdline").write_bytes(b"/portdetectorv2\0")
    (proc / "11" / "stat").write_text(_stat_line(STARTED))
    (proc / "11" / "mountinfo").write_text(_mountinfo("0:2", "0:3"))
    real_readlink, real_listdir = os.readlink, os.listdir
    world["deny"] = {"readlink": PermissionError(13, "Permission denied")}

    def readlink(path, *a, **k):
        if f"{os.sep}11{os.sep}fd" in str(path) and "readlink" in world["deny"]:
            raise world["deny"]["readlink"]
        return real_readlink(path, *a, **k)

    def listdir(path="."):
        if str(path).endswith(f"{os.sep}11{os.sep}fd") and "listdir" in world["deny"]:
            raise world["deny"]["listdir"]
        return real_listdir(path)

    monkeypatch.setattr(db_swap.os, "readlink", readlink)
    monkeypatch.setattr(db_swap.os, "listdir", listdir)
    return world


def _scan(w, allow=("11", STARTED)):
    return db_swap.open_handles(w["live"], w["proc"], allow)


def test_an_unreadable_process_refuses_by_default(opaque):
    with pytest.raises(db_swap.SwapRefused, match="cannot read fd 0 of process 11"):
        _scan(opaque, allow=None)
    with pytest.raises(db_swap.SwapRefused, match="process 11"):
        _swap(opaque)
    assert _count(opaque["live"]) == 10


def test_the_approved_process_is_allowed_and_named(opaque, capsys):
    assert _scan(opaque) == []
    err = capsys.readouterr().err
    assert "allowed process 11 (/portdetectorv2, started 4242)" in err
    assert _device(opaque["live"].parent) in err


def test_allowed_when_even_its_fd_list_is_unreadable(opaque):
    opaque["deny"]["listdir"] = PermissionError(13, "Permission denied")
    assert _scan(opaque) == []


def test_the_swap_refuses_with_the_exception(opaque):
    """The scan may skip the process, but the swap cannot prove it holds no
    path-only reference to the old files, so it changes nothing."""
    with pytest.raises(db_swap.SwapRefused, match="path-only reference"):
        _swap(opaque, allow_opaque=("11", STARTED))
    with pytest.raises(db_swap.SwapRefused, match="path-only reference"):
        _rollback(opaque, allow_opaque=("11", STARTED))
    assert not _marker(opaque).exists() and _count(opaque["live"]) == 10


def test_finish_refuses_with_the_exception_after_a_completed_swap(world):
    """finish lets the app back onto the result, so it refuses the exception
    too, even when the swap's release checks passed."""
    _swap(world)
    marker = _marker(world).read_bytes()
    assert json.loads(_ids_path(world).read_text())["released"] is True
    with pytest.raises(db_swap.SwapRefused, match="finish cannot prove .*path-only reference|"
                                                  "path-only reference.*finish cannot prove"):
        db_swap.finish(target=world["live"], expected_sha=_sha(world["compact"]),
                       proc_root=world["proc"], lock_path=world["lock"],
                       allow_opaque=("11", STARTED))
    assert _marker(world).read_bytes() == marker
    _finish(world)  # with the full scan it runs


def test_finish_refuses_with_the_exception_over_an_interrupted_legacy_record(world, monkeypatch):
    _interrupted_swap(world, monkeypatch, when="install")
    for path in (_ids_path(world), _marker(world)):  # as an older version recorded it
        data = json.loads(path.read_text())
        data["released"] = True
        data["hidden_before"] = 0
        path.write_text(json.dumps(data))
    marker = _marker(world).read_bytes()
    with pytest.raises(db_swap.SwapRefused, match="path-only reference"):
        _rollback(world, allow_opaque=("11", STARTED))
    with pytest.raises(db_swap.SwapRefused, match="path-only reference"):
        db_swap.finish(target=world["live"], expected_sha=_sha(world["backup"]),
                       proc_root=world["proc"], lock_path=world["lock"],
                       allow_opaque=("11", STARTED))
    assert _marker(world).read_bytes() == marker and not world["live"].exists()


def test_another_pid_or_a_restarted_process_refuses(opaque):
    with pytest.raises(db_swap.SwapRefused, match="cannot read fd 0 of process 11"):
        _scan(opaque, allow=("12", STARTED))
    with pytest.raises(db_swap.SwapRefused, match="started at 4242, not the approved 99"):
        _scan(opaque, allow=("11", "99"))
    (Path(opaque["proc"]) / "11" / "stat").unlink()
    with pytest.raises(db_swap.SwapRefused, match="start time"):
        _scan(opaque)


def test_refuses_when_the_approved_process_can_see_the_database_filesystem(opaque):
    (Path(opaque["proc"]) / "11" / "mountinfo").write_text(
        _mountinfo("0:2", _device(opaque["live"].parent)))
    with pytest.raises(db_swap.SwapRefused, match="can see the database's filesystem"):
        _scan(opaque)
    assert _count(opaque["live"]) == 10


@pytest.mark.parametrize("mounts", [
    None,
    "",
    "garbage\n",
    "20 1 0:2 / /m rw - ext4\n",                      # missing source and options
    "20 1 0:x / /m rw - ext4 /dev/x rw\n",            # device not numeric
    "a 1 0:2 / /m rw - ext4 /dev/x rw\n",             # mount id not numeric
    "20 1 0:2 / m rw - ext4 /dev/x rw\n",             # mount point not absolute
    "20 1 0:2 / /m rw ext4 /dev/x rw\n",              # no separator
    "20 1 0:2 / /m rw - ext4 /dev/x \n",              # empty super options
    "20 1 0:2 / /m rw - ext4 /dev/x rw\n20 1 :2 / /n rw - ext4 /dev/y rw\n",
])
def test_refuses_when_its_mount_table_is_missing_empty_or_malformed(opaque, mounts):
    path = Path(opaque["proc"]) / "11" / "mountinfo"
    if mounts is None:
        path.unlink()
    else:
        path.write_text(mounts)
    with pytest.raises(db_swap.SwapRefused, match="mounts of process 11"):
        _scan(opaque)


def test_only_permission_denied_is_excused(opaque):
    opaque["deny"]["readlink"] = OSError(5, "Input/output error")
    with pytest.raises(db_swap.SwapRefused, match="cannot read fd 0 of process 11"):
        _scan(opaque)


@pytest.mark.parametrize("own", [None, "0:1"])
def test_refuses_when_the_database_filesystem_is_not_in_our_own_mounts(opaque, own):
    path = Path(opaque["proc"]) / "self" / "mountinfo"
    if own is None:
        path.unlink()
    else:
        path.write_text(_mountinfo(own))
    with pytest.raises(db_swap.SwapRefused, match="mounts of process 11|cannot confirm"):
        _scan(opaque)


def test_a_second_unreadable_process_still_refuses(opaque, monkeypatch):
    proc = Path(opaque["proc"])
    (proc / "12" / "fd").mkdir(parents=True)
    os.symlink("/dev/null", proc / "12" / "fd" / "0")
    real = db_swap.os.readlink

    def readlink(path, *a, **k):
        if f"{os.sep}12{os.sep}fd" in str(path):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)

    monkeypatch.setattr(db_swap.os, "readlink", readlink)
    with pytest.raises(db_swap.SwapRefused, match="cannot read fd 0 of process 12"):
        _scan(opaque)


def test_a_readable_holder_is_still_reported_next_to_the_approved_process(opaque):
    (Path(opaque["proc"]) / "77" / "fd").mkdir(parents=True)
    os.symlink(str(opaque["live"]), Path(opaque["proc"]) / "77" / "fd" / "3")
    assert _scan(opaque) == [f"pid 77 has {opaque['live']} open"]


def test_a_readable_descriptor_after_a_denied_one_is_still_checked(opaque, monkeypatch):
    proc = Path(opaque["proc"])
    os.symlink(str(opaque["live"]), proc / "11" / "fd" / "5")
    real = db_swap.os.readlink

    def readlink(path, *a, **k):
        if str(path).endswith(f"{os.sep}11{os.sep}fd{os.sep}0"):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **k)

    real_listdir = db_swap.os.listdir

    def listdir(path="."):  # the denied descriptor first
        found = real_listdir(path)
        return sorted(found, key=int) if str(path).endswith(f"{os.sep}11{os.sep}fd") else found

    opaque["deny"].clear()
    monkeypatch.setattr(db_swap.os, "readlink", readlink)
    monkeypatch.setattr(db_swap.os, "listdir", listdir)
    assert _scan(opaque) == [f"pid 11 has {opaque['live']} open"]


def test_scans_after_the_old_files_are_removed_still_know_them(world, monkeypatch):
    before = db_swap.file_ids(world["live"])
    assert before
    seen = []
    real = db_swap.open_handles

    def recording(target, proc_root="/proc", allow_opaque=None, known_ids=frozenset()):
        seen.append(known_ids)
        return real(target, proc_root, allow_opaque, known_ids)

    monkeypatch.setattr(db_swap, "open_handles", recording)
    _swap(world)
    assert len(seen) == 4  # before the lock, before the marker, after unlink, after install
    assert seen[0] == frozenset()
    assert before <= seen[1]  # plus any side file the lock's connection made
    assert seen[2] == seen[3] == seen[1]


def test_parse_opaque():
    assert db_swap.parse_opaque("11:4242") == ("11", "4242")
    for bad in ("11", "11:", ":4242", "x:1", "11:4242:1", "-1:2"):
        with pytest.raises(argparse.ArgumentTypeError):
            db_swap.parse_opaque(bad)


def test_the_real_mount_table_parses(tmp_path):
    assert db_swap._mount_devices(Path("/proc/self/mountinfo"))
    nsfs = tmp_path / "mountinfo"  # as on a Docker host (CI runners)
    nsfs.write_text("252 35 0:5 net:[4026532218] /run/docker/netns/a52f rw shared:188 "
                    "- nsfs nsfs rw\n")
    assert db_swap._mount_devices(nsfs) == {"0:5"}


# --- a real descriptor kept from another mount namespace --------------------------


def _can_unshare() -> bool:
    if os.geteuid() != 0 or not hasattr(os, "unshare") or not shutil.which("mount"):
        return False
    probe = subprocess.run(["unshare", "-m", "true"], capture_output=True)
    return probe.returncode == 0


@pytest.mark.skipif(not _can_unshare(), reason="needs root and mount namespaces")
def test_a_descriptor_kept_after_its_mount_is_gone_is_still_found(tmp_path):
    """A process in its own mount namespace opens the database through another
    mount of its filesystem, then detaches both mounts there. Its descriptor's
    path does not read as the database and the filesystem is not in its mount
    table; the scan still finds it by device and inode."""
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    subprocess.run(["mount", "-t", "tmpfs", "tmpfs", str(mnt)], check=True)
    child = None
    try:
        db = mnt / "app.db"
        _sql(db, "CREATE TABLE t (x)")
        alt = tmp_path / "elsewhere"
        alt.mkdir()
        script = (
            "import os, subprocess, sys, time\n"
            "os.unshare(os.CLONE_NEWNS)\n"
            "subprocess.run(['mount', '--make-rprivate', '/'], check=True)\n"
            f"subprocess.run(['mount', '--bind', {str(mnt)!r}, {str(alt)!r}], check=True)\n"
            f"fd = os.open({str(alt / 'app.db')!r}, os.O_RDONLY)\n"
            f"subprocess.run(['umount', '-l', {str(alt)!r}], check=True)\n"
            f"subprocess.run(['umount', '-l', {str(mnt)!r}], check=True)\n"
            "print('ready', flush=True)\n"
            "time.sleep(60)\n"
        )
        child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == "ready"
        proc = tmp_path / "proc"
        proc.mkdir()
        os.symlink(f"/proc/{child.pid}", proc / str(child.pid))
        os.symlink("/proc/self", proc / "self")
        links = [os.readlink(f"/proc/{child.pid}/fd/{fd}")
                 for fd in os.listdir(f"/proc/{child.pid}/fd")]
        assert str(db) not in links  # the path alone would miss it
        assert _device(mnt) not in db_swap._mount_devices(
            Path(f"/proc/{child.pid}/mountinfo"))
        holders = db_swap.open_handles(db, str(proc))
        assert len(holders) == 1
        assert holders[0].startswith(f"pid {child.pid} has ")
        assert "same file as the database" in holders[0]
        # After the swap removes the file, only the recorded inode finds it.
        known = db_swap.file_ids(db)
        db.unlink()
        assert db_swap.open_handles(db, str(proc)) == []
        late = db_swap.open_handles(db, str(proc), known_ids=known)
        assert len(late) == 1 and late[0].startswith(f"pid {child.pid} has ")
    finally:
        if child is not None:
            child.kill()
            child.wait()
        subprocess.run(["umount", "-l", str(mnt)], check=False)


# --- the old files' inodes survive an interrupted swap -------------------------------


def _ids_path(w) -> Path:
    return Path(w["lock"] + ".ids.json")


def _alias(w, monkeypatch=None) -> Path:
    """A second name for the live database outside its folder, so the inode
    outlives the swap's unlink (as a descriptor kept through another mount
    would). The swap refuses a file with a second name (see the link count
    tests); with monkeypatch the link count check is switched off so the
    open-files scan behind it can be tested on its own."""
    alias_dir = w["tmp"] / "data-alias"
    alias_dir.mkdir(exist_ok=True)
    alias = alias_dir / "other-name.db"
    os.link(w["live"], alias)
    if monkeypatch is not None:
        monkeypatch.setattr(db_swap, "_other_names", lambda fds, expected: [])
    return alias


def _hold(w, path: Path, pid: str = "88") -> None:
    (Path(w["proc"]) / pid / "fd").mkdir(parents=True, exist_ok=True)
    os.symlink(str(path), Path(w["proc"]) / pid / "fd" / "3")


def _interrupted_swap(w, monkeypatch, when: str = "install", **overrides) -> None:
    """Kill the swap after the old files are removed: before the new copy
    ("install", the release already proven) or right after the removal,
    still holding the leases ("unlink", nothing proven)."""
    def crash(*args, **kwargs):
        raise SwapCrash("killed after the old files were removed")

    real_scan = db_swap.open_handles

    def scan(target, *args, **kwargs):
        if not target.exists():
            crash()
        return real_scan(target, *args, **kwargs)

    with monkeypatch.context() as m:
        if when == "install":
            m.setattr(db_swap, "_install", crash)
        else:
            m.setattr(db_swap, "open_handles", scan)
        with pytest.raises(SwapCrash):
            _swap(w, **overrides)
    assert _marker(w).exists() and not w["live"].exists()


class SwapCrash(BaseException):
    pass


def test_the_swap_records_the_old_files_before_removing_them(world, monkeypatch):
    before = db_swap.file_ids(world["live"])
    _interrupted_swap(world, monkeypatch)
    record = json.loads(_ids_path(world).read_text())
    assert record["target"] == str(world["live"])
    assert before <= db_swap._decode_ids(record["ids"])
    state = json.loads(_marker(world).read_text())
    assert db_swap._decode_ids(state["old_ids"]) == db_swap._decode_ids(record["ids"])


def test_rollback_after_an_interruption_finds_a_retained_alias(world, monkeypatch):
    alias = _alias(world, monkeypatch)
    _interrupted_swap(world, monkeypatch)
    _hold(world, alias)
    with pytest.raises(db_swap.SwapRefused, match="pid 88 has .*same file as the database"):
        _rollback(world)
    (Path(world["proc"]) / "88" / "fd" / "3").unlink()
    _rollback(world)
    _finish(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10
    assert not _ids_path(world).exists()


@pytest.mark.parametrize("lost", ["marker", "tmp"])
def test_either_record_alone_is_enough(world, monkeypatch, lost):
    alias = _alias(world, monkeypatch)
    _interrupted_swap(world, monkeypatch)
    if lost == "marker":
        _marker(world).write_text("")  # as left on a full disk
    else:
        _ids_path(world).unlink()  # as after a restart cleared /tmp
    _hold(world, alias)
    with pytest.raises(db_swap.SwapRefused, match="same file as the database"):
        _rollback(world)


def test_finish_finds_a_retained_alias_of_the_old_file(world, monkeypatch):
    alias = _alias(world, monkeypatch)
    _swap(world)
    _hold(world, alias)
    with pytest.raises(db_swap.SwapRefused, match="pid 88 has .*same file as the database"):
        _finish(world)
    assert _marker(world).exists()


def test_refuses_when_both_records_are_missing(world, monkeypatch):
    _interrupted_swap(world, monkeypatch)
    _marker(world).write_text("")
    _ids_path(world).unlink()
    with pytest.raises(db_swap.SwapRefused, match="record of the old files is missing"):
        _rollback(world)
    with pytest.raises(db_swap.SwapRefused, match="record of the old files is missing"):
        _finish(world)


@pytest.mark.parametrize("where,content", [
    ("tmp", "{not json"),
    ("tmp", json.dumps({"target": "/elsewhere/app.db", "ids": [[1, 2]]})),
    ("tmp", json.dumps({"target": "TARGET", "ids": [[1, "2"]]})),
    ("tmp", json.dumps({"target": "TARGET", "ids": "1:2"})),
    ("marker", "{not json"),
    ("marker", json.dumps({"started": "x"})),
    ("marker", json.dumps({"old_ids": [[1, -2]]})),
])
def test_refuses_on_a_corrupt_or_foreign_record(world, monkeypatch, where, content):
    _interrupted_swap(world, monkeypatch)
    path = _ids_path(world) if where == "tmp" else _marker(world)
    path.write_text(content.replace("TARGET", str(world["live"])))
    with pytest.raises(db_swap.SwapRefused, match="record"):
        _rollback(world)
    assert _marker(world).exists()


def test_refuses_before_changing_anything_when_the_record_cannot_be_written(world, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(db_swap, "_save_ids", fail)
    with pytest.raises(db_swap.SwapRefused, match="cannot record the old files"):
        _swap(world)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


# --- the kernel lease check: holders /proc does not show --------------------------


def _hidden_holder(path: Path, how: str = "open"):
    """A real process holding path, not in the test's process list, as a
    process whose open files cannot be read would be."""
    code = {
        "open": "import os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY)",
        "mmap": ("import mmap, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY); "
                 "m = mmap.mmap(fd, 0, prot=mmap.PROT_READ); os.close(fd)"),
    }[how] + "; print('ready', flush=True); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code, str(path)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    return proc


@pytest.mark.parametrize("how", ["open", "mmap"])
def test_a_holder_the_process_scan_cannot_see_stops_the_swap(world, how):
    holder = _hidden_holder(world["live"], how)
    try:
        with pytest.raises(db_swap.SwapRefused, match="another process has .*app.db open"):
            _swap(world)
    finally:
        holder.kill()
        holder.wait()
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10
    _swap(world)  # once it is gone


def test_a_hidden_holder_of_a_side_file_stops_the_swap(world):
    shm = Path(str(world["live"]) + "-shm")
    if not shm.exists():
        _sql(world["live"], "PRAGMA journal_mode=WAL")
        shm.touch()
    holder = _hidden_holder(shm)
    try:
        with pytest.raises(db_swap.SwapRefused, match="another process has .*-shm open"):
            _swap(world)
    finally:
        holder.kill()
        holder.wait()


def test_finish_refuses_while_a_hidden_process_holds_the_new_file(world):
    _swap(world)
    holder = _hidden_holder(world["live"])
    try:
        with pytest.raises(db_swap.SwapRefused, match="another process has"):
            _finish(world)
    finally:
        holder.kill()
        holder.wait()
    assert _marker(world).exists()
    _finish(world)


def test_refuses_when_leases_are_not_available(world, monkeypatch):
    real = db_swap.fcntl.fcntl

    def no_leases(fd, cmd, *args):
        if cmd == db_swap.fcntl.F_SETLEASE and args and args[0] == db_swap.fcntl.F_WRLCK:
            raise OSError(22, "Invalid argument")
        return real(fd, cmd, *args)

    monkeypatch.setattr(db_swap.fcntl, "fcntl", no_leases)
    with pytest.raises(db_swap.SwapRefused, match="cannot take a kernel lease"):
        _swap(world)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


def test_refuses_when_a_file_changed_between_the_lock_and_the_leases(world, monkeypatch):
    real = db_swap._hash_bound
    monkeypatch.setattr(db_swap, "_hash_bound", lambda path: (real(path)[0], "0" * 64))
    with pytest.raises(db_swap.SwapRefused, match="after the checks: .*app.db changed"):
        _swap(world)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


def test_closing_the_exclusive_lock_leaves_the_files_as_they_were(tmp_path):
    db = tmp_path / "w.db"
    con = sqlite3.connect(db, isolation_level=None)
    con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.close()
    wal = Path(str(db) + "-wal")
    assert wal.stat().st_size > 0
    before = {p: _sha(p) for p in (db, wal)}
    lock = db_swap.exclusive_lock(db)
    db_swap.digest_connection(lock)
    lock.close()
    assert {p: _sha(p) for p in (db, wal)} == before


@pytest.mark.skipif(not _can_unshare(), reason="needs root and mount namespaces")
def test_a_hidden_holder_in_another_mount_namespace_stops_the_swap(world, tmp_path):
    """Like Render's port watcher: a process in its own mount namespace, holding
    the database through a mount that is gone there, and not in the process
    list the scan reads. The kernel still counts its descriptor."""
    alias = tmp_path / "alias"
    alias.mkdir()
    script = (
        "import os, subprocess, time\n"
        "os.unshare(os.CLONE_NEWNS)\n"
        "subprocess.run(['mount', '--make-rprivate', '/'], check=True)\n"
        f"subprocess.run(['mount', '--bind', {str(world['live'].parent)!r}, {str(alias)!r}],"
        " check=True)\n"
        f"fd = os.open({str(alias / world['live'].name)!r}, os.O_RDONLY)\n"
        f"subprocess.run(['umount', '-l', {str(alias)!r}], check=True)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(db_swap.SwapRefused, match="another process has .*app.db open"):
            _swap(world)
    finally:
        holder.kill()
        holder.wait()
    assert _count(world["live"]) == 10


# --- the leased files are the checked files; the release proof ---------------------


def _during_leases(monkeypatch, action):
    """Run action right after the leases are taken."""
    real = db_swap.exclusive_leases

    @contextlib.contextmanager
    def wrapped(paths):
        with real(paths) as fds:
            action()
            yield fds

    monkeypatch.setattr(db_swap, "exclusive_leases", wrapped)


def _replace_with_identical_bytes(path: Path, data: bytes | None = None) -> None:
    """Same bytes, new inode. Give data when the file is leased: reading it
    would wait for the lease."""
    copy = path.with_name(path.name + ".copy")
    copy.write_bytes(path.read_bytes() if data is None else data)
    os.replace(copy, path)


def test_refuses_when_the_database_was_replaced_by_identical_bytes(world, monkeypatch):
    real = db_swap._hash_bound

    def hash_then_replace(path):
        result = real(path)
        if path == world["live"]:
            _replace_with_identical_bytes(path)
        return result

    monkeypatch.setattr(db_swap, "_hash_bound", hash_then_replace)
    with pytest.raises(db_swap.SwapRefused, match="not the file that was checked|replaced"):
        _swap(world)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


def test_refuses_when_a_side_file_appears_after_the_checks(world, monkeypatch):
    journal = Path(str(world["live"]) + "-journal")
    _during_leases(monkeypatch, journal.touch)
    with pytest.raises(db_swap.SwapRefused, match="-journal appeared"):
        _swap(world)
    assert not _marker(world).exists()
    assert _count(world["live"]) == 10


def test_refuses_when_the_database_is_replaced_just_before_removal(world, monkeypatch):
    real_marker = db_swap._write_marker
    data = world["live"].read_bytes()

    def marker_then_replace(marker, state):
        real_marker(marker, state)
        _replace_with_identical_bytes(world["live"], data)

    monkeypatch.setattr(db_swap, "_write_marker", marker_then_replace)
    with pytest.raises(db_swap.SwapRefused, match="just before removing .*replaced"):
        _swap(world)
    assert not _marker(world).exists()  # it removes the marker it created
    assert _count(world["live"]) == 10


def test_a_second_name_refuses_before_anything_is_removed(world):
    alias = _alias(world)
    with pytest.raises(db_swap.SwapRefused, match="app.db has 2 name.* expected 1"):
        _swap(world)
    assert not _marker(world).exists() and _count(world["live"]) == 10
    alias.unlink()
    _swap(world)


def test_a_second_name_in_a_directory_nobody_can_read_still_counts(world):
    """The link count is the filesystem's own, so a name the swap cannot see
    (an unreadable directory, a mount it cannot reach) counts all the same."""
    alias = _alias(world)
    alias.parent.chmod(0)
    try:
        with pytest.raises(db_swap.SwapRefused, match="2 name"):
            _swap(world)
    finally:
        alias.parent.chmod(0o755)
    assert not _marker(world).exists()


def test_a_name_added_during_the_removal_fails_before_the_copy(world, monkeypatch):
    real_unlink = Path.unlink
    alias = world["tmp"] / "late-name.db"

    def link_then_unlink(self, *a, **k):
        if self == world["live"]:
            os.link(self, alias)
        real_unlink(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", link_then_unlink)
        with pytest.raises(db_swap.SwapFailed, match="not provably released: .*1 name"):
            _swap(world)
    assert _marker(world).exists() and not world["live"].exists()
    assert json.loads(_ids_path(world).read_text())["released"] is False
    alias.unlink()
    _rollback(world)
    _finish(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_a_completed_swap_records_the_release(world):
    _swap(world)
    assert json.loads(_ids_path(world).read_text())["released"] is True
    assert json.loads(_marker(world).read_text())["released"] is True
    _finish(world)


def test_the_release_does_not_depend_on_filesystem_usage(world, monkeypatch):
    """Nothing in the release proof reads how much space is in use, so other
    allocations coming and going on the filesystem cannot fake or hide it."""
    real = os.statvfs
    calls = {"n": 0}

    def drifting(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(os, "statvfs", drifting)
    _swap(world)
    before = calls["n"]
    _finish(world)
    assert calls["n"] == before
    assert not hasattr(db_swap, "hidden_bytes")


def test_after_an_interruption_recovery_scans_every_process(world, monkeypatch):
    _interrupted_swap(world, monkeypatch, when="unlink")
    assert json.loads(_ids_path(world).read_text())["released"] is False
    _rollback(world)  # the full scan can speak for the removed files
    _finish(world, sha=_sha(world["backup"]))


@pytest.mark.parametrize("record", [
    {"released": "yes"},  # malformed
    {"released": 1},      # malformed
])
def test_recovery_refuses_a_malformed_release_record(world, monkeypatch, record):
    _interrupted_swap(world, monkeypatch, when="unlink")
    _marker(world).write_text("")
    data = json.loads(_ids_path(world).read_text())
    data.update(record)
    _ids_path(world).write_text(json.dumps(data))
    with pytest.raises(db_swap.SwapRefused, match="not a valid record|bad released"):
        _rollback(world)


def test_finish_puts_the_marker_back_if_its_lease_breaks(world, monkeypatch):
    _swap(world)
    calls = {"n": 0}
    real = db_swap.leases_broken

    def broken_in_finish(fds):
        calls["n"] += 1
        return [str(world["live"])] if calls["n"] >= 2 else real(fds)

    monkeypatch.setattr(db_swap, "leases_broken", broken_in_finish)
    with pytest.raises(db_swap.SwapRefused, match="while finishing; the marker was put back"):
        _finish(world)
    assert _marker(world).exists()


def test_finish_refuses_a_replaced_file(world, monkeypatch):
    _swap(world)
    real = db_swap.integrity_ok

    def check_then_replace(path):
        result = real(path)
        _replace_with_identical_bytes(world["live"])
        return result

    monkeypatch.setattr(db_swap, "integrity_ok", check_then_replace)
    with pytest.raises(db_swap.SwapRefused, match="replaced"):
        _finish(world)
    assert _marker(world).exists()


def test_a_path_only_handle_survives_a_lease_and_zero_links(tmp_path):
    """Why the swap refuses with an unreadable process: on Linux an O_PATH
    descriptor blocks no write lease, and after the file's last name is gone
    (link count 0, lease still intact) it can reopen the inode and read the
    old bytes. Nothing the swap can check from outside that process shows it."""
    import signal

    db = tmp_path / "app.db"
    db.write_bytes(b"original bytes")
    previous = signal.signal(signal.SIGIO, signal.SIG_IGN)
    path_fd = os.open(db, os.O_PATH)
    try:
        with db_swap.exclusive_leases([db]) as fds:  # granted despite the O_PATH handle
            db.unlink()
            assert os.fstat(fds[db]).st_nlink == 0
            assert db_swap.leases_broken(fds) == []
        reopened = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY)
        try:
            assert os.read(reopened, 100) == b"original bytes"
        finally:
            os.close(reopened)
    finally:
        os.close(path_fd)
        signal.signal(signal.SIGIO, previous)
