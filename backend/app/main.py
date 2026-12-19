import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.core.exceptions import (
    AppError,
    NotAuthenticatedError,
    app_error_handler,
    data_error_handler,
    http_exception_handler,
    not_authenticated_handler,
    overflow_handler,
    request_validation_handler,
    unhandled_exception_handler,
)
from app.core.logging import configure_logging, get_logger
from app.core.maintenance import DatabaseOfflineMiddleware
from app.core.middleware import (
    CorrelationIdMiddleware,
    HeadAsGetMiddleware,
    HttpsSchemeMiddleware,
    MaxBodySizeMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.monitoring import init_monitoring
from app.core.web_memory import InFlightRequests, WebMemoryWatch
from app.paths import STATIC_DIR
from app.routers import (
    account,
    admin,
    ai_labeling,
    auth,
    auto_onboarding_policies,
    categorization_rules,
    cities,
    engagement,
    event_categories,
    events,
    geocoding,
    health,
    home,
    notifications,
    oauth,
    onboarding,
    pages,
    public_events,
    registration,
    reporting,
    scheduler,
    seo,
    suggestions,
    unsupported_reports,
    version_history,
    visitors,
    websites,
)
from app.services import site_visits

settings = get_settings()
configure_logging(settings.log_level)
# Before the app is built, so Sentry (when SENTRY_DSN is set) wraps it.
init_monitoring(settings, component="web")
logger = get_logger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The web process deliberately starts NO scheduler and makes no external
    # network calls on startup. Background scraping runs in a separate dedicated
    # scheduler process (`python -m app.scheduler`), never per web worker — see
    # app.scheduler and docs/scheduler.md.
    logger.info("New app starting up (env=%s, port=%s)", settings.app_env, settings.app_port)
    memory_watch = WebMemoryWatch(
        log_seconds=settings.memory_log_seconds,
        recycle_rss_mb=settings.web_recycle_rss_mb,
        min_uptime_seconds=settings.web_recycle_min_uptime_seconds,
    )
    memory_task = (
        asyncio.create_task(memory_watch.run_forever()) if memory_watch.enabled else None
    )
    yield
    if memory_task is not None:
        memory_task.cancel()
    # Save the last minute of visitor counts rather than losing them.
    site_visits.flush()
    logger.info("New app shutting down")


# The interactive API docs enumerate every route, including all 96 admin
# endpoints, to anyone who asks — no authentication is involved in serving
# them. Useful in development, an unnecessary map of the attack surface in
# production, so they are switched off outside development.
def docs_enabled_for(app_env: str) -> bool:
    return app_env == "development"


_docs_enabled = docs_enabled_for(settings.app_env)

app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Middleware is applied in reverse registration order, so register the
# HEAD handling and correlation id last (outermost) and the request-size guard first.
app.add_middleware(MaxBodySizeMiddleware, max_bytes=settings.max_request_bytes)
if settings.security_headers_enabled:
    app.add_middleware(
        SecurityHeadersMiddleware,
        csp=settings.content_security_policy,
        behind_https=settings.behind_https,
    )
if settings.trusted_hosts:
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
app.add_middleware(CorrelationIdMiddleware)
if settings.behind_https:
    app.add_middleware(HttpsSchemeMiddleware)
# Outermost of all: everything inside sees a HEAD request as the GET it stands for.
app.add_middleware(HeadAsGetMiddleware)
# Outside the HEAD handling so uptime checks (HEAD) are never counted as visits.
app.add_middleware(site_visits.VisitTrackingMiddleware)
# Outermost, so the memory watch sees every request still being handled.
app.add_middleware(InFlightRequests)
# Outside everything else: in database offline mode (app.core.maintenance)
# no inner middleware or route runs, so nothing opens the database.
app.add_middleware(DatabaseOfflineMiddleware)

app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(NotAuthenticatedError, not_authenticated_handler)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, request_validation_handler)
app.add_exception_handler(OverflowError, overflow_handler)
app.add_exception_handler(DataError, data_error_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)

app.include_router(home.router)
app.include_router(seo.router)
app.include_router(pages.router)
app.include_router(version_history.router)
app.include_router(public_events.router)
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(oauth.router)
app.include_router(registration.router)
app.include_router(account.router)
app.include_router(admin.router)
app.include_router(cities.router)
# Registered before the websites router so /admin/websites/onboard is
# matched by the onboarding route rather than by /admin/websites/{website_id}.
app.include_router(onboarding.router)
app.include_router(websites.router)
app.include_router(events.router)
app.include_router(ai_labeling.router)
app.include_router(event_categories.router)
app.include_router(categorization_rules.router)
app.include_router(unsupported_reports.router)
app.include_router(suggestions.router)
app.include_router(notifications.router)
app.include_router(auto_onboarding_policies.router)
app.include_router(auto_onboarding_policies.decisions_router)
app.include_router(scheduler.router)
app.include_router(geocoding.router)
app.include_router(engagement.router)
app.include_router(reporting.router)
app.include_router(visitors.router)
