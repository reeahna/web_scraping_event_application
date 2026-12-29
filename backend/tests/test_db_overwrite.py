# ruff: noqa: F811 (the shared fixtures are imported, then named as test arguments)
"""scripts/db_overwrite.py: put a verified copy in place by writing it over the
live database file, never removing it."""

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_db_swap import (  # noqa: F401 (fixtures)
    STARTED,
    _clean,
    _compare,
    _count,
    _hidden_holder,
    _ids_path,
    _marker,
    _sha,
    _swap,
    db_swap,
    opaque,
    world,
)

_SPEC = importlib.util.spec_from_file_location(
    "db_overwrite", Path(__file__).resolve().parents[1] / "scripts" / "db_overwrite.py"
)
db_overwrite = importlib.util.module_from_spec(_SPEC)
sys.modules["db_overwrite"] = db_overwrite
_SPEC.loader.exec_module(db_overwrite)
assert db_overwrite.db_swap is db_swap  # one module, so the fixtures' patches apply


def _over(w, **overrides):
    kwargs = {"source": w["compact"], "expected_sha": _sha(w["compact"]), "target": w["live"],
              "report": _compare(w), "proc_root": w["proc"], "lock_path": w["lock"],
              **overrides}
    return db_overwrite.overwrite(**kwargs)


def _back(w, **overrides):
    kwargs = {"source": w["backup"], "expected_sha": _sha(w["backup"]), "target": w["live"],
              "report": None, "rollback": True, "proc_root": w["proc"], "lock_path": w["lock"],
              **overrides}
    return db_overwrite.overwrite(**kwargs)


def _done(w, sha=None, **overrides):
    return db_overwrite.finish(target=w["live"], expected_sha=sha or _sha(w["compact"]),
                               proc_root=w["proc"], lock_path=w["lock"], **overrides)


