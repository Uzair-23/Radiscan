"""The doctors' patient directory: every registered patient, with review counts.

Doctors can see every patient's record (see core/access.py), so this lists all
patient accounts rather than only those who shared with the doctor. Opening a
patient's history goes through ``/sharing/patients/{id}/history``, which is
audited.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from services.api.core.clinical import require_clinician
from services.api.core.security import current_user
from services.api.db.models import ReviewStatus, Role, Scan, User
from services.api.db.session import get_db
from services.api.schemas.schemas import PatientListItem

router = APIRouter(prefix="/patients", tags=["patients"])


@router.get("", response_model=list[PatientListItem])
def list_patients(
    q: str | None = Query(None, max_length=64, description="Filter by username or name"),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> list[PatientListItem]:
    """Every patient, those with studies awaiting review first."""
    require_clinician(user)
    query = db.query(User).filter(User.role == Role.patient, User.is_active.is_(True))
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(User.username.ilike(like) | User.full_name.ilike(like))
    patients = query.limit(limit).all()
    ids = [p.id for p in patients]

    counts: dict[int, dict] = {
        pid: {"scans": 0, "pending_review": 0, "approved": 0, "last": None} for pid in ids
    }
    if ids:
        rows = (
            db.query(Scan.patient_id, Scan.review_status, func.count(), func.max(Scan.created_at))
            .filter(Scan.patient_id.in_(ids))
            .group_by(Scan.patient_id, Scan.review_status)
            .all()
        )
        for pid, review_status, n, last in rows:
            c = counts[pid]
            c["scans"] += n
            if review_status in (ReviewStatus.pending_review, ReviewStatus.in_review):
                c["pending_review"] += n
            elif review_status == ReviewStatus.approved:
                c["approved"] += n
            if last is not None and (c["last"] is None or last > c["last"]):
                c["last"] = last

    out = [
        PatientListItem(
            id=p.id,
            username=p.username,
            full_name=p.full_name,
            scans=counts[p.id]["scans"],
            pending_review=counts[p.id]["pending_review"],
            approved=counts[p.id]["approved"],
            last_scan_at=counts[p.id]["last"],
        )
        for p in patients
    ]
    out.sort(
        key=lambda x: (
            -x.pending_review,
            -(x.last_scan_at.timestamp() if x.last_scan_at else 0),
            x.username,
        )
    )
    return out
