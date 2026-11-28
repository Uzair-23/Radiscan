"""Doctor review and approval: confirm the AI's findings, then the final report.

The workflow under test:

1. A patient uploads; the scan is analysed and is ``pending_review``.
2. The patient sees no AI output -- only that the scan awaits review.
3. A doctor confirms or rejects each finding the model flagged (and may add
   one it missed); the scan is ``in_review``.
4. Signing is refused until every flagged finding has a confirmed/rejected
   verdict. The final report is generated from the confirmed findings.
5. Once signed the scan is ``approved`` and the patient sees the final report.

Throughout, the stored model prediction is never modified.
"""

from __future__ import annotations

import pytest

from radiscan.constants import CHEXPERT_LABELS

pytest.importorskip("fastapi")

DOCTOR_CODE = "test-doctor-code"  # matches tests/conftest.py
PREFIX = "/api/v1"


def _account(client, username: str, role: str) -> dict:
    r = client.post(
        f"{PREFIX}/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": "a-strong-password",
            "full_name": username.title(),
            "role": role,
            **({"doctor_code": DOCTOR_CODE} if role == "doctor" else {}),
        },
    )
    assert r.status_code == 201, r.text
    r = client.post(
        f"{PREFIX}/auth/login", data={"username": username, "password": "a-strong-password"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _db():
    from services.api.db import session as session_mod

    return session_mod.SessionLocal()


@pytest.fixture
def people(client):
    return {
        "pat": _account(client, "priya", "patient"),
        "doc": _account(client, "drmehta", "doctor"),
        "other": _account(client, "drother", "doctor"),
    }


@pytest.fixture
def scan(client, people, png_bytes):
    """A patient's scan whose model calls are fixed: Pleural Effusion and
    Cardiomegaly positive, Pneumothorax deferred, everything else negative."""
    from services.api.db.models import Prediction

    r = client.post(
        f"{PREFIX}/predict",
        headers=people["pat"],
        files={"file": ("cxr.png", png_bytes, "image/png")},
    )
    assert r.status_code == 202, r.text
    sid = r.json()["scan_id"]
    calls = {"Pleural Effusion": 0.85, "Cardiomegaly": 0.7, "Pneumothorax": 0.5}
    with _db() as db:
        p = db.query(Prediction).filter(Prediction.scan_id == sid).one()
        probs, stds, cis, thr = {}, {}, {}, {}
        for label in p.label_set:
            prob = calls.get(label, 0.05)
            probs[label] = prob
            stds[label] = 0.01
            cis[label] = (
                [prob - 0.1, prob + 0.1] if label == "Pneumothorax" else [prob - 0.01, prob + 0.01]
            )
            thr[label] = 0.5
        p.probabilities, p.uncertainties, p.confidence_intervals, p.thresholds = (
            probs,
            stds,
            cis,
            thr,
        )
        db.commit()
    return sid


def _review(client, h, sid, **decisions):
    body = {
        "reviews": [{"label": k.replace("_", " "), "decision": v} for k, v in decisions.items()]
    }
    r = client.put(f"{PREFIX}/reviews/{sid}", headers=h, json=body)
    assert r.status_code == 200, r.text


def _status(client, h, sid) -> str:
    items = client.get(f"{PREFIX}/predict/scans", headers=h).json()["items"]
    return next(i for i in items if i["id"] == sid)["review_status"]


def _sign(client, h, sid, **extra):
    draft = client.get(f"{PREFIX}/reports/{sid}/final-draft", headers=h).json()
    body = {
        "impression": draft["impression"],
        "findings_text": draft["findings_text"],
        "recommendations": draft["recommendations"],
        "patient_findings": draft["patient_findings"],
        "sign": True,
        **extra,
    }
    return client.post(f"{PREFIX}/reports/{sid}/doctor", headers=h, json=body)


# --------------------------------------------------------------------------
def test_patient_sees_no_ai_output_before_approval(client, people, scan):
    pat = people["pat"]
    assert _status(client, pat, scan) == "pending_review"
    for path in (
        f"/predict/results/{scan}",
        f"/predict/enhanced/{scan}",
        f"/predict/heatmap/{scan}/Pleural_Effusion",
        f"/predict/compare/{scan}",
    ):
        assert client.get(f"{PREFIX}{path}", headers=pat).status_code == 403, path
    for path in (f"/reports/{scan}", f"/reports/{scan}/pdf", f"/reports/{scan}/patient-summary"):
        assert client.get(f"{PREFIX}{path}", headers=pat).status_code == 409, path
    state = client.get(f"{PREFIX}/reports/{scan}/doctor", headers=pat).json()
    assert state["status"] == "none" and state["review_status"] == "pending_review"
    # The patient can still see their own upload and its processing status.
    assert client.get(f"{PREFIX}/predict/status/{scan}", headers=pat).status_code == 200
    assert client.get(f"{PREFIX}/predict/image/{scan}", headers=pat).status_code == 200


def test_review_progress_lists_flagged_findings(client, people, scan):
    doc = people["doc"]
    prog = client.get(f"{PREFIX}/reviews/{scan}/progress", headers=doc).json()
    assert prog["flagged"] == ["Pleural Effusion", "Cardiomegaly", "Pneumothorax"]
    assert prog["outstanding"] == prog["flagged"] and prog["complete"] is False
    assert client.get(f"{PREFIX}/reviews/{scan}/progress", headers=people["pat"]).status_code == 403


def test_signing_is_refused_until_every_flagged_finding_is_decided(client, people, scan):
    doc = people["doc"]
    r = _sign(client, doc, scan)
    assert r.status_code == 409
    assert set(r.json()["detail"]["outstanding"]) == {
        "Pleural Effusion",
        "Cardiomegaly",
        "Pneumothorax",
    }

    _review(client, doc, scan, Pleural_Effusion="confirmed", Cardiomegaly="rejected")
    assert _status(client, doc, scan) == "in_review"
    r = _sign(client, doc, scan)
    assert r.status_code == 409 and r.json()["detail"]["outstanding"] == ["Pneumothorax"]

    # "Unsure" is not a decision the report can be signed on.
    _review(client, doc, scan, Pneumothorax="unsure")
    assert _sign(client, doc, scan).status_code == 409

    # Another doctor's verdicts do not count for me.
    _review(client, people["other"], scan, Pneumothorax="rejected")
    assert _sign(client, doc, scan).status_code == 409

    _review(client, doc, scan, Pneumothorax="rejected")
    r = _sign(client, doc, scan)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "signed" and r.json()["review_status"] == "approved"


def test_final_report_is_built_from_confirmed_findings(client, people, scan):
    doc = people["doc"]
    # Confirm one AI finding, reject one, rule out the deferred one, and add a
    # finding the model did not flag.
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="confirmed",
        Cardiomegaly="rejected",
        Pneumothorax="rejected",
        Atelectasis="confirmed",
    )
    draft = client.get(f"{PREFIX}/reports/{scan}/final-draft", headers=doc).json()
    assert draft["review"]["complete"] is True
    assert [f["label"] for f in draft["confirmed"]] == ["Pleural Effusion", "Atelectasis"]
    added = {f["label"]: f["added_by_doctor"] for f in draft["confirmed"]}
    assert added == {"Pleural Effusion": False, "Atelectasis": True}
    assert {f["label"] for f in draft["rejected"]} == {"Cardiomegaly", "Pneumothorax"}
    assert "Pleural Effusion" in draft["impression"] and "Atelectasis" in draft["impression"]
    assert "Cardiomegaly" not in draft["impression"]
    assert "Cardiomegaly" in draft["findings_text"]  # listed as ruled out
    assert set(draft["patient_findings"]) == {"Pleural Effusion", "Atelectasis"}

    signed = _sign(client, doc, scan).json()
    final = signed["latest"]["final_findings"]
    assert {(f["label"], f["decision"]) for f in final} == {
        ("Pleural Effusion", "confirmed"),
        ("Atelectasis", "confirmed"),
        ("Cardiomegaly", "rejected"),
        ("Pneumothorax", "rejected"),
    }


def test_no_confirmed_findings_gives_a_normal_report(client, people, scan):
    doc = people["doc"]
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="rejected",
        Cardiomegaly="rejected",
        Pneumothorax="rejected",
    )
    draft = client.get(f"{PREFIX}/reports/{scan}/final-draft", headers=doc).json()
    assert draft["confirmed"] == [] and draft["patient_findings"] == []
    assert "No significant abnormality" in draft["impression"]


