"""Transaction-local actor attribution. Never log tokens, URLs, request bodies or query text."""
from contextvars import ContextVar

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse


_actor = ContextVar("erp_control_request", default=None)
_BIND = text("SELECT set_config('erp.actor_id', :actor, true)")


@event.listens_for(Session, "after_begin")
def _restore_actor(session, transaction, conn):
    if session.info.get("erp.actor_id") and conn.dialect.name == "postgresql":
        # A SELECT here would precede the isolation statement on a retry.
        actor = int(session.info["erp.actor_id"])
        conn.exec_driver_sql(f"SET LOCAL erp.actor_id = '{actor}'")


async def identify(db, user_id):
    if not isinstance(db, AsyncSession) or not isinstance(db.bind, AsyncEngine) or db.bind.dialect.name != "postgresql":
        return
    db.info["erp.actor_id"] = user_id
    await db.execute(_BIND, {"actor": str(user_id)})
    info = _actor.get()
    if info is not None:
        info.update(engine=db.bind, session=db, actor=user_id)


async def _record(scope, info, status):
    params = scope.get("path_params", {})
    cid = str(params.get("company_id", ""))
    route = getattr(scope.get("route"), "path", "")
    if route.startswith("/") and not route.startswith("/api/v1/"):
        route = "/api/v1" + route
    if not info or not route or not cid.isascii() or not cid.isdigit() or not 0 < int(cid) <= 2147483647:
        return
    if status >= 400:
        action = "DENIED"
    elif status >= 300:
        return
    elif any(x in route for x in ("/export", "/download", "/print", "/pdf", "/xlsx", "/xml")):
        action = "EXPORT"
    elif scope["method"] == "GET" or any(route.endswith(k) for k in (
            "/query", "/preview", "/forecast", "/report", "/review", "/search", "/calculate")):
        action = "VIEW"
    else:
        return  # The database records committed mutations in their original transaction.
    ref = next((str(v) for k, v in params.items() if k != "company_id" and k.endswith("_id")
                and str(v).isascii() and str(v).isdigit() and 0 < int(v) < 10**19), None)
    # The body has been prepared. Release the read/failed transaction before
    # acquiring the audit connection, including when the pool has a single slot.
    if info["session"].in_transaction():
        await info["session"].rollback()
    # Independent of the request transaction, including rejected and read-only requests.
    async with info["engine"].begin() as conn:
        await conn.execute(_BIND, {"actor": str(info["actor"])})
        await conn.execute(text("SELECT erp_control_access(:cid,:actor,:path,:status,:action,:ref)"),
                           {"cid": int(cid), "actor": info["actor"], "path": route,
                            "status": status, "action": action, "ref": ref})


class ControlTrace:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        info = {}
        token = _actor.set(info)
        stopped = False

        async def traced(message):
            nonlocal stopped
            if stopped:
                return
            if message["type"] == "http.response.start":
                try:
                    await _record(scope, info, message["status"])
                except Exception:
                    if message["status"] < 400:
                        # If an authenticated read cannot be recorded, do not release its body.
                        stopped = True
                        await JSONResponse({"detail": "Журнал доступу тимчасово недоступний."},
                                           status_code=503, headers={"Cache-Control": "no-store"})(scope, receive, send)
                        return
            await send(message)
        try:
            await self.app(scope, receive, traced)
        finally:
            _actor.reset(token)
