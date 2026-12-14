"""FastAPI application: REST API, WebSockets and the buildless PWA."""

from __future__ import annotations

import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import (
    ALLOWED_SUBCOMMANDS,
    FRONTEND_DIR,
    CommandNotAllowed,
    Settings,
    get_settings,
    validate_key,
)
from .db import Database
from .herdr import HerdrClient, HerdrError
from .poller import LiveHub, Poller
from .push import (
    NotificationWatcher,
    Notifier,
    PushService,
    notification_payload,
    parse_subscription,
)
from .ssh_client import TransportError, create_transport

log = logging.getLogger("herdr_relay")


async def _resolve_route(state: Any, agent_id: str) -> tuple[str | None, str]:
    """(server, herdr target) for a relay agent id, refreshing once if unknown.

    An unknown id is retried after one list refresh, so a page cached before a
    server was added still finds its room.  When it stays unknown the bare id
    goes on to target validation, which rejects anything that is not a herdr
    name or pane id.
    """
    route = state.db.agent_route(agent_id)
    if route is None:
        try:
            await state.poller.refresh_agents()
        except Exception as exc:  # best effort; the command path reports the rest
            log.warning("route refresh failed for %s: %s", agent_id, exc)
        route = state.db.agent_route(agent_id)
    return route if route else (None, agent_id)


class PromptBody(BaseModel):
    text: str = Field(default="", max_length=20000)


class KeyBody(BaseModel):
    key: str = Field(default="")


class PushSubscribeBody(BaseModel):
    endpoint: str = Field(default="", max_length=2048)
    keys: dict[str, str] = Field(default_factory=dict)


class PushEndpointBody(BaseModel):
    endpoint: str = Field(default="", max_length=2048)


