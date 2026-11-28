"""Doctor and patient accounts, and who can see whose history.

The properties under test:

* every doctor can see every patient's history (doctors review and approve
  all reports), and doctor accounts need the registration code;
* a patient sees their own history and nobody else's;
* seeing a record is not owning it: only the uploader deletes a scan.

The optional sharing endpoints (grants, share codes) still work, but no longer
gate what a doctor can see.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

DOCTOR_CODE = "test-doctor-code"  # matches tests/conftest.py

PREFIX = "/api/v1"


def _account(client, username: str, role: str) -> dict:
    payload = {
        "username": username,
        "email": f"{username}@example.com",
        "password": "a-strong-password",
        "full_name": username.title(),
        "role": role,
        **({"doctor_code": DOCTOR_CODE} if role == "doctor" else {}),
    }
    r = client.post(f"{PREFIX}/auth/register", json=payload)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    r = client.post(
        f"{PREFIX}/auth/login", data={"username": username, "password": "a-strong-password"}
    )
    return {"id": uid, "h": {"Authorization": f"Bearer {r.json()['access_token']}"}}


def _upload(client, who, png, **form):
    r = client.post(
        f"{PREFIX}/predict",
        headers=who["h"],
        files={"file": ("cxr.png", png, "image/png")},
        data=form,
    )
    return r


@pytest.fixture
def people(client):
    return {
        "pat": _account(client, "priya", "patient"),
        "doc": _account(client, "drmehta", "doctor"),
        "other": _account(client, "drother", "doctor"),
    }


def _share(client, people, doctor="drmehta"):
    r = client.post(
        f"{PREFIX}/sharing/grants", headers=people["pat"]["h"], json={"doctor_username": doctor}
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_admin_cannot_be_self_assigned(client):
    r = client.post(
        f"{PREFIX}/auth/register",
        json={
            "username": "sneaky",
            "email": "s@example.com",
            "password": "a-strong-password",
            "role": "admin",
        },
    )
    assert r.status_code == 422


def test_role_is_reported_by_me(client, people):
    assert client.get(f"{PREFIX}/auth/me", headers=people["doc"]["h"]).json()["role"] == "doctor"
    assert client.get(f"{PREFIX}/auth/me", headers=people["pat"]["h"]).json()["role"] == "patient"


def test_patient_upload_joins_own_history(client, people, png_bytes):
    scan_id = _upload(client, people["pat"], png_bytes).json()["scan_id"]
    mine = client.get(f"{PREFIX}/predict/scans", headers=people["pat"]["h"]).json()
    item = next(i for i in mine["items"] if i["id"] == scan_id)
    assert item["patient_id"] == people["pat"]["id"]
    assert item["patient_username"] == "priya"
    assert item["review_status"] == "pending_review"


def test_every_doctor_sees_every_patient(client, people, png_bytes):
    """No grant needed: any doctor can open any patient's scans and history."""
    scan_id = _upload(client, people["pat"], png_bytes).json()["scan_id"]
    pid = people["pat"]["id"]
    for doc in (people["doc"], people["other"]):
        assert (
            client.get(f"{PREFIX}/predict/results/{scan_id}", headers=doc["h"]).status_code == 200
        )
        assert client.get(f"{PREFIX}/reports/{scan_id}", headers=doc["h"]).status_code == 200
        hist = client.get(f"{PREFIX}/sharing/patients/{pid}/history", headers=doc["h"])
        assert hist.status_code == 200
        assert [i["scan_id"] for i in hist.json()["items"]] == [scan_id]
        assert hist.json()["items"][0]["probabilities"]  # findings available for comparison
        assert client.get(f"{PREFIX}/predict/scans", headers=doc["h"]).json()["total"] == 1


def test_patient_directory_lists_all_patients(client, people, png_bytes):
    _account(client, "rahul", "patient")
    _upload(client, people["pat"], png_bytes)
    rows = client.get(f"{PREFIX}/patients", headers=people["other"]["h"]).json()
    by_name = {r["username"]: r for r in rows}
    assert set(by_name) == {"priya", "rahul"}  # patients only, no doctors
    assert by_name["priya"]["scans"] == 1 and by_name["priya"]["pending_review"] == 1
    assert rows[0]["username"] == "priya"  # awaiting review sorts first
    assert [
        r["username"]
        for r in client.get(f"{PREFIX}/patients?q=rah", headers=people["doc"]["h"]).json()
    ] == ["rahul"]
    assert client.get(f"{PREFIX}/patients", headers=people["pat"]["h"]).status_code == 403


