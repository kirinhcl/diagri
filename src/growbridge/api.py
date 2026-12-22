import asyncio
import csv
import hmac
import io
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from inspect import signature
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .body_limit import BodyLimit
from .dashboard import COOKIE, SESSION_SECONDS, BrowserSessions
from .httperror import CodedHTTPError
from .jsonsafe import json_safe
from .service import Bridge, BridgeError, PumpOffUnconfirmed
from .workbench.auth import allowed_origins, trusted_hosts
from .workbench.common import SecretBody

UNPROCESSABLE = 422
# The hosts every server answers for; the registered entry addresses join them in create_app.
LOCAL_HOSTS = ("localhost", "127.0.0.1")
# A BridgeError subclass with a meaning of its own: (coarse code, reason). Any other BridgeError
# answers 409 with code and reason null.
BRIDGE_ERROR_CODES = {PumpOffUnconfirmed: ("interlock", "pump_unconfirmed")}


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: str = Field(min_length=8, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")


class Level(Operation):
    level: StrictInt = Field(ge=0, le=100)


class Outlet(Operation):
    number: StrictInt = Field(ge=1, le=5)
    on: StrictBool


class Pump(Operation):
    seconds: float = Field(gt=0, le=60)


class BrowserCode(SecretBody):
    code: str = Field(min_length=20, max_length=100)


def takes_secret(endpoint: Callable | None) -> bool:
    """Whether a route's body is a ``SecretBody``; an unknown route counts as one."""
    if endpoint is None:
        return True
    kinds = [parameter.annotation for parameter in signature(endpoint).parameters.values()]
    return any(isinstance(kind, type) and issubclass(kind, SecretBody) for kind in kinds)


def create_app(
    settings,
    bridge=None,
    workbench: APIRouter | None = None,
    on_shutdown: Callable[[], Awaitable[None]] | None = None,
):
    """With ``settings.auto_research`` the shared token and its browser sessions are read-only
    (the three write endpoints answer 403), the registered entry addresses join the trusted
    hosts and allowed origins, and ``workbench`` (see ``workbench.api``) is mounted.

    ``on_shutdown`` runs when the server stops (uvicorn runs the lifespan shutdown on SIGTERM and
    SIGINT, before it raises the signal again), before the bridge stops: ``serve`` ends an
    automatic irrigation in flight there, so its pump-off still reaches the device. The bridge
    stops even when the hook fails."""
    bridge = bridge or Bridge(settings)
    sessions = BrowserSessions()
    allowed = {settings.url, f"http://localhost:{settings.port}"}
    hosts = list(LOCAL_HOSTS)
    if settings.auto_research:
        allowed |= allowed_origins(settings)
        hosts += trusted_hosts(settings)

    def check_origin(request: Request):
        if request.headers.get("origin") not in allowed:
            raise CodedHTTPError(
                403, "Browser origin is not allowed", code="entry", reason="origin_not_allowed"
            )

    @asynccontextmanager
    async def lifespan(app):
        await bridge.start()
        yield
        try:
            if on_shutdown is not None:
                await on_shutdown()
        finally:
            await bridge.stop()

    async def bearer(authorization: Annotated[str | None, Header()] = None):
        expected = f"Bearer {settings.token}"
        # As bytes: compare_digest raises on a text that is not ASCII, and a header may be one.
        if authorization is None or not hmac.compare_digest(
            authorization.encode(), expected.encode()
        ):
            raise CodedHTTPError(
                401, "Authentication required", code="session", reason="not_signed_in"
            )

    async def authorize(request: Request, authorization: Annotated[str | None, Header()] = None):
        if authorization is not None:
            await bearer(authorization)
            return
        if not sessions.valid(request.cookies.get(COOKIE)):
            raise CodedHTTPError(
                401,
                "Open the dashboard with growbridge dashboard to connect",
                code="session",
                reason="dashboard_not_connected",
            )
        if request.method not in {"GET", "HEAD"}:
            check_origin(request)
            if request.headers.get("x-growbridge-ui") != "1":
                raise CodedHTTPError(
                    403,
                    "Browser control header is required",
                    code="entry",
                    reason="not_from_page",
                )

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.bridge = bridge
    app.state.browser_sessions = sessions
    api = APIRouter(dependencies=[Depends(authorize)])
    # Added first, so innermost: the host check answers first and the security headers wrap a 413.
    app.add_middleware(BodyLimit, limit=settings.max_request_body_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    async def writes_closed():
        if settings.auto_research:
            raise CodedHTTPError(
                403,
                "Device writes go through the workbench",
                code="entry",
                reason="use_workbench",
            )

    @app.middleware("http")
    async def browser_headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        # Every browser enforces every CSP header, so a route's own policy can only tighten this
        # default: it is always sent, as an added header when the route set one.
        default_policy = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        response.headers.append("Content-Security-Policy", default_policy)
        return response

    web = Path(__file__).parent / "web"
    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return FileResponse(web / "index.html")

    if workbench is not None:

        @app.get("/workbench", include_in_schema=False)
        async def workbench_page():
            return FileResponse(web / "workbench.html")

    @app.post("/ui/session", dependencies=[Depends(bearer)])
    async def browser_link():
        return {"code": sessions.issue(), "expires_in": 60}

    @app.post("/ui/session/redeem")
    async def redeem(request: Request, code: BrowserCode, response: Response):
        check_origin(request)
        session = sessions.redeem(code.code)
        response.set_cookie(
            COOKIE, session, max_age=SESSION_SECONDS, httponly=True, samesite="strict"
        )
        return {"connected": True}

    @api.post("/ui/logout")
    async def logout(request: Request, response: Response):
        sessions.revoke(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE)
        return {"connected": False}

    @api.get("/ui/settings")
    async def ui_settings():
        return {
            "stale_seconds": settings.stale_seconds,
            "max_pump_seconds": settings.max_pump_seconds,
            "pump_cooldown_seconds": settings.pump_cooldown_seconds,
            "pump_ready_at": bridge.store.last_pump() + settings.pump_cooldown_seconds,
            "retention_days": settings.retention_days,
        }

    @app.exception_handler(CodedHTTPError)
    async def coded_error(request, error: CodedHTTPError):
        return JSONResponse(status_code=error.status, content=error.body())

    @app.exception_handler(BridgeError)
    async def bridge_error(request, error):
        code, reason = next(
            (pair for kind, pair in BRIDGE_ERROR_CODES.items() if isinstance(error, kind)),
            (None, None),
        )
        # the pump's device id is not in hand here (the endpoint names it, the error does not)
        params = {"device_id": None} if reason == "pump_unconfirmed" else {}
        return JSONResponse(
            status_code=409,
            content={"detail": str(error), "code": code, "reason": reason, "params": params},
        )

    @app.exception_handler(RequestValidationError)
    async def unprocessable(request, error: RequestValidationError):
        """FastAPI's own 422 body, except that a NaN or an infinity the request carried is
        echoed as text: JSON cannot hold it, and the answer would otherwise fail with 500.
        A route that takes a secret answers without ``input``, whichever field is wrong: the
        error about one field can carry the whole body. ``msg`` and ``ctx`` name only the rule."""
        problems = error.errors()
        if takes_secret(request.scope.get("endpoint")):
            problems = [{k: v for k, v in item.items() if k != "input"} for item in problems]
        detail = json_safe(jsonable_encoder(problems))
        return JSONResponse(status_code=UNPROCESSABLE, content={"detail": detail})

    @api.get("/health")
    async def health():
        return bridge.health()

    @api.get("/status")
    async def status(refresh: bool = False):
        return await bridge.status(refresh)

    @api.get("/history")
    async def history(
        hours: float = Query(default=24, gt=0, le=168),
        limit: int = Query(default=500, ge=1, le=2000),
    ):
        return {"samples": bridge.store.history(hours, limit)}

    @api.get("/history/series")
    async def history_series(
        hours: float = Query(default=24, gt=0, le=168),
        points: int = Query(default=600, ge=2, le=2000),
    ):
        return bridge.store.series(hours, points)

    @api.get("/activity")
    async def activity(limit: int = Query(default=20, ge=1, le=100)):
        return {"operations": bridge.store.activity(limit)}

    @api.get("/history/export.csv")
    async def export_csv(hours: float = Query(default=24, gt=0, le=168)):
        end = time.time()
        fields = [
            "timestamp_utc",
            "temperature_c",
            "humidity_percent",
            "vpd_kpa",
            "co2_ppm",
            "ppfd_umol_m2_s",
            "soil_temperature_c",
            "outlet_1_on",
            "outlet_2_on",
            "outlet_3_on",
            "outlet_4_on",
            "outlet_5_on",
            "light_level",
            "exhaust_level",
            "fan_level",
        ]

        def number(value):
            return value if isinstance(value, (int, float)) and math.isfinite(value) else ""

        def rows():
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow(fields)
            yield stream.getvalue()
            for at, data in bridge.store.iter_samples(end - hours * 3600, end):
                stream.seek(0)
                stream.truncate()
                sensor = data.get("sensor", {})
                values = [datetime.fromtimestamp(at, UTC).isoformat()]
                values += [
                    number(sensor.get(key))
                    for key in ("temp", "humi", "vpd", "co2", "ppfd", "tempSoil")
                ]
                values += [
                    number(data.get("outlet", {}).get(f"O{i}", {}).get("on")) for i in range(1, 6)
                ]
                values += [
                    number(data.get(key, {}).get("level")) for key in ("light", "blower", "fan")
                ]
                writer.writerow(values)
                yield stream.getvalue()

        return StreamingResponse(
            rows(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="growbridge-history.csv"'},
        )

    @api.post("/control/{device}", dependencies=[Depends(writes_closed)])
    async def level(device: str, operation: Level):
        if device not in {"light", "exhaust", "fan"}:
            raise CodedHTTPError(
                404,
                "Unknown device",
                code="state",
                reason="record_not_found",
                params={"record_kind": "device", "record_id": device},
            )
        return await asyncio.shield(
            bridge.operate(operation.request_id, device, {"level": operation.level})
        )

    @api.post("/outlet", dependencies=[Depends(writes_closed)])
    async def outlet(operation: Outlet):
        return await asyncio.shield(
            bridge.operate(
                operation.request_id, "outlet", {"number": operation.number, "on": operation.on}
            )
        )

    @api.post("/pump", dependencies=[Depends(writes_closed)])
    async def pump(operation: Pump):
        return await asyncio.shield(
            bridge.operate(operation.request_id, "pump", {"seconds": operation.seconds})
        )

    app.include_router(api)
    if settings.auto_research and workbench is not None:
        app.include_router(workbench)
    return app
