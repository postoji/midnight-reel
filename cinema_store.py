"""
一起看电影 — 数据层

影片身份用内容指纹（见 cinema_library.compute_video_id），不用路径，
所以改名 / 移动文件后已生成的弹幕不会丢。

弹幕的 kind 有四种，边界很重要：
  pregen  影片属性，跨会话共享（第二次看同一部片直接复用），session_id 恒为空
  user    这次观影里用户发的，绑 session_id
  reply   AI 对用户弹幕的实时回应，绑 session_id
  scene   AI 被当前画面/台词触动后的主动弹幕，绑 session_id
"""

import asyncio
import time
import uuid

import aiosqlite

from database import get_db

DANMAKU_KINDS = ("pregen", "reply", "user", "scene")
BUCKET_SEC = 30

_claim_lock = asyncio.Lock()


async def ensure_cinema_tables(db) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cinema_videos (
            video_id        TEXT PRIMARY KEY,
            rel_path        TEXT NOT NULL,
            display_name    TEXT NOT NULL DEFAULT '',
            size_bytes      INTEGER NOT NULL DEFAULT 0,
            duration_sec    REAL NOT NULL DEFAULT 0,
            fps             REAL NOT NULL DEFAULT 0,
            width           INTEGER NOT NULL DEFAULT 0,
            height          INTEGER NOT NULL DEFAULT 0,
            container       TEXT NOT NULL DEFAULT '',
            fourcc          TEXT NOT NULL DEFAULT '',
            playable        TEXT NOT NULL DEFAULT 'unknown',
            playable_reason TEXT NOT NULL DEFAULT '',
            proxy_rel_path  TEXT NOT NULL DEFAULT '',
            proxy_status    TEXT NOT NULL DEFAULT '',
            proxy_error     TEXT NOT NULL DEFAULT '',
            subtitle_path   TEXT NOT NULL DEFAULT '',
            subtitle_kind   TEXT NOT NULL DEFAULT '',
            subtitle_source TEXT NOT NULL DEFAULT '',
            subtitle_cues   INTEGER NOT NULL DEFAULT 0,
            subtitle_offset_sec REAL NOT NULL DEFAULT 0,
            pregen_status   TEXT NOT NULL DEFAULT 'none',
            pregen_done_sec REAL NOT NULL DEFAULT 0,
            last_position_sec REAL NOT NULL DEFAULT 0,
            missing         INTEGER NOT NULL DEFAULT 0,
            first_seen_at   REAL NOT NULL,
            updated_at      REAL NOT NULL
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_videos_updated ON cinema_videos(updated_at DESC)")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cinema_danmaku (
            id          TEXT PRIMARY KEY,
            video_id    TEXT NOT NULL,
            t_sec       REAL NOT NULL,
            bucket      INTEGER NOT NULL,
            kind        TEXT NOT NULL,
            text        TEXT NOT NULL,
            session_id  TEXT NOT NULL DEFAULT '',
            reply_to    TEXT NOT NULL DEFAULT '',
            seg_index   INTEGER NOT NULL DEFAULT -1,
            created_at  REAL NOT NULL
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_danmaku_window ON cinema_danmaku(video_id, bucket, t_sec)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_danmaku_kind ON cinema_danmaku(video_id, kind)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_danmaku_session ON cinema_danmaku(session_id, t_sec)")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cinema_pregen_segments (
            video_id    TEXT NOT NULL,
            seg_index   INTEGER NOT NULL,
            start_sec   REAL NOT NULL,
            end_sec     REAL NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',
            context_kind TEXT NOT NULL DEFAULT '',
            cue_count   INTEGER NOT NULL DEFAULT 0,
            frame_count INTEGER NOT NULL DEFAULT 0,
            danmaku_count INTEGER NOT NULL DEFAULT 0,
            model_key   TEXT NOT NULL DEFAULT '',
            attempts    INTEGER NOT NULL DEFAULT 0,
            error       TEXT NOT NULL DEFAULT '',
            updated_at  REAL NOT NULL,
            PRIMARY KEY (video_id, seg_index)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cinema_sessions (
            session_id  TEXT PRIMARY KEY,
            video_id    TEXT NOT NULL,
            video_title TEXT NOT NULL DEFAULT '',
            started_at  REAL NOT NULL,
            ended_at    REAL,
            last_pos_sec REAL NOT NULL DEFAULT 0,
            user_count  INTEGER NOT NULL DEFAULT 0,
            reply_count INTEGER NOT NULL DEFAULT 0,
            memory_id   TEXT NOT NULL DEFAULT ''
        )
    """)
    # 老库补列。video_title 存下来是因为影片行会因为换片被删/标记 missing，
    # 而观后感要永久留存，「第几次看」只能靠片名这个跨影片行的锚点来数。
    for col, defn in (("video_title", "TEXT NOT NULL DEFAULT ''"),
                      ("memory_id", "TEXT NOT NULL DEFAULT ''")):
        try:
            await db.execute(f"ALTER TABLE cinema_sessions ADD COLUMN {col} {defn}")
        except Exception:
            pass
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_sessions_video ON cinema_sessions(video_id, started_at DESC)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_sessions_title ON cinema_sessions(video_title, started_at ASC)")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cinema_session_notes (
            note_id      TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL,
            video_id     TEXT NOT NULL,
            start_sec    REAL NOT NULL,
            end_sec      REAL NOT NULL,
            summary      TEXT NOT NULL DEFAULT '',
            characters   TEXT NOT NULL DEFAULT '',
            mood         TEXT NOT NULL DEFAULT '',
            open_threads TEXT NOT NULL DEFAULT '',
            created_at   REAL NOT NULL
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_notes_session ON cinema_session_notes(session_id, end_sec DESC)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_cinema_notes_video ON cinema_session_notes(video_id, end_sec DESC)")


# ── 影片 ─────────────────────────────────────────
_VIDEO_FIELDS = (
    "rel_path", "display_name", "size_bytes", "duration_sec", "fps", "width", "height",
    "container", "fourcc", "playable", "playable_reason", "proxy_rel_path", "proxy_status",
    "proxy_error", "subtitle_path", "subtitle_kind", "subtitle_source", "subtitle_cues",
    "subtitle_offset_sec", "pregen_status", "pregen_done_sec", "last_position_sec", "missing",
)


async def upsert_video(db, video: dict) -> None:
    """按 video_id 写入或更新。路径变了就更新路径，弹幕自动跟着走。"""
    video_id = str(video.get("video_id") or "").strip()
    if not video_id:
        raise ValueError("upsert_video 需要 video_id")
    now = time.time()
    cur = await db.execute("SELECT video_id FROM cinema_videos WHERE video_id=?", (video_id,))
    exists = await cur.fetchone()
    if exists:
        cols = [k for k in _VIDEO_FIELDS if k in video]
        if not cols:
            return
        sets = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
        args = [video[c] for c in cols] + [now, video_id]
        await db.execute(f"UPDATE cinema_videos SET {sets} WHERE video_id=?", args)
        return
    payload = {k: video.get(k) for k in _VIDEO_FIELDS}
    payload["rel_path"] = str(payload.get("rel_path") or "")
    for k in ("display_name", "container", "fourcc", "playable_reason", "proxy_rel_path",
              "proxy_status", "proxy_error", "subtitle_path", "subtitle_kind", "subtitle_source"):
        payload[k] = str(payload.get(k) or "")
    payload["playable"] = str(payload.get("playable") or "unknown")
    payload["pregen_status"] = str(payload.get("pregen_status") or "none")
    for k in ("size_bytes", "width", "height", "subtitle_cues", "missing"):
        payload[k] = int(payload.get(k) or 0)
    for k in ("duration_sec", "fps", "subtitle_offset_sec", "pregen_done_sec", "last_position_sec"):
        payload[k] = float(payload.get(k) or 0)
    cols = list(_VIDEO_FIELDS) + ["video_id", "first_seen_at", "updated_at"]
    args = [payload[k] for k in _VIDEO_FIELDS] + [video_id, now, now]
    await db.execute(
        f"INSERT INTO cinema_videos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        args,
    )


async def get_video(video_id: str) -> dict | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM cinema_videos WHERE video_id=?", (str(video_id or ""),))
        row = await cur.fetchone()
    return dict(row) if row else None


async def list_videos(include_missing: bool = False) -> list[dict]:
    sql = "SELECT * FROM cinema_videos"
    if not include_missing:
        sql += " WHERE missing=0"
    sql += " ORDER BY display_name COLLATE NOCASE ASC"
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql)
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def mark_videos_missing(db, present_ids: set[str]) -> int:
    """扫描后把没找到的标 missing=1，但弹幕一条都不删。"""
    cur = await db.execute("SELECT video_id FROM cinema_videos")
    all_ids = {r[0] for r in await cur.fetchall()}
    gone = all_ids - set(present_ids or ())
    now = time.time()
    for vid in gone:
        await db.execute(
            "UPDATE cinema_videos SET missing=1, updated_at=? WHERE video_id=? AND missing=0",
            (now, vid),
        )
    return len(gone)


async def update_video_fields(video_id: str, **fields) -> None:
    # 字段名要拼进 SQL，必须走白名单。静默忽略会让写错字段名的调用悄悄不生效，
    # 表现是「状态一直不更新」，比直接报错难查得多。
    unknown = [k for k in fields if k not in _VIDEO_FIELDS]
    if unknown:
        raise ValueError(f"未知字段: {', '.join(sorted(unknown))}")
    cols = list(fields)
    if not cols:
        return
    sets = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
    args = [fields[c] for c in cols] + [time.time(), str(video_id or "")]
    async with get_db() as db:
        await db.execute(f"UPDATE cinema_videos SET {sets} WHERE video_id=?", args)
        await db.commit()


# ── 弹幕 ─────────────────────────────────────────
async def insert_danmaku(items: list[dict]) -> int:
    """批量插入，bucket 在这里统一算，调用方不用管。"""
    rows = []
    now = time.time()
    for item in items or []:
        text = str(item.get("text") or "").strip()
        video_id = str(item.get("video_id") or "").strip()
        kind = str(item.get("kind") or "").strip()
        if not text or not video_id or kind not in DANMAKU_KINDS:
            continue
        t_sec = max(0.0, float(item.get("t_sec") or 0))
        rows.append((
            str(item.get("id") or uuid.uuid4().hex),
            video_id,
            t_sec,
            int(t_sec // BUCKET_SEC),
            kind,
            text,
            "" if kind == "pregen" else str(item.get("session_id") or ""),
            str(item.get("reply_to") or ""),
            int(item.get("seg_index", -1) if item.get("seg_index") is not None else -1),
            float(item.get("created_at") or now),
        ))
    if not rows:
        return 0
    async with get_db() as db:
        await db.executemany(
            "INSERT OR REPLACE INTO cinema_danmaku "
            "(id, video_id, t_sec, bucket, kind, text, session_id, reply_to, seg_index, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        await db.commit()
    return len(rows)


async def list_danmaku(video_id: str, start_sec: float, end_sec: float,
                       kinds: tuple[str, ...] = DANMAKU_KINDS) -> list[dict]:
    kinds = tuple(k for k in (kinds or ()) if k in DANMAKU_KINDS) or DANMAKU_KINDS
    start_sec = max(0.0, float(start_sec or 0))
    end_sec = max(start_sec, float(end_sec or 0))
    # bucket 先粗筛走索引，t_sec 再精筛
    lo = int(start_sec // BUCKET_SEC)
    hi = int(end_sec // BUCKET_SEC)
    placeholders = ", ".join("?" * len(kinds))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT * FROM cinema_danmaku "
            f"WHERE video_id=? AND bucket BETWEEN ? AND ? AND t_sec>=? AND t_sec<=? "
            f"AND kind IN ({placeholders}) ORDER BY t_sec ASC",
            (str(video_id or ""), lo, hi, start_sec, end_sec, *kinds),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def count_danmaku_by_kind(video_id: str) -> dict[str, int]:
    async with get_db() as db:
        cur = await db.execute(
            "SELECT kind, COUNT(*) FROM cinema_danmaku WHERE video_id=? GROUP BY kind",
            (str(video_id or ""),),
        )
        rows = await cur.fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


async def delete_danmaku_by_kind(video_id: str, kind: str) -> int:
    async with get_db() as db:
        cur = await db.execute(
            "DELETE FROM cinema_danmaku WHERE video_id=? AND kind=?",
            (str(video_id or ""), str(kind or "")),
        )
        await db.commit()
        return cur.rowcount or 0


# ── 预生成分段 ────────────────────────────────────
async def init_pregen_segments(video_id: str, segments: list[dict],
                               *, resume: bool = False) -> dict:
    """建立整片的分段表。

    resume=False：整表重建，全部 pending（调用方负责清弹幕）。
    resume=True ：保住已 done 的段，只把未完成的打回 pending，并**删掉这些段
    已有的铺底弹幕**。

    最后那半句是这个函数存在的理由。分段表是进度的唯一来源，而弹幕表是产物；
    「继续」时如果只重排状态却留着产物，未完成段会被重新生成一遍叠上去——同一
    个时间点飞出两条不同的弹幕，而且两轮文本不同所以查重查不出来。旧实现无条件
    DELETE 整个分段表，等于把 done 也打回 pending，于是「继续」必然全片翻倍。

    分段边界变了（时长回填、切分策略改动）时无法对齐旧产物，只能整表重建并让
    调用方清空重来，返回 rebuilt=True 告知。
    """
    video_id = str(video_id or "")
    now = time.time()
    plan = [
        (int(s["seg_index"]), float(s["start_sec"]), float(s["end_sec"]))
        for s in (segments or [])
    ]
    stats = {"total": len(plan), "kept": 0, "requeued": 0,
             "danmaku_removed": 0, "rebuilt": False}

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT seg_index, start_sec, end_sec, status FROM cinema_pregen_segments "
            "WHERE video_id=? ORDER BY seg_index ASC", (video_id,))
        old = {int(r["seg_index"]): dict(r) for r in await cur.fetchall()}

        # 边界必须逐段吻合，否则旧的 done 描述的是另一套切分，留着就是错位
        compatible = len(old) == len(plan) and all(
            i in old and abs(old[i]["start_sec"] - a) < 0.5
            and abs(old[i]["end_sec"] - b) < 0.5
            for i, a, b in plan
        )

        if not resume or not compatible:
            stats["rebuilt"] = True
            await db.execute("DELETE FROM cinema_pregen_segments WHERE video_id=?",
                             (video_id,))
            if plan:
                await db.executemany(
                    "INSERT INTO cinema_pregen_segments "
                    "(video_id, seg_index, start_sec, end_sec, status, updated_at) "
                    "VALUES (?,?,?,?,'pending',?)",
                    [(video_id, i, a, b, now) for i, a, b in plan])
            await db.commit()
            stats["requeued"] = len(plan)
            return stats

        stale = [i for i, _a, _b in plan if old[i]["status"] != "done"]
        stats["kept"] = len(plan) - len(stale)
        stats["requeued"] = len(stale)
        for i in stale:
            cur = await db.execute(
                "DELETE FROM cinema_danmaku WHERE video_id=? AND kind='pregen' AND seg_index=?",
                (video_id, i))
            stats["danmaku_removed"] += cur.rowcount or 0
            await db.execute(
                "UPDATE cinema_pregen_segments SET status='pending', danmaku_count=0, "
                "context_kind='', cue_count=0, frame_count=0, attempts=0, error='', "
                "model_key='', updated_at=? WHERE video_id=? AND seg_index=?",
                (now, video_id, i))
        await db.commit()
    return stats


async def claim_next_pending_segment(video_id: str) -> dict | None:
    """取下一个待处理段并原子置为 running，供多个 worker 并发拉取。"""
    video_id = str(video_id or "")
    async with _claim_lock:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM cinema_pregen_segments "
                "WHERE video_id=? AND status='pending' ORDER BY seg_index ASC LIMIT 1",
                (video_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            seg = dict(row)
            await db.execute(
                "UPDATE cinema_pregen_segments SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE video_id=? AND seg_index=?",
                (time.time(), video_id, seg["seg_index"]),
            )
            await db.commit()
        seg["status"] = "running"
        seg["attempts"] = int(seg.get("attempts") or 0) + 1
        return seg


async def bump_pregen_attempt(video_id: str, seg_index: int) -> int:
    """重试前 +1，返回新的 attempts。"""
    async with get_db() as db:
        await db.execute(
            "UPDATE cinema_pregen_segments SET attempts=attempts+1, updated_at=? "
            "WHERE video_id=? AND seg_index=?",
            (time.time(), str(video_id or ""), int(seg_index)),
        )
        cur = await db.execute(
            "SELECT attempts FROM cinema_pregen_segments WHERE video_id=? AND seg_index=?",
            (str(video_id or ""), int(seg_index)),
        )
        row = await cur.fetchone()
        await db.commit()
    return int(row[0]) if row else 0


async def finish_pregen_segment(video_id: str, seg_index: int, *, status: str,
                                danmaku_count: int = 0, context_kind: str = "",
                                cue_count: int = 0, frame_count: int = 0,
                                model_key: str = "", error: str = "") -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE cinema_pregen_segments SET status=?, danmaku_count=?, context_kind=?, "
            "cue_count=?, frame_count=?, model_key=?, error=?, updated_at=? "
            "WHERE video_id=? AND seg_index=?",
            (str(status), int(danmaku_count), str(context_kind or ""), int(cue_count),
             int(frame_count), str(model_key or ""), str(error or "")[:500], time.time(),
             str(video_id or ""), int(seg_index)),
        )
        await db.commit()


async def reset_pregen_segments(video_id: str) -> int:
    """把分段全部打回 pending。清空铺底弹幕时必须一起做。

    分段表是进度的唯一来源（pregen_progress 只读它，不看弹幕表）。只删弹幕不
    重置状态，段还留在 done，于是 done_sec 仍是全片长度、playable_now 仍是
    true——界面显示「已铺到 9:00」而弹幕数是 0。
    """
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE cinema_pregen_segments SET status='pending', danmaku_count=0, "
            "context_kind='', cue_count=0, frame_count=0, attempts=0, error='', "
            "model_key='', updated_at=? WHERE video_id=?",
            (time.time(), str(video_id or "")),
        )
        await db.commit()
        return cur.rowcount or 0


async def pregen_progress(video_id: str) -> dict:
    """done_sec 是「已连续铺底到第几秒」——中间有一段没成就停在那里。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT seg_index, start_sec, end_sec, status FROM cinema_pregen_segments "
            "WHERE video_id=? ORDER BY seg_index ASC",
            (str(video_id or ""),),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    counts = {"pending": 0, "running": 0, "done": 0, "failed": 0, "skipped": 0}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    done_sec = 0.0
    for r in rows:
        if r["status"] != "done":
            done_sec = float(r["start_sec"])
            break
        done_sec = float(r["end_sec"])
    return {
        "total": len(rows),
        "done": counts["done"],
        "failed": counts["failed"],
        "running": counts["running"],
        "pending": counts["pending"],
        "skipped": counts["skipped"],
        "done_sec": done_sec,
    }


# ── 观影会话 ──────────────────────────────────────
def normalize_video_title(title: str) -> str:
    """必须和 count_prior_impressions 里的 LOWER(TRIM(...)) 完全等价，
    否则同一个片名在 Python 侧和 SQL 侧算出两个结果，往次数会静默漏数。"""
    return str(title or "").strip().lower()


async def create_session(video_id: str, video_title: str = "") -> str:
    session_id = uuid.uuid4().hex
    async with get_db() as db:
        if not video_title:
            cur = await db.execute(
                "SELECT display_name FROM cinema_videos WHERE video_id=?", (str(video_id or ""),)
            )
            row = await cur.fetchone()
            video_title = str(row[0]) if row and row[0] else ""
        await db.execute(
            "INSERT INTO cinema_sessions (session_id, video_id, video_title, started_at) VALUES (?,?,?,?)",
            (session_id, str(video_id or ""), str(video_title or ""), time.time()),
        )
        await db.commit()
    return session_id


async def attach_session_memory(session_id: str, memory_id: str) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE cinema_sessions SET memory_id=? WHERE session_id=?",
            (str(memory_id or ""), str(session_id or "")),
        )
        await db.commit()


