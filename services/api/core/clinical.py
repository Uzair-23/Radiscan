"""Clinical-workflow rules shared by the review, worklist, report and summary routes.

Kept in one module so that "is this finding deferred?" and "how urgent is this
study?" have exactly one answer everywhere -- the worklist, the review screen
and the agreement statistics must never disagree about what the model said.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from radiscan.reporting.generator import CRITICAL_FINDINGS, FOLLOW_UP
from radiscan.reporting.patient_summary import FINDINGS as PATIENT_LABELS
from services.api.db.models import (
    DoctorReport,
    FindingReview,
    Prediction,
    ReviewDecision,
    ReviewStatus,
    Scan,
    User,
)

# Same rule as radiscan.reporting.generator.ReportGenerator: a finding whose
# credible interval straddles its own threshold, or whose posterior spread is
# too wide, is not a call the system makes alone.
UNCERTAINTY_DEFER = 0.15
NO_FINDING = "No Finding"

RISK_RANK = {"critical": 3, "high": 2, "moderate": 1, "low": 0}


def require_clinician(user: User) -> None:
    if not user.is_clinician:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only doctors can do this")


def is_deferred(label: str, prob: float, std: float, lo: float, hi: float, thr: float) -> bool:
    if label == NO_FINDING:
        return False
    return (lo < thr <= hi) or std >= UNCERTAINTY_DEFER


def finding_rows(prediction: Prediction) -> list[dict[str, Any]]:
    """Every label with the model's call on it: positive, negative or deferred."""
    rows = []
    for label in prediction.label_set:
        prob = float(prediction.probabilities.get(label, 0.0))
        std = float(prediction.uncertainties.get(label, 0.0))
        lo, hi = prediction.confidence_intervals.get(label, [prob, prob])
        thr = float(prediction.thresholds.get(label, 0.5))
        deferred = is_deferred(label, prob, std, float(lo), float(hi), thr)
        rows.append(
            {
                "label": label,
                "probability": prob,
                "uncertainty": std,
                "ci_low": float(lo),
                "ci_high": float(hi),
                "threshold": thr,
                "positive": prob >= thr and not deferred,
                "deferred": deferred,
            }
        )
    return rows


def urgency(prediction: Prediction) -> dict[str, Any]:
    """What puts a study near the top of a reporting queue, and why."""
    rows = finding_rows(prediction)
    critical = [r["label"] for r in rows if r["positive"] and r["label"] in CRITICAL_FINDINGS]
    deferred = [r["label"] for r in rows if r["deferred"]]
    quality = (prediction.quality or {}).get("status")
    reasons = []
    if critical:
        reasons.append("possible " + ", ".join(critical))
    if deferred:
        reasons.append(f"{len(deferred)} indeterminate finding(s)")
    if quality == "poor":
        reasons.append("poor image quality")
    return {
        "risk_rank": RISK_RANK.get(prediction.risk_level, 0),
        "critical_findings": critical,
        "deferred_findings": deferred,
        "quality": quality,
        "reasons": reasons,
    }


def latest_report(db: Session, scan_id: int) -> DoctorReport | None:
    return (
        db.query(DoctorReport)
        .filter(DoctorReport.scan_id == scan_id)
        .order_by(DoctorReport.version.desc())
        .first()
    )


# --------------------------------------------------------------------------
# Review gate: the doctor confirms the AI's findings, then the final report
# --------------------------------------------------------------------------
def flagged_labels(prediction: Prediction) -> list[str]:
    """Findings the model called positive or declined to call (deferred).

    Each one needs the doctor's confirmed/rejected verdict before the report
    can be approved. Ordered by model probability, highest first.
    """
    rows = [r for r in finding_rows(prediction) if r["label"] != NO_FINDING]
    rows = [r for r in rows if r["positive"] or r["deferred"]]
    return [r["label"] for r in sorted(rows, key=lambda r: -r["probability"])]


def my_reviews(db: Session, scan_id: int, reviewer_id: int) -> dict[str, FindingReview]:
    rows = (
        db.query(FindingReview)
        .filter(FindingReview.scan_id == scan_id, FindingReview.reviewer_id == reviewer_id)
        .all()
    )
    return {r.label: r for r in rows}


def review_progress(prediction: Prediction, reviews: dict[str, FindingReview]) -> dict[str, Any]:
    flagged = flagged_labels(prediction)
    decided = [
        lb
        for lb in flagged
        if lb in reviews
        and reviews[lb].decision in (ReviewDecision.confirmed, ReviewDecision.rejected)
    ]
    outstanding = [lb for lb in flagged if lb not in decided]
    return {
        "flagged": flagged,
        "decided": decided,
        "outstanding": outstanding,
        "complete": not outstanding,
    }