def create_app(
    settings: Settings | None = None, transport: Any | None = None
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.db_path)
        transport_impl = transport if transport is not None else create_transport(settings)
        client = HerdrClient(transport_impl, settings)
        hub = LiveHub()
        poller = Poller(settings, client, db, hub)
        push = PushService(settings, db)
        notifier = Notifier(settings, db, push, hub)
        watcher = NotificationWatcher(settings, poller, notifier)

        app.state.settings = settings
        app.state.db = db
        app.state.transport = transport_impl
        app.state.client = client
        app.state.hub = hub
        app.state.poller = poller
        app.state.push = push
        app.state.notifier = notifier
        app.state.watcher = watcher
        app.state.started_at = time.time()

        await poller.start()
        await watcher.start()
        log.info("herdr-relay %s started in %s mode", __version__, settings.relay_mode)
        try:
            yield
        finally:
            await watcher.stop()
            await poller.stop()
            await transport_impl.close()
            db.close()

    app = FastAPI(title="herdr-relay", version=__version__, lifespan=lifespan)

    # ----------------------------------------------------------- auth helper
    def token_ok(supplied: str | None) -> bool:
        if not settings.auth_required:
            return True
        return secrets.compare_digest(settings.relay_token, supplied or "")

    async def require_token(
        request: Request, x_relay_token: str = Header(default="")
    ) -> None:
        header = x_relay_token or request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            header = header[7:]
        supplied = header or request.query_params.get("token", "")
        if not token_ok(supplied):
            raise HTTPException(status_code=401, detail="invalid relay token")

    api = APIRouter(prefix="/api", dependencies=[Depends(require_token)])

    # ---------------------------------------------------------------- REST
    @api.get("/health")
    async def health(request: Request, probe: bool = Query(default=False)):
        state = request.app.state
        body: dict[str, Any] = {
            "ok": True,
            "version": __version__,
            "mode": settings.relay_mode,
            "uptime_s": round(time.time() - state.started_at, 1),
            "db": state.db.stats(),
            "poller": state.poller.stats(),
            "notifications": state.watcher.stats(),
            "allowlist": sorted(ALLOWED_SUBCOMMANDS),
        }
        if probe:
            ok, detail = await state.transport.healthcheck()
            body["probe"] = {"ok": ok, "detail": detail}
            body["ok"] = ok
            if not ok:
                return JSONResponse(status_code=503, content=body)
        return body

    @api.get("/agents")
    async def list_agents(request: Request, refresh: bool = Query(default=False)):
        state = request.app.state
        if refresh or not state.db.list_agents():
            try:
                await state.poller.refresh_agents()
            except Exception as exc:
                if not state.db.list_agents():
                    raise HTTPException(
                        status_code=503,
                        detail=f"herdr unreachable: {type(exc).__name__}: {exc}",
                    ) from exc
        return {
            "agents": state.db.list_agents(),
            "servers": state.db.server_names(),
            "mode": settings.relay_mode,
        }

    @api.post("/refresh")
    async def refresh(request: Request):
        agents = await request.app.state.poller.refresh_agents()
        return {"ok": True, "agents": agents}

    # ------------------------------------------------------------- Web Push
    def push_service(request: Request) -> PushService:
        service: PushService = request.app.state.push
        if not service.available:
            raise HTTPException(
                status_code=503,
                detail=f"push unavailable: {service.error or 'unknown reason'}",
            )
        return service

    @api.get("/push/vapid-public-key")
    async def vapid_public_key(request: Request):
        return {"public_key": push_service(request).public_key}

    @api.post("/push/subscribe")
    async def push_subscribe(request: Request, body: PushSubscribeBody):
        service = push_service(request)
        try:
            endpoint, p256dh, auth = parse_subscription(body.endpoint, body.keys)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        created = service.subscribe(endpoint, p256dh, auth)
        request.app.state.db.record_event(None, "push_subscribe", {"created": created})
        return {"ok": True, "created": created, "subscriptions": service.count()}

    @api.post("/push/unsubscribe")
    async def push_unsubscribe(request: Request, body: PushEndpointBody):
        service = request.app.state.push
        endpoint = (body.endpoint or "").strip()
        if not endpoint or len(endpoint) > 2048:
            raise HTTPException(status_code=400, detail="endpoint is required")
        removed = service.unsubscribe(endpoint)
        request.app.state.db.record_event(None, "push_unsubscribe", {"removed": removed})
        return {"ok": True, "removed": removed, "subscriptions": service.count()}

    @api.post("/push/test")
    async def push_test(request: Request):
        service = push_service(request)
        payload = notification_payload(
            {
                "id": "push-test",
                "display_name": "HERDR",
                "server": "",
                "status": "idle",
            },
            "done",
            "알림이 도착했습니다. 이 알림이 보이면 설정이 끝난 거예요.",
        )
        payload["title"] = "HERDR · 알림 테스트"
        payload["tag"] = "herdr-test"
        payload["url"] = "/frontend/"
        payload["agentId"] = None
        result = await service.send_all(payload)
        return {"ok": True, **result}

    @api.get("/agents/{agent_id}/messages")
    async def messages(
        request: Request,
        agent_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
        before_id: int | None = Query(default=None, ge=1),
    ):
        state = request.app.state
        rows = state.db.messages(agent_id, limit=limit, before_id=before_id)
        more = state.db.has_more(agent_id, rows[0]["id"]) if rows else False
        return {
            "agent": state.db.get_agent(agent_id),
            "messages": rows,
            "has_more": more,
        }

    @api.post("/agents/{agent_id}/prompt")
    async def send_prompt(request: Request, agent_id: str, body: PromptBody):
        state = request.app.state
        text = body.text.strip("\n")
        if not text.strip():
            raise HTTPException(status_code=400, detail="prompt is empty")
        if len(text) > settings.max_prompt_chars:
            raise HTTPException(
                status_code=400,
                detail=f"prompt exceeds {settings.max_prompt_chars} characters",
            )
        route = await _resolve_route(state, agent_id)
        server, target = route
        try:
            await state.client.prompt(target, text, server=server)
        except CommandNotAllowed as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        message = state.db.add_message(agent_id, role="user", kind="prompt", content=text)
        state.db.record_event(agent_id, "prompt", {"chars": len(text)})
        if message:
            await state.hub.broadcast_room(
                agent_id, {"type": "message", "agent_id": agent_id, "messages": [message]}
            )
        try:
            await state.poller.poll_agent(agent_id, refresh_list=True)
        except Exception as exc:  # submission already happened; report stale state
            log.warning("post-prompt poll failed: %s", exc)
        return {
            "ok": True,
            "message": message,
            "agent": state.db.get_agent(agent_id),
        }

    @api.post("/agents/{agent_id}/keys")
    async def send_keys(request: Request, agent_id: str, body: KeyBody):
        state = request.app.state
        key = validate_key(body.key)
        route = await _resolve_route(state, agent_id)
        server, target = route
        await state.client.send_key(target, key, server=server)
        action = next(
            (name for name, mapped in {"approve": "enter", "cancel": "esc", "stop": "ctrl+c"}.items() if mapped == key),
            key,
        )
        message = state.db.record_approval(agent_id, action, key)
        if message:
            await state.hub.broadcast_room(
                agent_id, {"type": "message", "agent_id": agent_id, "messages": [message]}
            )
        try:
            await state.poller.poll_agent(agent_id, refresh_list=True)
        except Exception as exc:
            log.warning("post-key poll failed: %s", exc)
        return {
            "ok": True,
            "key": key,
            "action": action,
            "message": message,
            "agent": state.db.get_agent(agent_id),
        }

    app.include_router(api)

    # ---------------------------------------------------------- WebSockets
    def ws_token_ok(websocket: WebSocket) -> bool:
        supplied = websocket.query_params.get("token") or websocket.headers.get(
            "x-relay-token", ""
        )
        return token_ok(supplied)

    @app.websocket("/ws/agents")
    async def ws_agents(websocket: WebSocket):
        if not ws_token_ok(websocket):
            await websocket.close(code=4401)
            return
        state = websocket.app.state
        await websocket.accept()
        # Refresh before joining the fan-out so this client gets one clean
        # snapshot, and a stale cache never hides a newly started agent.
        try:
            await state.poller.refresh_agents()
        except Exception as exc:
            await websocket.send_json(
                {"type": "error", "error": {"code": "list_unavailable", "message": str(exc)}}
            )
        await state.hub.join_list(websocket)
        try:
            await websocket.send_json(
                {"type": "agents", "agents": state.db.list_agents()}
            )
            while True:
                raw = await websocket.receive_text()
                if raw == "ping":
                    await websocket.send_json({"type": "pong", "t": time.time()})
        except WebSocketDisconnect:
            pass
        finally:
            await state.hub.leave_list(websocket)

    @app.websocket("/ws/agents/{agent_id}")
    async def ws_agent_room(websocket: WebSocket, agent_id: str):
        if not ws_token_ok(websocket):
            await websocket.close(code=4401)
            return
        state = websocket.app.state
        await websocket.accept()
        await state.hub.join_room(agent_id, websocket)
        try:
            if state.db.get_agent(agent_id) is None:
                try:
                    await state.poller.refresh_agents()
                except Exception as exc:
                    log.warning("room snapshot failed: %s", exc)
            rows = state.db.messages(agent_id, limit=settings.history_limit)
            more = state.db.has_more(agent_id, rows[0]["id"]) if rows else False
            await websocket.send_json(
                {
                    "type": "history",
                    "agent_id": agent_id,
                    "agent": state.db.get_agent(agent_id),
                    "messages": rows,
                    "has_more": more,
                }
            )
            try:
                await state.poller.poll_agent(agent_id, refresh_list=True)
            except Exception as exc:
                log.warning("initial room poll failed: %s", exc)
            while True:
                raw = await websocket.receive_text()
                if raw == "ping":
                    await websocket.send_json({"type": "pong", "t": time.time()})
        except WebSocketDisconnect:
            pass
        finally:
            await state.hub.leave_room(agent_id, websocket)

    # -------------------------------------------------------------- errors
    @app.exception_handler(CommandNotAllowed)
    async def _not_allowed(_: Request, exc: CommandNotAllowed):
        return JSONResponse(status_code=400, content={"error": "command_not_allowed", "message": str(exc)})

    @app.exception_handler(HerdrError)
    async def _herdr_error(_: Request, exc: HerdrError):
        status = 409 if exc.code == "agent_blocked" else 502
        return JSONResponse(status_code=status, content={"error": exc.code, "message": exc.message})

    @app.exception_handler(TransportError)
    async def _transport_error(_: Request, exc: TransportError):
        return JSONResponse(status_code=503, content={"error": "transport_error", "message": str(exc)})

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    # --------------------------------------------------------------- static
    @app.get("/", include_in_schema=False)
    async def index():
        return RedirectResponse(url="/frontend/", status_code=307)

    @app.get("/manifest.json", include_in_schema=False)
    async def manifest():
        return FileResponse(FRONTEND_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        return FileResponse(
            FRONTEND_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/"},
        )

    # Icons: one raster file per size, all full-bleed squares (no transparency,
    # no rounded corners) so iOS can apply its own squircle mask. The SVG is the
    # vector form used for browser tabs.
    ICON_CACHE = {"Cache-Control": "public, max-age=86400"}
    PNG_ICONS = {"180", "192", "512"}

    @app.get("/icon.svg", include_in_schema=False)
    async def icon():
        return FileResponse(
            FRONTEND_DIR / "icon.svg", media_type="image/svg+xml", headers=ICON_CACHE
        )

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    async def apple_icon():
        return FileResponse(
            FRONTEND_DIR / "apple-touch-icon.png", media_type="image/png", headers=ICON_CACHE
        )

    @app.get("/icon-{size}.png", include_in_schema=False)
    async def png_icon(size: str):
        if size not in PNG_ICONS:
            raise HTTPException(status_code=404)
        return FileResponse(
            FRONTEND_DIR / f"icon-{size}.png", media_type="image/png", headers=ICON_CACHE
        )

    if Path(FRONTEND_DIR).is_dir():
        app.mount(
            "/frontend",
            StaticFiles(directory=str(FRONTEND_DIR), html=True),
            name="frontend",
        )

    return app


app = create_app()
