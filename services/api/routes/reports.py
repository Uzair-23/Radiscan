"""Clinical report retrieval, the doctor's final report, and PDF export.

The approval workflow, end to end:

1. The model's analysis produces the AI report (``Report``) -- unchanged.
2. A doctor records a verdict on each finding (``routes/reviews.py``).
3. ``GET /reports/{id}/final-draft`` writes the final report from the
   findings that doctor *confirmed*.
4. The doctor edits it and signs (``POST /reports/{id}/doctor`` with
   ``sign=true``). Signing is refused until every finding the model flagged
   has a confirmed/rejected verdict; the verdicts are frozen into the signed
   version as ``final_findings``.
5. Only then does the patient see anything: the final report, the
   plain-language summary and the PDF. Patients never see the raw AI output.
"""

from __future__ import annotations

import difflib
import io
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from radiscan.reporting.patient_summary import FINDINGS as PATIENT_LABELS
from radiscan.reporting.patient_summary import build_summary
from services.api.core.access import viewable_scan
from services.api.core.clinical import (
    build_final_draft,
    final_findings,
    latest_report,
    my_reviews,
    require_clinician,
    require_released,
    review_progress,
)
from services.api.core.security import current_user
from services.api.db.models import (
    AuditLog,
    DoctorReport,
    FollowUp,
    Prediction,
    Reminder,
    Report,
    ReviewStatus,
    Scan,
    User,
)
from services.api.db.session import get_db
from services.api.schemas.schemas import (
    DoctorReportIn,
    DoctorReportState,
    DoctorReportVersion,
    FinalDraft,
    FinalFinding,
    PatientSummary,
    ReportOut,
    ReviewProgress,
)

router = APIRouter(prefix="/reports", tags=["reports"])


def _report_for(scan_id: int, db: Session, user: User) -> tuple[Scan, Report]:
    scan = viewable_scan(scan_id, db, user)
    prediction = db.query(Prediction).filter(Prediction.scan_id == scan.id).first()
    report = (
        db.query(Report).filter(Report.prediction_id == prediction.id).first()
        if prediction
        else None
    )
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No report generated for this scan yet")
    return scan, report


@router.get("/{scan_id}", response_model=ReportOut)
def get_report(
    scan_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)
) -> ReportOut:
    """The AI report for doctors; the doctor-approved final report for patients."""
    scan, report = _report_for(scan_id, db, user)
    if not user.is_clinician:
        require_released(db, user, scan)
        final = latest_report(db, scan.id)
        assert final is not None  # require_released guarantees a signed version
        return ReportOut(
            scan_id=scan_id,
            risk_level="approved",
            summary=final.impression,
            report={
                "kind": "final",
                "impression": final.impression,
                "findings_text": final.findings_text,
                "recommendations": final.recommendations,
                "final_findings": list(final.final_findings or []),
                "follow_up": final.follow_up.value,
                "follow_up_weeks": final.follow_up_weeks,
                "signed_by": final.author.full_name or final.author.username,
                "signed_at": final.signed_at.isoformat() if final.signed_at else None,
                "version": final.version,
            },
            text=_final_text(final),
            created_at=final.signed_at or final.created_at,
        )
    return ReportOut(
        scan_id=scan_id,
        risk_level=report.payload.get("risk_level", "unknown"),
        summary=report.summary,
        report=report.payload,
        text=report.text,
        created_at=report.created_at,
    )


def _final_text(r: DoctorReport) -> str:
    who = r.author.full_name or r.author.username
    parts = [
        "FINAL REPORT (doctor-approved)",
        f"Approved by {who} on {r.signed_at:%d %b %Y %H:%M} UTC" if r.signed_at else "",
        "",
        "IMPRESSION",
        r.impression,
    ]
    if r.findings_text:
        parts += ["", "FINDINGS", r.findings_text]
    if r.recommendations:
        parts += ["", "RECOMMENDATIONS", r.recommendations]
    return "\n".join(parts).strip()