def test_patients_see_only_their_own_history(client, people, png_bytes):
    other_patient = _account(client, "rahul", "patient")
    scan_id = _upload(client, people["pat"], png_bytes).json()["scan_id"]
    pid = people["pat"]["id"]
    assert (
        client.get(f"{PREFIX}/predict/status/{scan_id}", headers=other_patient["h"]).status_code
        == 404
    )
    assert (
        client.get(
            f"{PREFIX}/sharing/patients/{pid}/history", headers=other_patient["h"]
        ).status_code
        == 404
    )
    assert client.get(f"{PREFIX}/predict/scans", headers=other_patient["h"]).json()["total"] == 0
    # The patient's own history lists the scan but none of the model's output.
    own = client.get(f"{PREFIX}/sharing/patients/{pid}/history", headers=people["pat"]["h"])
    item = own.json()["items"][0]
    assert item["scan_id"] == scan_id and item["review_status"] == "pending_review"
    assert item["probabilities"] == {} and item["risk_level"] is None


def test_doctor_registration_needs_the_code(client):
    base = {"email": "x@example.com", "password": "a-strong-password", "role": "doctor"}
    r = client.post(f"{PREFIX}/auth/register", json={**base, "username": "nocode"})
    assert r.status_code == 403
    r = client.post(
        f"{PREFIX}/auth/register",
        json={**base, "username": "wrongcode", "doctor_code": "guess"},
    )
    assert r.status_code == 403
    r = client.post(
        f"{PREFIX}/auth/register",
        json={**base, "username": "realdoc", "doctor_code": DOCTOR_CODE},
    )
    assert r.status_code == 201 and r.json()["role"] == "doctor"
    # Patients need no code.
    r = client.post(
        f"{PREFIX}/auth/register",
        json={**base, "email": "p@example.com", "username": "pat2", "role": "patient"},
    )
    assert r.status_code == 201


def test_doctor_registration_closed_without_a_configured_code(client, monkeypatch):
    from services.api.routes import auth as auth_mod

    monkeypatch.setattr(auth_mod.settings, "doctor_signup_code", "")
    monkeypatch.setattr(auth_mod.settings, "debug", False)
    r = client.post(
        f"{PREFIX}/auth/register",
        json={
            "username": "anydoc",
            "email": "a@example.com",
            "password": "a-strong-password",
            "role": "doctor",
            "doctor_code": "anything",
        },
    )
    assert r.status_code == 403


def test_sharing_still_works_but_is_optional(client, people):
    _share(client, people)
    grants = client.get(f"{PREFIX}/sharing/grants", headers=people["doc"]["h"]).json()
    assert [g["patient_username"] for g in grants] == ["priya"]
    mine = client.get(f"{PREFIX}/sharing/grants", headers=people["pat"]["h"]).json()
    assert [g["doctor_username"] for g in mine] == ["drmehta"]


def test_sharing_twice_is_idempotent(client, people):
    a, b = _share(client, people), _share(client, people)
    assert a["id"] == b["id"]
    assert len(client.get(f"{PREFIX}/sharing/grants", headers=people["pat"]["h"]).json()) == 1


def test_doctor_upload_joins_any_patients_history(client, people, png_bytes):
    r = _upload(client, people["doc"], png_bytes, patient_username="nobody")
    assert r.status_code == 404  # no such patient

    scan_id = _upload(client, people["doc"], png_bytes, patient_username="priya").json()["scan_id"]
    # ...and the patient sees the doctor's upload in their own history.
    hist = client.get(
        f"{PREFIX}/sharing/patients/{people['pat']['id']}/history", headers=people["pat"]["h"]
    ).json()
    assert scan_id in [i["scan_id"] for i in hist["items"]]
    assert hist["items"][0]["uploaded_by"] == "drmehta"


def test_doctor_unlinked_upload_still_works(client, people, png_bytes):
    r = _upload(client, people["doc"], png_bytes, patient_ref="anon-17")
    assert r.status_code == 202
    res = client.get(
        f"{PREFIX}/predict/results/{r.json()['scan_id']}", headers=people["doc"]["h"]
    ).json()
    assert res["patient_id"] is None