# 「这部片子之前写过几篇观后感」的判定条件，计数和取正文共用一份，免得条件漂移。
#
# 按「片名」数而不是按 video_id 数：video_id 是内容指纹，同一部片换个清晰度重新
# 下载就变了，按 id 数会把真实的重看误报成第一次。而且观后感要求永不删除，影片行
# 却会因为腾空间被删——片名是唯一能跨越换片留下来的锚点。
#
# JOIN memories 是要求那篇观后感确实还在，让「第几次」和实际留存的篇数永远自洽。
_PRIOR_IMPRESSIONS_FROM = (
    "FROM cinema_sessions s JOIN memories m ON m.id = s.memory_id "
    "WHERE s.memory_id <> '' AND s.started_at < ? AND LOWER(TRIM(s.video_title)) = ?"
)


async def count_prior_impressions(video_title: str, before_ts: float) -> int:
    title = normalize_video_title(video_title)
    if not title:
        return 0
    async with get_db() as db:
        cur = await db.execute(
            f"SELECT COUNT(*) {_PRIOR_IMPRESSIONS_FROM}", (float(before_ts or 0), title)
        )
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def list_prior_impressions(video_title: str, before_ts: float, limit: int = 2) -> list[dict]:
    """最近几篇写给同一部片子的观后感，让这次的能接上「上次我们看到……」。"""
    title = normalize_video_title(video_title)
    if not title:
        return []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT m.content AS content, s.started_at AS started_at {_PRIOR_IMPRESSIONS_FROM} "
            "ORDER BY s.started_at DESC LIMIT ?",
            (float(before_ts or 0), title, max(1, int(limit))),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_session(session_id: str) -> dict | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM cinema_sessions WHERE session_id=?", (str(session_id or ""),)
        )
        row = await cur.fetchone()
    return dict(row) if row else None