# --------------------------------------------------------------------------
# Doctor-edited, signed report
# --------------------------------------------------------------------------
def _ai_draft(report: Report) -> dict[str, str]:
    """The AI report reduced to the three fields a doctor edits."""
    payload = report.payload
    findings = [
        f"{f['label']}: {f['probability'] * 100:.0f}% "
        f"(95% CI {f['ci_low'] * 100:.0f}-{f['ci_high'] * 100:.0f}%)"
        for f in payload.get("positive_findings", [])
    ]
    findings += [
        f"{f['label']}: indeterminate, {f['probability'] * 100:.0f}% "
        f"(95% CI {f['ci_low'] * 100:.0f}-{f['ci_high'] * 100:.0f}%) - needs review"
        for f in payload.get("deferred_findings", [])
    ]
    return {
        "impression": report.summary,
        "findings_text": "\n".join(findings),
        "recommendations": "\n".join(payload.get("recommendations", [])),
    }


def _edit_ratio(draft: dict[str, str], impression: str, findings: str, recs: str) -> float:
    before = "\n".join([draft["impression"], draft["findings_text"], draft["recommendations"]])
    after = "\n".join([impression, findings, recs])
    return round(1.0 - difflib.SequenceMatcher(None, before, after).ratio(), 3)


def _version_out(r: DoctorReport) -> DoctorReportVersion:
    return DoctorReportVersion(
        version=r.version,
        author_username=r.author.username,
        author_name=r.author.full_name,
        impression=r.impression,
        findings_text=r.findings_text,
        recommendations=r.recommendations,
        patient_findings=list(r.patient_findings or []),
        follow_up=r.follow_up,
        follow_up_weeks=r.follow_up_weeks,
        patient_note=r.patient_note,
        edit_ratio=r.edit_ratio,
        created_at=r.created_at,
        signed_at=r.signed_at,
        final_findings=[FinalFinding(**f) for f in (r.final_findings or [])],
    )


def _status(r: DoctorReport | None) -> str:
    return "none" if r is None else ("signed" if r.signed else "draft")


@router.get("/{scan_id}/doctor", response_model=DoctorReportState)
def get_doctor_report(
    scan_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)
) -> DoctorReportState:
    """The doctor's report on this scan, with the AI draft and every version.

    A patient sees only a signed report, and only its latest version: drafts
    and the edit history are part of the clinical record, not the result.
    """
    scan, report = _report_for(scan_id, db, user)
    latest = latest_report(db, scan.id)
    if not user.is_clinician:
        if latest is None or not latest.signed:
            return DoctorReportState(
                scan_id=scan.id,
                status="none",
                ai_draft={},
                latest=None,
                history=[],
                review_status=scan.review_status,
            )
        return DoctorReportState(
            scan_id=scan.id,
            status="signed",
            ai_draft={},
            latest=_version_out(latest),
            history=[],
            review_status=scan.review_status,
        )
    history = (
        db.query(DoctorReport)
        .filter(DoctorReport.scan_id == scan.id)
        .order_by(DoctorReport.version.desc())
        .all()
    )
    return DoctorReportState(
        scan_id=scan.id,
        status=_status(latest),  # type: ignore[arg-type]
        ai_draft=_ai_draft(report),
        latest=_version_out(latest) if latest else None,
        history=[_version_out(r) for r in history],
        review_status=scan.review_status,
    )


@router.get("/{scan_id}/final-draft", response_model=FinalDraft)
def final_draft(
    scan_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)
) -> FinalDraft:
    """The final report generated from the findings I confirmed on review.

    Available at any point so the doctor can preview it; ``review.complete``
    says whether it can be signed yet.
    """
    require_clinician(user)
    scan, _ = _report_for(scan_id, db, user)
    prediction = db.query(Prediction).filter(Prediction.scan_id == scan.id).one()
    reviews = my_reviews(db, scan.id, user.id)
    draft = build_final_draft(prediction, reviews)
    return FinalDraft(
        scan_id=scan.id,
        review=ReviewProgress(**review_progress(prediction, reviews)),
        confirmed=[FinalFinding(**f) for f in draft["confirmed"]],
        rejected=[FinalFinding(**f) for f in draft["rejected"]],
        impression=draft["impression"],
        findings_text=draft["findings_text"],
        recommendations=draft["recommendations"],
        patient_findings=draft["patient_findings"],
    )


