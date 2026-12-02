import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from .config import load_config
from .database import create_client
from .repositories import ExperimentRepository
from .session_routes import router as session_router
from .sessions import SessionService
from .websocket_routes import router as websocket_router

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yml"
PRODUCTION = os.getenv("APP_ENV") == "production"
ALLOWED_ORIGINS = [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "").split(",") if origin.strip()]


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.config = load_config(Path(os.getenv("CONFIG_PATH", str(DEFAULT_CONFIG_PATH))))
    uri = os.getenv("MONGODB_URI")
    if PRODUCTION and (
        not uri or not uri.startswith("mongodb+srv://")
        or not ALLOWED_ORIGINS or any(not origin.startswith("https://") or "*" in origin for origin in ALLOWED_ORIGINS)
    ):
        raise RuntimeError("Production requires an Atlas URI and an explicit HTTPS origin allowlist")
    client = create_client(uri or "mongodb://127.0.0.1:27017/experiment")
    try:
        app.state.database = client.get_default_database()
        app.state.sessions = SessionService(ExperimentRepository(app.state.database))
        try:
            await app.state.sessions.initialize(app.state.config)
            yield
        finally:
            await app.state.sessions.close()
    finally:
        await client.close()


app = FastAPI(
    title="Human–AI Experiment Platform",
    lifespan=lifespan,
    openapi_url=None if PRODUCTION else "/openapi.json",
)
app.state.allowed_origins = ALLOWED_ORIGINS
if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
        expose_headers=["X-Experiment-Time"],
    )
app.include_router(session_router)
app.include_router(websocket_router)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    if request.url.path in {"/api/session/reconnect", "/api/session/new"}:
        # FastAPI's default validation response includes the rejected input.
        return JSONResponse(status_code=422, content={"detail": "Invalid participant request"})
    return await request_validation_exception_handler(request, error)


@app.exception_handler(PyMongoError)
async def database_error(request: Request, error: PyMongoError):
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


@app.get("/api/health")
async def health(request: Request):
    try:
        await request.app.state.database.command("ping")
    except PyMongoError:
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "unreachable"})
    return {"status": "ok", "database": "connected"}
