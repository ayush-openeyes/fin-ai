"""One-off: fill the dashboard's stage-date columns (evaluation_at, offer_at,
hire_at, joined_at) for applications that reached a milestone before Fin AI
recorded these dates.

Sources, earliest date wins (record_milestones never moves a date later):
  1. Fin AI's own timeline (CandidateActivity stage events).
  2. Optional: Ingenium's stage history for linked applications, as a JSON
     file of [{"finai_application_id", "to_stage", "created_at"}] exported
     from Ingenium's stage_events (it keeps every move; Fin AI only saw some).

Only those four columns are written. Dry run by default; --apply commits.

    python scripts/backfill_stage_dates.py [--ingenium history.json] [--apply]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.services import recruitment_service as rs  # noqa: E402

_INGENIUM_SUMMARY = re.compile(r"^Stage set to (.+) in Ingenium$")


def _when(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def backfill(db, ingenium_rows: list[dict]) -> dict:
    apps = {a.id: a for a in db.query(models.Application).all()}
    stamped: dict[str, set] = {}

    def apply(app_id, when, **stage):
        app = apps.get(app_id)
        if app is not None:
            for name in rs.record_milestones(app, _when(when), **stage):
                stamped.setdefault(app_id, set()).add(name)

    A = models.CandidateActivity
    for act in db.query(A).filter(A.application_id.isnot(None)).order_by(A.created_at):
        payload = act.payload or {}
        match = _INGENIUM_SUMMARY.match(act.summary or "")
        if payload.get("source") == "ingenium" and match:
            apply(act.application_id, act.created_at, ingenium_stage=match.group(1))
        elif payload.get("to") in models.ALL_STAGES:
            apply(act.application_id, act.created_at, finai_stage=payload["to"])

    for row in ingenium_rows:
        apply(row["finai_application_id"], row["created_at"], ingenium_stage=row["to_stage"])

    counts = {name: sum(1 for s in stamped.values() if name in s) for name in rs.MILESTONES}
    return {"applications": len(stamped), "dates_set": counts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ingenium", type=Path, help="JSON export of Ingenium stage history")
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    args = parser.parse_args()
    rows = json.loads(args.ingenium.read_text()) if args.ingenium else []
    db = SessionLocal()
    try:
        result = backfill(db, rows)
        if args.apply:
            db.commit()
        else:
            db.rollback()
        print(json.dumps({**result, "applied": args.apply}))
    finally:
        db.close()


if __name__ == "__main__":
    main()
