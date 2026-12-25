from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI, APIRouter, Request
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
import socketio
import os
import logging
from pathlib import Path
import time
from pymongo.errors import ConnectionFailure, PyMongoError
from services.db_service import DatabaseService
from services.db_monitoring import configure_mongo_monitor
from services.performance_metrics import TimingSummary

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')
# auto-deploy pipeline test marker

READINESS_PROBE_TIMEOUT_SECONDS = 1.0
READINESS_RESULT_TTL_SECONDS = 1.0
PERFORMANCE_REPORT_DEFAULT_SECONDS = 30
EVENT_LOOP_SAMPLE_SECONDS = 0.1
MAX_HTTP_TIMING_GROUPS = 128


class PerformanceMonitor:
    def __init__(self, report_seconds: int):
        self.report_seconds = report_seconds
        self.http: dict[tuple[str, int], TimingSummary] = {}
        self.overflow = TimingSummary()
        self.loop_lag = TimingSummary()
        self.realtime: dict[str, TimingSummary] = {}
        self.mongo = None

    def observe_http(self, request: Request, status: int, duration_ms: float):
        route = request.scope.get("route")
        route_template = route.path if isinstance(route, APIRoute) else "<unmatched_or_mounted>"
        key = (route_template, status)
        summary = self.http.get(key)
        if summary is None:
            if len(self.http) < MAX_HTTP_TIMING_GROUPS:
                summary = self.http[key] = TimingSummary()
            else:
                summary = self.overflow
        summary.observe(duration_ms)

    def observe_realtime(self, stage: str, duration_ms: float):
        # Stage names are fixed strings supplied by server handlers.
        summary = self.realtime.get(stage)
        if summary is None:
            summary = self.realtime[stage] = TimingSummary()
        summary.observe(duration_ms)

    def report(self):
        if self.mongo is not None:
            self.mongo.report()
        if not (self.http or self.overflow.count or self.loop_lag.count or self.realtime):
            return
        logger.info(
            "performance_summary http=%s http_overflow=%s event_loop_lag=%s",
            [
                {"route": route, "status": status, **timing.summary()}
                for (route, status), timing in self.http.items()
            ],
            self.overflow.summary(),
            self.loop_lag.summary(),
        )
        if self.realtime:
            logger.info(
                "realtime_performance_summary stages=%s",
                {stage: timing.summary() for stage, timing in self.realtime.items()},
            )
            self.realtime.clear()
        self.http.clear()
        self.overflow = TimingSummary()
        self.loop_lag = TimingSummary()

    async def sample_event_loop(self):
        loop = asyncio.get_running_loop()
        report_at = loop.time() + self.report_seconds
        while True:
            expected = loop.time() + EVENT_LOOP_SAMPLE_SECONDS
            await asyncio.sleep(EVENT_LOOP_SAMPLE_SECONDS)
            now = loop.time()
            self.loop_lag.observe(max(0.0, now - expected) * 1000)
            if now >= report_at:
                self.report()
                report_at = now + self.report_seconds


def configure_performance_monitor():
    if os.getenv("PERFORMANCE_MONITORING_ENABLED", "").strip().lower() != "true":
        return None
    try:
        report_seconds = int(os.getenv(
            "PERFORMANCE_REPORT_INTERVAL_SECONDS", str(PERFORMANCE_REPORT_DEFAULT_SECONDS)
        ))
        if not 1 <= report_seconds <= 300:
            raise ValueError
    except ValueError:
        logger.warning("Invalid performance report interval; using the default")
        report_seconds = PERFORMANCE_REPORT_DEFAULT_SECONDS
    return PerformanceMonitor(report_seconds)

# PERFORMANCE: Socket.IO with optimized settings
sio = socketio.AsyncServer(
    async_mode='asgi',
    cors_allowed_origins='*',
    logger=False,  # Disable logging for speed
    engineio_logger=False,
    ping_timeout=20,  # Faster connection timeout
    ping_interval=10,  # More frequent pings for real-time feel
    max_http_buffer_size=1e6,  # 1MB max for fast transfers
    async_handlers=True  # Async handlers for better concurrency
)

@asynccontextmanager
async def lifespan(app):
    from services.firebase_service import init_firebase
    from websocket.socket_handlers import register_socket_handlers

    app.state.accepting_traffic = False
    app.state.readiness_probe = None
    app.state.performance_monitor = None
    monitor = configure_performance_monitor()
    if monitor is not None:
        monitor.mongo = configure_mongo_monitor()
    DatabaseService.open_db(monitor=monitor.mongo if monitor is not None else None)
    try:
        try:
            await DatabaseService.ping(timeout=6.0)
            logger.info("Configured MongoDB is reachable")
        except (asyncio.TimeoutError, ConnectionFailure):
            logger.warning("Configured MongoDB is unreachable; retaining the configured client")
        except PyMongoError:
            raise RuntimeError("Configured MongoDB rejected the startup probe") from None

        try:
            init_firebase()
        except Exception as e:
            logger.warning(f"Firebase Admin SDK init failed: {e} - Google/Firebase token verification unavailable")

        realtime_enabled = os.getenv("REALTIME_PERFORMANCE_MONITORING_ENABLED", "").strip().lower() == "true"
        observer = monitor.observe_realtime if monitor is not None and realtime_enabled else None
        drain_realtime_writes, app.state.revoke_socket_tokens, app.state.force_end_match, app.state.force_ban_disconnect = await register_socket_handlers(
            sio, observe_realtime=observer, accepting_traffic=lambda: app.state.accepting_traffic,
        )
        logger.info("Socket.IO handlers registered")
        app.state.performance_monitor = monitor
        sampler = asyncio.create_task(monitor.sample_event_loop()) if monitor else None

        from services.premium_expiry_notifier import run_premium_expiry_notifier
        expiry_notifier = asyncio.create_task(run_premium_expiry_notifier())

        app.state.accepting_traffic = True
        try:
            yield
        finally:
            app.state.accepting_traffic = False
            app.state.performance_monitor = None
            expiry_notifier.cancel()
            await asyncio.gather(expiry_notifier, return_exceptions=True)
            if sampler is not None:
                sampler.cancel()
                await asyncio.gather(sampler, return_exceptions=True)
            probe = app.state.readiness_probe
            if probe is not None and not probe.done():
                probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
            try:
                await sio.shutdown()
            finally:
                try:
                    await drain_realtime_writes()
                finally:
                    app.state.revoke_socket_tokens = None
                    app.state.force_end_match = None
                    app.state.force_ban_disconnect = None
    finally:
        await DatabaseService.close_db()
        if monitor is not None:
            monitor.report()