def final_findings(prediction: Prediction, reviews: dict[str, FindingReview]) -> list[dict]:
    """The doctor's verdict on every finding they decided, in report order.

    Confirmed findings first (by model probability), then rejected ones.
    "Unsure" verdicts never reach the final report: the gate refuses to sign
    while a flagged finding is unsure, and an unflagged one marked unsure is
    simply not part of the report.
    """
    rows = {r["label"]: r for r in finding_rows(prediction)}
    out = []
    for label, rv in reviews.items():
        if rv.decision not in (ReviewDecision.confirmed, ReviewDecision.rejected):
            continue
        r = rows.get(label)
        if r is None:  # label set changed between model versions
            continue
        flagged = r["positive"] or r["deferred"]
        out.append(
            {
                "label": label,
                "decision": rv.decision.value,
                "model_positive": bool(r["positive"]),
                "model_deferred": bool(r["deferred"]),
                "model_probability": float(r["probability"]),
                "ci_low": float(r["ci_low"]),
                "ci_high": float(r["ci_high"]),
                "added_by_doctor": rv.decision == ReviewDecision.confirmed and not flagged,
                "note": rv.note,
            }
        )
    out.sort(key=lambda f: (f["decision"] != "confirmed", -f["model_probability"]))
    return out


def build_final_draft(prediction: Prediction, reviews: dict[str, FindingReview]) -> dict[str, Any]:
    """Impression, findings and recommendations written from confirmed findings.

    Deterministic text the doctor then edits and signs. Nothing here comes
    from the model except the probabilities quoted for reference.
    """
    findings = final_findings(prediction, reviews)
    confirmed = [f for f in findings if f["decision"] == "confirmed"]
    rejected = [f for f in findings if f["decision"] == "rejected"]
    # "No Finding" confirmed by the doctor is a statement of normality, not a finding.
    abnormal = [f for f in confirmed if f["label"] != NO_FINDING]

    if abnormal:
        names = ", ".join(f["label"] for f in abnormal)
        impression = f"Findings consistent with: {names}."
        critical = [f["label"] for f in abnormal if f["label"] in CRITICAL_FINDINGS]
        if critical:
            impression += f" Clinically urgent: {', '.join(critical)}."
    else:
        impression = "No significant abnormality confirmed on this radiograph."

    lines = []
    for f in abnormal:
        source = (
            "added on review (not flagged by the AI)"
            if f["added_by_doctor"]
            else f"AI {f['model_probability'] * 100:.0f}% "
            f"(95% CI {f['ci_low'] * 100:.0f}-{f['ci_high'] * 100:.0f}%)"
        )
        line = f"{f['label']}: present - confirmed by the reviewing doctor; {source}."
        if f["note"]:
            line += f" Note: {f['note']}"
        lines.append(line)
    if rejected:
        lines.append(
            "Not present on review (AI suggestion rejected): "
            + ", ".join(f["label"] for f in rejected)
            + "."
        )

    recs = [FOLLOW_UP[f["label"]] for f in abnormal if f["label"] in FOLLOW_UP]
    if not recs:
        recs = ["No further imaging required on the basis of this radiograph."]
    recs.append("Correlate with clinical findings.")

    return {
        "confirmed": confirmed,
        "rejected": rejected,
        "impression": impression,
        "findings_text": "\n".join(lines),
        "recommendations": "\n".join(dict.fromkeys(recs)),
        "patient_findings": [f["label"] for f in abnormal if f["label"] in PATIENT_LABELS],
    }


def mark_in_review(scan: Scan) -> None:
    """A doctor started the review of this scan, or reopened it by amending.

    An approved scan stays approved while doctors only add verdicts: it is
    the latest report *version* that the patient sees, and a verdict alone
    does not change it. Saving an unsigned amendment does reopen it, and that
    path sets the status directly.
    """
    if scan.review_status != ReviewStatus.approved:
        scan.review_status = ReviewStatus.in_review


def is_released(db: Session, scan: Scan) -> bool:
    """The patient may see this scan's results: its latest report is signed."""
    latest = latest_report(db, scan.id)
    return latest is not None and latest.signed


def require_released(db: Session, user: User, scan: Scan) -> None:
    """Patients see AI output only after a doctor has approved the report.

    Doctors and admins are never blocked. 409, not 404: the patient may know
    the scan exists (it is in their list); it is just not ready.
    """
    if user.is_clinician:
        return
    if not is_released(db, scan):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Awaiting doctor review. Your results will be available here once a doctor "
            "has reviewed and approved the report.",
        )
