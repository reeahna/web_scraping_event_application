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
"""

from __future__ import annotations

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


def offline_file() -> str:
    from app.config import get_settings

    return get_settings().db_offline_file


def database_offline() -> bool:
    path = offline_file()
    return bool(path) and os.path.exists(path)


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
