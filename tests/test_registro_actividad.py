"""
Hermetic tests for «Actividad» (docs/AUDIT_LOG_PLAN.md): the change log
(SQLAlchemy hooks), the request log (AuditMiddleware), client errors, session
recordings (local-disk storage) and the viewer gate. Own SQLite file behind a
get_db override; no real DB, no R2, no network.

Run: venv/bin/python -m pytest tests/test_registro_actividad.py -q
"""

import gzip
import json
import os
import tempfile
import uuid

import pytest
from fastapi import Body, Depends, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from auth import verify_google_token
from main import app
from models import (
    AuditChange,
    AuditRequest,
    Base,
    ClientEvent,
    ReplaySession,
    StorefrontPageCategory,
    TaskUser,
    get_db,
)
from services import audit, audit_context

_tmpdir = tempfile.mkdtemp(prefix="audit_tests_")
engine = create_engine(
    f"sqlite:///{os.path.join(_tmpdir, 'audit.db')}",
    connect_args={"check_same_thread": False},
)
Base.metadata.create_all(bind=engine)
TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

client = TestClient(app, raise_server_exceptions=False)

HERNAN = "hernan@example.com"
JARED = "jared@example.com"
_current_user = {"email": HERNAN}
_saved: dict = {}


def _override_get_db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


def _override_user():
    audit_context.set_actor(_current_user["email"])
    return dict(_current_user)


# Throwaway routes that behave like real ones (same get_db, same models).
def _set_category(handle: str, slug: str, db: Session = Depends(get_db)):
    row = db.get(StorefrontPageCategory, handle)
    if row is None:
        row = StorefrontPageCategory(handle=handle, category_slug=slug)
        db.add(row)
    else:
        row.category_slug = slug
    db.commit()
    return {"ok": True}


def _set_then_fail(handle: str, db: Session = Depends(get_db)):
    row = db.get(StorefrontPageCategory, handle)
    row.category_slug = "nunca-guardado"
    db.flush()
    db.rollback()
    raise HTTPException(
        status_code=409, detail="El precio está abajo del mínimo ($26,808.40)"
    )


def _bulk(db: Session = Depends(get_db)):
    n = (
        db.query(StorefrontPageCategory)
        .filter(StorefrontPageCategory.category_slug == "a")
        .update({"category_slug": "b"}, synchronize_session=False)
    )
    db.commit()
    return {"n": n}


def _boom(payload: dict = Body(default={}), db: Session = Depends(get_db)):
    raise RuntimeError("se rompió calcular el piso")


for path, fn, method in (
    ("/__audit_test/category", _set_category, "POST"),
    ("/__audit_test/fail", _set_then_fail, "POST"),
    ("/__audit_test/bulk", _bulk, "POST"),
    ("/__audit_test/boom", _boom, "POST"),
):
    app.add_api_route(
        path, fn, methods=[method], dependencies=[Depends(verify_google_token)]
    )


def setup_module(module):
    for dep in (get_db, verify_google_token):
        if dep in app.dependency_overrides:
            _saved[dep] = app.dependency_overrides[dep]
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[verify_google_token] = _override_user
    audit.session_factory = TestingSession
    audit.WRITE_SYNC = True
    audit.reset_table_check()
    os.environ["REPLAY_STORAGE_DIR"] = os.path.join(_tmpdir, "replays")
    db = TestingSession()
    db.add(TaskUser(email=HERNAN, display_name="Hernán"))
    db.commit()
    db.close()


def teardown_module(module):
    for dep in (get_db, verify_google_token):
        app.dependency_overrides.pop(dep, None)
    app.dependency_overrides.update(_saved)
    audit.session_factory = None
    audit.WRITE_SYNC = False
    os.environ.pop("REPLAY_STORAGE_DIR", None)


@pytest.fixture(autouse=True)
def _as_hernan(monkeypatch):
    _current_user["email"] = HERNAN
    monkeypatch.setenv("AUDIT_VIEWER_EMAILS", JARED)
    monkeypatch.delenv("DISABLE_AUTH", raising=False)
    import routes.audit as ra

    monkeypatch.setattr(ra, "DISABLE_AUTH", False)
    yield


