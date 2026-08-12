from contextlib import asynccontextmanager

import aiosqlite

from config import DB_PATH


@asynccontextmanager
async def get_db():
    async with aiosqlite.connect(DB_PATH) as db:
        yield db


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        from cinema_store import ensure_cinema_tables
        await ensure_cinema_tables(db)
        await db.commit()
