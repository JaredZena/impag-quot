"""«Actividad»: session recordings, errors people ran into, and the change log.

Write side (any admin user, the browser sends these on its own):
- POST /audit/replay/{session_id}/chunk?seq=N   rrweb events, gzip (R2, not Neon)
- POST /audit/client-events                     errors the person saw

Read side (AUDIT_VIEWER_EMAILS, comma-separated; unset = OWNER_EMAILS; both
unset = nobody, fail-closed, so recordings are never open to the whole team):
- GET /audit/people, /audit/errors, /audit/errors/{fingerprint},
  /audit/changes, /audit/tables, /audit/sessions, /audit/sessions/{id},
  /audit/sessions/{id}/chunks/{seq}

Job: POST /jobs/audit/prune (recordings 90 days, logs 365 days).
Plan: docs/AUDIT_LOG_PLAN.md.
"""

import datetime as dt
import gzip
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import DISABLE_AUTH, verify_google_token
from models import (
    AuditChange,
    AuditRequest,
    ClientEvent,
    ReplaySession,
    TaskUser,
    get_db,
)
from routes.jobs import verify_job_token
from services import audit_storage
from services.audit import _clip, fingerprint, normalize

router = APIRouter(prefix="/audit", tags=["audit"])
jobs_router = APIRouter(prefix="/jobs/audit", tags=["jobs"])

MAX_CHUNK_BYTES = 3 * 1024 * 1024
MAX_EVENTS_PER_BATCH = 50
SESSION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
CLIENT_KINDS = {
    "api_error",
    "network_error",
    "js_error",
    "unhandled_rejection",
    "screen_crash",
    "toast",
    "alert",
    "session_expired",
    "blocked",
    "form_error",
}


def _emails(name: str) -> set[str]:
    return {e.strip().lower() for e in os.getenv(name, "").split(",") if e.strip()}


def viewer_emails() -> set[str]:
    return _emails("AUDIT_VIEWER_EMAILS") or _emails("OWNER_EMAILS")


def can_view(user: dict) -> bool:
    return DISABLE_AUTH or str(user.get("email") or "").lower() in viewer_emails()


def require_viewer(user: dict = Depends(verify_google_token)) -> dict:
    if not can_view(user):
        raise HTTPException(status_code=403, detail="«Actividad» es sólo para Jared")
    return user


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _since(days: int) -> dt.datetime:
    return _now() - dt.timedelta(days=max(1, min(days, 400)))


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # sqlite drops the zone; everything is stored in UTC
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.isoformat()


def _check_session_id(session_id: str) -> str:
    session_id = session_id.lower()
    if not SESSION_ID.match(session_id):
        raise HTTPException(status_code=400, detail="Sesión de grabación no válida")
    return session_id


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "")
    return (
        forwarded.split(",")[0].strip()
        or (request.client.host if request.client else None)
    ) or None


# ==================== write side ====================


@router.get("/viewer")
def viewer(user: dict = Depends(verify_google_token)):
    """Whether this login may open «Actividad» (the admin shows the menu item)."""
    return {"success": True, "data": {"can_view": can_view(user)}}