def _as(email):
    _current_user["email"] = email


def _db():
    return TestingSession()


def _sid():
    return str(uuid.uuid4())


# ---------------------------------------------------------------- change log


def test_insert_and_update_are_logged_with_who_and_old_new():
    sid = _sid()
    h = {"X-Replay-Session": sid, "X-Client-Request-Id": _sid()}
    assert (
        client.post(
            "/__audit_test/category?handle=kit-solar-1000&slug=energia", headers=h
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/__audit_test/category?handle=kit-solar-1000&slug=invernaderos", headers=h
        ).status_code
        == 200
    )
    db = _db()
    rows = (
        db.query(AuditChange)
        .filter(AuditChange.row_id == "kit-solar-1000")
        .order_by(AuditChange.id)
        .all()
    )
    assert [r.action for r in rows] == ["insert", "update"]
    assert rows[0].changes["category_slug"] == [None, "energia"]
    assert rows[1].changes == {"category_slug": ["energia", "invernaderos"]}
    assert {r.actor for r in rows} == {HERNAN}
    assert {r.actor_kind for r in rows} == {"user"}
    assert {r.replay_session_id for r in rows} == {sid}
    # the request rows exist and link to the same request key
    req = (
        db.query(AuditRequest)
        .filter(AuditRequest.request_key == rows[1].request_key)
        .one()
    )
    assert req.method == "POST" and req.status == 200 and req.actor == HERNAN
    assert req.request_body is None  # bodies only when it failed
    db.close()


def test_rolled_back_change_leaves_no_rows_and_failure_is_logged():
    client.post("/__audit_test/category?handle=malla-90&slug=a")
    before = _db().query(AuditChange).filter(AuditChange.row_id == "malla-90").count()
    res = client.post(
        "/__audit_test/fail?handle=malla-90",
        headers={"X-Client-Request-Id": "11111111-2222-3333-4444-555555555555"},
    )
    assert res.status_code == 409
    db = _db()
    assert (
        db.query(AuditChange).filter(AuditChange.row_id == "malla-90").count() == before
    )
    req = (
        db.query(AuditRequest)
        .filter(
            AuditRequest.client_request_id == "11111111-2222-3333-4444-555555555555"
        )
        .one()
    )
    assert req.status == 409
    assert "abajo del mínimo" in req.error_detail
    assert req.actor == HERNAN
    db.close()


def test_bulk_update_is_one_row_with_count():
    client.post("/__audit_test/category?handle=bulk-1&slug=a")
    client.post("/__audit_test/category?handle=bulk-2&slug=a")
    res = client.post("/__audit_test/bulk")
    assert res.status_code == 200 and res.json()["n"] >= 2
    db = _db()
    row = (
        db.query(AuditChange)
        .filter(AuditChange.action == "bulk_update")
        .order_by(AuditChange.id.desc())
        .first()
    )
    assert row is not None
    assert row.changes["rows"] >= 2
    assert "storefront_page_category" in row.changes["sql"]
    assert row.actor == HERNAN
    db.close()


def test_500_keeps_traceback_and_user_gets_json():
    res = client.post("/__audit_test/boom", json={"price": 1, "password": "x"})
    assert res.status_code == 500
    assert "Avísale a Jared" in res.json()["detail"]
    db = _db()
    req = db.query(AuditRequest).filter(AuditRequest.path == "/__audit_test/boom").one()
    assert req.status == 500
    assert "se rompió calcular el piso" in (req.traceback or "")
    body = json.loads(req.request_body)
    assert body == {"price": 1, "password": "<oculto>"}
    db.close()


def test_job_calls_are_attributed_to_the_job_not_a_person(monkeypatch):
    monkeypatch.setenv("JOB_TRIGGER_SECRET", "s3cret")
    res = client.post(
        "/jobs/audit/prune?dry_run=true", headers={"X-Job-Token": "s3cret"}
    )
    assert res.status_code == 200
    req = (
        _db().query(AuditRequest).filter(AuditRequest.path == "/jobs/audit/prune").one()
    )
    assert req.actor_kind == "job" and req.actor == "job:/jobs/audit/prune"


