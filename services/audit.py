"""Audit log: who changed what, and which requests failed (docs/AUDIT_LOG_PLAN.md).

Two writers:

1. AuditMiddleware (pure ASGI, between CORS and _ServerErrorKeepsCors) opens a
   context per request (services/audit_context.py) and, after the response,
   writes one audit_request row for every mutating request and every failed
   one from a known person or job. Request body, response detail and the
   traceback are kept only when the request failed.

2. SQLAlchemy hooks on every Session write one audit_change row per inserted,
   updated or deleted row (changed columns only) and per bulk UPDATE/DELETE,
   inside the same transaction: a rolled-back save leaves no change rows.
   Writes run in a SAVEPOINT and every failure is swallowed, so the audit log
   can never break a save (e.g. before the migration has run).
"""

import asyncio
import datetime as dt
import decimal
import enum
import hashlib
import json
import math
import os
import re
import sys
import time
import traceback
import unicodedata
import uuid

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from services import audit_context

# Tables never logged: the audit tables themselves, and machine-written noise.
SKIP_TABLES = {
    "audit_request",
    "audit_change",
    "client_event",
    "replay_session",
    "ai_usage",
    "document_chunk",
    "notification",
    "classify_log",
    "query",
    "alembic_version",
}
# Columns that change on every save and say nothing about what the person did.
SKIP_COLUMNS = {
    "last_updated",
    "updated_at",
    "created_at",
    "calculated_price_updated_at",
}
LABEL_COLUMNS = (
    "name",
    "title",
    "quote_number",
    "handle",
    "customer_name",
    "display_name",
    "concept",
    "sku",
    "email",
    "ref",
)
MAX_TEXT = 2000
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
SKIP_PATH_PREFIXES = (
    "/audit/replay/",
    "/audit/client-events",
    "/static",
    "/docs",
    "/openapi",
)
SKIP_PATHS = {"/", "/health", "/favicon.ico"}
SECRET_KEYS = re.compile(
    r"pass|token|secret|authorization|api[_-]?key|card|cvv", re.IGNORECASE
)
_UUIDISH = re.compile(r"^[0-9a-zA-Z-]{8,36}$")

# Set by main.py: changes with no request context inside the web process
# (background threads) are "system"; anything else is a script.
PROCESS_LABEL: str | None = None

# Middleware writes use this session factory (tests point it at their engine).
session_factory = None
# Tests write the request row before the response returns to them.
WRITE_SYNC = False

_pending_tasks: set = set()
_tables_ok: bool | None = None


# ---------------------------------------------------------------- helpers


