from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()
_is_sqlite = settings.database_url.startswith("sqlite")

# How long a SQLite connection waits for another one's write to finish before
# giving up with "database is locked" (seconds).
SQLITE_BUSY_TIMEOUT_SECONDS = 30

connect_args = (
    {"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_SECONDS}
    if _is_sqlite
    else {}
)
engine = create_engine(settings.database_url, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def install_connection_barrier(target_engine, database_url: str) -> None:
    """Database offline mode (app.core.maintenance) for one SQLite engine.

    Every connection holds a shared lock on the barrier file from before its
    offline check until the file is closed. A database swap holds that lock
    exclusively, so no connection can be opening, or open, while the file is
    replaced, and one that checks after the swap sees its marker and refuses.
    Used for the app's engine and for the migrations' own engine
    (migrations/env.py)."""
    import os

    from app.core.maintenance import acquire_shared_barrier, refuse_while_offline

    key = "bulletin_barrier_fd"
    detached: dict[int, int] = {}

    @event.listens_for(target_engine, "do_connect")
    def _connect_behind_barrier(dialect, conn_rec, cargs, cparams):
        fd = acquire_shared_barrier()
        try:
            refuse_while_offline(database_url)
            connection = dialect.connect(*cargs, **cparams)
        except BaseException:
            if fd is not None:
                os.close(fd)
            raise
        if fd is not None:
            stale = conn_rec.info.pop(key, None)
            if stale is not None:
                os.close(stale)
            conn_rec.info[key] = fd
        return connection

    # SQLAlchemy fires these just before it closes the DBAPI connection, so
    # close it here first (closing twice is harmless): the lock is released
    # only once the file is really closed.
    @event.listens_for(target_engine, "close")
    def _release_barrier(dbapi_connection, conn_rec) -> None:
        fd = conn_rec.info.pop(key, None)
        if fd is not None:
            try:
                dbapi_connection.close()
            finally:
                os.close(fd)

    @event.listens_for(target_engine, "detach")
    def _keep_barrier_with_detached(dbapi_connection, conn_rec) -> None:
        fd = conn_rec.info.pop(key, None)
        if fd is not None:
            detached[id(dbapi_connection)] = fd

    @event.listens_for(target_engine, "close_detached")
    def _release_detached_barrier(dbapi_connection) -> None:
        fd = detached.pop(id(dbapi_connection), None)
        if fd is not None:
            try:
                dbapi_connection.close()
            finally:
                os.close(fd)


if _is_sqlite:
    install_connection_barrier(engine, settings.database_url)

    @event.listens_for(engine, "connect")
    def _configure_sqlite_connection(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        # SQLite ignores FK constraints unless explicitly enabled per-connection.
        cursor.execute("PRAGMA foreign_keys=ON")
        # Write-ahead logging lets pages keep reading while the scheduler is
        # writing (scrapes, imports, sweeps). In the default journal mode a long
        # write blocks every reader, and pages failed with "database is locked".
        # The setting is stored in the database file, so this is a no-op after
        # the first connection. An in-memory database answers "memory" instead.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
        # In WAL mode, NORMAL syncs the disk at each checkpoint rather than on
        # every commit, which makes writes (imports above all) much cheaper.
        # It is SQLite's recommended setting for WAL: the database can't be
        # corrupted, and a crashed or killed process (an out-of-memory restart)
        # loses nothing. Only a power cut or an OS crash could undo the last
        # moments of commits, which the next scheduled import would redo.
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