def test_scripts_without_a_request_are_marked_script():
    db = _db()
    db.add(StorefrontPageCategory(handle="desde-script", category_slug="x"))
    db.commit()
    row = db.query(AuditChange).filter(AuditChange.row_id == "desde-script").one()
    assert row.actor_kind in ("script", "job")
    assert row.actor  # script:<name> or "system" inside the web process
    db.close()


def test_public_successful_get_is_not_logged():
    before = _db().query(AuditRequest).count()
    client.get("/health")
    client.get("/audit/viewer")
    assert _db().query(AuditRequest).count() == before


# ---------------------------------------------------------------- client errors


def _events(session_id, *events):
    return client.post(
        "/audit/client-events", json={"session_id": session_id, "events": list(events)}
    )


def test_client_errors_group_by_message_and_search_ignores_accents():
    sid = _sid()
    for price in ("26,808.40", "31,098.00"):
        res = _events(
            sid,
            {
                "kind": "api_error",
                "message": f"El precio está abajo del mínimo (${price}). Sube el precio.",
                "status": 409,
                "method": "PUT",
                "endpoint": "/products/979",
                "ts": 1765400000000,
                "url": "https://impag-admin-app.vercel.app/products/979/edit",
            },
        )
        assert res.status_code == 200
    _events(
        sid,
        {
            "kind": "js_error",
            "message": "Cannot read properties of undefined",
            "detail": {"stack": "x" * 9000},
        },
    )

    _as(JARED)
    groups = client.get("/audit/errors?days=7").json()["data"]
    precio = [g for g in groups if g["kind"] == "api_error"]
    assert len(precio) == 1 and precio[0]["count"] == 2
    assert precio[0]["people"] == [{"email": HERNAN, "name": "Hernán"}]
    assert precio[0]["last_session_id"] == sid

    for q in ("MINIMO", "mínimo", "abajo minimo", "products/979"):
        found = client.get("/audit/errors", params={"days": 7, "q": q}).json()["data"]
        assert [g["kind"] for g in found] == ["api_error"], q
    assert client.get("/audit/errors", params={"q": "x" * 200}).json()["data"] == []
    assert client.get("/audit/errors", params={"q": ""}).status_code == 200

    occ = client.get(f"/audit/errors/{precio[0]['fingerprint']}").json()["data"]
    assert len(occ) == 2 and occ[0]["endpoint"] == "/products/979"
    js = next(g for g in groups if g["kind"] == "js_error")
    detail = client.get(f"/audit/errors/{js['fingerprint']}").json()["data"][0][
        "detail"
    ]
    assert len(detail["stack"]) <= 4000


def test_server_500_without_browser_report_appears_as_server_error():
    client.post("/__audit_test/boom", json={})
    _as(JARED)
    groups = client.get("/audit/errors?kind=server_error").json()["data"]
    assert any(g["endpoint"] == "/__audit_test/boom" for g in groups)
    fp = next(g for g in groups if g["endpoint"] == "/__audit_test/boom")["fingerprint"]
    occ = client.get(f"/audit/errors/{fp}").json()["data"]
    assert occ and "se rompió" in occ[0]["request"]["traceback"]


def test_bad_client_event_payloads():
    assert (
        client.post(
            "/audit/client-events", json={"events": [{"kind": "x"}]}
        ).status_code
        == 422
    )
    too_many = [{"kind": "js_error", "message": "m"}] * 51
    assert (
        client.post("/audit/client-events", json={"events": too_many}).status_code
        == 422
    )
    res = _events("not-a-uuid", {"kind": "weird", "message": "  "})
    assert res.status_code == 200
    row = _db().query(ClientEvent).order_by(ClientEvent.id.desc()).first()
    assert (
        row.kind == "js_error"
        and row.message == "(sin mensaje)"
        and row.replay_session_id is None
    )


# ---------------------------------------------------------------- recordings


