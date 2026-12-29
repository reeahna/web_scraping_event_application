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
    _sql,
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
    if "report" not in overrides:
        overrides["report"] = _compare(w)
    kwargs = {"source": w["compact"], "expected_sha": _sha(w["compact"]), "target": w["live"],
              "proc_root": w["proc"], "lock_path": w["lock"], **overrides}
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
    assert state["mode"] == "overwrite" and state["phase"] == "written"
    assert len(_marker(world).read_bytes()) == db_overwrite.MARKER_BYTES
    assert json.loads(_ids_path(world).read_text())["mode"] == "overwrite"
    _done(world)
    assert not _marker(world).exists() and not _ids_path(world).exists()
    assert _count(world["live"]) == 8


_UID_MAP = "         0          0 4294967295\n"


def _isolated(w, **status):
    """pid 11 as a process the kernel would refuse any open of the database:
    an unprivileged user that cannot gain privileges, and files mode 600."""
    proc = Path(w["proc"])
    other = 4242 if os.stat(w["live"]).st_uid != 4242 else 4243
    fields = {"Uid": "\t".join([str(other)] * 4), "CapEff": "0000000000000000",
              "CapPrm": "0000000000000000", "CapAmb": "0000000000000000",
              "NoNewPrivs": "1", **status}
    (proc / "11" / "status").write_text("".join(f"{k}:\t{v}\n" for k, v in fields.items()))
    (proc / "11" / "uid_map").write_text(_UID_MAP)
    (proc / "self" / "uid_map").write_text(_UID_MAP)
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(w["live"]) + suffix)
        if path.exists():
            path.chmod(0o600)
    return w


def test_runs_with_the_approved_unreadable_process(opaque):
    """The exception db_swap refuses is fine here: nothing is removed, and the
    process provably cannot open the database's files at all."""
    _isolated(opaque)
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

    def write_then_someone_opens(fd, source, check):
        result = real(fd, source, lambda: None)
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
    def half_then_full(fd, source, check):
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
    with pytest.raises(db_swap.SwapRefused, match="no valid record"):
        _back(world)
    with pytest.raises(db_swap.SwapRefused, match="no valid record"):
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
    with pytest.raises(db_swap.SwapRefused, match="no valid record"):
        _back(world)
    with pytest.raises(db_swap.SwapRefused, match="no valid record"):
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


def test_refuses_unless_the_backup_fits_back(world, monkeypatch):
    """Before changing anything there must be room to write the backup back,
    and a rollback refuses too if it no longer fits."""
    sha = _sha(world["live"])
    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_room", lambda target, files: world["backup"].stat().st_size - 1)
        with pytest.raises(db_swap.SwapRefused, match="do not fit"):
            _over(world)
    assert not _marker(world).exists() and _sha(world["live"]) == sha
    _over(world)
    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_room", lambda target, files: 0)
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


# --- review 6549789480: bounded lease breaks, bound records, durable markers -----------


class SwapCrash(BaseException):
    pass


def test_a_forced_lease_expiry_during_a_stalled_write_stops_it(world, monkeypatch):
    """The kernel takes a lease away after lease-break-time even if its
    holder ignores the break. The write checks its leases before every
    chunk, so a stalled write that lost its lease stops at the next one."""
    setting = Path("/proc/sys/fs/lease-break-time")
    try:
        old = setting.read_text()
        setting.write_text("1")
    except OSError:
        pytest.skip("cannot shorten the lease break time here")
    real = db_overwrite._write_over
    seen = {}

    def stalled(fd, source, check):
        check()
        seen["proc"] = subprocess.Popen(
            [sys.executable, "-c", "import os, sys, time; os.open(sys.argv[1], os.O_RDONLY); "
             "print('opened', flush=True); time.sleep(30)", str(world["live"])],
            stdout=subprocess.PIPE, text=True)
        seen["opened"] = seen["proc"].stdout.readline().strip()  # only once the lease is gone
        return real(fd, source, check)

    try:
        with monkeypatch.context() as m:
            m.setattr(db_overwrite, "_write_over", stalled)
            with pytest.raises(db_swap.SwapFailed, match="opened the database during the write"):
                _over(world)
    finally:
        setting.write_text(old)
        if "proc" in seen:
            seen["proc"].kill()
            seen["proc"].wait()
    assert seen["opened"] == "opened"
    assert _sha(world["live"]) != _sha(world["compact"])  # not a single chunk after the break
    assert _marker(world).exists()
    _back(world)
    _done(world, sha=_sha(world["backup"]))


