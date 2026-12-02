import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from .config import load_config
from .database import create_client

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yml"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.config = load_config(Path(os.getenv("CONFIG_PATH", str(DEFAULT_CONFIG_PATH))))
    client = create_client(os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017/experiment"))
    try:
        app.state.database = client.get_default_database()
        yield
    finally:
        await client.close()


app = FastAPI(title="Human–AI Experiment Platform", lifespan=lifespan)


@app.get("/api/health")
async def health(request: Request):
    try:
        await request.app.state.database.command("ping")
    except PyMongoError:
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "unreachable"})
    return {"status": "ok", "database": "connected"}