def _chunk(sid, seq, events, gz=True, **params):
    raw = json.dumps(events).encode()
    body = gzip.compress(raw) if gz else raw
    q = {"seq": seq, "gz": 1 if gz else 0, **params}
    return client.post(f"/audit/replay/{sid}/chunk", params=q, content=body)


def test_recording_upload_list_and_replay():
    sid = _sid()
    ev0 = [
        {"type": 4, "timestamp": 1000, "data": {"href": "x"}},
        {"type": 2, "timestamp": 1001, "data": {}},
    ]
    ev1 = [{"type": 3, "timestamp": 61000, "data": {}}]
    assert (
        _chunk(
            sid, 0, ev0, first_ts=1000, last_ts=1001, url="https://a/hoy"
        ).status_code
        == 200
    )
    assert (
        _chunk(
            sid,
            1,
            ev1,
            gz=False,
            first_ts=61000,
            last_ts=61000,
            url="https://a/productos",
        ).status_code
        == 200
    )
    # retry of the same chunk overwrites, doesn't duplicate
    assert _chunk(sid, 1, ev1, first_ts=61000, last_ts=61000).status_code == 200
    _events(sid, {"kind": "toast", "message": "No se pudo guardar", "ts": 30000})

    db = _db()
    s = db.get(ReplaySession, sid)
    assert s.actor == HERNAN and s.chunk_count == 2 and s.error_count == 1
    assert s.first_url == "https://a/hoy" and s.last_url == "https://a/productos"
    db.close()

    # Hernán can record but not watch
    assert client.get("/audit/sessions").status_code == 403
    assert client.get(f"/audit/sessions/{sid}/chunks/0").status_code == 403
    assert client.get("/audit/viewer").json()["data"]["can_view"] is False

    _as(JARED)
    assert client.get("/audit/viewer").json()["data"]["can_view"] is True
    listed = client.get("/audit/sessions?days=1").json()["data"]
    mine = next(x for x in listed if x["id"] == sid)
    assert mine["duration_s"] == 60 and mine["actor_name"] == "Hernán"
    assert sid in [
        x["id"] for x in client.get("/audit/sessions?errors_only=true").json()["data"]
    ]

    detail = client.get(f"/audit/sessions/{sid}").json()["data"]
    assert detail["chunks"] == [0, 1] and detail["expired"] is False
    assert any(t["type"] == "error" for t in detail["timeline"])
    got = client.get(f"/audit/sessions/{sid}/chunks/1")
    assert (
        got.status_code == 200 and got.json() == ev1
    )  # httpx un-gzips like the browser
    assert client.get(f"/audit/sessions/{sid}/chunks/7").status_code == 404
    assert client.get("/audit/sessions/nope").status_code == 400
    assert client.get(f"/audit/sessions/{_sid()}").status_code == 404


def test_recording_rejects_bad_input():
    sid = _sid()
    assert (
        client.post(f"/audit/replay/{sid}/chunk?seq=0", content=b"").status_code == 400
    )
    assert (
        client.post(f"/audit/replay/{sid}/chunk?seq=0&gz=1", content=b"{}").status_code
        == 400
    )
    assert client.post(
        "/audit/replay/../../etc/chunk?seq=0", content=gzip.compress(b"[]")
    ).status_code in (400, 404)
    assert (
        client.post(
            f"/audit/replay/{sid}/chunk?seq=-1", content=gzip.compress(b"[]")
        ).status_code
        == 422
    )
    big = b"\x1f\x8b" + os.urandom(3 * 1024 * 1024)
    assert (
        client.post(f"/audit/replay/{sid}/chunk?seq=0", content=big).status_code == 413
    )


def test_recording_uploads_are_not_themselves_logged():
    before = _db().query(AuditRequest).count()
    _chunk(_sid(), 0, [{"type": 4, "timestamp": 1}])
    _events(None, {"kind": "js_error", "message": "x"})
    assert _db().query(AuditRequest).count() == before


# ---------------------------------------------------------------- change log screen