@router.post("/replay/{session_id}/chunk")
async def upload_chunk(
    session_id: str,
    request: Request,
    seq: int = Query(..., ge=0, le=100000),
    first_ts: float | None = Query(None),
    last_ts: float | None = Query(None),
    url: str | None = Query(None, max_length=2000),
    gz: int = Query(1),
    user: dict = Depends(verify_google_token),
    db: Session = Depends(get_db),
):
    session_id = _check_session_id(session_id)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Grabación vacía")
    if len(body) > MAX_CHUNK_BYTES:
        raise HTTPException(
            status_code=413, detail="Pedazo de grabación demasiado grande"
        )
    if gz:
        if body[:2] != b"\x1f\x8b":
            raise HTTPException(
                status_code=400, detail="La grabación no viene comprimida"
            )
    else:
        body = gzip.compress(body)

    now = _now()
    db.info["audit_disabled"] = True  # metadata upkeep, not a person's change
    row = db.get(ReplaySession, session_id)
    if row is None:
        row = ReplaySession(
            id=session_id,
            actor=user.get("email"),
            started_at=now,
            last_seen_at=now,
            chunk_count=0,
            bytes=0,
            error_count=0,
            first_url=_clip(url, 1000),
            user_agent=_clip(request.headers.get("user-agent"), 400),
            ip=_clip(_client_ip(request), 64),
            storage_prefix=f"{audit_storage.PREFIX}/{now:%Y-%m-%d}/{session_id}",
        )
        db.add(row)
        try:
            db.flush()
        except IntegrityError:  # two chunks raced to create it
            db.rollback()
            db.info["audit_disabled"] = True
            row = db.get(ReplaySession, session_id)
            if row is None:
                raise HTTPException(status_code=409, detail="Reintenta") from None

    audit_storage.put(audit_storage.chunk_key(row.storage_prefix, seq), body)

    row.last_seen_at = now
    row.chunk_count = max(row.chunk_count or 0, seq + 1)
    row.bytes = (row.bytes or 0) + len(body)
    if first_ts is not None and (row.first_ts is None or first_ts < row.first_ts):
        row.first_ts = first_ts
    if last_ts is not None and (row.last_ts is None or last_ts > row.last_ts):
        row.last_ts = last_ts
    if url:
        row.last_url = _clip(url, 1000)
        row.first_url = row.first_url or _clip(url, 1000)
    db.commit()
    return {"success": True}


class ClientEventIn(BaseModel):
    kind: str = Field(..., max_length=24)
    message: str = Field(..., max_length=5000)
    ts: float | None = None
    url: str | None = Field(None, max_length=2000)
    status: int | None = None
    method: str | None = Field(None, max_length=8)
    endpoint: str | None = Field(None, max_length=2000)
    client_request_id: str | None = Field(None, max_length=36)
    detail: dict | None = None


class ClientEventsIn(BaseModel):
    session_id: str | None = Field(None, max_length=36)
    events: list[ClientEventIn] = Field(..., max_length=MAX_EVENTS_PER_BATCH)


def _endpoint_path(endpoint: str | None) -> str:
    if not endpoint:
        return ""
    return re.sub(r"/\d+(?=/|$)", "/#", endpoint.split("?", 1)[0])


@router.post("/client-events")
def client_events(
    payload: ClientEventsIn,
    request: Request,
    user: dict = Depends(verify_google_token),
    db: Session = Depends(get_db),
):
    db.info["audit_disabled"] = True
    session_id = None
    if payload.session_id and SESSION_ID.match(payload.session_id.lower()):
        session_id = payload.session_id.lower()
    now = _now()
    agent = _clip(request.headers.get("user-agent"), 400)
    stored = 0
    for e in payload.events:
        kind = e.kind if e.kind in CLIENT_KINDS else "js_error"
        message = (e.message or "").strip() or "(sin mensaje)"
        detail = e.detail or None
        if detail:
            # Stacks and server answers can be long; keep the useful head.
            detail = {
                str(k)[:40]: (_clip(v, 4000) if isinstance(v, str) else v)
                for k, v in list(detail.items())[:20]
            }
        db.add(
            ClientEvent(
                at=now,
                client_ts=e.ts,
                actor=user.get("email"),
                replay_session_id=session_id,
                kind=kind,
                message=_clip(message, 1000),
                fingerprint=fingerprint(
                    kind, message, e.method, _endpoint_path(e.endpoint)
                ),
                search_text=_clip(
                    normalize(f"{message} {e.endpoint or ''} {e.url or ''}"), 2000
                ),
                page_url=_clip(e.url, 1000),
                client_request_id=e.client_request_id
                if e.client_request_id and len(e.client_request_id) <= 36
                else None,
                status=e.status
                if e.status is not None and -1 < e.status < 1000
                else None,
                method=_clip(e.method, 8),
                endpoint=_clip(e.endpoint, 500),
                detail=detail,
                user_agent=agent,
            )
        )
        stored += 1
    if session_id and stored:
        row = db.get(ReplaySession, session_id)
        if row is not None:
            row.error_count = (row.error_count or 0) + stored
    db.commit()
    return {"success": True, "data": {"stored": stored}}


