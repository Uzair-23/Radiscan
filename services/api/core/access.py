"""Who may see which scan. Every route asks this module; none decides alone.

The rules, in full:

* The **uploader** of a scan can always see it.
* A **patient** can see every scan in their own history, whoever uploaded it,
  and nobody else's.
* A **doctor** (any clinician role) can see every patient's history and every
  scan: reviewing and approving reports is the doctor's job, and the worklist
  is shared by all doctors.
* An **admin** can see everything.

Because the doctor role opens every record, it is not self-service: signing up
as a doctor needs the deployment's doctor registration code (see
``routes/auth.py``). Every time a doctor opens someone else's history it is
written to the audit log.

What a patient may see *of* a scan they can see -- the AI output only after a
doctor has approved the report -- is decided in ``core/clinical.py``
(:func:`require_released`), not here.
"""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import or_
from sqlalchemy.orm import Query, Session

from services.api.db.models import AccessGrant, Role, Scan, User


def active_grant(db: Session, patient_id: int, doctor_id: int) -> AccessGrant | None:
    """Kept for the (now optional) sharing endpoints; no longer gates access."""
    return (
        db.query(AccessGrant)
        .filter(
            AccessGrant.patient_id == patient_id,
            AccessGrant.doctor_id == doctor_id,
            AccessGrant.revoked_at.is_(None),
        )
        .first()
    )


def can_view_patient(db: Session, user: User, patient_id: int) -> bool:
    if user.role == Role.admin or user.id == patient_id:
        return True
    return user.is_clinician


def can_view_scan(db: Session, user: User, scan: Scan) -> bool:
    if user.role == Role.admin or user.is_clinician or scan.user_id == user.id:
        return True
    return scan.patient_id is not None and scan.patient_id == user.id


def viewable_scan(scan_id: int, db: Session, user: User) -> Scan:
    scan = db.get(Scan, scan_id)
    if scan is None or not can_view_scan(db, user, scan):
        # 404 rather than 403: never confirm that a scan exists to someone who
        # may not see it.
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Scan {scan_id} not found")
    return scan


def visible_scans(db: Session, user: User) -> Query:
    """Every scan this user may see, as a query to filter and page further."""
    query = db.query(Scan)
    if user.role == Role.admin or user.is_clinician:
        return query
    return query.filter(or_(Scan.user_id == user.id, Scan.patient_id == user.id))
