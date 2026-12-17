#!/usr/bin/env python3
"""Fill `job.auto_title` for trees built before automatic titles existed.

New trees get an automatic title from the worker when they complete or are
recomputed, and an old tree gets one the first time its viewer is opened. This
fills in the rest, so My Jobs shows a meaningful name for every tree rather
than only the ones somebody has viewed since 2026-12-15.

Reads each tree read-only (app/services/job_title_service.py) and writes only
`job.auto_title`; a typed `job.title` is never touched. Connects to the
production database, the same way scripts/dikarya_whats_new.py does.

Usage:
  scripts/dikarya_backfill_auto_titles.py --dry-run          # always first
  scripts/dikarya_backfill_auto_titles.py --apply
  scripts/dikarya_backfill_auto_titles.py --apply --refresh  # recompute set ones too
"""
import argparse
import importlib.util
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _bootstrap():
    """Reuse the What's New CLI's venv re-exec and production env loading."""
    spec = importlib.util.spec_from_file_location(
        "dikarya_whats_new", REPO_ROOT / "scripts" / "dikarya_whats_new.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._reexec_in_project_venv()
    module._load_env()
    module._ensure_secret_key()
    module._require_database_url()
    return module._build_app()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="report, write nothing")
    mode.add_argument("--apply", action="store_true", help="write auto_title")
    parser.add_argument("--refresh", action="store_true",
                        help="also recompute jobs that already have an auto_title")
    parser.add_argument("--limit", type=int, default=0, help="stop after N jobs (0 = all)")
    parser.add_argument("--batch", type=int, default=200, help="commit every N writes")
    args = parser.parse_args()

    app = _bootstrap()
    from app.extensions import db
    from app.models import Job
    from app.services.job_title_service import compute_auto_title

    with app.app_context():
        query = Job.query.filter(Job.deleted_at.is_(None))
        if not args.refresh:
            query = query.filter(Job.auto_title.is_(None))
        ids = [row[0] for row in query.with_entities(Job.id).order_by(Job.created_at).all()]
        if args.limit:
            ids = ids[: args.limit]
        counts = {"written": 0, "unchanged": 0, "no_tree": 0, "failed": 0}
        from collections import Counter
        from app.services.job_title_service import FALLBACK_AUTO_TITLE
        shapes = Counter()
        pending = 0
        for index, job_id in enumerate(ids, 1):
            job = db.session.get(Job, job_id)
            try:
                value = compute_auto_title(job_id, job.metrics if isinstance(job.metrics, dict) else {})
            except Exception as exc:
                counts["failed"] += 1
                print(f"FAILED {job_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)
                continue
            if not value:
                counts["no_tree"] += 1
                continue
            if value == job.auto_title:
                counts["unchanged"] += 1
                continue
            counts["written"] += 1
            shapes["fallback" if value == FALLBACK_AUTO_TITLE else
                   "observation" if (" — iNat " in value or " — MO " in value) else "genus"] += 1
            if args.dry_run:
                if counts["written"] <= 25:
                    print(f"{job_id}: {value}")
                continue
            job.auto_title = value
            pending += 1
            if pending >= args.batch:
                db.session.commit()
                pending = 0
                print(f"... {index}/{len(ids)}", file=sys.stderr)
        if args.apply and pending:
            db.session.commit()
        verb = "would write" if args.dry_run else "wrote"
        print(f"jobs={len(ids)} {verb}={counts['written']} unchanged={counts['unchanged']} "
              f"no_tree={counts['no_tree']} failed={counts['failed']} "
              + " ".join(f"{k}={v}" for k, v in sorted(shapes.items())))
    # Successful batches stay committed; a failed job still fails the run.
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
