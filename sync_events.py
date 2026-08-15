from __future__ import annotations

import json
import time


async def append_sync_event(db, event: dict) -> int:
    payload = dict(event or {})
    cur = await db.execute(
        "INSERT INTO sync_events (event_type, entity_type, entity_id, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            str(payload.get("type") or payload.get("event_type") or ""),
            str(payload.get("entity_type") or ""),
            str(payload.get("entity_id") or ""),
            json.dumps(payload, ensure_ascii=False),
            float(payload.get("created_at") or time.time()),
        ),
    )
    return cur.lastrowid or 0


def attach_sync_seq(event: dict, seq: int) -> dict:
    out = dict(event or {})
    out["seq"] = seq
    return out