@router.post("/{scan_id}/doctor", response_model=DoctorReportState)
def save_doctor_report(
    scan_id: int,
    payload: DoctorReportIn,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> DoctorReportState:
    """Save a new version of my report on this scan; optionally sign it.

    Signing (approving) needs my confirmed/rejected verdict on every finding
    the model flagged; it freezes those verdicts into the signed version and
    releases the report to the patient. Signing with a follow-up interval on a
    scan that belongs to a patient also creates a reminder in their account.
    Saving without signing after approval is an amendment: only the latest
    version counts, so the report is withdrawn from the patient until the
    amendment is signed.
    """
    require_clinician(user)
    scan, report = _report_for(scan_id, db, user)
    unknown = [lb for lb in payload.patient_findings if lb not in PATIENT_LABELS]
    if unknown:
        raise HTTPException(422, f"Unknown findings: {unknown}")

    snapshot: list[dict] | None = None
    if payload.sign:
        prediction = db.query(Prediction).filter(Prediction.scan_id == scan.id).one()
        reviews = my_reviews(db, scan.id, user.id)
        progress = review_progress(prediction, reviews)
        if not progress["complete"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {
                    "message": "Confirm or reject every finding the AI flagged before "
                    "approving the report.",
                    "outstanding": progress["outstanding"],
                },
            )
        snapshot = final_findings(prediction, reviews)

    latest = latest_report(db, scan.id)
    now = datetime.now(timezone.utc)
    impression = payload.impression.strip()
    findings = payload.findings_text.strip()
    recs = payload.recommendations.strip()
    row = DoctorReport(
        scan_id=scan.id,
        version=(latest.version + 1) if latest else 1,
        author_id=user.id,
        impression=impression,
        findings_text=findings,
        recommendations=recs,
        patient_findings=list(dict.fromkeys(payload.patient_findings)),
        follow_up=payload.follow_up,
        follow_up_weeks=payload.follow_up_weeks,
        patient_note=(payload.patient_note or "").strip() or None,
        edit_ratio=_edit_ratio(_ai_draft(report), impression, findings, recs),
        created_at=now,
        signed_at=now if payload.sign else None,
        final_findings=snapshot,
    )
    db.add(row)
    scan.review_status = ReviewStatus.approved if payload.sign else ReviewStatus.in_review
    action = "report.sign" if payload.sign else ("report.amend" if latest else "report.draft")
    db.add(
        AuditLog(
            user_id=user.id,
            action=action,
            resource=f"scan:{scan.uuid}",
            detail=f"version {row.version}, edited {row.edit_ratio:.0%} of AI draft",
            ip_address=request.client.host if request.client else None,
        )
    )
    if payload.sign and payload.follow_up_weeks and scan.patient_id is not None:
        db.add(
            Reminder(
                patient_id=scan.patient_id,
                created_by_id=user.id,
                scan_id=scan.id,
                due_date=date.today() + timedelta(weeks=payload.follow_up_weeks),
                note=f"Follow-up chest X-ray / review ({payload.follow_up.value})",
            )
        )
    db.commit()
    return get_doctor_report(scan_id, db, user)


@router.get("/{scan_id}/patient-summary", response_model=PatientSummary)
def patient_summary(
    scan_id: int,
    lang: str = Query("en", pattern="^(en|hi|mr)$"),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
) -> PatientSummary:
    """Plain-language summary for the patient, only once a doctor has signed."""
    scan, _ = _report_for(scan_id, db, user)
    latest = latest_report(db, scan.id)
    if latest is None or not latest.signed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Awaiting doctor review. A plain-language summary is available once a doctor "
            "has reviewed and signed this report.",
        )
    built = build_summary(
        lang, list(latest.patient_findings or []), latest.follow_up.value, latest.follow_up_weeks
    )
    return PatientSummary(
        scan_id=scan.id,
        language=lang,  # type: ignore[arg-type]
        title=built["title"],
        headline=built["headline"],
        findings=built["findings"],
        no_findings_text=built["no_findings_text"],
        next_steps=built["next_steps"],
        doctor_note=latest.patient_note,
        doctor_note_label=built["doctor_note_label"],
        signed_by=latest.author.full_name or latest.author.username,
        signed_at=latest.signed_at,  # type: ignore[arg-type]
        disclaimer=built["disclaimer"],
    )