def test_a_side_file_appearing_during_the_write_fails_it(world, monkeypatch):
    real = db_overwrite._write_over

    def journal_appears(fd, source, check):
        Path(str(world["live"]) + "-journal").write_bytes(b"")
        return real(fd, source, check)

    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_write_over", journal_appears)
        with pytest.raises(db_swap.SwapFailed, match="-journal appeared"):
            _over(world)
    assert _marker(world).exists()


def _crash_mid_write(world, monkeypatch):
    def half_then_crash(fd, source, check):
        os.pwrite(fd, b"\0" * 4096, 0)
        raise SwapCrash("killed during the write")

    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_write_over", half_then_crash)
        with pytest.raises(SwapCrash):
            _over(world)
    assert _marker(world).exists()


def test_after_a_crash_the_marker_alone_is_enough(world, monkeypatch):
    _crash_mid_write(world, monkeypatch)
    _ids_path(world).unlink()  # a restart cleared /tmp
    state = db_overwrite._unseal(_marker(world).read_text())
    assert state["phase"] == "writing" and state["backup_sha256"] == _sha(world["backup"])
    _back(world)
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_after_a_crash_a_torn_marker_falls_back_to_tmp(world, monkeypatch):
    _crash_mid_write(world, monkeypatch)
    data = _marker(world).read_bytes()
    _marker(world).write_bytes(data[: len(data) // 3])  # a torn write
    assert db_overwrite._unseal(_marker(world).read_text()) is None
    _back(world)
    _done(world, sha=_sha(world["backup"]))


def test_a_torn_marker_and_no_tmp_record_refuses(world, monkeypatch):
    _crash_mid_write(world, monkeypatch)
    _marker(world).write_bytes(_marker(world).read_bytes()[:100])
    _ids_path(world).unlink()
    with pytest.raises(db_swap.SwapRefused, match="no valid record"):
        _back(world)
    assert _marker(world).exists()


def test_an_interrupted_rollback_can_be_run_again(world, monkeypatch):
    _crash_mid_write(world, monkeypatch)

    def crash(fd, source, check):
        os.pwrite(fd, b"\0" * 4096, 0)
        raise SwapCrash("killed during the rollback")

    with monkeypatch.context() as m:
        m.setattr(db_overwrite, "_write_over", crash)
        with pytest.raises(SwapCrash):
            _back(world)
    state = db_overwrite._unseal(_marker(world).read_text())
    assert state["rollback"] is True and state["phase"] == "writing"
    with pytest.raises(db_swap.SwapRefused, match="did not complete"):
        _done(world, sha=_sha(world["backup"]))
    _back(world)
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_rollback_after_a_completed_shrink(world):
    _over(world)
    _back(world)
    assert _sha(world["live"]) == _sha(world["backup"])
    with pytest.raises(db_swap.SwapRefused, match="the last write put"):
        _done(world)  # the compacted copy is no longer what was written last
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10


def test_rollback_only_with_the_recorded_backup(world, tmp_path):
    _over(world)
    other = tmp_path / "other.db"
    shutil.copyfile(world["compact"], other)
    with pytest.raises(db_swap.SwapRefused, match="recorded the backup"):
        _back(world, source=other, expected_sha=_sha(other))
    assert _sha(world["live"]) == _sha(world["compact"])


def test_rollback_needs_this_tools_marker(world):
    with pytest.raises(db_swap.SwapRefused, match="no overwrite to roll back"):
        _back(world)
    assert not _marker(world).exists()


def test_rollback_refuses_a_replaced_file(world):
    _over(world)
    copy = world["live"].with_name("copy")
    copy.write_bytes(world["live"].read_bytes())
    os.replace(copy, world["live"])
    with pytest.raises(db_swap.SwapRefused, match="not the file that was written over"):
        _back(world)


def test_the_forward_write_needs_its_backup(world):
    world["backup"].rename(world["backup"].with_name("moved.db"))
    with pytest.raises(db_swap.SwapRefused, match="a rollback would have nothing"):
        _over(world, report=_compare_with_moved_backup(world))
    assert not _marker(world).exists()


def _compare_with_moved_backup(w):
    moved = w["backup"].with_name("moved.db")
    report = db_swap.compare(before=moved, after=w["compact"], plan_dir=w["plan"],
                             confirm=w["confirm"])
    report["before"] = str(w["backup"])  # names the backup's old place
    return report


def test_finish_checks_its_conditions_under_the_lock(world):
    """The tool, file and digest checks run inside the swap lock: with the
    lock held elsewhere, finish refuses on the lock, before reading them."""
    _over(world)
    Path(world["lock"]).write_text("1\n")
    try:
        with pytest.raises(db_swap.SwapRefused, match="another swap is running"):
            _done(world, sha="0" * 64)
    finally:
        Path(world["lock"]).unlink()
    _done(world)


# --- review 6549898217: the unreadable process must be unable to open the files -------


@pytest.mark.parametrize(("change", "expected"), [
    ({"CapEff": "0000000000000400"}, "holds capabilities"),
    ({"CapPrm": "0000000000000002"}, "holds capabilities"),
    ({"NoNewPrivs": "0"}, "could gain privileges"),
    ({"Uid": "OWNER"}, "owns"),
])
def test_refuses_an_unreadable_process_that_could_open_the_files(opaque, change, expected):
    if change.get("Uid") == "OWNER":  # the files' owner, whoever runs the tests
        change = {"Uid": "\t".join([str(os.stat(opaque["live"]).st_uid)] * 4)}
    _isolated(opaque, **change)
    sha = _sha(opaque["live"])
    with pytest.raises(db_swap.SwapRefused, match=expected):
        _over(opaque, allow_opaque=("11", STARTED))
    assert not _marker(opaque).exists() and _sha(opaque["live"]) == sha


def test_refuses_files_open_to_others(opaque):
    _isolated(opaque)
    opaque["live"].chmod(0o644)
    with pytest.raises(db_swap.SwapRefused, match="open to group or others .*chmod 600"):
        _over(opaque, allow_opaque=("11", STARTED))
    assert not _marker(opaque).exists()


def test_refuses_another_user_namespace_or_unreadable_status(opaque):
    _isolated(opaque)
    (Path(opaque["proc"]) / "11" / "uid_map").write_text("0 100000 65536\n")
    with pytest.raises(db_swap.SwapRefused, match="another user namespace"):
        _over(opaque, allow_opaque=("11", STARTED))
    (Path(opaque["proc"]) / "11" / "status").unlink()
    with pytest.raises(db_swap.SwapRefused, match="cannot read the user and capabilities"):
        _over(opaque, allow_opaque=("11", STARTED))


def test_finish_rechecks_that_the_process_cannot_open_the_files(opaque):
    _isolated(opaque)
    _over(opaque, allow_opaque=("11", STARTED))
    opaque["live"].chmod(0o644)
    with pytest.raises(db_swap.SwapRefused, match="open to group or others"):
        _done(opaque, allow_opaque=("11", STARTED))
    assert _marker(opaque).exists()


def test_a_real_unprivileged_process_cannot_reopen_a_mode_600_file(tmp_path):
    """The kernel side of the argument: a path-only handle held by a process
    with no capabilities and another user id cannot be reopened on a mode 600
    file, so it cannot read a partly written database."""
    if os.geteuid() != 0:
        pytest.skip("needs root to switch user")
    db = tmp_path / "app.db"
    db.write_bytes(b"secret")
    db.chmod(0o600)
    tmp_path.chmod(0o755)
    code = ("import os, sys; fd = os.open(sys.argv[1], os.O_PATH); os.setgroups([]); "
            "os.setgid(1000); os.setuid(1000)\n"
            "try:\n os.open(f'/proc/self/fd/{fd}', os.O_RDONLY); print('opened')\n"
            "except PermissionError: print('refused')")
    out = subprocess.run([sys.executable, "-c", code, str(db)], capture_output=True, text=True)
    assert out.stdout.strip() == "refused", out.stderr


# --- review 6549898217: finish from the checksummed record; the rollback reserve ------


def test_finish_with_a_torn_marker_and_a_valid_tmp_record(world):
    _over(world)
    data = _marker(world).read_bytes()
    _marker(world).write_bytes(data[:300])
    _done(world)
    assert not _marker(world).exists()


def test_finish_with_a_valid_marker_after_tmp_is_lost(world):
    _over(world)
    _ids_path(world).unlink()
    _done(world)
    assert not _marker(world).exists()


def test_an_interrupted_finish_after_tmp_loss_puts_back_a_sealed_marker(world, monkeypatch):
    _over(world)
    _ids_path(world).unlink()
    calls = {"n": 0}
    real = db_swap.leases_broken

    def broken_in_finish(fds):
        calls["n"] += 1
        return [str(world["live"])] if calls["n"] >= 2 else real(fds)

    with monkeypatch.context() as m:
        m.setattr(db_swap, "leases_broken", broken_in_finish)
        with pytest.raises(db_swap.SwapRefused, match="the marker was put back"):
            _done(world)
    state = db_overwrite._unseal(_marker(world).read_text())
    assert state["phase"] == "written" and state["finish_interrupted"] is True
    _ids_path(world).unlink(missing_ok=True)
    _done(world)  # the sealed marker alone is enough
    assert not _marker(world).exists()


def _bigger(w):
    """A live database (and backup) well above the cleaned copy's size."""
    _sql(w["live"], "UPDATE event_provenance SET payload = hex(randomblob(500000)) "
         "WHERE event_id IN (1, 2)")
    shutil.copyfile(w["live"], w["backup"])
    w["compact"].unlink()
    _clean(w["backup"], w["compact"])
    assert w["backup"].stat().st_size > 2 * w["compact"].stat().st_size


def test_the_room_for_a_rollback_stays_reserved_until_finish(world, monkeypatch):
    _bigger(world)
    _over(world)
    reserve = Path(str(world["live"]) + db_overwrite.RESERVE_SUFFIX)
    held = reserve.stat().st_blocks * 512
    assert held >= world["backup"].stat().st_size - world["live"].stat().st_blocks * 512
    real = os.statvfs

    class Full:  # everything else on the disk was taken meanwhile
        def __init__(self, path):
            self.f_frsize, self.f_bavail = real(path).f_frsize, 0

    with monkeypatch.context() as m:
        m.setattr(db_overwrite.os, "statvfs", Full)
        _back(world)
    assert _sha(world["live"]) == _sha(world["backup"])
    assert reserve.exists() and reserve.stat().st_size == 0  # cut, not removed
    _done(world, sha=_sha(world["backup"]))
    assert not reserve.exists()


def test_finish_frees_the_reserve(world):
    _bigger(world)
    _over(world)
    reserve = Path(str(world["live"]) + db_overwrite.RESERVE_SUFFIX)
    assert reserve.exists()
    _done(world)
    assert not reserve.exists() and _count(world["live"]) == 8


def test_a_left_reserve_blocks_a_new_overwrite(world):
    Path(str(world["live"]) + db_overwrite.RESERVE_SUFFIX).write_bytes(b"")
    with pytest.raises(db_swap.SwapRefused, match="rollback-reserve exists"):
        _over(world)


def test_rollback_from_a_reuploaded_backup_after_tmp_is_lost(world, monkeypatch, tmp_path):
    """After a restart /tmp is empty: the backup comes back from the
    off-server copy, and the marker's record checks it by sha256."""
    off_server = tmp_path / "off-server.db"
    shutil.copyfile(world["backup"], off_server)
    _crash_mid_write(world, monkeypatch)
    _ids_path(world).unlink()
    world["backup"].unlink()
    shutil.copyfile(off_server, world["backup"])  # uploaded again over SSH
    _back(world)
    _done(world, sha=_sha(world["backup"]))
    assert _count(world["live"]) == 10
