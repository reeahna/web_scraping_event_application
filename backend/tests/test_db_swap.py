"""scripts/db_swap.py: put a verified copy in place of the SQLite database,
refusing unless the site is offline, imports are paused, nothing holds the
file and nothing was written since the backup."""

import hashlib
import importlib.util
import os
import sqlite3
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


def _make_db(path: Path, rows: int) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT)")
    con.executemany("INSERT INTO events (title) VALUES (?)", [(f"e{i}",) for i in range(rows)])
    con.commit()
    con.close()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_proc(root: Path, links: dict[str, list[str]]) -> str:
    """A /proc with one directory per pid whose fd entries link to files."""
    for pid, targets in {"1": [], **links}.items():
        fd_dir = root / pid / "fd"
        fd_dir.mkdir(parents=True)
        for n, target in enumerate(targets):
            os.symlink(target, fd_dir / str(n))
    return str(root)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    data, scratch = tmp_path / "data", tmp_path / "tmp"
    data.mkdir()
    scratch.mkdir()
    target, source = data / "app.db", scratch / "compact.db"
    _make_db(target, 500)
    _make_db(source, 100)
    offline, pause = scratch / "offline", scratch / "pause"
    offline.touch()
    pause.touch()
    settings = get_settings()
    monkeypatch.setattr(settings, "db_offline_file", str(offline))
    monkeypatch.setattr(settings, "scheduler_pause_file", str(pause))
    recorded = db_swap.fingerprint(target)
    proc = _fake_proc(tmp_path / "proc", {"42": ["/dev/null"]})
    return {"target": target, "source": source, "offline": offline, "pause": pause,
            "recorded": recorded, "proc": proc, "tmp": tmp_path}


def _swap(s, **overrides):
    kwargs = {"source": s["source"], "expected_sha": _sha(s["source"]), "target": s["target"],
              "recorded": s["recorded"], "proc_root": s["proc"], **overrides}
    return db_swap.swap(**kwargs)


def _count(db: Path) -> int:
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT count(*) FROM events").fetchone()[0]
    finally:
        con.close()


def test_swap_puts_the_verified_copy_in_place(setup):
    result = _swap(setup)
    assert result["integrity_check"] == "ok"
    assert _count(setup["target"]) == 100
    assert not Path(str(setup["target"]) + ".swap").exists()
    assert not Path(str(setup["target"]) + "-wal").exists()


def test_rollback_skips_the_fingerprint(setup):
    con = sqlite3.connect(setup["target"])
    con.execute("INSERT INTO events (title) VALUES ('late')")
    con.commit()
    con.close()
    assert _swap(setup, recorded=None)["integrity_check"] == "ok"


@pytest.mark.parametrize("missing", ["offline", "pause"])
def test_refuses_without_offline_mode_and_pause(setup, missing):
    setup[missing].unlink()
    with pytest.raises(db_swap.SwapRefused):
        _swap(setup)
    assert _count(setup["target"]) == 500


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_refuses_while_a_process_holds_the_database(setup, suffix):
    proc = _fake_proc(setup["tmp"] / "proc2", {"77": [str(setup["target"]) + suffix]})
    with pytest.raises(db_swap.SwapRefused, match="pid 77"):
        _swap(setup, proc_root=proc)
    assert _count(setup["target"]) == 500


def test_a_deleted_but_open_file_still_counts(setup):
    proc = _fake_proc(setup["tmp"] / "proc2", {"77": [str(setup["target"]) + " (deleted)"]})
    with pytest.raises(db_swap.SwapRefused, match="pid 77"):
        _swap(setup, proc_root=proc)


def test_fails_closed_when_processes_cannot_be_read(setup):
    with pytest.raises(db_swap.SwapRefused, match="cannot list"):
        _swap(setup, proc_root=str(setup["tmp"] / "no-proc"))
    empty = setup["tmp"] / "empty-proc"
    empty.mkdir()
    with pytest.raises(db_swap.SwapRefused, match="no processes"):
        _swap(setup, proc_root=str(empty))


def test_refuses_an_unapproved_copy(setup):
    with pytest.raises(db_swap.SwapRefused, match="not the approved"):
        _swap(setup, expected_sha="0" * 64)
    assert _count(setup["target"]) == 500


def test_refuses_a_corrupt_copy(setup):
    bad = setup["tmp"] / "tmp" / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(db_swap.SwapRefused, match="integrity_check"):
        _swap(setup, source=bad, expected_sha=_sha(bad))
    assert _count(setup["target"]) == 500


def test_refuses_when_the_database_changed_since_the_backup(setup):
    con = sqlite3.connect(setup["target"])
    con.execute("INSERT INTO events (title) VALUES ('written after backup')")
    con.commit()
    con.close()
    with pytest.raises(db_swap.SwapRefused, match="changed since the backup"):
        _swap(setup)
    assert _count(setup["target"]) == 501


def test_refuses_a_source_in_the_target_folder(setup):
    inside = setup["target"].parent / "copy.db"
    inside.write_bytes(setup["source"].read_bytes())
    with pytest.raises(db_swap.SwapRefused, match="target's folder"):
        _swap(setup, source=inside)


