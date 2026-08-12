from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from cinema_routes import router as cinema_router
from config import BASE_DIR, DATA_DIR
from database import init_db
from ws import manager

app = FastAPI(title="AI Cinema Companion")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.mount("/uploads", StaticFiles(directory=DATA_DIR / "uploads"), name="uploads")
app.include_router(cinema_router)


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
