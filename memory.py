from __future__ import annotations

import json
import os
import struct
from typing import Iterable

import aiosqlite

SUMMARY_MEMORY_TYPES = {
    "daily",
    "event",
    "summary",
    "long_term",
    "short_term",
}


def _parse_json_response(raw: str):
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if isinstance(data, list):
        return data[0] if data else None
    return data


def _pack_embedding(vec: Iterable[float] | None) -> bytes:
    vals = [float(v) for v in (vec or [])]
    if not vals:
        return b""
    return struct.pack(f"<{len(vals)}f", *vals)


async def get_embedding(text: str) -> list[float]:
    seed = abs(hash(str(text or "")))
    return [((seed >> (i * 7)) & 0xFF) / 255.0 for i in range(8)]


def _memory_time_payload(mem: dict) -> dict:
    payload = {}
    if mem.get("source_start_ts") is not None:
        payload["source_start_ts"] = float(mem["source_start_ts"])
    if mem.get("source_end_ts") is not None:
        payload["source_end_ts"] = float(mem["source_end_ts"])
    return payload


def memory_kind_for_type(memory_type: str) -> str:
    return "long_term" if str(memory_type or "").lower() not in {"daily", "event"} else "short_term"


async def _delete_main_daily_ids(ids: set[str]) -> int:
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    sql = (
        f"DELETE FROM memories WHERE id IN ({placeholders}) "
        "AND LOWER(type) IN ('daily', 'event', 'summary', 'long_term', 'short_term')"
    )
    from database import DB_PATH
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, tuple(ids))
        await db.commit()
        return cur.rowcount or 0


async def build_surfacing_memories(user_text: str, max_total: int = 3):
    return [], set()
