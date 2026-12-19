"""Event retention and provenance pruning (see app/services/retention.py).

`plan` reads only. It writes a plan folder (events.txt, provenance.txt,
summary.json) and prints the plan's sha256. Nothing is deleted.

`execute` deletes exactly an approved plan, and only when:
  * --confirm is the sha256 printed by `plan` for that folder (the plan
    someone reviewed), and no list in it changed since;
  * imports are stopped: the pause switch is on (settings.scheduler_pause_file
    exists, so start.sh cannot start the scheduler again), no scheduler
    process is running (a draining one still writes) and no scheduler
    heartbeat arrived for 5 minutes. Each batch first takes the database's
    write lock (no other connection can write until it commits), then checks
    all of this again under that lock, and the run stops the moment it no
    longer holds. The run holds an exclusive maintenance lock file, which
    keeps the scheduler paused even if the pause file is removed;
  * the disk has room: a checkpoint runs first and its actual result is
    printed; with under 16 MiB free the run refuses (and later stops) unless
    the checkpoint finished, and each batch is sized to fit in half of the
    existing WAL file, measured from the batches before it (the first holds
    one id). A batch that still runs out of space is rolled back whole; the
    run stops and prints what was committed before it;
  * --part names what was approved: events (cleanup A) or provenance (B).
Every batch is re-checked against the whole policy before it is deleted.

Usage (from backend/, production: in the Render Shell):

    python scripts/retention.py plan --out /tmp/retention-plan
    python scripts/retention.py execute --out /tmp/retention-plan \
        --confirm <plan sha256> --part events
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.database import SessionLocal
from app.services.retention import (
    MaintenanceLock,
    PlanError,
    checkpoint,
    execute_events,
    execute_provenance,
    free_bytes,
    load_approved_plan,
    quiescence_guard,
    quiescence_problems,
    read_plan_ids,
    require_room_to_write,
    write_plan,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="write a reviewable plan; reads only")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--events-only", action="store_true", help="skip the provenance list")
    e = sub.add_parser("execute", help="delete exactly an approved plan")
    e.add_argument("--out", type=Path, required=True)
    e.add_argument("--confirm", required=True, help="the plan sha256 that was approved")
    e.add_argument("--part", choices=("events", "provenance"), required=True)
    e.add_argument("--batch", type=int, default=0, help="rows per transaction")
    e.add_argument("--limit", type=int, default=0, help="stop after this many ids (a trial)")
    args = parser.parse_args()

    with SessionLocal() as db:
        if args.command == "plan":
            summary = write_plan(db, args.out, include_provenance=not args.events_only)
            print(json.dumps(summary, indent=2, sort_keys=True))
            print(f"\nplan sha256: {summary['plan_sha256']}")
            return 0
        try:
            summary = load_approved_plan(args.out, args.confirm)
        except (PlanError, FileNotFoundError) as exc:
            print(f"refused: {exc}")
            return 2
        if args.part not in summary:
            print(f"refused: the plan has no {args.part} list")
            return 2
        pause_file = get_settings().scheduler_pause_file
        problems = quiescence_problems(db, pause_file=pause_file)
        if problems:
            print("refused: imports are not paused: " + "; ".join(problems))
            print(f"pause with `touch {pause_file}` and wait until the scheduler has exited")
            return 2
        result = checkpoint(db)
        if result is not None:
            print(
                f"checkpoint: busy={result.busy} log={result.log_frames} "
                f"checkpointed={result.checkpointed_frames} free_bytes={free_bytes(db)}"
            )
        try:
            require_room_to_write(db, result)
        except PlanError as exc:
            print(f"refused: {exc}")
            return 2
        ids = read_plan_ids(args.out, summary, args.part)
        if args.limit:
            ids = ids[: args.limit]
        guard = quiescence_guard(db, pause_file=pause_file)
        try:
            with MaintenanceLock(get_settings().maintenance_lock_file):
                if args.part == "events":
                    report = execute_events(db, ids, batch_size=args.batch or 200, guard=guard)
                else:
                    report = execute_provenance(
                        db, ids, batch_size=args.batch or 2000, guard=guard
                    )
        except PlanError as exc:
            print(f"stopped: {exc}")
            if exc.report is not None:
                print("committed before the stop (these stay deleted):")
                print(json.dumps(exc.report.__dict__, indent=2))
            return 3
        print(json.dumps(report.__dict__, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
