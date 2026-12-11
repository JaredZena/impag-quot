"""Who is acting in the current request, for the audit log (docs/AUDIT_LOG_PLAN.md).

No imports from the rest of the app, so auth.py and routes/jobs.py can call
set_actor() without import cycles.

The middleware puts ONE dict in a ContextVar per request. FastAPI runs sync
dependencies and sync endpoints in worker threads, each with a *copy* of the
context: a ContextVar.set() inside verify_google_token would never reach the
endpoint's thread. Copies share the same dict object, though, so mutating it
(set_actor) is seen everywhere in the request: the endpoint's flush hook and
the middleware that writes the request row afterwards.
"""

from contextvars import ContextVar

_audit_ctx: ContextVar[dict | None] = ContextVar("impag_audit_ctx", default=None)


def current() -> dict | None:
    return _audit_ctx.get()


def begin(ctx: dict):
    return _audit_ctx.set(ctx)


def end(token) -> None:
    _audit_ctx.reset(token)


def set_actor(actor: str | None, kind: str = "user") -> None:
    """Called once the request's identity is verified (auth.py, routes/jobs.py)."""
    ctx = _audit_ctx.get()
    if ctx is None or not actor:
        return
    # A verified person beats the "job" guess the middleware made from headers.
    if ctx.get("actor_kind") == "user" and kind != "user":
        return
    ctx["actor"] = str(actor)[:255]
    ctx["actor_kind"] = kind


def note_traceback(text: str) -> None:
    """_ServerErrorKeepsCors (main.py) hands over the traceback of a 500."""
    ctx = _audit_ctx.get()
    if ctx is not None:
        ctx["traceback"] = text[-8000:]