# ==================== read side ====================


def _display_names(db: Session) -> dict[str, str]:
    try:
        return {
            (u.email or "").lower(): u.display_name or u.email
            for u in db.query(TaskUser).all()
            if u.email
        }
    except Exception:
        return {}


@router.get("/people")
def people(
    days: int = 90, _: dict = Depends(require_viewer), db: Session = Depends(get_db)
):
    since = _since(days)
    names = _display_names(db)
    found: dict[str, int] = {}
    for model, col in (
        (ReplaySession, ReplaySession.started_at),
        (ClientEvent, ClientEvent.at),
        (AuditChange, AuditChange.at),
    ):
        q = (
            db.query(model.actor, func.count())
            .filter(col >= since, model.actor.isnot(None))
            .group_by(model.actor)
        )
        if model is AuditChange:
            q = q.filter(AuditChange.actor_kind == "user")
        for actor, count in q:
            found[actor] = found.get(actor, 0) + count
    rows = [
        {"email": a, "name": names.get(a.lower(), a), "events": n}
        for a, n in sorted(found.items(), key=lambda kv: -kv[1])
    ]
    return {"success": True, "data": rows}


def _server_errors_query(db: Session, since, actor: str | None):
    q = db.query(AuditRequest).filter(
        AuditRequest.at >= since, AuditRequest.status >= 500
    )
    if actor:
        q = q.filter(AuditRequest.actor == actor)
    return q


def _path_shape(path: str) -> str:
    return re.sub(r"/\d+(?=/|$)", "/#", path or "")