async def touch_session(session_id: str, last_pos_sec: float) -> None:
    pos = max(0.0, float(last_pos_sec or 0))
    async with get_db() as db:
        cur = await db.execute(
            "SELECT video_id FROM cinema_sessions WHERE session_id=?", (str(session_id or ""),)
        )
        row = await cur.fetchone()
        if not row:
            return
        await db.execute(
            "UPDATE cinema_sessions SET last_pos_sec=? WHERE session_id=?",
            (pos, str(session_id)),
        )
        await db.execute(
            "UPDATE cinema_videos SET last_position_sec=?, updated_at=? WHERE video_id=?",
            (pos, time.time(), row[0]),
        )
        await db.commit()


async def insert_session_note(note: dict) -> str:
    """写入影院临时剧情摘要。只进 cinema_session_notes，不进主 memories。"""
    note_id = str(note.get("note_id") or uuid.uuid4().hex)
    session_id = str(note.get("session_id") or "")
    video_id = str(note.get("video_id") or "")
    start_sec = max(0.0, float(note.get("start_sec") or 0))
    end_sec = max(start_sec, float(note.get("end_sec") or 0))
    summary = str(note.get("summary") or "").strip()
    if not session_id or not video_id or not summary:
        return ""
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO cinema_session_notes "
            "(note_id, session_id, video_id, start_sec, end_sec, summary, characters, mood, open_threads, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                note_id, session_id, video_id, start_sec, end_sec, summary,
                str(note.get("characters") or "").strip(),
                str(note.get("mood") or "").strip(),
                str(note.get("open_threads") or "").strip(),
                float(note.get("created_at") or time.time()),
            ),
        )
        await db.commit()
    return note_id


