"""Event retention and provenance pruning (see app/services/retention.py).

`plan` reads only. It writes a plan folder (events.txt, provenance.txt,
summary.json) and prints the plan's sha256. Nothing is deleted.

`execute` deletes exactly an approved plan, and only when:
  * --confirm is the sha256 printed by `plan` for that folder (the plan
    someone reviewed), and no list in it changed since;
  * the pause switch is on (settings.scheduler_pause_file exists, so
    start.sh cannot start the scheduler again mid-cleanup) and the scheduler
    has not sent a heartbeat for 5 minutes (imports paused);
  * --part names what was approved: events (cleanup A) or provenance (B).
Every batch is re-checked against the whole policy before it is deleted.

Usage (from backend/, production: in the Render Shell):

    python scripts/retention.py plan --out /tmp/retention-plan
    python scripts/retention.py execute --out /tmp/retention-plan \
        --confirm <plan sha256> --part events
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.database import SessionLocal
from app.services.retention import (
    PlanError,
    execute_events,
    execute_provenance,
    load_approved_plan,
    read_plan_ids,
    scheduler_is_idle,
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
        if not pause_file or not os.path.exists(pause_file):
            print(
                f"refused: imports are not paused; run `touch {pause_file or '<pause file>'}`"
                " and wait for the scheduler to stop"
            )
            return 2
        if not scheduler_is_idle(db):
            print("refused: the scheduler sent a heartbeat in the last 5 minutes; pause it first")
            return 2
        ids = read_plan_ids(args.out, summary, args.part)
        if args.limit:
            ids = ids[: args.limit]
        try:
            if args.part == "events":
                report = execute_events(db, ids, batch_size=args.batch or 200)
            else:
                report = execute_provenance(db, ids, batch_size=args.batch or 2000)
        except PlanError as exc:
            print(f"stopped, batch rolled back: {exc}")
            return 3
        print(json.dumps(report.__dict__, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
