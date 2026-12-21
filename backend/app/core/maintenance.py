"""Database offline mode, for swapping the SQLite file without a restart.

While ``settings.db_offline_file`` exists (default
``/tmp/bulletin-db-offline``), the web app answers every request with a short
"down for maintenance" page and touches no database, except the liveness check
Render uses (``/health/live``) and static files, which need none. Each such
request also closes the connection pool, so once in-flight requests finish no
process in the web server holds the database open. The scheduler treats the
file as a pause too. ``scripts/db_swap.py`` then replaces the database file and
the file's removal brings the site back, opening the new database.

A restart is not used because it clears ``/tmp``, where the backup and the
compacted copy live. See docs/disk-recovery.md.

While a swap is in progress, and until the operator confirms the result with
``db_swap.py finish``, a marker sits next to the database file on the
persistent disk (``app.db.swap-in-progress``). It survives a restart, so a
restart mid-swap cannot bring the site up on a missing or half-copied file:
offline mode stays on, ``start.sh`` skips migrations (which would otherwise
create a new, empty database) and the scheduler, and no process in the app can
open a database connection (see ``refuse_while_offline`` in app.database).
"""

from __future__ import annotations

import contextlib
import os

from starlette.responses import HTMLResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_ALWAYS_SERVED = ("/health/live", "/static/")

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Bulletin: back shortly</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body><main><h1>Back in a few minutes</h1>
<p>Bulletin is down briefly for maintenance. Please try again shortly.</p>
</main></body></html>"""


SWAP_MARKER_SUFFIX = ".swap-in-progress"


def offline_file() -> str:
    from app.config import get_settings

    return get_settings().db_offline_file


def sqlite_file(database_url: str | None = None) -> str:
    """The database file of a SQLite URL, or "" for anything else."""
    if database_url is None:
        from app.config import get_settings

        database_url = get_settings().database_url
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return ""
    path = database_url[len(prefix):].split("?", 1)[0]
    return "" if not path or path == ":memory:" else path


def swap_marker(database_url: str | None = None) -> str:
    """The lasting marker of a swap in progress, next to the database file."""
    path = sqlite_file(database_url)
    return path + SWAP_MARKER_SUFFIX if path else ""


def database_offline(database_url: str | None = None) -> bool:
    return any(
        path and os.path.exists(path) for path in (offline_file(), swap_marker(database_url))
    )


def barrier_file() -> str:
    from app.config import get_settings

    return get_settings().db_barrier_file


def acquire_shared_barrier() -> int | None:
    """A shared lock on the barrier file, held by one database connection
    for its whole life (released by closing the returned descriptor). It
    cannot be taken while a swap holds the lock exclusively, and a swap
    cannot start while any connection holds it."""
    import fcntl
    import sqlite3

    path = barrier_file()
    if not path:
        return None
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise sqlite3.OperationalError("database offline for maintenance (swap running)") from exc
    return fd


@contextlib.contextmanager
def operator_barrier():
    """For the operator's own tools that open database files directly
    (scripts/db_backup.py, wal_check.py, db_swap.py digest and compare): the
    same shared lock app connections hold, for the tool's whole run. A tool
    cannot run while a swap holds the lock, and a swap cannot start while a
    tool runs. Unlike app connections they do not refuse in offline mode, so
    the swapped-in file can be verified before db_swap.py finish."""
    import sqlite3

    try:
        fd = acquire_shared_barrier()
    except sqlite3.OperationalError as exc:
        raise SystemExit(f"refused: a database swap is running ({exc}); retry after it") from exc
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def refuse_while_offline(database_url: str | None = None) -> None:
    """Raise instead of opening a database connection in offline mode."""
    if database_offline(database_url):
        import sqlite3

        raise sqlite3.OperationalError("database offline for maintenance")


def close_database_connections() -> None:
    from app.database import engine

    engine.dispose()


class DatabaseOfflineMiddleware:
    """Outermost middleware: in offline mode nothing inside it runs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not database_offline():
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == _ALWAYS_SERVED[0] or path.startswith(_ALWAYS_SERVED[1]):
            await self.app(scope, receive, send)
            return
        close_database_connections()
        response = HTMLResponse(_PAGE, status_code=503, headers={"Retry-After": "300"})
        await response(scope, receive, send)
