import logging
from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from cinema_routes import router as cinema_router
from config import BASE_DIR, DATA_DIR
from database import init_db
from ws import manager

log = logging.getLogger("cinema")


class _QuietCamFilter(logging.Filter):
    _noisy = {"/api/cinema/stream/"}

    def filter(self, record):  # noqa: A003 - logging.Filter API
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(path in msg for path in self._noisy)


class _StripAcceptEncodingForMedia:
    _noisy = ("/api/cinema/stream/",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = str(scope.get("path") or "")
            if any(path.startswith(prefix) for prefix in self._noisy):
                headers = [
                    (k, v) for k, v in scope.get("headers", [])
                    if k.lower() != b"accept-encoding"
                ]
                scope = dict(scope)
                scope["headers"] = headers
        await self.app(scope, receive, send)


app = FastAPI(title="玫瑰影院")
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.add_middleware(_StripAcceptEncodingForMedia)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r".*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.mount("/uploads", StaticFiles(directory=DATA_DIR / "uploads"), name="uploads")
app.include_router(cinema_router)

logging.getLogger("uvicorn.access").addFilter(_QuietCamFilter())


@app.on_event("startup")
async def startup():
    await init_db()


@app.get("/")
async def index():
    return FileResponse(BASE_DIR / "static" / "cinema.html")


@app.get("/cinema")
async def cinema_page():
    return FileResponse(BASE_DIR / "static" / "cinema.html")


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except Exception:
        manager.disconnect(ws)