def _inode(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


def test_writes_the_copy_into_the_same_file_and_shrinks_it(world):
    before = _inode(world["live"])
    big = world["live"].stat().st_size
    result = _over(world)
    assert _inode(world["live"]) == before  # nothing removed or replaced
    assert world["live"].stat().st_size == world["compact"].stat().st_size <= big
    assert _sha(world["live"]) == _sha(world["compact"])
    assert result["bytes"] == world["compact"].stat().st_size
    state = json.loads(_marker(world).read_text())
    assert state["mode"] == "overwrite" and state["written"] is True
    assert json.loads(_ids_path(world).read_text())["mode"] == "overwrite"
    _done(world)
    assert not _marker(world).exists() and not _ids_path(world).exists()
    assert _count(world["live"]) == 8


def test_runs_with_the_approved_unreadable_process(opaque):
    """The exception db_swap refuses is fine here: nothing is removed, so no
    reference the process might hold can reach an old file."""
    with pytest.raises(db_swap.SwapRefused, match="process 11"):
        _over(opaque)
    assert not _marker(opaque).exists()
    _over(opaque, allow_opaque=("11", STARTED))
    with pytest.raises(db_swap.SwapRefused, match="process 11"):
        _done(opaque)
    _done(opaque, allow_opaque=("11", STARTED))
    assert _count(opaque["live"]) == 8


@pytest.mark.parametrize("how", ["open", "mmap"])
def test_a_holder_no_scan_can_see_stops_it_before_anything_changes(world, how):
    sha = _sha(world["live"])
    holder = _hidden_holder(world["live"], how)
    try:
        with pytest.raises(db_swap.SwapRefused, match="refused an exclusive lease"):
            _over(world)
    finally:
        holder.kill()
        holder.wait()
    assert not _marker(world).exists() and _sha(world["live"]) == sha


def test_a_path_only_handle_sees_the_new_file_not_an_old_one(world):
    """An O_PATH reference blocks no lease and so does not stop the overwrite,
    but the inode it names is the live file itself: reopened afterwards it
    reads the approved copy. There is no old file for it to reach."""
    code = ("import os, sys; fd = os.open(sys.argv[1], os.O_PATH); print('ready', flush=True); "
            "sys.stdin.readline(); r = os.open(f'/proc/self/fd/{fd}', os.O_RDONLY); "
            "data = b''\n"
            "while chunk := os.read(r, 1 << 20): data += chunk\n"
            "import hashlib; print(hashlib.sha256(data).hexdigest(), flush=True)")
    holder = subprocess.Popen([sys.executable, "-c", code, str(world["live"])],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        _over(world)
        holder.stdin.write("go\n")
        holder.stdin.flush()
        assert holder.stdout.readline().strip() == _sha(world["compact"])
    finally:
        holder.kill()
        holder.wait()


def test_an_open_during_the_write_fails_it_and_rollback_restores(world, monkeypatch):
    real = db_overwrite._write_over
    started = {}

    def write_then_someone_opens(fd, source):
        result = real(fd, source)
        started["proc"] = subprocess.Popen(
            [sys.executable, "-c", "import os, sys, time; os.open(sys.argv[1], os.O_RDONLY); "
             "time.sleep(30)", str(world["live"])])
        deadline = time.monotonic() + 10
        while not db_swap.leases_broken({world["live"]: fd}) and time.monotonic() < deadline:
            time.sleep(0.05)
        return result

    try:
        with monkeypatch.context() as m:
            m.setattr(db_overwrite, "_write_over", write_then_someone_opens)
            with pytest.raises(db_swap.SwapFailed, match="lease broken on .*app.db"):
                _over(world)
    finally:
        started["proc"].kill()
        started["proc"].wait()
    assert _marker(world).exists()  # the site stays offline
    _back(world)
    assert _sha(world["live"]) == _sha(world["backup"])
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_a_failed_write_keeps_the_site_offline_and_rolls_back(world, monkeypatch):
    def half_then_full(fd, source):
        os.pwrite(fd, b"\0" * 4096, 0)  # the header is gone: the file is unreadable
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_write_over", half_then_full)
        with pytest.raises(db_swap.SwapFailed, match="No space left"):
            _over(world)
    assert _marker(world).exists()
    with pytest.raises(db_swap.SwapRefused, match="was not finished"):
        _over(world)  # forward again is refused while the marker is there
    with pytest.raises(db_swap.SwapRefused):
        _done(world)  # the file is not the approved copy
    _back(world)
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_the_old_wal_is_emptied_so_its_frames_are_never_replayed(world):
    """Writes still in the WAL are part of the live database (and the backup),
    but not of the new file: the overwrite empties the WAL before writing."""
    con = sqlite3.connect(world["live"], isolation_level=None)
    con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("INSERT INTO notes VALUES ('only in the wal')")
    con.close()
    wal = Path(str(world["live"]) + "-wal")
    assert wal.stat().st_size > 0
    world["backup"].unlink()
    src = sqlite3.connect(world["live"])
    src.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    dest = sqlite3.connect(world["backup"])
    src.backup(dest)
    dest.close()
    src.close()
    _clean(world["backup"], world["compact"].with_name("again.db"))
    shutil.move(world["compact"].with_name("again.db"), world["compact"])
    assert wal.stat().st_size > 0  # still there when the overwrite starts
    _over(world)
    assert wal.stat().st_size == 0
    _done(world)
    assert _count(world["live"]) == 8
    assert _count(world["live"], "notes") == 3  # the WAL row came through the backup


def test_refuses_when_the_live_database_changed_since_the_backup(world):
    sha = _sha(world["live"])
    report = _compare(world)
    con = sqlite3.connect(world["live"])
    con.execute("INSERT INTO notes VALUES ('late')")
    con.commit()
    con.close()
    sha = _sha(world["live"])
    with pytest.raises(db_swap.SwapRefused, match="differs from the backup"):
        _over(world, report=report)
    assert not _marker(world).exists() and _sha(world["live"]) == sha


def test_never_writes_over_a_swap_left_unfinished(world):
    _swap(world)  # db_swap's own marker, for a file it linked in
    with pytest.raises(db_swap.SwapRefused, match="not left by this tool"):
        _back(world)
    with pytest.raises(db_swap.SwapRefused, match="not left by this tool"):
        _done(world)


def test_an_empty_marker_is_read_from_the_tmp_record(world):
    _over(world)
    _marker(world).write_text("")  # as on a full disk
    _done(world)  # the /tmp record says which tool left it
    assert not _marker(world).exists()


def test_refuses_with_an_empty_marker_and_no_record(world):
    _over(world)
    _marker(world).write_text("")
    _ids_path(world).unlink()  # as after a restart cleared /tmp
    with pytest.raises(db_swap.SwapRefused, match="not left by this tool"):
        _back(world)
    with pytest.raises(db_swap.SwapRefused, match="not left by this tool"):
        _done(world)


def test_finish_refuses_a_replaced_file(world):
    _over(world)
    data = world["live"].read_bytes()
    copy = world["live"].with_name("copy")
    copy.write_bytes(data)
    os.replace(copy, world["live"])
    with pytest.raises(db_swap.SwapRefused, match="not the file that was written over"):
        _done(world)
    assert _marker(world).exists()


def test_rollback_refuses_when_the_original_does_not_fit(world, monkeypatch):
    _over(world)
    real = os.statvfs

    class Full:
        def __init__(self, path):
            st = real(path)
            self.f_frsize, self.f_bavail = st.f_frsize, 0

    con = sqlite3.connect(world["backup"])  # an original much bigger than the copy
    con.execute("INSERT INTO notes VALUES (?)", ("x" * (4 << 20),))
    con.commit()
    con.close()
    monkeypatch.setattr(db_overwrite.os, "statvfs", Full)
    with pytest.raises(db_swap.SwapRefused, match="do not fit"):
        _back(world)
    assert _sha(world["live"]) == _sha(world["compact"])


def test_refuses_without_offline_mode_or_pause(world):
    world["offline"].unlink()
    with pytest.raises(db_swap.SwapRefused, match="offline mode is off"):
        _over(world)
    assert not _marker(world).exists()


def test_cli(world, monkeypatch, capsys):
    out = world["tmp"] / "tmp" / "compare.json"
    out.write_text(json.dumps(_compare(world)))
    monkeypatch.setattr(db_swap, "SWAP_LOCK_FILE", world["lock"])
    monkeypatch.setattr(db_swap, "open_handles", lambda *a, **k: [])
    assert db_overwrite.main(["overwrite", "--source", str(world["compact"]),
                              "--sha", _sha(world["compact"]), "--target", str(world["live"]),
                              "--report", str(out)]) == 0
    assert db_overwrite.main(["finish", "--target", str(world["live"]),
                              "--sha", _sha(world["compact"])]) == 0
    assert db_overwrite.main(["finish", "--target", str(world["live"]),
                              "--sha", "x"]) == 2
    with pytest.raises(SystemExit):
        db_overwrite.main(["overwrite", "--source", str(world["backup"]), "--sha", "x",
                           "--target", str(world["live"])])  # neither report nor rollback
    assert "REFUSED" in capsys.readouterr().out