# Create the main FastAPI app with performance settings
app = FastAPI(
    title="Raccoon API",
    lifespan=lifespan,
    docs_url=None,  # Disable docs in production for speed
    redoc_url=None,
    openapi_url=None
)

# PERFORMANCE: GZip compression for all responses
app.add_middleware(GZipMiddleware, minimum_size=500)

# PERFORMANCE: Request timing middleware
class PerformanceMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start_time = time.perf_counter()
        monitor = getattr(request.app.state, "performance_monitor", None)
        try:
            response = await call_next(request)
        except Exception:
            if monitor is not None:
                monitor.observe_http(request, 500, (time.perf_counter() - start_time) * 1000)
            raise
        process_time = (time.perf_counter() - start_time) * 1000
        response.headers["X-Process-Time"] = f"{process_time:.2f}ms"
        if monitor is not None:
            monitor.observe_http(request, response.status_code, process_time)
        return response

app.add_middleware(PerformanceMiddleware)

# COOP Middleware for Firebase Auth popup support
class COOPMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # Allow popups to communicate with opener (required for Firebase Google Auth)
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
        response.headers["Cross-Origin-Embedder-Policy"] = "unsafe-none"
        # PERFORMANCE: Add caching headers for static content
        if request.url.path.startswith('/api/static'):
            response.headers["Cache-Control"] = "public, max-age=31536000"
        return response

# Add COOP middleware
app.add_middleware(COOPMiddleware)

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Import and include auth routes
from routes.auth import router as auth_router
from routes.auth_multiple import router as auth_multiple_router
from routes.admin import router as admin_router
from routes.payments import router as payments_router
from routes.reports import router as reports_router
from routes.stats import router as stats_router
from routes.turn import router as turn_router
from routes.profile import router as profile_router
from routes.geo import router as geo_router
from routes.push import router as push_router
api_router.include_router(auth_router)
api_router.include_router(auth_multiple_router)
api_router.include_router(admin_router)
api_router.include_router(payments_router)
api_router.include_router(reports_router)
api_router.include_router(stats_router)
api_router.include_router(turn_router)
api_router.include_router(profile_router)
api_router.include_router(geo_router)
api_router.include_router(push_router)

# Basic route
@api_router.get("/")
async def root():
    return {"message": "🦝 Raccoon App API - Real-time matching platform"}

# Health check endpoint
@api_router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "raccoon-api"}


@api_router.get("/health/live")
async def liveness_check():
    return JSONResponse({"status": "alive"}, headers={"Cache-Control": "no-store"})


async def probe_database_readiness():
    try:
        await DatabaseService.ping(timeout=READINESS_PROBE_TIMEOUT_SECONDS)
        ready = True
    except (asyncio.TimeoutError, PyMongoError):
        ready = False
    return ready, time.monotonic()


@api_router.get("/health/ready")
async def readiness_check(request: Request):
    state = request.app.state
    ready = False
    if getattr(state, "accepting_traffic", False):
        probe = state.readiness_probe
        if probe is None or (
            probe.done()
            and (
                probe.cancelled()
                or probe.exception() is not None
                or time.monotonic() - probe.result()[1] >= READINESS_RESULT_TTL_SECONDS
            )
        ):
            probe = state.readiness_probe = asyncio.create_task(probe_database_readiness())
        try:
            ready, _ = await asyncio.shield(probe)
        except asyncio.CancelledError:
            if state.accepting_traffic:
                raise
        ready = ready and state.accepting_traffic

    return JSONResponse(
        {"status": "ready" if ready else "unready"},
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )

# Include the router in the main app
app.include_router(api_router)

# Serve uploaded profile pictures (uploads/avatars/<user_id>.jpg)
AVATAR_UPLOAD_DIR = ROOT_DIR / "uploads" / "avatars"
AVATAR_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/api/static/avatars", StaticFiles(directory=str(AVATAR_UPLOAD_DIR)), name="avatars")

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Combine FastAPI and Socket.IO
socket_app = socketio.ASGIApp(
    sio,
    other_asgi_app=app,
    socketio_path='/api/socket.io'
)

# Export socket_app as app for uvicorn
app = socket_app
