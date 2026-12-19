"""Database offline mode (app.core.maintenance): while the offline file
exists the site serves a maintenance page and touches no database, so the
database file can be swapped without a restart."""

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
