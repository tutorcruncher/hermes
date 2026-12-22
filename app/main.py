import logging
from contextlib import asynccontextmanager

import logfire
import sentry_sdk
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.callbooker.views import router as callbooker_router
from app.core.config import settings
from app.core.logging import get_logger
from app.main_app.views import router as main_app_router
from app.pipedrive.views import router as pipedrive_router
from app.tc2.views import router as tc2_router

logger = get_logger('hermes')

# Initialize Logfire
if settings.logfire_token:
    logfire.configure(
        token=settings.logfire_token,
        service_name='hermes',
        environment=settings.logfire_environment,
        # Spans go to Logfire only. The console exporter writes spans straight to
        # stdout and raises BrokenPipeError when the Heroku log stream closes,
        # which Sentry reports as "Exception while exporting Span". App logs still
        # reach stdout through the stdlib StreamHandler in app/core/logging.py.
        console=False,
    )
    # Send stdlib logging records to Logfire as well as stdout. Without this every
    # logger.error (including swallowed webhook processing errors) is only visible
    # in the rolling Heroku log buffer, not in Logfire.
    logging.getLogger().addHandler(logfire.LogfireLoggingHandler())
    # Trace outbound TC2/Pipedrive API calls, including error responses.
    logfire.instrument_httpx()

# Initialize Sentry
if settings.sentry_dsn:
    sentry_sdk.init(dsn=settings.sentry_dsn, traces_sample_rate=1.0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan (startup and shutdown)"""
    # Startup
    logger.info('Starting Hermes application')
    from app.core.redis import redis_client

    await redis_client.ping()
    logger.info('Redis connected')
    yield
    # Shutdown
    logger.info('Shutting down Hermes application')
    await redis_client.aclose()


# Create FastAPI app
app = FastAPI(
    title='Hermes',
    description='Sales system integrating TC2, Pipedrive, and Callbooker',
    version='4.0.0',
    lifespan=lifespan,
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],  # Configure appropriately for production
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

# Instrument with Logfire
logfire.instrument_fastapi(app)


@app.get('/')
async def root():
    """Health check endpoint"""
    return {'status': 'ok', 'app': 'Hermes', 'version': '4.0.0'}


@app.get('/health')
async def health():
    """Health check endpoint"""
    return {'status': 'healthy'}


app.include_router(main_app_router)
app.include_router(pipedrive_router)
app.include_router(tc2_router)
app.include_router(callbooker_router)
