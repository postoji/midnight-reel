"""
一起看电影 API：片库 / 视频流 / 弹幕 / 预生成 / 观影会话
"""

import asyncio
import logging
import uuid

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from config import SETTINGS
from cinema_danmaku import (
    CinemaError, cancel_pregen, clear_pregen, generate_reply, get_cinema_model_key,
    get_cinema_text_model_key, maybe_generate_scene_comment, maybe_write_session_note, run_pregen,
    video_pregen_summary, write_session_impression,
)
from cinema_library import (
    CINEMA_DEFAULT_ROOT, get_cinema_root, media_type_for, scan_library, video_playback_path,
)
from cinema_store import (
    count_danmaku_by_kind, create_session, end_session, get_session,
    get_video, insert_danmaku, list_danmaku, list_videos, touch_session, update_video_fields,
)
from cinema_transcode import ensure_proxy, ffmpeg_status, reset_ffmpeg_cache

log = logging.getLogger("cinema")
router = APIRouter()


class DurationBody(BaseModel):
    duration_sec: float


class PregenBody(BaseModel):
    force: bool = False
    model_key: str = ""


class PositionBody(BaseModel):
    position_sec: float


class DanmakuBody(BaseModel):
    video_id: str
    session_id: str = ""
    t_sec: float
    text: str
    client_id: str = ""     # 前端乐观渲染用的临时 id，只在广播里回显，不入库


@router.get("/api/cinema/library")
async def cinema_library():
    root = get_cinema_root()
    videos = await list_videos()
    for v in videos:
        v["danmaku_counts"] = await count_danmaku_by_kind(v["video_id"])
    return {
        "root": str(root) if root else "",
        "root_configured": str(SETTINGS.get("cinema_root") or ""),
        "root_default": str(CINEMA_DEFAULT_ROOT),
        "root_ok": bool(root),
        "ffmpeg": ffmpeg_status(),
        "model_key": str(SETTINGS.get("cinema_model_key") or ""),
        "text_model_key": str(SETTINGS.get("cinema_text_model_key") or ""),
        "videos": videos,
    }


@router.post("/api/cinema/scan")
async def cinema_scan(reprobe: bool = Query(False)):
    reset_ffmpeg_cache()
    return await scan_library(reprobe=reprobe)


@router.get("/api/cinema/videos/{video_id}")
async def cinema_video_detail(video_id: str):
    row = await get_video(video_id)
    if not row:
        raise HTTPException(404, "影片不存在")
    row["danmaku_counts"] = await count_danmaku_by_kind(video_id)
    row["pregen"] = await video_pregen_summary(video_id)
    return row


@router.put("/api/cinema/videos/{video_id}/duration")
async def cinema_set_duration(video_id: str, body: DurationBody):
    """cv2 对某些容器的 FRAME_COUNT 是估算值，前端用 video.duration 回填更准。"""
    if not await get_video(video_id):
        raise HTTPException(404, "影片不存在")
    dur = max(0.0, float(body.duration_sec or 0))
    if dur <= 0:
        raise HTTPException(400, "时长不合法")
    await update_video_fields(video_id, duration_sec=dur)
    return {"ok": True, "duration_sec": dur}


@router.post("/api/cinema/videos/{video_id}/proxy")
async def cinema_start_proxy(video_id: str):
    result = await ensure_proxy(video_id)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error") or "转换失败")
    return result


@router.get("/api/cinema/stream/{video_id}")
async def cinema_stream(video_id: str):
    """Range（拖进度条）由 Starlette 的 FileResponse 原生处理。
    不要传 Cache-Control: no-store——视频要能被浏览器缓存，加了每次 seek 都回源。"""
    path, row = await video_playback_path(video_id)
    if not row:
        raise HTTPException(404, "影片不存在")
    if not path:
        raise HTTPException(404, "文件已移动或删除")
    return FileResponse(path, media_type=media_type_for(path))


@router.get("/api/cinema/videos/{video_id}/danmaku")
async def cinema_list_danmaku(video_id: str, start: float = Query(0.0), end: float = Query(0.0),
                              session_id: str = Query("")):
    end = end if end > start else start + 120.0
    items = await list_danmaku(video_id, start, end)
    if session_id:
        # 别的会话的 user/reply/scene 不该混进这次观影
        items = [d for d in items if d["kind"] == "pregen" or d["session_id"] == session_id]
    return {"items": items, "start": start, "end": end}


@router.post("/api/cinema/videos/{video_id}/pregen")
async def cinema_start_pregen(video_id: str, body: PregenBody):
    if not await get_video(video_id):
        raise HTTPException(404, "影片不存在")
    try:
        return await run_pregen(video_id, model_key=body.model_key, force=body.force)
    except CinemaError as e:
        raise HTTPException(400, str(e))