def test_refuses_before_deleting_anything_when_space_is_short(setup, monkeypatch):
    import shutil
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage(10**9, 10**9, 0))
    monkeypatch.setattr(db_swap, "SPARE_BYTES", 10**9)
    with pytest.raises(db_swap.SwapRefused, match="nothing was changed"):
        _swap(setup)
    assert _count(setup["target"]) == 500


def test_cli_fingerprint_and_swap(setup, monkeypatch, capsys):
    fp = setup["tmp"] / "tmp" / "fp.json"
    assert db_swap.main(["fingerprint", "--db", str(setup["target"]), "--out", str(fp)]) == 0
    assert db_swap.main(["fingerprint", "--db", str(setup["target"]), "--out", str(fp)]) == 2
    monkeypatch.setattr(db_swap, "open_handles", lambda target, proc_root="/proc": [])
    code = db_swap.main(["swap", "--source", str(setup["source"]), "--sha",
                         _sha(setup["source"]), "--target", str(setup["target"]),
                         "--fingerprint", str(fp)])
    assert code == 0
    assert '"integrity_check": "ok"' in capsys.readouterr().out
    assert _count(setup["target"]) == 100


def _app_like(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        PRAGMA foreign_keys = OFF;
        CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE event_provenance (id INTEGER PRIMARY KEY,
            event_id INTEGER REFERENCES events(id));
        CREATE TABLE saved_events (id INTEGER PRIMARY KEY,
            event_id INTEGER REFERENCES events(id));
    """)
    con.executemany("INSERT INTO events VALUES (?, ?)", [(i, f"e{i}") for i in range(1, 11)])
    # Event i has history rows 10*i .. 10*i+2.
    con.executemany("INSERT INTO event_provenance VALUES (?, ?)",
                    [(10 * i + k, i) for i in range(1, 11) for k in range(3)])
    con.execute("INSERT INTO saved_events VALUES (1, 5)")
    con.commit()
    con.close()


@pytest.fixture
def cleaned(tmp_path):
    before, after, plan = tmp_path / "before.db", tmp_path / "after.db", tmp_path / "plan"
    _app_like(before)
    plan.mkdir()
    (plan / "events.txt").write_text("1\n2\n")
    (plan / "provenance.txt").write_text("31\n41\n")
    con = sqlite3.connect(before)
    con.execute("VACUUM INTO ?", (str(after),))
    con.close()
    con = sqlite3.connect(after)
    con.execute("DELETE FROM event_provenance WHERE event_id IN (1, 2) OR id IN (31, 41)")
    con.execute("DELETE FROM events WHERE id IN (1, 2)")
    con.commit()
    con.close()
    return before, after, plan


def test_compare_accepts_a_cleanup_that_matches_the_plan(cleaned):
    before, after, plan = cleaned
    report = db_swap.compare(before=before, after=after, plan_dir=plan)
    assert report["ok"], report["problems"]
    assert report["events_removed"] == 2
    assert report["rows"]["event_provenance"] == {"before": 30, "after": 22}


def test_compare_catches_an_unplanned_event_deletion(cleaned):
    before, after, plan = cleaned
    con = sqlite3.connect(after)
    con.execute("DELETE FROM event_provenance WHERE event_id = 7")
    con.execute("DELETE FROM events WHERE id = 7")
    con.commit()
    con.close()
    report = db_swap.compare(before=before, after=after, plan_dir=plan)
    assert not report["ok"]
    assert report["events_removed_not_in_plan"] == 1
    assert report["provenance_removed_not_in_plan"] == 0


def test_compare_catches_an_unplanned_provenance_deletion(cleaned):
    before, after, plan = cleaned
    con = sqlite3.connect(after)
    con.execute("DELETE FROM event_provenance WHERE id = 90")
    con.commit()
    con.close()
    assert db_swap.compare(before=before, after=after, plan_dir=plan)[
        "provenance_removed_not_in_plan"] == 1


def test_compare_catches_orphans_and_changes_to_other_tables(cleaned):
    before, after, plan = cleaned
    con = sqlite3.connect(after)
    con.execute("UPDATE saved_events SET event_id = 1")
    con.execute("INSERT INTO saved_events VALUES (2, 3)")
    con.commit()
    con.close()
    report = db_swap.compare(before=before, after=after, plan_dir=plan)
    assert not report["ok"]
    assert report["foreign_key_problems_new"] == 1
    assert any("saved_events" in p for p in report["problems"])


def test_compare_cli_exit_codes(cleaned, capsys):
    before, after, plan = cleaned
    args = ["compare", "--before", str(before), "--after", str(after), "--plan", str(plan)]
    assert db_swap.main(args) == 0
    bad = after.parent / "bad.db"
    bad.write_bytes(b"x" * 4096)
    assert db_swap.main(["compare", "--before", str(before), "--after", str(bad),
                         "--plan", str(plan)]) == 3


def test_rollback_needs_only_the_room_the_original_had(setup, monkeypatch):
    """The original filled the disk before, so putting it back must not
    demand spare room on top; a forward swap still does."""
    import shutil
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    size = setup["source"].stat().st_size
    old = sum(p.stat().st_size for p in setup["target"].parent.iterdir())
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage(10**9, 10**9, size - old + 1))
    with pytest.raises(db_swap.SwapRefused, match="nothing was changed"):
        _swap(setup)
    assert _swap(setup, recorded=None, spare=0)["integrity_check"] == "ok"