@router.get("/{scan_id}/pdf")
def report_pdf(
    scan_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)
) -> StreamingResponse:
    """Render the report as a PDF.

    Uses reportlab, not weasyprint: weasyprint needs a GTK3 runtime that fails
    to install on Windows for most students, and it was a hard dependency in v1
    purely for this one feature.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        HRFlowable,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    scan, report = _report_for(scan_id, db, user)
    payload = report.payload
    # Patients get the doctor-approved final report, and only once it exists.
    patient_view = not user.is_clinician
    if patient_view:
        require_released(db, user, scan)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        title=f"RadiScan Report {scan.uuid[:8]}",
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=15, spaceAfter=4)
    h2 = ParagraphStyle(
        "h2",
        parent=styles["Heading2"],
        fontSize=10.5,
        spaceBefore=10,
        spaceAfter=4,
        textColor=colors.HexColor("#334155"),
    )
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=9, leading=13)
    small = ParagraphStyle("small", parent=body, fontSize=7.5, textColor=colors.HexColor("#64748B"))

    story = [
        Paragraph("RadiScan AI &mdash; Chest Radiograph Analysis", h1),
        HRFlowable(width="100%", color=colors.HexColor("#CBD5E1"), spaceAfter=8),
    ]

    meta = [
        ["Scan ID", scan.uuid],
        ["Patient", scan.patient_username or scan.patient_ref or "-"],
        ["Scan date", f"{scan.created_at:%d %b %Y}"],
    ]
    if not patient_view:
        meta += [
            ["Generated", payload.get("generated_at", "-")],
            ["Model version", payload.get("model_version", "-")],
            ["Risk level", str(payload.get("risk_level", "-")).upper()],
        ]
    quality = (payload.get("technical") or {}).get("quality")
    if quality and not patient_view:
        meta.append(["Image quality", f"{quality['status'].upper()} - {quality['recommendation']}"])
    table = Table(meta, colWidths=[38 * mm, 130 * mm])
    table.setStyle(
        TableStyle(
            [
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#64748B")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("LINEBELOW", (0, 0), (-1, -2), 0.25, colors.HexColor("#E2E8F0")),
            ]
        )
    )
    story += [table, Spacer(1, 6)]

    signed = latest_report(db, scan.id)
    if signed is not None and signed.signed:

        def para(text: str) -> Paragraph:
            safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            return Paragraph(safe.replace("\n", "<br/>"), body)

        who = signed.author.full_name or signed.author.username
        story += [
            Paragraph("Final report &mdash; reviewed and approved by a doctor", h2),
            Paragraph(
                f"Approved by {who} (@{signed.author.username}) on "
                f"{signed.signed_at:%d %b %Y %H:%M} UTC &middot; version {signed.version}",
                small,
            ),
        ]
        verdicts = list(signed.final_findings or [])
        confirmed = [f for f in verdicts if f["decision"] == "confirmed"]
        rejected = [f for f in verdicts if f["decision"] == "rejected"]
        if confirmed:
            rows = [["Confirmed finding", "Source"]]
            for f in confirmed:
                if f.get("added_by_doctor"):
                    source = "Added by doctor"
                elif patient_view:
                    source = "AI suggestion, confirmed by doctor"
                else:
                    source = f"AI {f['model_probability'] * 100:.0f}%, confirmed by doctor"
                rows.append([f["label"], source])
            t = Table(rows, colWidths=[80 * mm, 88 * mm])
            t.setStyle(
                TableStyle(
                    [
                        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E2E8F0")),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            story += [Spacer(1, 4), t, Spacer(1, 6)]
        if rejected:
            story.append(
                Paragraph(
                    "<b>Ruled out on review:</b> " + ", ".join(f["label"] for f in rejected),
                    body,
                )
            )
        story += [Paragraph("<b>Impression</b>", body), para(signed.impression)]
        if signed.findings_text:
            story += [Paragraph("<b>Findings</b>", body), para(signed.findings_text)]
        if signed.recommendations:
            story += [Paragraph("<b>Recommendations</b>", body), para(signed.recommendations)]
        if signed.follow_up != FollowUp.none:
            weeks = f" in {signed.follow_up_weeks} weeks" if signed.follow_up_weeks else ""
            story.append(Paragraph(f"<b>Follow-up:</b> {signed.follow_up.value}{weeks}", body))
        if not patient_view:
            story += [Spacer(1, 4), Paragraph("Automated analysis (AI draft)", h2)]
    else:
        story.append(Paragraph("NOT YET REVIEWED BY A DOCTOR &mdash; automated analysis only.", h2))

    if patient_view:
        story += [
            Spacer(1, 10),
            HRFlowable(width="100%", color=colors.HexColor("#CBD5E1")),
            Paragraph(
                "This report was prepared with the help of RadiScan AI, a research "
                "decision-support prototype, and reviewed and approved by the doctor named "
                "above. Discuss it with your doctor.",
                small,
            ),
        ]
        doc.build(story)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="radiscan_final_{scan.uuid[:8]}.pdf"'
            },
        )

    story += [Paragraph("Impression", h2), Paragraph(payload.get("summary", ""), body)]

    positives = payload.get("positive_findings", [])
    if positives:
        story.append(Paragraph("Findings", h2))
        rows = [["Finding", "Probability", "95% CI", "Uncertainty", "Reliability"]]
        rows += [
            [
                f["label"],
                f"{f['probability'] * 100:.1f}%",
                f"{f['ci_low'] * 100:.0f}–{f['ci_high'] * 100:.0f}%",
                f"±{f['uncertainty']:.3f}",
                f["reliability"],
            ]
            for f in positives
        ]
        t = Table(rows, colWidths=[52 * mm, 26 * mm, 30 * mm, 28 * mm, 28 * mm])
        t.setStyle(
            TableStyle(
                [
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E2E8F0")),
                    ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story += [t]

    deferred = payload.get("deferred_findings", [])
    if deferred:
        story.append(Paragraph("Indeterminate &mdash; referred for human review", h2))
        for f in deferred:
            story.append(
                Paragraph(
                    f"{f['label']}: {f['probability'] * 100:.1f}% "
                    f"(95% CI {f['ci_low'] * 100:.0f}–{f['ci_high'] * 100:.0f}%), "
                    f"uncertainty ±{f['uncertainty']:.3f}",
                    body,
                )
            )

    story.append(Paragraph("Recommendations", h2))
    for i, rec in enumerate(payload.get("recommendations", []), 1):
        story.append(Paragraph(f"{i}. {rec}", body))

    negatives = payload.get("negative_findings", [])
    if negatives:
        story += [Paragraph("Negative for", h2), Paragraph(", ".join(negatives), body)]

    story += [
        Spacer(1, 10),
        HRFlowable(width="100%", color=colors.HexColor("#CBD5E1")),
        Paragraph(payload.get("disclaimer", ""), small),
    ]

    doc.build(story)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="radiscan_{scan.uuid[:8]}.pdf"'},
    )