async def list_session_notes(session_id: str, *, before_sec: float | None = None,
                             limit: int = 3) -> list[dict]:
    sql = "SELECT * FROM cinema_session_notes WHERE session_id=?"
    args: list = [str(session_id or "")]
    if before_sec is not None:
        sql += " AND end_sec<=?"
        args.append(max(0.0, float(before_sec or 0)))
    sql += " ORDER BY end_sec DESC LIMIT ?"
    args.append(max(1, int(limit)))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql, args)
        rows = [dict(r) for r in await cur.fetchall()]
    return list(reversed(rows))


async def last_session_note(session_id: str) -> dict | None:
    rows = await list_session_notes(session_id, limit=1)
    return rows[-1] if rows else None


async def end_session(session_id: str) -> dict:
    session_id = str(session_id or "")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM cinema_sessions WHERE session_id=?", (session_id,))
        row = await cur.fetchone()
        if not row:
            return {}
        cur = await db.execute(
            "SELECT kind, COUNT(*) FROM cinema_danmaku WHERE session_id=? GROUP BY kind",
            (session_id,),
        )
        counts = {str(r[0]): int(r[1]) for r in await cur.fetchall()}
        await db.execute(
            "UPDATE cinema_sessions SET ended_at=?, user_count=?, reply_count=? WHERE session_id=?",
            (time.time(), counts.get("user", 0), counts.get("reply", 0), session_id),
        )
        await db.commit()
    out = dict(row)
    out.update({
        "ended_at": time.time(),
        "user_count": counts.get("user", 0),
        "reply_count": counts.get("reply", 0),
    })
    return out


async def session_transcript(session_id: str) -> list[dict]:
    """这场观影里「我们俩」实际聊的内容（不含铺底弹幕）。v2 写记忆的入口。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT t_sec, kind, text, created_at FROM cinema_danmaku "
            "WHERE session_id=? AND kind IN ('user','reply') ORDER BY t_sec ASC, created_at ASC",
            (str(session_id or ""),),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]