def test_patient_sees_final_report_after_approval(client, people, scan):
    doc, pat = people["doc"], people["pat"]
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="confirmed",
        Cardiomegaly="rejected",
        Pneumothorax="rejected",
    )
    assert (
        _sign(client, doc, scan, patient_note="Let us check again in 6 weeks.").status_code == 200
    )
    assert _status(client, pat, scan) == "approved"

    report = client.get(f"{PREFIX}/reports/{scan}", headers=pat)
    assert report.status_code == 200
    body = report.json()["report"]
    assert body["kind"] == "final" and body["signed_by"] == "Drmehta"
    assert [f["label"] for f in body["final_findings"] if f["decision"] == "confirmed"] == [
        "Pleural Effusion"
    ]
    assert "disclaimer" not in body and "positive_findings" not in body  # not the AI report

    state = client.get(f"{PREFIX}/reports/{scan}/doctor", headers=pat).json()
    assert state["status"] == "signed" and state["latest"]["final_findings"]
    summary = client.get(f"{PREFIX}/reports/{scan}/patient-summary", headers=pat)
    assert summary.status_code == 200
    assert [f["label"] for f in summary.json()["findings"]] == ["Pleural Effusion"]
    pdf = client.get(f"{PREFIX}/reports/{scan}/pdf", headers=pat)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"

    # Raw model output stays doctor-only even after approval.
    assert client.get(f"{PREFIX}/predict/results/{scan}", headers=pat).status_code == 403