@router.get("/api/cinema/videos/{video_id}/pregen")
async def cinema_pregen_status(video_id: str):
    return await video_pregen_summary(video_id)


@router.delete("/api/cinema/videos/{video_id}/pregen")
async def cinema_cancel_pregen(video_id: str, clear: bool = Query(False)):
    if clear:
        return await clear_pregen(video_id)
    return {"ok": True, "stopped": await cancel_pregen(video_id), "removed": 0}


@router.post("/api/cinema/sessions")
async def cinema_create_session(video_id: str = Query(...)):
    video = await get_video(video_id)
    if not video:
        raise HTTPException(404, "影片不存在")
    session_id = await create_session(video_id, str(video.get("display_name") or ""))
    return {"session_id": session_id, "video_id": video_id}


@router.put("/api/cinema/sessions/{session_id}/position")
async def cinema_touch_session(session_id: str, body: PositionBody):
    await touch_session(session_id, body.position_sec)
    sess = await get_session(session_id)
    if sess:
        asyncio.create_task(_maybe_scene_comment_bg(
            str(sess.get("video_id") or ""), session_id, body.position_sec,
        ))
        asyncio.create_task(_maybe_session_note_bg(session_id, body.position_sec))
    return {"ok": True}


async def _maybe_scene_comment_bg(video_id: str, session_id: str, position_sec: float) -> None:
    try:
        await maybe_generate_scene_comment(video_id, session_id, position_sec)
    except CinemaError as e:
        log.info("cinema scene comment skipped: %s", e)
    except Exception as e:
        log.warning("cinema scene comment failed: %s: %s", type(e).__name__, e)


async def _maybe_session_note_bg(session_id: str, position_sec: float, *, force: bool = False) -> None:
    try:
        await maybe_write_session_note(session_id, position_sec, force=force)
    except Exception as e:
        log.warning("cinema session note failed: %s: %s", type(e).__name__, e)


@router.post("/api/cinema/sessions/{session_id}/end")
async def cinema_end_session(session_id: str, impression: bool = Query(True)):
    out = await end_session(session_id)
    if not out:
        return {"ok": False, "error": "会话不存在"}
    asyncio.create_task(_maybe_session_note_bg(
        session_id, float(out.get("last_pos_sec") or 0), force=True,
    ))
    if impression:
        # 后台写，不让用户在「返回」上等模型。幂等由 write_session_impression 自己保证
        asyncio.create_task(_write_impression_bg(session_id))
        out["impression_pending"] = True
    return out


async def _write_impression_bg(session_id: str) -> None:
    try:
        await write_session_impression(session_id)
    except CinemaError as e:
        log.info("cinema impression skipped: %s", e)
    except Exception as e:
        log.warning("cinema impression failed: %s: %s", type(e).__name__, e)


@router.post("/api/cinema/danmaku")
async def cinema_post_danmaku(body: DanmakuBody):
    """用户弹幕先入库先广播（让用户立刻看到自己的弹幕飞出去），
    然后后台起生成任务，HTTP 立即返回。绝不让用户等 AI。"""
    text = str(body.text or "").strip()
    if not text:
        raise HTTPException(400, "弹幕不能为空")
    if len(text) > 60:
        raise HTTPException(400, "弹幕最多 60 个字")
    if not await get_video(body.video_id):
        raise HTTPException(404, "影片不存在")
    session_id = str(body.session_id or "")
    if session_id and not await get_session(session_id):
        session_id = ""

    now_sec = max(0.0, float(body.t_sec or 0))
    item = {
        "id": uuid.uuid4().hex,
        "video_id": body.video_id,
        "t_sec": now_sec,
        "kind": "user",
        "text": text,
        "session_id": session_id,
    }
    await insert_danmaku([item])
    try:
        from ws import manager
        # 广播必然比本函数的 HTTP 响应先到浏览器，所以前端那时还不知道服务端 id。
        # 回显 client_id 让它认出「这条是我刚发的」，否则自己的弹幕会渲染两遍。
        payload = dict(item)
        if body.client_id:
            payload["client_id"] = str(body.client_id)[:64]
        await manager.broadcast({"type": "cinema_danmaku_new", "data": payload})
    except Exception as e:
        log.warning("cinema user danmaku broadcast failed: %s", type(e).__name__)

    replying = False
    if session_id:
        try:
            model_key = get_cinema_text_model_key()
            asyncio.create_task(generate_reply(
                body.video_id, session_id, user_danmaku_id=item["id"],
                user_text=text, now_sec=now_sec, model_key=model_key,
            ))
            replying = True
        except CinemaError as e:
            log.info("cinema reply skipped: %s", e)
    return {"ok": True, "item": item, "replying": replying}
