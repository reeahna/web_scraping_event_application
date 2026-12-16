"""gunicorn settings for production (start.sh passes ``-c python:app.core.gunicorn_conf``).

The app is imported once in the gunicorn master (``preload_app``), and each
worker is a fork of it. A replacement worker is then ready in well under a
second instead of re-importing the app, which takes several seconds on the
Render instance. That keeps a memory restart (app/core/web_memory.py) short
enough that Render's 5-second health check never times out.

Forking copies nothing up front: the worker shares the master's memory until
it writes to it. ``gc.freeze()`` keeps the garbage collector from touching
(and so copying) the objects the master already holds.
"""

from __future__ import annotations

import gc

preload_app = True


def pre_fork(server, worker) -> None:
    gc.freeze()


def post_fork(server, worker) -> None:
    # Never share a database connection across processes. The master should
    # have opened none, but dropping the pool in the child makes sure.
    from app.database import engine

    engine.dispose(close=False)