def test_changes_filters_search_and_paging():
    for i in range(5):
        client.post(f"/__audit_test/category?handle=pagina-{i}&slug=energia-solar")
    _as(JARED)
    page1 = client.get("/audit/changes?limit=3").json()
    assert len(page1["data"]) == 3 and page1["next_before_id"]
    page2 = client.get(
        f"/audit/changes?limit=3&before_id={page1['next_before_id']}"
    ).json()
    assert {r["id"] for r in page1["data"]}.isdisjoint({r["id"] for r in page2["data"]})
    assert all(r["actor_kind"] == "user" for r in page1["data"])

    found = client.get("/audit/changes", params={"q": "PÁGINA 3"}).json()["data"]
    assert [r["row_id"] for r in found] == ["pagina-3"]
    assert client.get("/audit/changes", params={"actor": HERNAN}).json()["data"]
    assert (
        client.get("/audit/changes", params={"actor": "nadie@x.com"}).json()["data"]
        == []
    )
    tables = client.get("/audit/tables").json()["data"]
    assert any(t["table"] == "storefront_page_category" for t in tables)
    jobs = client.get("/audit/changes?who=jobs").json()["data"]
    assert all(r["actor_kind"] != "user" for r in jobs)
    people = client.get("/audit/people").json()["data"]
    assert people[0]["email"] == HERNAN and people[0]["name"] == "Hernán"


def test_viewer_fails_closed_when_nothing_is_configured(monkeypatch):
    monkeypatch.delenv("AUDIT_VIEWER_EMAILS", raising=False)
    monkeypatch.delenv("OWNER_EMAILS", raising=False)
    _as(JARED)
    assert client.get("/audit/errors").status_code == 403
    monkeypatch.setenv("OWNER_EMAILS", f"{JARED}, otro@x.com")
    assert client.get("/audit/errors").status_code == 200


# ---------------------------------------------------------------- retention


def test_prune_deletes_only_what_is_past_retention(monkeypatch):
    import datetime as dt

    from services import audit_storage

    monkeypatch.setenv("JOB_TRIGGER_SECRET", "s3cret")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=120)
    old_sid = _sid()
    db = _db()
    db.info["audit_disabled"] = True
    db.add(
        ReplaySession(
            id=old_sid,
            actor=HERNAN,
            started_at=old,
            last_seen_at=old,
            storage_prefix=f"replays/{old:%Y-%m-%d}/{old_sid}",
        )
    )
    db.add(
        ClientEvent(
            at=old - dt.timedelta(days=300),
            kind="js_error",
            message="viejo",
            fingerprint="f",
        )
    )
    db.commit()
    db.close()
    audit_storage.put(
        f"replays/{old:%Y-%m-%d}/{old_sid}/000000.json.gz", gzip.compress(b"[]")
    )
    fresh_sid = _sid()
    _chunk(fresh_sid, 0, [{"type": 4, "timestamp": 1}])

    dry = client.post(
        "/jobs/audit/prune?dry_run=true", headers={"X-Job-Token": "s3cret"}
    ).json()
    assert dry["replay_sessions"] == 1 and dry["client_event"] == 1
    assert _db().get(ReplaySession, old_sid) is not None

    res = client.post("/jobs/audit/prune", headers={"X-Job-Token": "s3cret"}).json()
    assert res["replay_objects_deleted"] == 1
    db = _db()
    assert db.get(ReplaySession, old_sid) is None
    assert db.get(ReplaySession, fresh_sid) is not None
    assert db.query(ClientEvent).filter(ClientEvent.message == "viejo").count() == 0
    db.close()
    assert audit_storage.list_seqs(
        f"replays/{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}/{fresh_sid}"
    ) == [0]
    assert client.post("/jobs/audit/prune").status_code == 403


def test_same_number_in_another_type_is_not_a_change():
    import decimal

    assert audit._same_value(decimal.Decimal("0.1500"), 0.15)
    assert audit._same_value(decimal.Decimal("27500.00"), 27500)
    assert not audit._same_value(decimal.Decimal("22241.38"), 27500.0)
    assert not audit._same_value(True, 1)
    assert not audit._same_value("0.15", 0.15)
