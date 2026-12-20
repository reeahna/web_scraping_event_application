#!/usr/bin/env bash
# Container entrypoint: run migrations, then the web server (primary) with the
# scheduler supervised alongside it. Both share the one SQLite database on the
# persistent disk.
set -euo pipefail

# A database swap in progress (scripts/db_swap.py, docs/disk-recovery.md)
# leaves a marker next to the database file until the operator confirms the
# result. While it exists: no migrations (on a missing file they would create
# a new, empty database), no scheduler, and the app serves only its
# maintenance page (app/core/maintenance.py). This survives a restart.
DB_SWAP_MARKER="$(python -c 'from app.core.maintenance import swap_marker; print(swap_marker())')"
export DB_SWAP_MARKER
if [ -n "$DB_SWAP_MARKER" ] && [ -e "$DB_SWAP_MARKER" ]; then
  echo "[start.sh] database swap in progress ($DB_SWAP_MARKER): maintenance mode, no migrations"
else
  # Apply any pending database migrations (idempotent; a no-op once up to date).
  alembic upgrade head
fi

# Supervise the background scraper: if it exits for any reason, log it and
# restart after a short backoff. Crucially, its death never takes down the web
# server — the site stays up even if the scheduler is unhealthy.
#
# Pause switch: while $SCHEDULER_PAUSE_FILE exists the scheduler is not
# started (and a running one stops itself at its next heartbeat). In Render
# Shell: `touch /tmp/bulletin-scheduler.pause` pauses imports, `rm` resumes
# them. No restart or setting change is needed; see docs/disk-recovery.md.
# A running cleanup holds $MAINTENANCE_LOCK_FILE, and database offline mode
# ($DB_OFFLINE_FILE, see app/core/maintenance.py) pauses imports too.
SCHEDULER_PAUSE_FILE="${SCHEDULER_PAUSE_FILE-/tmp/bulletin-scheduler.pause}"
MAINTENANCE_LOCK_FILE="${MAINTENANCE_LOCK_FILE-/tmp/bulletin-maintenance.lock}"
DB_OFFLINE_FILE="${DB_OFFLINE_FILE-/tmp/bulletin-db-offline}"
export SCHEDULER_PAUSE_FILE MAINTENANCE_LOCK_FILE DB_OFFLINE_FILE
scheduler_paused() {
  { [ -n "$SCHEDULER_PAUSE_FILE" ] && [ -e "$SCHEDULER_PAUSE_FILE" ]; } ||
    { [ -n "$MAINTENANCE_LOCK_FILE" ] && [ -e "$MAINTENANCE_LOCK_FILE" ]; } ||
    { [ -n "$DB_OFFLINE_FILE" ] && [ -e "$DB_OFFLINE_FILE" ]; } ||
    { [ -n "${DB_SWAP_MARKER-}" ] && [ -e "${DB_SWAP_MARKER-}" ]; }
}
(
  paused=0
  while true; do
    if scheduler_paused; then
      if [ "$paused" -eq 0 ]; then
        echo "[start.sh] scheduler paused: pause file, maintenance lock or offline file exists"
        paused=1
      fi
      sleep 5
      continue
    fi
    if [ "$paused" -eq 1 ]; then
      echo "[start.sh] scheduler resuming: pause, lock and offline files removed"
      paused=0
    fi
    python -m app.scheduler || echo "[start.sh] scheduler exited (code $?); restarting in 5s"
    sleep 5
  done
) &

# The web server is the container's primary process. The container lives and
# dies with it, so the platform restarts the container only when the web server
# itself exits, not on a scheduler blip.
#
# gunicorn runs the app as one uvicorn worker. The master process holds the
# listening socket, so when the worker restarts itself for memory (over
# WEB_RECYCLE_RSS_MB, see app/core/web_memory.py) a new worker, forked from the
# preloaded master (app/core/gunicorn_conf.py), serves within a second and
# requests queue on the socket instead of failing. --timeout 0 keeps uvicorn's
# behaviour of never killing a slow request while the worker runs; a memory
# restart cancels any request still running after 3 s, a deploy after 10 s.
export WEB_RECYCLE_RSS_MB="${WEB_RECYCLE_RSS_MB:-180}"
exec gunicorn app.main:app \
  --config python:app.core.gunicorn_conf \
  --worker-class app.core.web_memory.DrainCappedWorker \
  --workers 1 \
  --bind "0.0.0.0:${PORT:-8100}" \
  --timeout 0 \
  --graceful-timeout 30 \
  --access-logfile -
