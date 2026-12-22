"""Database offline mode (app.core.maintenance): while the offline file
exists the site serves a maintenance page and touches no database, so the
database file can be swapped without a restart."""

import os
from pathlib import Path

import pytest

from app.core import maintenance
from app.services import site_visits


@pytest.fixture
def offline(tmp_path, monkeypatch):
    path = tmp_path / "db-offline"
    monkeypatch.setattr(maintenance, "offline_file", lambda: str(path))
    disposed: list[int] = []
    monkeypatch.setattr(maintenance, "close_database_connections", lambda: disposed.append(1))
    return path, disposed


def test_pages_serve_normally_without_the_file(client, offline):
    path, disposed = offline
    assert client.get("/").status_code == 200
    assert disposed == []


def test_offline_mode_serves_a_maintenance_page_and_closes_connections(client, offline):
    path, disposed = offline
    path.touch()
    for url in ("/", "/admin", "/health/ready", "/api/events"):
        response = client.get(url, follow_redirects=False)
        assert response.status_code == 503, url
        assert response.headers["retry-after"] == "300"
        assert "maintenance" in response.text
    assert len(disposed) == 4


def test_liveness_and_static_files_still_answer_offline(client, offline):
    path, disposed = offline
    path.touch()
    assert client.get("/health/live").status_code == 200
    static_root = Path(__file__).resolve().parents[2] / "frontend" / "static"
    rel = next(static_root.rglob("*.css")).relative_to(static_root)
    assert client.get(f"/static/{rel.as_posix()}").status_code == 200
    assert disposed == []


def test_site_back_once_the_file_is_removed(client, offline):
    path, _ = offline
    path.touch()
    assert client.get("/").status_code == 503
    path.unlink()
    assert client.get("/").status_code == 200


def test_visit_counts_are_not_written_offline(offline, monkeypatch):
    path, _ = offline
    path.touch()
    called: list[int] = []
    monkeypatch.setattr(site_visits, "SessionLocal", lambda: called.append(1), raising=False)
    site_visits.flush()
    assert called == []


def test_empty_setting_turns_offline_mode_off(monkeypatch):
    monkeypatch.setattr(maintenance, "offline_file", lambda: "")
    assert maintenance.database_offline() is False


def test_default_offline_file_is_in_tmp():
    # A restart clears /tmp, so the site never stays offline by accident.
    from app.config import get_settings

    assert get_settings().db_offline_file == "/tmp/bulletin-db-offline"


def test_a_swap_marker_keeps_the_site_offline(client, tmp_path, monkeypatch):
    """The marker next to the database survives a restart (unlike /tmp), so
    a half-finished swap never comes back online by itself."""
    marker = tmp_path / "app.db.swap-in-progress"
    monkeypatch.setattr(maintenance, "offline_file", lambda: str(tmp_path / "no-offline-file"))
    monkeypatch.setattr(maintenance, "swap_marker", lambda database_url=None: str(marker))
    monkeypatch.setattr(maintenance, "close_database_connections", lambda: None)
    assert client.get("/").status_code == 200
    marker.touch()
    assert maintenance.database_offline() is True
    assert client.get("/").status_code == 503


def test_no_new_database_connection_while_offline(offline):
    from app.database import _is_sqlite

    if not _is_sqlite:
        pytest.skip("offline mode guards the SQLite file; PostgreSQL has no file to swap")
    from sqlalchemy.exc import OperationalError

    from app.database import engine

    path, _ = offline
    engine.dispose()
    path.touch()
    with pytest.raises(OperationalError, match="offline for maintenance"):
        engine.connect()
    path.unlink()
    with engine.connect() as con:
        assert con.exec_driver_sql("SELECT 1").scalar() == 1


@pytest.mark.parametrize(("url", "expected"), [
    ("sqlite:////data/app.db", "/data/app.db.swap-in-progress"),
    ("sqlite:///./app.db", "./app.db.swap-in-progress"),
    ("sqlite:///:memory:", ""),
    ("postgresql://u@h/db", ""),
])
def test_swap_marker_sits_next_to_the_database_file(url, expected):
    assert maintenance.swap_marker(url) == expected


def _boot_guard(tmp_path: Path) -> Path:
    """start.sh's migration step, cut out, with alembic replaced by a log line."""
    text = (Path(__file__).resolve().parents[1] / "start.sh").read_text()
    start = text.index('DB_SWAP_MARKER="$(python')
    end = text.index("\nfi\n", start) + len("\nfi\n")
    script = tmp_path / "boot.sh"
    script.write_text("set -euo pipefail\nalembic() { echo migrated >> " + str(tmp_path / "log")
                      + "; }\n" + text[start:end])
    return script


@pytest.mark.parametrize("marker_present", [False, True])
def test_start_sh_skips_migrations_during_a_swap(tmp_path, marker_present):
    import subprocess
    import sys

    db = tmp_path / "app.db"
    if marker_present:
        Path(str(db) + ".swap-in-progress").touch()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db}",
           "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", str(_boot_guard(tmp_path))], env=env, text=True,
                         capture_output=True, cwd=Path(__file__).resolve().parents[1],
                         timeout=60)
    assert out.returncode == 0, out.stderr
    migrated = (tmp_path / "log").exists()
    assert migrated is not marker_present
    assert ("maintenance mode" in out.stdout) is marker_present