def normalize(text: str | None) -> str:
    """Lowercase, no accents: «Hernán MÍNIMO» -> «hernan minimo»."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def fingerprint(*parts: str | None) -> str:
    """Group the same error with different numbers/ids together."""
    cleaned = []
    for part in parts:
        p = normalize(part)
        p = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}", "<id>", p)
        p = re.sub(r"\d[\d,.]*", "#", p)
        cleaned.append(p.strip())
    return hashlib.sha1("|".join(cleaned).encode()).hexdigest()[:40]


def _json_safe(value, depth: int = 0):
    if value is None or isinstance(value, (bool, int, str)):
        if isinstance(value, str) and len(value) > MAX_TEXT:
            return value[:MAX_TEXT] + "…"
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, decimal.Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return _json_safe(value.value, depth)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if depth > 4:
        return str(value)[:200]
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in list(value.items())[:200]}
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        # Embedding vectors: hundreds of floats, useless in a log.
        if len(seq) > 50 and all(isinstance(x, (int, float)) for x in seq[:50]):
            return f"<vector {len(seq)}>"
        return [_json_safe(v, depth + 1) for v in seq[:200]]
    if hasattr(value, "tolist"):  # numpy arrays (pgvector)
        return _json_safe(value.tolist(), depth)
    return str(value)[:MAX_TEXT]


def _same_value(old, new) -> bool:
    """0.1500 (Numeric column) vs 0.15 (float from the form) is no change."""
    if isinstance(old, bool) != isinstance(new, bool):
        return False  # True == 1 in Python, but a flag set to 1 is a change
    if old == new:
        return True
    numeric = (int, float, decimal.Decimal)
    if (
        isinstance(old, numeric)
        and isinstance(new, numeric)
        and not isinstance(old, bool)
        and not isinstance(new, bool)
    ):
        try:
            return decimal.Decimal(str(old)) == decimal.Decimal(str(new))
        except decimal.InvalidOperation:
            return False
    return False


def _clip(value: str | None, length: int) -> str | None:
    if value is None:
        return None
    value = str(value)
    return value if len(value) <= length else value[: length - 1] + "…"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _actor_fields() -> tuple[str | None, str, str | None, str | None]:
    ctx = audit_context.current()
    if ctx is not None:
        return (
            ctx.get("actor"),
            ctx.get("actor_kind") or "public",
            ctx.get("request_key"),
            ctx.get("replay_session_id"),
        )
    if PROCESS_LABEL:
        return PROCESS_LABEL, "job", None, None
    script = os.path.basename(sys.argv[0] or "") or "python"
    return f"script:{script}"[:255], "script", None, None


def _audit_tables_exist(connection) -> bool:
    """Checked once per process: before the migration runs nothing is written."""
    global _tables_ok
    if _tables_ok is None:
        try:
            _tables_ok = inspect(connection).has_table("audit_change")
        except Exception:
            return False
    return bool(_tables_ok)


def reset_table_check() -> None:
    global _tables_ok
    _tables_ok = None


# ---------------------------------------------------------------- change hooks


def _row_label(obj, mapper) -> str | None:
    for key in LABEL_COLUMNS:
        if key in mapper.column_attrs:
            try:
                value = getattr(obj, key)
            except Exception:
                continue
            if value:
                return _clip(str(value), 300)
    return None


def _row_id(obj, mapper) -> str | None:
    try:
        ident = mapper.primary_key_from_instance(obj)
    except Exception:
        return None
    if not ident or all(v is None for v in ident):
        return None
    return _clip(",".join("" if v is None else str(v) for v in ident), 120)


def _changes_for(obj, mapper, action: str) -> dict:
    state = inspect(obj)
    changes: dict = {}
    for attr in mapper.column_attrs:
        key = attr.key
        if key in SKIP_COLUMNS:
            continue
        if action == "update":
            hist = state.attrs[key].history
            if not hist.added and not hist.deleted:
                continue
            new = hist.added[0] if hist.added else None
            old = hist.deleted[0] if hist.deleted else None
            if hist.added and not hist.deleted and not hist.unchanged:
                # Old value was never loaded: say so instead of claiming None.
                old = "<sin leer>"
            if _same_value(old, new):
                continue
            changes[key] = [_json_safe(old), _json_safe(new)]
        else:
            value = state.dict.get(key)
            if value is None:
                continue
            pair = (
                [None, _json_safe(value)]
                if action == "insert"
                else [_json_safe(value), None]
            )
            changes[key] = pair
    return changes


def _insert_changes(session: Session, rows: list[dict]) -> None:
    if not rows:
        return
    from models import AuditChange

    try:
        connection = session.connection()
        if not _audit_tables_exist(connection):
            return
        with connection.begin_nested():
            connection.execute(AuditChange.__table__.insert(), rows)
    except Exception:
        print("⚠️ audit: could not write change rows")
        traceback.print_exc()


def _after_flush(session: Session, flush_context) -> None:
    if session.info.get("audit_disabled"):
        return
    try:
        actor, kind, request_key, replay = _actor_fields()
        at = _now()
        rows = []
        for action, objects in (
            ("insert", session.new),
            ("update", session.dirty),
            ("delete", session.deleted),
        ):
            for obj in list(objects):
                mapper = inspect(obj).mapper
                table = getattr(mapper.local_table, "name", None)
                if not table or table in SKIP_TABLES:
                    continue
                if action == "update" and not session.is_modified(
                    obj, include_collections=False
                ):
                    continue
                changes = _changes_for(obj, mapper, action)
                if action == "update" and not changes:
                    continue
                label = _row_label(obj, mapper)
                row_id = _row_id(obj, mapper)
                rows.append(
                    {
                        "at": at,
                        "request_key": request_key,
                        "replay_session_id": replay,
                        "actor": actor,
                        "actor_kind": kind,
                        "table_name": table[:80],
                        "row_id": row_id,
                        "action": action,
                        "label": label,
                        "search_text": _clip(
                            normalize(f"{table} #{row_id or ''} {label or ''}"), 400
                        ),
                        "changes": changes,
                    }
                )
        _insert_changes(session, rows)
    except Exception:
        print("⚠️ audit: change hook failed")
        traceback.print_exc()


def _bulk_sql(statement) -> str:
    try:
        return str(statement.compile(compile_kwargs={"literal_binds": True}))
    except Exception:
        return str(statement)


def _do_orm_execute(orm_execute_state):
    """query.update()/delete() and update()/delete() statements skip the flush."""
    if not (orm_execute_state.is_update or orm_execute_state.is_delete):
        return None
    session = orm_execute_state.session
    if session.info.get("audit_disabled"):
        return None
    try:
        table = orm_execute_state.statement.table.name
    except Exception:
        table = None
    if not table or table in SKIP_TABLES:
        return None
    result = orm_execute_state.invoke_statement()
    try:
        actor, kind, request_key, replay = _actor_fields()
        sql = _clip(_bulk_sql(orm_execute_state.statement), MAX_TEXT)
        rowcount = getattr(result, "rowcount", None)
        action = "bulk_update" if orm_execute_state.is_update else "bulk_delete"
        _insert_changes(
            session,
            [
                {
                    "at": _now(),
                    "request_key": request_key,
                    "replay_session_id": replay,
                    "actor": actor,
                    "actor_kind": kind,
                    "table_name": table[:80],
                    "row_id": None,
                    "action": action,
                    "label": None,
                    "search_text": _clip(normalize(f"{table} {sql}"), 400),
                    "changes": {"sql": sql, "rows": rowcount},
                }
            ],
        )
    except Exception:
        print("⚠️ audit: bulk hook failed")
        traceback.print_exc()
    return result


_installed = False


def install_hooks() -> None:
    """Listen on every Session (SessionLocal, scripts, tests). Idempotent."""
    global _installed
    if _installed:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    _installed = True


# ---------------------------------------------------------------- request log


def _redact(value, depth: int = 0):
    if depth > 6:
        return value
    if isinstance(value, dict):
        return {
            k: ("<oculto>" if SECRET_KEYS.search(str(k)) else _redact(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v, depth + 1) for v in value]
    return value


def redact_body(raw: bytes, content_type: str) -> str | None:
    if not raw:
        return None
    text = raw[:16384].decode("utf-8", "replace")
    if "json" in content_type:
        try:
            text = json.dumps(_redact(json.loads(text)), ensure_ascii=False)
        except ValueError:
            pass
    elif "x-www-form-urlencoded" in content_type:
        text = re.sub(
            r"((?:pass|token|secret|api_?key)[^=&]*=)[^&]*",
            r"\1<oculto>",
            text,
            flags=re.IGNORECASE,
        )
    return _clip(text, 4000)


def _write_request_row(row: dict) -> None:
    factory = session_factory
    if factory is None:
        from models import SessionLocal

        factory = SessionLocal
    from models import AuditRequest

    db = factory()
    db.info["audit_disabled"] = True
    try:
        if not _audit_tables_exist(db.connection()):
            return
        db.execute(AuditRequest.__table__.insert(), [row])
        db.commit()
    except Exception:
        db.rollback()
        print("⚠️ audit: could not write request row")
        traceback.print_exc()
    finally:
        db.close()


def _should_skip(path: str) -> bool:
    return path in SKIP_PATHS or path.startswith(SKIP_PATH_PREFIXES)


def _clean_id(value: str | None) -> str | None:
    if value and _UUIDISH.match(value):
        return value
    return None


class AuditMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") == "OPTIONS"
            or _should_skip(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        job_guess = bool(headers.get("x-job-token") or headers.get("x-api-key"))
        ctx = {
            "request_key": str(uuid.uuid4()),
            "actor": None,
            # A bearer token = a person from the admin, even before it's verified
            # (so their 401/403s are logged too); verify_google_token fills actor.
            "actor_kind": "job"
            if job_guess
            else ("user" if headers.get("authorization") else "public"),
            "replay_session_id": _clean_id(headers.get("x-replay-session")),
            "client_request_id": _clean_id(headers.get("x-client-request-id")),
            "traceback": None,
        }
        if job_guess:
            ctx["actor"] = f"job:{scope.get('path', '')}"[:255]

        content_type = headers.get("content-type", "")
        capture_body = scope["method"] in MUTATING and "multipart" not in content_type
        body = bytearray()

        async def _receive():
            message = await receive()
            if capture_body and message["type"] == "http.request" and len(body) < 16384:
                body.extend(message.get("body", b"")[: 16384 - len(body)])
            return message

        status_holder = {"status": 500, "content_type": ""}
        resp_body = bytearray()

        async def _send(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"content-type":
                        status_holder["content_type"] = v.decode("latin-1")
            elif (
                message["type"] == "http.response.body"
                and status_holder["status"] >= 400
            ):
                if len(resp_body) < 4096:
                    resp_body.extend(message.get("body", b"")[: 4096 - len(resp_body)])
            await send(message)

        token = audit_context.begin(ctx)
        started = time.perf_counter()
        try:
            await self.app(scope, _receive, _send)
        finally:
            audit_context.end(token)
            try:
                self._schedule(
                    scope,
                    headers,
                    ctx,
                    status_holder,
                    body,
                    content_type,
                    resp_body,
                    started,
                )
            except Exception:
                traceback.print_exc()

    def _schedule(
        self, scope, headers, ctx, status_holder, body, content_type, resp_body, started
    ):
        status = status_holder["status"]
        method = scope["method"]
        kind = ctx.get("actor_kind") or "public"
        failed = status >= 400
        if kind == "public":
            if status < 500:
                return  # storefront visitors and bots: only server errors
        elif method not in MUTATING and not failed:
            return
        detail = None
        if failed and resp_body:
            text = bytes(resp_body).decode("utf-8", "replace")
            try:
                parsed = json.loads(text)
                d = parsed.get("detail", parsed) if isinstance(parsed, dict) else parsed
                detail = d if isinstance(d, str) else json.dumps(d, ensure_ascii=False)
            except ValueError:
                detail = text
        client = scope.get("client") or ("", 0)
        ip = headers.get("x-forwarded-for", "").split(",")[0].strip() or client[0]
        row = {
            "request_key": ctx["request_key"],
            "at": _now(),
            "actor": ctx.get("actor"),
            "actor_kind": kind,
            "method": method[:8],
            "path": _clip(scope.get("path", ""), 500),
            "query": _clip(scope.get("query_string", b"").decode("latin-1"), 1000)
            or None,
            "status": status,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "replay_session_id": ctx.get("replay_session_id"),
            "client_request_id": ctx.get("client_request_id"),
            "ip": _clip(ip, 64),
            "user_agent": _clip(headers.get("user-agent"), 400),
            "request_body": redact_body(bytes(body), content_type) if failed else None,
            "error_detail": _clip(detail, 4000),
            "traceback": ctx.get("traceback") if status >= 500 else None,
        }
        if WRITE_SYNC:
            _write_request_row(row)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _write_request_row(row)
            return
        task = loop.create_task(asyncio.to_thread(_write_request_row, row))
        _pending_tasks.add(task)
        task.add_done_callback(_pending_tasks.discard)