def test_amending_withdraws_the_report_until_re_signed(client, people, scan):
    doc, pat = people["doc"], people["pat"]
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="confirmed",
        Cardiomegaly="rejected",
        Pneumothorax="rejected",
    )
    assert _sign(client, doc, scan).status_code == 200

    amend = client.post(
        f"{PREFIX}/reports/{scan}/doctor",
        headers=doc,
        json={"impression": "Amended wording.", "sign": False},
    )
    assert amend.status_code == 200 and amend.json()["status"] == "draft"
    assert _status(client, doc, scan) == "in_review"
    assert client.get(f"{PREFIX}/reports/{scan}", headers=pat).status_code == 409

    assert _sign(client, doc, scan).status_code == 200
    assert _status(client, pat, scan) == "approved"
    assert client.get(f"{PREFIX}/reports/{scan}", headers=pat).status_code == 200


def test_another_patient_cannot_see_the_approved_report(client, people, scan):
    doc = people["doc"]
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="confirmed",
        Cardiomegaly="rejected",
        Pneumothorax="rejected",
    )
    _sign(client, doc, scan)
    stranger = _account(client, "rahul", "patient")
    assert client.get(f"{PREFIX}/reports/{scan}", headers=stranger).status_code == 404
    assert client.get(f"{PREFIX}/reports/{scan}/pdf", headers=stranger).status_code == 404


def test_workflow_never_changes_the_model_prediction(client, people, scan):
    """Reviewing and approving are bookkeeping around the prediction, not edits to it."""
    from services.api.db.models import Prediction, Report

    def snapshot():
        with _db() as db:
            p = db.query(Prediction).filter(Prediction.scan_id == scan).one()
            r = db.query(Report).filter(Report.prediction_id == p.id).one()
            return (
                dict(p.probabilities),
                dict(p.uncertainties),
                dict(p.confidence_intervals),
                dict(p.thresholds),
                p.risk_level,
                p.model_version,
                p.temperature,
                r.payload,
            )

    before = snapshot()
    doc = people["doc"]
    _review(
        client,
        doc,
        scan,
        Pleural_Effusion="rejected",
        Cardiomegaly="rejected",
        Pneumothorax="confirmed",
        Edema="confirmed",
    )
    assert _sign(client, doc, scan).status_code == 200
    assert snapshot() == before
    # The doctor's view of the AI output is unchanged too.
    res = client.get(f"{PREFIX}/predict/results/{scan}", headers=doc).json()
    assert {f["label"]: f["probability"] for f in res["findings"]} == before[0]
    assert set(before[0]) == set(CHEXPERT_LABELS)