@router.get("/errors")
def errors(
    days: int = 7,
    actor: str | None = None,
    kind: str | None = None,
    q: str | None = Query(None, max_length=200),
    _: dict = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Errors grouped by what the person saw. Server 500s that no browser
    reported (jobs, raw fetches) show up as kind «server_error»."""
    since = _since(days)
    names = _display_names(db)
    needle = normalize(q).strip() if q else ""
    terms = [t for t in needle.split() if t][:6]

    groups: dict[str, dict] = {}

    def _add(fp, kind_, message, at, who, session_id, client_ts, status, endpoint):
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=dt.timezone.utc)
        g = groups.get(fp)
        if g is None:
            g = groups[fp] = {
                "fingerprint": fp,
                "kind": kind_,
                "message": message,
                "count": 0,
                "people": set(),
                "first_at": at,
                "last_at": at,
                "last_session_id": session_id,
                "last_client_ts": client_ts,
                "status": status,
                "endpoint": endpoint,
            }
        g["count"] += 1
        if who:
            g["people"].add(who)
        g["first_at"] = min(g["first_at"], at)
        if at >= g["last_at"]:
            g["last_at"] = at
            g["message"] = message
            if session_id:
                g["last_session_id"] = session_id
                g["last_client_ts"] = client_ts

    reported: set[str] = set()
    if kind != "server_error":
        cq = db.query(ClientEvent).filter(ClientEvent.at >= since)
        if actor:
            cq = cq.filter(ClientEvent.actor == actor)
        if kind:
            cq = cq.filter(ClientEvent.kind == kind)
        for term in terms:
            cq = cq.filter(ClientEvent.search_text.like(f"%{term}%"))
        for e in cq.order_by(ClientEvent.at.asc()).limit(20000):
            if e.client_request_id:
                reported.add(e.client_request_id)
            _add(
                e.fingerprint,
                e.kind,
                e.message,
                e.at,
                e.actor,
                e.replay_session_id,
                e.client_ts,
                e.status,
                e.endpoint,
            )

    if kind in (None, "", "server_error"):
        sq = _server_errors_query(db, since, actor)
        for r in sq.order_by(AuditRequest.at.asc()).limit(5000):
            if r.client_request_id and r.client_request_id in reported:
                continue
            message = r.error_detail or f"Error {r.status} en {r.method} {r.path}"
            haystack = normalize(f"{message} {r.path}")
            if terms and not all(t in haystack for t in terms):
                continue
            fp = fingerprint(
                "server_error", r.method, _path_shape(r.path), str(r.status)
            )
            _add(
                fp,
                "server_error",
                message,
                r.at,
                r.actor,
                r.replay_session_id,
                None,
                r.status,
                r.path,
            )

    out = []
    for g in sorted(groups.values(), key=lambda g: g["last_at"], reverse=True):
        people_list = sorted(g["people"])
        out.append(
            {
                **g,
                "people": [
                    {"email": p, "name": names.get(p.lower(), p)} for p in people_list
                ],
                "first_at": _iso(g["first_at"]),
                "last_at": _iso(g["last_at"]),
            }
        )
    return {"success": True, "data": out[:500]}


def _request_info(r: AuditRequest | None) -> dict | None:
    if r is None:
        return None
    return {
        "id": r.id,
        "at": _iso(r.at),
        "method": r.method,
        "path": r.path,
        "query": r.query,
        "status": r.status,
        "duration_ms": r.duration_ms,
        "error_detail": r.error_detail,
        "request_body": r.request_body,
        "traceback": r.traceback,
        "actor": r.actor,
        "ip": r.ip,
    }


@router.get("/errors/{fp}")
def error_occurrences(
    fp: str,
    days: int = 30,
    actor: str | None = None,
    _: dict = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    since = _since(days)
    names = _display_names(db)
    items = []
    cq = db.query(ClientEvent).filter(
        ClientEvent.fingerprint == fp, ClientEvent.at >= since
    )
    if actor:
        cq = cq.filter(ClientEvent.actor == actor)
    events = cq.order_by(ClientEvent.at.desc()).limit(200).all()
    req_ids = [e.client_request_id for e in events if e.client_request_id]
    by_client_id = {}
    if req_ids:
        for r in db.query(AuditRequest).filter(
            AuditRequest.client_request_id.in_(req_ids)
        ):
            by_client_id[r.client_request_id] = r
    for e in events:
        items.append(
            {
                "source": "client",
                "id": e.id,
                "at": _iso(e.at),
                "client_ts": e.client_ts,
                "actor": e.actor,
                "actor_name": names.get((e.actor or "").lower(), e.actor),
                "kind": e.kind,
                "message": e.message,
                "page_url": e.page_url,
                "status": e.status,
                "method": e.method,
                "endpoint": e.endpoint,
                "detail": e.detail,
                "user_agent": e.user_agent,
                "replay_session_id": e.replay_session_id,
                "request": _request_info(by_client_id.get(e.client_request_id)),
            }
        )
    if not items:
        # A server-only group: match by recomputing the fingerprint.
        for r in (
            _server_errors_query(db, since, actor)
            .order_by(AuditRequest.at.desc())
            .limit(2000)
        ):
            if (
                fingerprint(
                    "server_error", r.method, _path_shape(r.path), str(r.status)
                )
                != fp
            ):
                continue
            items.append(
                {
                    "source": "server",
                    "id": r.id,
                    "at": _iso(r.at),
                    "client_ts": None,
                    "actor": r.actor,
                    "actor_name": names.get((r.actor or "").lower(), r.actor),
                    "kind": "server_error",
                    "message": r.error_detail or f"Error {r.status}",
                    "page_url": None,
                    "status": r.status,
                    "method": r.method,
                    "endpoint": r.path,
                    "detail": None,
                    "user_agent": r.user_agent,
                    "replay_session_id": r.replay_session_id,
                    "request": _request_info(r),
                }
            )
            if len(items) >= 200:
                break
    return {"success": True, "data": items}


def _change_out(c: AuditChange, names: dict) -> dict:
    return {
        "id": c.id,
        "at": _iso(c.at),
        "actor": c.actor,
        "actor_name": names.get((c.actor or "").lower(), c.actor),
        "actor_kind": c.actor_kind,
        "table": c.table_name,
        "row_id": c.row_id,
        "action": c.action,
        "label": c.label,
        "changes": c.changes,
        "replay_session_id": c.replay_session_id,
        "request_key": c.request_key,
    }


@router.get("/changes")
def changes(
    days: int = 30,
    actor: str | None = None,
    who: str | None = Query(None, pattern="^(people|jobs|all)$"),
    table: str | None = None,
    q: str | None = Query(None, max_length=200),
    before_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    _: dict = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    names = _display_names(db)
    cq = db.query(AuditChange).filter(AuditChange.at >= _since(days))
    if actor:
        cq = cq.filter(AuditChange.actor == actor)
    elif who == "people" or who is None:
        cq = cq.filter(AuditChange.actor_kind == "user")
    elif who == "jobs":
        cq = cq.filter(AuditChange.actor_kind != "user")
    if table:
        cq = cq.filter(AuditChange.table_name == table)
    if q:
        needle = normalize(q).strip()
        for term in [t for t in needle.split() if t][:6]:
            cq = cq.filter(
                or_(
                    AuditChange.search_text.like(f"%{term}%"),
                    AuditChange.row_id == term.lstrip("#"),
                )
            )
    if before_id:
        cq = cq.filter(AuditChange.id < before_id)
    rows = cq.order_by(AuditChange.id.desc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "success": True,
        "data": [_change_out(c, names) for c in rows],
        "next_before_id": rows[-1].id if more and rows else None,
    }


@router.get("/tables")
def tables(
    days: int = 90, _: dict = Depends(require_viewer), db: Session = Depends(get_db)
):
    rows = (
        db.query(AuditChange.table_name, func.count())
        .filter(AuditChange.at >= _since(days))
        .group_by(AuditChange.table_name)
        .order_by(func.count().desc())
        .all()
    )
    return {"success": True, "data": [{"table": t, "count": n} for t, n in rows]}


def _session_out(s: ReplaySession, names: dict) -> dict:
    duration = None
    if s.first_ts and s.last_ts and s.last_ts >= s.first_ts:
        duration = int((s.last_ts - s.first_ts) / 1000)
    return {
        "id": s.id,
        "actor": s.actor,
        "actor_name": names.get((s.actor or "").lower(), s.actor),
        "started_at": _iso(s.started_at),
        "last_seen_at": _iso(s.last_seen_at),
        "duration_s": duration,
        "first_ts": s.first_ts,
        "last_ts": s.last_ts,
        "chunk_count": s.chunk_count,
        "bytes": s.bytes,
        "error_count": s.error_count,
        "first_url": s.first_url,
        "last_url": s.last_url,
        "user_agent": s.user_agent,
        "ip": s.ip,
    }


@router.get("/sessions")
def sessions(
    days: int = 7,
    actor: str | None = None,
    errors_only: bool = False,
    before: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    _: dict = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    names = _display_names(db)
    sq = db.query(ReplaySession).filter(ReplaySession.started_at >= _since(days))
    if actor:
        sq = sq.filter(ReplaySession.actor == actor)
    if errors_only:
        sq = sq.filter(ReplaySession.error_count > 0)
    if before:
        try:
            cutoff = dt.datetime.fromisoformat(before)
        except ValueError:
            raise HTTPException(status_code=400, detail="Fecha no válida") from None
        sq = sq.filter(ReplaySession.started_at < cutoff)
    rows = sq.order_by(ReplaySession.started_at.desc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "success": True,
        "data": [_session_out(s, names) for s in rows],
        "next_before": _iso(rows[-1].started_at) if more and rows else None,
    }


@router.get("/sessions/{session_id}")
def session_detail(
    session_id: str, _: dict = Depends(require_viewer), db: Session = Depends(get_db)
):
    session_id = _check_session_id(session_id)
    s = db.get(ReplaySession, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="No hay grabación con ese número")
    names = _display_names(db)
    seqs = audit_storage.list_seqs(s.storage_prefix)
    timeline = []
    for e in (
        db.query(ClientEvent)
        .filter(ClientEvent.replay_session_id == session_id)
        .order_by(ClientEvent.at)
        .limit(2000)
    ):
        timeline.append(
            {
                "type": "error",
                "at": _iso(e.at),
                "ts": e.client_ts,
                "kind": e.kind,
                "message": e.message,
                "status": e.status,
                "endpoint": e.endpoint,
                "fingerprint": e.fingerprint,
            }
        )
    for r in (
        db.query(AuditRequest)
        .filter(AuditRequest.replay_session_id == session_id)
        .order_by(AuditRequest.at)
        .limit(2000)
    ):
        timeline.append(
            {
                "type": "request",
                "at": _iso(r.at),
                "ts": None,
                "method": r.method,
                "path": r.path,
                "status": r.status,
                "error_detail": r.error_detail,
                "duration_ms": r.duration_ms,
            }
        )
    for c in (
        db.query(AuditChange)
        .filter(AuditChange.replay_session_id == session_id)
        .order_by(AuditChange.at)
        .limit(2000)
    ):
        timeline.append({"type": "change", "ts": None, **_change_out(c, names)})
    timeline.sort(key=lambda t: t.get("at") or "")
    return {
        "success": True,
        "data": {
            "session": _session_out(s, names),
            "chunks": seqs,
            "expired": not seqs and (s.chunk_count or 0) > 0,
            "timeline": timeline,
        },
    }


@router.get("/sessions/{session_id}/chunks/{seq}")
def session_chunk(
    session_id: str,
    seq: int,
    _: dict = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    session_id = _check_session_id(session_id)
    s = db.get(ReplaySession, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="No hay grabación con ese número")
    data = audit_storage.get(audit_storage.chunk_key(s.storage_prefix, seq))
    if data is None:
        raise HTTPException(
            status_code=404, detail="Ese pedazo de la grabación ya no existe"
        )
    # The browser un-gzips it on its own (Content-Encoding).
    return Response(
        content=data,
        media_type="application/json",
        headers={"Content-Encoding": "gzip", "Cache-Control": "private, max-age=86400"},
    )


# ==================== retention ====================


def _days_env(name: str, default: int) -> int:
    try:
        return max(7, int(os.getenv(name, str(default))))
    except ValueError:
        return default


@jobs_router.post("/prune", dependencies=[Depends(verify_job_token)])
def prune(dry_run: bool = False, db: Session = Depends(get_db)):
    """Recordings older than REPLAY_RETENTION_DAYS (90), logs older than
    AUDIT_RETENTION_DAYS (365)."""
    db.info["audit_disabled"] = True
    replay_days = _days_env("REPLAY_RETENTION_DAYS", 90)
    log_days = _days_env("AUDIT_RETENTION_DAYS", 365)
    replay_cutoff = _now() - dt.timedelta(days=replay_days)
    log_cutoff = _now() - dt.timedelta(days=log_days)

    old_days = [d for d in audit_storage.list_days() if d < f"{replay_cutoff:%Y-%m-%d}"]
    result = {
        "dry_run": dry_run,
        "replay_days_deleted": old_days,
        "replay_objects_deleted": 0,
        "replay_sessions": db.query(ReplaySession)
        .filter(ReplaySession.started_at < replay_cutoff)
        .count(),
        "audit_request": db.query(AuditRequest)
        .filter(AuditRequest.at < log_cutoff)
        .count(),
        "audit_change": db.query(AuditChange)
        .filter(AuditChange.at < log_cutoff)
        .count(),
        "client_event": db.query(ClientEvent)
        .filter(ClientEvent.at < log_cutoff)
        .count(),
    }
    if dry_run:
        return result
    for day in old_days:
        result["replay_objects_deleted"] += audit_storage.delete_day(day)
    db.query(ReplaySession).filter(ReplaySession.started_at < replay_cutoff).delete(
        synchronize_session=False
    )
    db.query(AuditRequest).filter(AuditRequest.at < log_cutoff).delete(
        synchronize_session=False
    )
    db.query(AuditChange).filter(AuditChange.at < log_cutoff).delete(
        synchronize_session=False
    )
    db.query(ClientEvent).filter(ClientEvent.at < log_cutoff).delete(
        synchronize_session=False
    )
    db.commit()
    return result