def test_revoking_a_grant_does_not_hide_records_from_doctors(client, people, png_bytes):
    pat_scan = _upload(client, people["pat"], png_bytes).json()["scan_id"]
    grant = _share(client, people)
    r = client.delete(f"{PREFIX}/sharing/grants/{grant['id']}", headers=people["pat"]["h"])
    assert r.status_code == 204
    assert (
        client.get(f"{PREFIX}/predict/results/{pat_scan}", headers=people["doc"]["h"]).status_code
        == 200
    )


def test_only_patients_grant_and_only_to_doctors(client, people):
    r = client.post(
        f"{PREFIX}/sharing/grants", headers=people["doc"]["h"], json={"doctor_username": "drother"}
    )
    assert r.status_code == 403
    _account(client, "rahul", "patient")
    r = client.post(
        f"{PREFIX}/sharing/grants", headers=people["pat"]["h"], json={"doctor_username": "rahul"}
    )
    assert r.status_code == 404


def test_patient_cannot_revoke_someone_elses_grant(client, people):
    grant = _share(client, people)
    other_patient = _account(client, "rahul", "patient")
    r = client.delete(f"{PREFIX}/sharing/grants/{grant['id']}", headers=other_patient["h"])
    assert r.status_code == 404


def test_seeing_is_not_deleting(client, people, png_bytes):
    scan_id = _upload(client, people["pat"], png_bytes).json()["scan_id"]
    assert (
        client.delete(f"{PREFIX}/predict/{scan_id}", headers=people["doc"]["h"]).status_code == 403
    )
    assert (
        client.delete(f"{PREFIX}/predict/{scan_id}", headers=people["pat"]["h"]).status_code == 204
    )


def test_history_views_are_audited(client, people):
    from services.api.db import session as session_mod
    from services.api.db.models import AuditLog

    client.get(
        f"{PREFIX}/sharing/patients/{people['pat']['id']}/history", headers=people["doc"]["h"]
    )
    db = session_mod.SessionLocal()
    try:
        actions = {a.action for a in db.query(AuditLog).all()}
    finally:
        db.close()
    assert "history.view" in actions


def test_old_database_is_upgraded_in_place(tmp_path):
    """A scans table from before the split gains its new columns without data loss."""
    import sqlalchemy as sa

    from services.api.db.migrate import upgrade

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        c.execute(sa.text("CREATE TABLE scans (id INTEGER PRIMARY KEY, user_id INTEGER)"))
        c.execute(sa.text("INSERT INTO scans (id, user_id) VALUES (1, 1)"))

    assert upgrade(engine) == ["scans.patient_id", "scans.review_status"]
    assert upgrade(engine) == []  # idempotent
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT id, patient_id, review_status FROM scans")).all() == [
            (1, None, None)
        ]


def test_review_status_is_backfilled_from_existing_reports(tmp_path):
    """Upgrading a database with reports puts each study in the right state."""
    import sqlalchemy as sa

    from services.api.db.migrate import upgrade

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        c.execute(
            sa.text(
                "CREATE TABLE scans (id INTEGER PRIMARY KEY, user_id INTEGER, "
                "patient_id INTEGER, status VARCHAR(10))"
            )
        )
        c.execute(
            sa.text(
                "CREATE TABLE doctor_reports (id INTEGER PRIMARY KEY, scan_id INTEGER, "
                "version INTEGER, signed_at DATETIME)"
            )
        )
        c.execute(sa.text("CREATE TABLE finding_reviews (id INTEGER PRIMARY KEY, scan_id INTEGER)"))
        c.execute(
            sa.text(
                "INSERT INTO scans (id, user_id, status) VALUES "
                "(1, 1, 'completed'), (2, 1, 'completed'), (3, 1, 'completed'), "
                "(4, 1, 'completed'), (5, 1, 'failed')"
            )
        )
        # 1: signed. 2: signed then amended (latest unsigned). 3: reviewed only.
        c.execute(
            sa.text(
                "INSERT INTO doctor_reports (scan_id, version, signed_at) VALUES "
                "(1, 1, '2026-01-01'), (2, 1, '2026-01-01'), (2, 2, NULL)"
            )
        )
        c.execute(sa.text("INSERT INTO finding_reviews (scan_id) VALUES (3)"))

    applied = upgrade(engine)
    assert "scans.review_status" in applied and "doctor_reports.final_findings" in applied
    with engine.connect() as c:
        got = dict(c.execute(sa.text("SELECT id, review_status FROM scans")).all())
    assert got == {1: "approved", 2: "in_review", 3: "in_review", 4: "pending_review", 5: None}
