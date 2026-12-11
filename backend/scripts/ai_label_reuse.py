"""Category reuse for AI labeling (app/services/ai_label_reuse.py): fill the
content digest on existing labels, or undo reused categories.

Nothing here turns reuse on: that is AI_LABEL_REUSE_MODE, and changing it
needs separate approval. The backfill only fills events.ai_content_digest on
labels that have none (so they can count as sources once reuse runs); it
changes no category, label or visibility, and without --apply it only counts.

Usage (from backend/, with its venv active):

    python scripts/ai_label_reuse.py backfill            # count only
    python scripts/ai_label_reuse.py backfill --apply    # fill digests, 500 rows a commit
    python scripts/ai_label_reuse.py revert --event 123  # undo one reused category
    python scripts/ai_label_reuse.py revert --since 2026-12-10T00:00:00+00:00
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import SessionLocal
from app.services.ai_label_reuse import backfill_digests, revert


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("backfill", help="fill ai_content_digest on existing AI labels")
    fill.add_argument("--apply", action="store_true", help="write the digests")
    undo = sub.add_parser("revert", help="undo reused categories")
    target = undo.add_mutually_exclusive_group(required=True)
    target.add_argument("--event", type=int, help="one event id")
    target.add_argument("--since", type=datetime.fromisoformat, help="every reuse since then")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.command == "backfill":
            count = backfill_digests(db, apply=args.apply)
            verb = "Filled" if args.apply else "Would fill (dry run)"
            print(f"{verb} ai_content_digest on {count} labeled event(s).")
        else:
            count = revert(db, event_id=args.event, since=args.since)
            print(f"Reverted {count} reused categor{'y' if count == 1 else 'ies'}.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
