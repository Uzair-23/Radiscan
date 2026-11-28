"""Additive schema upgrades for databases created by an earlier version.

``create_all`` creates missing *tables* but never alters existing ones. A
database from before the doctor/patient split has a ``scans`` table without
``patient_id``, and on Postgres a ``role`` enum without the new values. This
adds them in place, so upgrading never means deleting anyone's history.

Deliberately tiny and idempotent. A project that keeps growing should move to
Alembic; for one additive change, a migration framework is more moving parts
than the change itself.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)


def upgrade(engine: Engine) -> list[str]:
    applied: list[str] = []
    insp = inspect(engine)

    if "scans" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("scans")}
        if "patient_id" not in cols:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE scans ADD COLUMN patient_id INTEGER REFERENCES users(id)")
                )
                conn.execute(
                    text("CREATE INDEX IF NOT EXISTS ix_scans_patient_id ON scans (patient_id)")
                )
            applied.append("scans.patient_id")

    if "predictions" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("predictions")}
        if "quality" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE predictions ADD COLUMN quality JSON"))
            applied.append("predictions.quality")

    if "scans" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("scans")}
        if "review_status" not in cols:
            col_type = "VARCHAR(14)"
            if engine.dialect.name == "postgresql":
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "DO $$ BEGIN CREATE TYPE reviewstatus AS ENUM "
                            "('pending_review', 'in_review', 'approved'); "
                            "EXCEPTION WHEN duplicate_object THEN NULL; END $$;"
                        )
                    )
                col_type = "reviewstatus"
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE scans ADD COLUMN review_status {col_type}"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_scans_review_status "
                        "ON scans (review_status)"
                    )
                )
                # Backfill, so studies analysed before the workflow existed land
                # in the right place: approved if their latest report version is
                # signed, in review if any doctor started, pending otherwise.
                tables = set(insp.get_table_names()) if "status" in cols else set()
                if "doctor_reports" in tables:
                    conn.execute(
                        text(
                            "UPDATE scans SET review_status = 'approved' WHERE status = "
                            "'completed' AND EXISTS (SELECT 1 FROM doctor_reports d WHERE "
                            "d.scan_id = scans.id AND d.signed_at IS NOT NULL AND d.version = "
                            "(SELECT MAX(version) FROM doctor_reports d2 "
                            "WHERE d2.scan_id = scans.id))"
                        )
                    )
                    conn.execute(
                        text(
                            "UPDATE scans SET review_status = 'in_review' WHERE status = "
                            "'completed' AND review_status IS NULL AND EXISTS "
                            "(SELECT 1 FROM doctor_reports d WHERE d.scan_id = scans.id)"
                        )
                    )
                if "finding_reviews" in tables:
                    conn.execute(
                        text(
                            "UPDATE scans SET review_status = 'in_review' WHERE status = "
                            "'completed' AND review_status IS NULL AND EXISTS "
                            "(SELECT 1 FROM finding_reviews r WHERE r.scan_id = scans.id)"
                        )
                    )
                if "status" in cols:
                    conn.execute(
                        text(
                            "UPDATE scans SET review_status = 'pending_review' "
                            "WHERE status = 'completed' AND review_status IS NULL"
                        )
                    )
            applied.append("scans.review_status")

    if "doctor_reports" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("doctor_reports")}
        if "final_findings" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE doctor_reports ADD COLUMN final_findings JSON"))
            applied.append("doctor_reports.final_findings")

    if engine.dialect.name == "postgresql":
        # Native enum: new values must be added explicitly, outside a transaction.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            for value in ("doctor", "patient"):
                conn.execute(text(f"ALTER TYPE role ADD VALUE IF NOT EXISTS '{value}'"))
        applied.append("role enum values")

    for item in applied:
        log.info("Schema upgraded: %s", item)
    return applied
