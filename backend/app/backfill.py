"""Command line for the library backfill (same options as the admin page button).

    docker compose exec backend python -m app.backfill --dry-run
    docker compose exec backend python -m app.backfill --stamp-only
    docker compose exec backend python -m app.backfill --limit 25 --max-minutes 30
    docker compose exec backend python -m app.backfill --rollback [--id 12 --id 40]

Read services/backfill.py for what it does. A real run never starts before
--not-before-hour (default 5, America/New_York); --dry-run and --rollback do not wait.
Exit status: 0 done, 1 some files failed, 2 another backfill is running, 3 not started
(before the allowed hour).
"""
import argparse
import json
import os
import sys
import time


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.backfill",
                                description="Prepare the video library for copy playout.")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would happen (probe only); change nothing")
    p.add_argument("--stamp-only", action="store_true",
                   help="only hash and stamp files already on spec (no rewrite, no re-encode)")
    p.add_argument("--limit", type=int, default=None, metavar="N", help="at most N files")
    p.add_argument("--max-minutes", type=float, default=None, metavar="N",
                   help="stop starting new files after N minutes")
    p.add_argument("--not-before-hour", type=int, default=None, metavar="H",
                   help="do not run before this hour (0-23) in America/New_York (default 5)")
    p.add_argument("--sleep", type=float, default=None, metavar="S",
                   help="seconds to pause between files (default BACKFILL_SLEEP_SECONDS, 3)")
    p.add_argument("--retry-failed", action="store_true",
                   help="also try files an earlier run marked as failed")
    p.add_argument("--rollback", action="store_true",
                   help="undo: put replaced files back and clear the stamps it set")
    p.add_argument("--id", type=int, action="append", dest="ids", metavar="ID",
                   help="with --rollback: only this media id (repeatable)")
    p.add_argument("--json", action="store_true", help="print the final summary as JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.not_before_hour is not None and not 0 <= args.not_before_hour <= 23:
        print("--not-before-hour must be 0-23", file=sys.stderr)
        return 64
    if args.limit is not None and args.limit < 1:
        print("--limit must be at least 1", file=sys.stderr)
        return 64
    from app import main as app_main      # opens the database and adds any missing columns
    from app.models.media import Media
    from app.services import backfill

    if args.rollback:
        out = backfill.rollback(app_main.SessionLocal, Media, args.ids, dry_run=args.dry_run)
        print(json.dumps(out) if args.json else
              f"{'would restore' if args.dry_run else 'restored'} {out['restored']} file(s), "
              f"{'would unstamp' if args.dry_run else 'unstamped'} {out['unstamped']}; "
              f"kept original missing for {out['missing_original'] or 'none'}")
        return 1 if out["missing_original"] else 0

    progress = backfill.Progress(echo=lambda line: print(time.strftime("%H:%M:%S ") + line, flush=True))
    try:
        s = backfill.run(app_main.SessionLocal, Media, os.getenv("MEDIA_PATH", "/app/media"),
                         dry_run=args.dry_run, stamp_only=args.stamp_only, limit=args.limit,
                         max_minutes=args.max_minutes, not_before_hour=args.not_before_hour,
                         sleep_seconds=args.sleep, retry_failed=args.retry_failed,
                         progress=progress)
    except backfill.BackfillBusy as e:
        print(f"not started: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({k: s[k] for k in ("counts", "total", "stopped_because", "options")}))
    if s["stopped_because"] and s["stopped_because"].endswith("not started"):
        return 3
    return 1 if s["counts"].get("failed") or s["counts"].get("would fail") else 0


if __name__ == "__main__":
    sys.exit(main())
