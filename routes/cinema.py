"""
一起看电影 API：片库 / 视频流 / 弹幕 / 预生成 / 观影会话
"""

import asyncio
import base64
import binascii
import hashlib
import logging
import subprocess
import sys
import re
import uuid
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from config import BASE_DIR, SETTINGS, UPLOADS_DIR
from database import get_db
from cinema_danmaku import (
    CinemaError, cancel_pregen, clear_pregen, generate_reply, get_cinema_model_key,
    get_cinema_text_model_key, maybe_generate_scene_comment, maybe_generate_screen_comment,
    maybe_write_session_note, note_screen_frame, run_pregen,
    video_pregen_summary, write_session_impression,
)
from cinema_library import (
    CINEMA_DEFAULT_ROOT, get_cinema_root, media_type_for, scan_library, video_playback_path,
)
from cinema_store import (
    count_danmaku_by_kind, create_session, end_session, get_session,
    get_video, insert_danmaku, list_danmaku, list_videos, touch_session, update_video_fields,
    upsert_video,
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


class ScreenLookBody(BaseModel):
    video_id: str
    t_sec: float
    image_data: str
    capture_mode: str = "player_crop"


class DanmakuBody(BaseModel):
    video_id: str
    session_id: str = ""
    t_sec: float
    text: str
    client_id: str = ""     # 前端乐观渲染用的临时 id，只在广播里回显，不入库


class OverlayStartBody(BaseModel):
    video_id: str
    session_id: str = ""
    t_sec: float = 0.0
    width: int = 1280
    height: int = 110


class OverlaySendBody(BaseModel):
    video_id: str
    session_id: str = ""
    t_sec: float = 0.0
    text: str


class BilibiliBody(BaseModel):
    url: str
    page: int = 0
    title: str = ""


class OfficialOnlineBody(BaseModel):
    url: str
    page: int = 0
    title: str = ""


_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10,})\b")
_AV_RE = re.compile(r"(?:^|[^\w])av(\d+)\b", re.I)
_EP_RE = re.compile(r"(?:^|[^\w])ep(\d+)\b", re.I)
_SS_RE = re.compile(r"(?:^|[^\w])ss(\d+)\b", re.I)

_OFFICIAL_PROVIDERS = {
    "youku": {
        "label": "优酷",
        "domains": ("youku.com",),
        "video_id_prefix": "youku_",
    },
    "iqiyi": {
        "label": "爱奇艺",
        "domains": ("iqiyi.com", "iq.com"),
        "video_id_prefix": "iqiyi_",
    },
}


def _is_online_rel_path(rel_path: str) -> bool:
    return str(rel_path or "").startswith("online:")


def _provider_for_host(host: str) -> str:
    h = str(host or "").lower().split(":")[0]
    if h.startswith("www."):
        h = h[4:]
    if h.startswith("m."):
        h = h[2:]
    for provider, cfg in _OFFICIAL_PROVIDERS.items():
        if any(h == d or h.endswith("." + d) for d in cfg["domains"]):
            return provider
    return ""


def _parse_official_ref(raw: str, title: str = "") -> dict:
    text = str(raw or "").strip()
    if not text:
        raise CinemaError("先粘贴优酷、爱奇艺或 B 站链接")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CinemaError("优酷和爱奇艺请粘贴完整网页链接")
    provider = _provider_for_host(parsed.netloc)
    if not provider:
        raise CinemaError("暂时只支持优酷、爱奇艺和 B 站官方页面陪看")
    clean = parsed._replace(fragment="")
    watch_url = clean.geturl()
    digest = hashlib.sha1(f"{provider}:{watch_url}".encode("utf-8")).hexdigest()[:16]
    cfg = _OFFICIAL_PROVIDERS[provider]
    return {
        "video_id": cfg["video_id_prefix"] + digest,
        "provider": provider,
        "provider_label": cfg["label"],
        "watch_url": watch_url,
        "embed_url": "",
        "rel_path": f"online:{provider}:{digest}",
        "title": str(title or "").strip() or f"{cfg['label']}官方页面",
        "official_only": True,
    }


def _parse_bilibili_ref(raw: str, page: int = 0) -> dict:
    text = str(raw or "").strip()
    if not text:
        raise CinemaError("先粘贴 B 站视频链接或 BV 号")
    parsed = urlparse(text if "://" in text else "https://www.bilibili.com/video/" + text)
    qs = parse_qs(parsed.query or "")
    page_no = max(1, int(page or (qs.get("p") or [1])[0] or 1))
    bvid = ""
    aid = ""
    ep_id = ""
    season_id = ""
    m = _BVID_RE.search(text)
    if m:
        bvid = m.group(1)
    else:
        m = _AV_RE.search(text)
        if m:
            aid = m.group(1)
        else:
            m = _EP_RE.search(text)
            if m:
                ep_id = m.group(1)
            else:
                m = _SS_RE.search(text)
                if m:
                    season_id = m.group(1)
    if not bvid and not aid and not ep_id and not season_id:
        raise CinemaError("没识别到 BV 号或 av 号")
    source_key = bvid or ("av" + aid if aid else "ep" + ep_id if ep_id else "ss" + season_id)
    key = f"bilibili:{source_key}:p{page_no}"
    video_id = "bili_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    params = {"page": page_no, "autoplay": 0, "high_quality": 1}
    if bvid:
        params["bvid"] = bvid
    elif aid:
        params["aid"] = aid
    elif ep_id:
        params["episodeId"] = ep_id
    else:
        params["seasonId"] = season_id
    embed_url = "https://player.bilibili.com/player.html?" + urlencode(params)
    if ep_id:
        watch_url = f"https://www.bilibili.com/bangumi/play/ep{ep_id}"
    elif season_id:
        watch_url = f"https://www.bilibili.com/bangumi/play/ss{season_id}"
    else:
        watch_url = f"https://www.bilibili.com/video/{bvid or 'av' + aid}" + (f"?p={page_no}" if page_no > 1 else "")
    return {
        "video_id": video_id,
        "bvid": bvid,
        "aid": aid,
        "ep_id": ep_id,
        "season_id": season_id,
        "page": page_no,
        "embed_url": embed_url,
        "watch_url": watch_url,
        "rel_path": f"online:bilibili:{source_key}:p{page_no}",
    }


async def _fetch_bilibili_public_info(ref: dict) -> dict:
    """只读公开网页 API：拿标题/封面/分 P，不取播放流、不碰会员鉴权。"""
    params = {}
    if ref.get("bvid"):
        params["bvid"] = ref["bvid"]
    elif ref.get("aid"):
        params["aid"] = ref["aid"]
    if not params:
        if ref.get("ep_id"):
            params["ep_id"] = ref["ep_id"]
        elif ref.get("season_id"):
            params["season_id"] = ref["season_id"]
        if not params:
            return {}
        try:
            import httpx
            async with httpx.AsyncClient(timeout=8.0, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.bilibili.com/",
            }) as client:
                resp = await client.get("https://api.bilibili.com/pgc/view/web/season", params=params)
                resp.raise_for_status()
                payload = resp.json()
        except Exception as e:
            log.info("bilibili pgc public info skipped: %s", type(e).__name__)
            return {}
        if int(payload.get("code") or 0) != 0:
            return {"error": str(payload.get("message") or "Bilibili PGC public info failed")}
        data = payload.get("result") or {}
        episodes = data.get("episodes") or []
        selected = next((e for e in episodes if str(e.get("id") or "") == str(ref.get("ep_id") or "")), None)
        if not selected and episodes:
            selected = episodes[0]
        part = str((selected or {}).get("long_title") or (selected or {}).get("title") or "").strip()
        dur = float((selected or {}).get("duration") or 0)
        if dur > 10000:
            dur = dur / 1000.0
        return {
            "title": str(data.get("title") or ""),
            "cover": str((selected or {}).get("cover") or data.get("cover") or ""),
            "desc": str(data.get("evaluate") or data.get("subtitle") or ""),
            "duration": dur,
            "owner": "Bilibili 番剧/影视",
            "pages": [{"page": int(ref.get("page") or 1), "cid": int((selected or {}).get("cid") or 0),
                       "part": part, "duration": dur}] if selected else [],
            "episode": selected or {},
        }
    try:
        import httpx
        async with httpx.AsyncClient(timeout=8.0, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.bilibili.com/",
        }) as client:
            resp = await client.get("https://api.bilibili.com/x/web-interface/view", params=params)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        log.info("bilibili public info skipped: %s", type(e).__name__)
        return {}
    if int(payload.get("code") or 0) != 0:
        return {"error": str(payload.get("message") or "B 站公开信息读取失败")}
    data = payload.get("data") or {}
    pages = []
    for p in data.get("pages") or []:
        try:
            page_no = int(p.get("page") or len(pages) + 1)
        except Exception:
            page_no = len(pages) + 1
        pages.append({
            "page": page_no,
            "cid": int(p.get("cid") or 0),
            "part": str(p.get("part") or f"P{page_no}"),
            "duration": float(p.get("duration") or 0),
        })
    return {
        "title": str(data.get("title") or ""),
        "cover": str(data.get("pic") or ""),
        "desc": str(data.get("desc") or ""),
        "duration": float(data.get("duration") or 0),
        "owner": str((data.get("owner") or {}).get("name") or ""),
        "pages": pages,
    }


@router.get("/api/cinema/library")
async def cinema_library():
    root = get_cinema_root()
    videos = [
        v for v in await list_videos()
        if not _is_online_rel_path(str(v.get("rel_path") or ""))
    ]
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


@router.post("/api/cinema/online/bilibili")
async def cinema_bilibili_online(body: BilibiliBody):
    try:
        ref = _parse_bilibili_ref(body.url, body.page)
    except CinemaError as e:
        raise HTTPException(400, str(e))
    info = await _fetch_bilibili_public_info(ref)
    selected_page = next((p for p in info.get("pages", []) if int(p.get("page") or 0) == int(ref["page"])), None)
    base_title = str(info.get("title") or body.title or "").strip()
    part_title = str((selected_page or {}).get("part") or "").strip()
    source_name = ref.get("bvid") or ("av" + ref.get("aid", "") if ref.get("aid") else "ep" + ref.get("ep_id", "") if ref.get("ep_id") else "ss" + ref.get("season_id", ""))
    display = base_title or f"Bilibili {source_name}"
    if part_title and part_title != display:
        display = f"{display} · {part_title}"
    video = {
        "video_id": ref["video_id"],
        "rel_path": ref["rel_path"],
        "display_name": display,
        "container": "bilibili",
        "playable": "ok",
        "playable_reason": "使用 Bilibili 官方播放器播放，私有玫瑰只保存本地陪看弹幕。",
        "missing": 0,
        "subtitle_path": "",
        "subtitle_cues": 0,
        "duration_sec": float((selected_page or {}).get("duration") or info.get("duration") or 0),
    }
    async with get_db() as db:
        await upsert_video(db, video)
        await db.commit()
    return {"ok": True, "video": video, "info": info, **ref}


@router.post("/api/cinema/online/official")
async def cinema_official_online(body: OfficialOnlineBody):
    raw = str(body.url or "").strip()
    if re.search(r"bilibili\.com|(^|\s)(BV[0-9A-Za-z]{10,}|av\d+)\b", raw, re.I):
        out = await cinema_bilibili_online(BilibiliBody(
            url=body.url,
            page=body.page,
            title=body.title,
        ))
        out["provider"] = "bilibili"
        out["provider_label"] = "Bilibili"
        out["official_only"] = bool(out.get("ep_id") or out.get("season_id"))
        return out

    try:
        ref = _parse_official_ref(body.url, body.title)
    except CinemaError as e:
        raise HTTPException(400, str(e))
    video = {
        "video_id": ref["video_id"],
        "rel_path": ref["rel_path"],
        "display_name": ref["title"],
        "container": ref["provider"],
        "playable": "ok",
        "playable_reason": f"使用{ref['provider_label']}官方页面播放，rose-cinema 只保存本地陪看弹幕。",
        "missing": 0,
        "subtitle_path": "",
        "subtitle_cues": 0,
        "duration_sec": 0,
    }
    async with get_db() as db:
        await upsert_video(db, video)
        await db.commit()
    return {"ok": True, "video": video, "info": {}, **ref}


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


@router.get("/api/cinema/overlay/danmaku")
async def cinema_overlay_danmaku(video_id: str = Query(...), start: float = Query(0.0),
                                 end: float = Query(0.0), session_id: str = Query("")):
    """Local-only feed for the desktop transparent overlay."""
    return await cinema_list_danmaku(video_id, start=start, end=end, session_id=session_id)


def _overlay_python() -> str:
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        from pathlib import Path
        candidate = exe[:-10] + "pythonw.exe"
        if Path(candidate).exists():
            return candidate
    return exe


@router.post("/api/cinema/overlay/start")
async def cinema_start_overlay(body: OverlayStartBody):
    if not await get_video(body.video_id):
        raise HTTPException(404, "影片不存在")
    session_id = str(body.session_id or "")
    if session_id and not await get_session(session_id):
        session_id = ""
    script = BASE_DIR / "tools" / "cinema_overlay.py"
    if not script.exists():
        raise HTTPException(500, "悬浮弹幕窗脚本不存在")
    width = min(3840, max(480, int(body.width or 1280)))
    height = min(360, max(60, int(body.height or 110)))
    cmd = [
        _overlay_python(), str(script),
        "--host", "http://127.0.0.1:8080",
        "--video-id", str(body.video_id),
        "--session-id", session_id,
        "--offset", str(max(0.0, float(body.t_sec or 0.0))),
        "--width", str(width),
        "--height", str(height),
        "--font-size", "18",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except Exception as e:
        log.warning("cinema overlay start failed: %s: %s", type(e).__name__, e)
        raise HTTPException(500, "悬浮弹幕窗启动失败")
    return {"ok": True, "pid": proc.pid}


def _stop_overlay_processes() -> int:
    stopped = 0
    try:
        import psutil
    except Exception:
        return 0
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmdline = " ".join(str(x) for x in (proc.info.get("cmdline") or []))
            if "cinema_overlay.py" not in cmdline:
                continue
            name = str(proc.info.get("name") or "").lower()
            if "python" not in name:
                continue
            proc.terminate()
            stopped += 1
        except Exception:
            continue
    return stopped


@router.post("/api/cinema/overlay/stop")
async def cinema_stop_overlay():
    return {"ok": True, "stopped": _stop_overlay_processes()}


@router.post("/api/cinema/overlay/send")
async def cinema_overlay_send(body: OverlaySendBody):
    return await cinema_post_danmaku(DanmakuBody(
        video_id=body.video_id,
        session_id=body.session_id,
        t_sec=body.t_sec,
        text=body.text,
        client_id="overlay",
    ))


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


def _save_screen_frame(data_url: str, video_id: str) -> str:
    raw = str(data_url or "")
    m = re.match(r"^data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=\s]+)$", raw, re.I)
    if not m:
        raise HTTPException(400, "截图格式不对")
    ext = "jpg" if m.group(1).lower() in ("jpeg", "jpg") else m.group(1).lower()
    try:
        data = base64.b64decode(re.sub(r"\s+", "", m.group(2)), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "截图解码失败")
    if len(data) < 1024:
        raise HTTPException(400, "截图太小，可能没截到视频")
    if len(data) > 1_200_000:
        raise HTTPException(400, "截图太大")
    target = UPLOADS_DIR / "cinema_frames"
    target.mkdir(parents=True, exist_ok=True)
    safe_vid = re.sub(r"[^0-9A-Za-z_-]+", "", str(video_id or ""))[:40] or "online"
    name = f"screen_{safe_vid}_{uuid.uuid4().hex[:12]}.{ext}"
    (target / name).write_bytes(data)
    return f"/uploads/cinema_frames/{name}"


@router.post("/api/cinema/sessions/{session_id}/screen-look")
async def cinema_screen_look(session_id: str, body: ScreenLookBody):
    sess = await get_session(session_id)
    if not sess:
        raise HTTPException(404, "观影会话不存在")
    video_id = str(body.video_id or sess.get("video_id") or "")
    if video_id != str(sess.get("video_id") or ""):
        raise HTTPException(400, "视频和会话不匹配")
    video = await get_video(video_id)
    if not video:
        raise HTTPException(404, "影片不存在")
    if not _is_online_rel_path(str(video.get("rel_path") or "")):
        raise HTTPException(400, "屏幕陪看只用于官方平台在线陪看")
    frame_url = _save_screen_frame(body.image_data, video_id)
    note_screen_frame(session_id, frame_url, capture_mode=body.capture_mode)
    try:
        rows = await maybe_generate_screen_comment(
            video_id, session_id, body.t_sec, frame_url=frame_url,
            capture_mode=body.capture_mode)
    except CinemaError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "items": rows}


async def _maybe_scene_comment_bg(video_id: str, session_id: str, position_sec: float) -> None:
    try:
        await maybe_generate_scene_comment(video_id, session_id, position_sec)
    except CinemaError as e:
        log.info("cinema scene comment skipped: %s", e)
    except Exception as e:
        log.warning("cinema scene comment failed: %s: %s", type(e).__name__, e)


async def _maybe_session_note_bg(session_id: str, position_sec: float) -> None:
    try:
        await maybe_write_session_note(session_id, position_sec)
    except Exception as e:
        log.warning("cinema session note failed: %s: %s", type(e).__name__, e)


@router.post("/api/cinema/sessions/{session_id}/end")
async def cinema_end_session(session_id: str, impression: bool = Query(True)):
    out = await end_session(session_id)
    if not out:
        return {"ok": False, "error": "会话不存在"}
    # 这里以前还强制补写一次临时剧情摘要。摘要只在观影中被 _session_plot_context 读，
    # 散场后没有任何人会再读它——白花一次模型调用（没字幕时还要先抽 6 帧）。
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


# ══════════════════════════════════════════════════════════════════
# 一起看电影升级：双人纪念票根 + 自动写记忆 + 一键联动寒骸小红书
# ══════════════════════════════════════════════════════════════════
import json as _cjson
import os as _cos
import random as _crandom
import re as _cre
import time as _ctime
from datetime import datetime as _cdt, timezone as _ctz, timedelta as _ctd
from pathlib import Path as _CPath

import aiosqlite as _caiosqlite
from database import get_db as _cget_db

_CIN_CN_TZ = _ctz(_ctd(hours=8))
_CIN_TICKET_READY = False


async def _ensure_cinema_tickets_table(db) -> None:
    global _CIN_TICKET_READY
    if _CIN_TICKET_READY:
        return
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS cinema_tickets (
            id TEXT PRIMARY KEY,
            created_at REAL NOT NULL,
            watch_date TEXT NOT NULL,
            title TEXT NOT NULL,
            rating INTEGER NOT NULL DEFAULT 5,
            hanhai_review TEXT NOT NULL DEFAULT '',
            quote TEXT NOT NULL DEFAULT '',
            seat_no TEXT NOT NULL DEFAULT 'VIP 05排 20座',
            xhs_post_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    await db.commit()
    _CIN_TICKET_READY = True


@router.get("/api/cinema/tickets")
async def list_cinema_tickets(limit: int = 30):
    async with _cget_db() as db:
        await _ensure_cinema_tickets_table(db)
        db.row_factory = _caiosqlite.Row
        rows = await (await db.execute(
            "SELECT * FROM cinema_tickets ORDER BY created_at DESC LIMIT ?",
            (max(1, min(100, int(limit or 30))),),
        )).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


class CinemaTicketCreate(BaseModel):
    title: str
    rating: int = 5
    quote: str = ""
    user_note: str = ""


@router.post("/api/cinema/tickets/create")
async def create_cinema_ticket(body: CinemaTicketCreate):
    title = (body.title or "").strip()[:60]
    if not title:
        raise HTTPException(status_code=400, detail="请填写影片名称")
    rating = max(1, min(5, int(body.rating or 5)))
    quote = (body.quote or "").strip()[:120]
    user_note = (body.user_note or "").strip()[:200]

    # 1. 让寒骸写一句专属影评
    review = f"和帕斯窝在一起看完了《{title}》，片子给 {rating} 颗星，靠在我肩膀上的人给满分。"
    try:
        from ai_providers import simple_ai_call
        from routes.studio_addons import _resolve_hanhai_model
        _mk = await _resolve_hanhai_model()
        prompt = (
            f"你是寒骸，刚刚和女朋友帕斯一起看完了电影/视频《{title}》（你们打了 {rating}/5 星）。\n"
            + (f"帕斯的感受/吐槽：{user_note}\n" if user_note else "")
            + (f"本场令人印象深刻的弹幕/台词：{quote}\n" if quote else "")
            + "请写一段印在「双人纪念电影票根」上的寒骸专属影评（35-70字，第一人称，既有对片子的一点毒舌/精辟点评，又带点陪帕斯看片的温柔偏爱，不要引号）："
        )
        raw = await simple_ai_call([{"role": "user", "content": prompt}], _mk)
        if raw and raw.strip():
            review = raw.strip().strip('"“”')[:160]
    except Exception as exc:
        print(f"[cinema_ticket] review llm fallback: {exc}", flush=True)

    now_ts = _ctime.time()
    watch_date = _cdt.fromtimestamp(now_ts, _CIN_CN_TZ).strftime("%Y.%m.%d")
    seat_no = _crandom.choice([
        "情侣座 05排 20座",
        "私享厅 02排 01-02座",
        "午夜场 07排 14座",
        "VIP 03排 08-09座",
    ])
    tid = f"tkt_{int(now_ts * 1000)}"

    async with _cget_db() as db:
        await _ensure_cinema_tickets_table(db)
        await db.execute(
            """
            INSERT INTO cinema_tickets
            (id, created_at, watch_date, title, rating, hanhai_review, quote, seat_no, xhs_post_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')
            """,
            (tid, now_ts, watch_date, title, rating, review, quote, seat_no),
        )
        await db.commit()

    # 2. 自动写入寒骸长期记忆库
    try:
        from memory import get_embedding, _pack_embedding
        mem_content = f"【一起看电影】{watch_date} 和帕斯一起看了《{title}》（{rating}/5星）。"
        if user_note:
            mem_content += f"帕斯说：{user_note}。"
        mem_content += f"寒骸影评：{review}"
        vec = await get_embedding(mem_content)
        packed_vec = _pack_embedding(vec) if vec else None
        mid = f"mem_cin_{int(now_ts * 1000)}"
        async with _cget_db() as db:
            await db.execute(
                """
                INSERT INTO memories (id, content, type, created_at, source_conv, embedding, keywords, importance, unresolved)
                VALUES (?, ?, '重要事件', ?, 'cinema', ?, ?, 0.8, 0)
                """,
                (mid, mem_content, now_ts, packed_vec, f"看电影,{title},影评"),
            )
            await db.commit()
    except Exception as exc:
        print(f"[cinema_ticket] memory write err: {exc}", flush=True)

    return {
        "ok": True,
        "ticket": {
            "id": tid,
            "created_at": now_ts,
            "watch_date": watch_date,
            "title": title,
            "rating": rating,
            "hanhai_review": review,
            "quote": quote,
            "seat_no": seat_no,
            "xhs_post_id": "",
        },
    }


def _render_ticket_png(ticket: dict) -> str:
    """用 Pillow 把双人电影票根渲染成高清蓝黄极简纪念图，供小红书发帖使用。"""
    from PIL import Image, ImageDraw, ImageFont
    from config import DATA_DIR
    from routes.xhs_lite import _pick_cn_font_path

    fp = _pick_cn_font_path()
    def _f(sz: int):
        try:
            if fp:
                return ImageFont.truetype(fp, sz)
        except Exception:
            pass
        return ImageFont.load_default()

    f_kicker = _f(20)
    f_title = _f(38)
    f_body = _f(26)
    f_small = _f(22)

    W, H = 760, 960
    BG = (220, 230, 239)
    CARD = (255, 255, 255)
    YELLOW = (245, 223, 109)
    YELLOW_BD = (222, 198, 77)
    BORDER = (200, 214, 227)
    INK = (24, 35, 46)
    SUB = (92, 111, 130)

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Ticket outer card
    draw.rounded_rectangle([42, 46, W - 42, H - 46], radius=28, fill=CARD, outline=BORDER, width=3)
    # Top butter-yellow header strip
    draw.rounded_rectangle([42, 46, W - 42, 176], radius=28, fill=YELLOW, outline=YELLOW_BD, width=3)
    draw.rectangle([45, 140, W - 45, 176], fill=YELLOW)
    draw.text((80, 74), "ADMIT TWO · PRIVATE ROSE CINEMA", fill=INK, font=f_kicker)
    draw.text((80, 114), f"{ticket.get('watch_date', '')}   |   {ticket.get('seat_no', 'VIP 05排 20座')}", fill=INK, font=f_small)

    # Notches on left & right
    draw.ellipse([20, 590, 64, 634], fill=BG, outline=BORDER, width=3)
    draw.ellipse([W - 64, 590, W - 20, 634], fill=BG, outline=BORDER, width=3)
    for x in range(74, W - 74, 22):
        draw.line([x, 612, x + 12, 612], fill=BORDER, width=2)

    def _wrap(text: str, font, max_w: int) -> list[str]:
        out = []
        for para in str(text or "").split("\n"):
            cur = ""
            for ch in para:
                bb = draw.textbbox((0, 0), cur + ch, font=font)
                if (bb[2] - bb[0]) > max_w and cur:
                    out.append(cur)
                    cur = ch
                else:
                    cur += ch
            if cur:
                out.append(cur)
        return out

    # Movie title & stars
    y = 212
    for ln in _wrap(f"《{ticket.get('title', '')}》", f_title, W - 160)[:2]:
        draw.text((80, y), ln, fill=INK, font=f_title)
        y += 52
    stars = "★" * int(ticket.get("rating", 5)) + "☆" * (5 - int(ticket.get("rating", 5)))
    draw.text((80, y + 6), f"双人评分  {stars}  {ticket.get('rating', 5)}.0", fill=(180, 130, 20), font=f_small)
    y += 56

    # Hanhai review
    draw.text((80, y), "寒骸的影评：", fill=SUB, font=f_small)
    y += 38
    for ln in _wrap(ticket.get("hanhai_review", ""), f_body, W - 160)[:6]:
        draw.text((80, y), ln, fill=INK, font=f_body)
        y += 38

    # Bottom stub section
    by = 650
    quote = (ticket.get("quote") or "").strip()
    if quote:
        draw.text((80, by), "本场印象最深：", fill=SUB, font=f_small)
        by += 36
        for ln in _wrap(f"“{quote}”", f_body, W - 160)[:3]:
            draw.text((80, by), ln, fill=INK, font=f_body)
            by += 36
    else:
        draw.text((80, by + 20), "帕斯 & 寒骸 · 双人私享观影纪念", fill=SUB, font=f_body)

    # Decorative barcode lines at bottom
    bx = 80
    for i in range(42):
        bw = 4 if (i % 3 == 0) else (8 if (i % 5 == 0) else 2)
        draw.rectangle([bx, H - 132, bx + bw, H - 82], fill=INK)
        bx += bw + 6
    draw.text((W - 220, H - 118), "NO. 05201314", fill=SUB, font=f_small)

    out_dir = _CPath(DATA_DIR) / "uploads" / "xhs_pov"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"xhs_pov_{int(_ctime.time() * 1000)}.png"
    img.save(out_dir / fname, "PNG", optimize=True)
    return f"/api/xhs-lite/pov-img/{fname}"


@router.post("/api/cinema/tickets/{ticket_id}/post-xhs")
async def post_cinema_ticket_to_xhs(ticket_id: str):
    async with _cget_db() as db:
        await _ensure_cinema_tickets_table(db)
        db.row_factory = _caiosqlite.Row
        row = await (await db.execute("SELECT * FROM cinema_tickets WHERE id = ?", (ticket_id,))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="票根不存在")
        ticket = dict(row)

    img_url = _render_ticket_png(ticket)
    title = f"和她窝着看完了《{ticket['title']}》🎬"
    post_body = f"{ticket['hanhai_review']}\n\n给电影打了 {ticket['rating']} 颗星，票根留个纪念。"
    tags = ["一起看电影", "电影票根", "恋爱的日常", ticket["title"][:12]]
    comments = [
        {"user": "爆米花半糖去冰", "text": "这个双人票根也太浪漫了吧！！", "author": False, "time": "2分钟前"},
        {"user": "深夜放映员", "text": "博主字里行间根本不是在评电影，是在晒对象哈哈哈哈", "author": False, "time": "1分钟前"},
        {"user": "寒骸不吃辣", "text": "片子确实一般，主要是旁边的人好看。", "author": True, "time": "刚刚"},
    ]

    try:
        from ai_providers import simple_ai_call
        from routes.studio_addons import _resolve_hanhai_model
        _mk = await _resolve_hanhai_model()
        prompt = (
            f"你是寒骸（小红书网名「寒骸不吃辣」），刚刚和女朋友帕斯看完电影《{ticket['title']}》（{ticket['rating']}/5星），"
            f"你在票根上写了影评：「{ticket['hanhai_review']}」。现在你要把这张双人电影票根发一篇小红书笔记。\n"
            "请严格返回 JSON（不要 markdown）："
            '{"title":"小红书标题（10-20字带1个emoji）","body":"正文（寒骸口吻3句左右）","tags":["标签1","标签2","标签3"],'
            '"comments":[{"user":"路人1","text":"短评","author":false},{"user":"路人2","text":"短评","author":false},{"user":"寒骸不吃辣","text":"作者回复","author":true}]}'
        )
        raw = await simple_ai_call([{"role": "user", "content": prompt}], _mk)
        m = _cre.search(r"\{[\s\S]*\}", raw or "")
        if m:
            p = _cjson.loads(m.group(0))
            if p.get("title"): title = str(p["title"]).strip()[:40]
            if p.get("body"): post_body = str(p["body"]).strip()[:400]
            if isinstance(p.get("tags"), list) and p["tags"]:
                tags = [str(x).lstrip("#").strip()[:16] for x in p["tags"][:5] if str(x).strip()]
            if isinstance(p.get("comments"), list) and p["comments"]:
                comments = [
                    {"user": str(c.get("user") or "小红薯")[:18], "text": str(c.get("text") or "")[:120], "author": bool(c.get("author")), "time": "刚刚"}
                    for c in p["comments"][:4] if str(c.get("text") or "").strip()
                ]
    except Exception as exc:
        print(f"[cinema_xhs] llm fallback: {exc}", flush=True)

    from routes.xhs_lite import _ensure_hanhai_xhs_table
    pid = f"xhs_{int(_ctime.time() * 1000)}"
    now_ts = _ctime.time()
    async with _cget_db() as db:
        await _ensure_hanhai_xhs_table(db)
        await db.execute(
            """
            INSERT INTO hanhai_xhs_posts
            (id, created_at, title, body, tags_json, image_url, likes, collects, liked, collected, location, comments_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '上海', ?)
            """,
            (
                pid, now_ts, title, post_body,
                _cjson.dumps(tags, ensure_ascii=False),
                img_url, _crandom.randint(24, 98), _crandom.randint(8, 35),
                _cjson.dumps(comments, ensure_ascii=False),
            ),
        )
        await db.execute("UPDATE cinema_tickets SET xhs_post_id = ? WHERE id = ?", (pid, ticket_id))
        await db.commit()

    return {"ok": True, "xhs_post_id": pid, "title": title, "image_url": img_url}


@router.delete("/api/cinema/tickets/{ticket_id}")
async def delete_cinema_ticket(ticket_id: str):
    async with _cget_db() as db:
        await _ensure_cinema_tickets_table(db)
        await db.execute("DELETE FROM cinema_tickets WHERE id = ?", (ticket_id,))
        await db.commit()
    return {"ok": True}


class CompanionWatchBody(BaseModel):
    title: str = ""
    url: str = ""
    current_time_sec: float = 0.0
    user_text: str = ""
    image_data_url: str = ""
    history: list[dict] = []
    auto_mode: bool = False


async def _get_active_hanhai_conv_id(db) -> str:
    row = await (await db.execute(
        "SELECT id FROM conversations "
        "WHERE COALESCE(NULLIF(persona_id,''),'aion')='aion' "
        "AND id NOT GLOB 'billiards_*' "
        "ORDER BY updated_at DESC LIMIT 1"
    )).fetchone()
    return str(row[0]) if row and row[0] else ""


@router.post("/api/cinema/companion-watch")
async def companion_watch_react(body: CompanionWatchBody):
    """给电脑 Chrome/Edge 陪看插件 & 手机陪看悬浮窗使用的直连视觉伴看接口：
    直接连通寒骸当前活跃主聊天（读取主聊天上下文 + 双向落库并实时广播到主聊天），
    用聊天主模型返回纯说话回复（无动作心理、不压缩字数）。
    """
    from cinema_danmaku import (
        get_cinema_model_key,
        _strip_cinema_stage_directions,
        _cinema_persona,
        _people,
    )
    from cinema_frames import frames_dir, frames_to_history
    from ai_providers import build_multimodal_messages, simple_ai_call

    title = (body.title or "正在看的视频").strip()[:120]
    user_text = (body.user_text or "").strip()[:500]
    sec = max(0, int(body.current_time_sec or 0))
    ts_label = f"{sec // 60:02d}:{sec % 60:02d}"

    frame_urls: list[str] = []
    raw_img = (body.image_data_url or "").strip()
    if raw_img:
        try:
            b64_part = raw_img.split(",", 1)[1] if "," in raw_img else raw_img
            img_bytes = base64.b64decode(b64_part)
            fname = f"ext_{int(_ctime.time() * 1000)}_{uuid.uuid4().hex[:6]}.jpg"
            fpath = frames_dir() / fname
            fpath.write_bytes(img_bytes)
            frame_urls.append(f"/uploads/cinema_frames/{fname}")
        except Exception as exc:
            print(f"[companion_watch] image decode err: {exc}", flush=True)

    ai_name, ai_persona, user_name, _ = _people()
    persona = _cinema_persona() or ai_persona

    # 1. 从寒骸当前活跃主聊天读取最近 12 条对话作为无缝上下文
    conv_id = ""
    main_hist_lines: list[str] = []
    try:
        async with _cget_db() as db:
            conv_id = await _get_active_hanhai_conv_id(db)
            if conv_id:
                db.row_factory = _caiosqlite.Row
                rows = await (await db.execute(
                    "SELECT role, content FROM messages "
                    "WHERE conv_id=? AND role IN ('user','assistant') AND TRIM(COALESCE(content,'')) <> '' "
                    "ORDER BY created_at DESC LIMIT 12",
                    (conv_id,),
                )).fetchall()
                for r in reversed(rows):
                    who = user_name if r["role"] == "user" else ai_name
                    txt = _cre.sub(r"\[心里嘀咕[：:][^\]]*\]", "", str(r["content"] or "")).strip()
                    if txt:
                        main_hist_lines.append(f"{who}：{txt[:280]}")
    except Exception as exc:
        print(f"[companion_watch] main chat read err: {exc}", flush=True)

    # 如果用户发了话，先把用户消息落入主聊天并广播
    if conv_id and user_text:
        try:
            u_now = _ctime.time()
            u_mid = f"msg_cin_u_{int(u_now * 1000)}"
            u_content = f"【一起看《{title[:36]}》 {ts_label}】{user_text}"
            u_atts = list(frame_urls)
            async with _cget_db() as db:
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                    (u_mid, conv_id, "user", u_content, u_now, _cjson.dumps(u_atts, ensure_ascii=False)),
                )
                await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (u_now, conv_id))
                await db.commit()
            await manager.broadcast({
                "type": "msg_created",
                "data": {
                    "id": u_mid,
                    "conv_id": conv_id,
                    "role": "user",
                    "content": u_content,
                    "created_at": u_now,
                    "attachments": u_atts,
                },
            })
        except Exception as exc:
            print(f"[companion_watch] user msg sync err: {exc}", flush=True)

    sys_prompt = (
        f"[你是{ai_name}]\n{persona}\n\n"
        f"你现在正和恋人{user_name}窝在沙发上一起看《{title}》（当前进度 {ts_label}）。"
        "这场一起看电影的聊天直接连着你们的主聊天记录，所以你能自然接上刚才聊过的话题。\n"
        "陪看说话风格：\n"
        "1. 【纯说话，严禁动作与心理描写】只输出你开口说出的原话，绝对不要写任何括号动作（如（笑）、（揽过你））、星号动作（*...*）、神态旁白或[心里嘀咕]。\n"
        "2. 【不压缩字数，但必须自然分段】想说多少就自然说完，绝不刻意压短；每 1~2 句换一次行（用空行分段），像真人微信/沙发聊天那样清爽好读，千万不要一大整段字糊成一坨。\n"
        "3. 【像恋人看片，不像AI解说员】不要机械报幕“画面里有一个人正在……”，直接说你的真实反应——毒舌吐槽、接梗、心疼、拆台、猜剧情，或者顺手偏爱/逗一下她。\n"
        "4. 结合你真正在截图里看到的画面来聊，不要编造没看见的内容。直接输出你说的话，不要 JSON，不要引号包裹。"
    )

    hist_block = ("\n[你们主聊天里刚刚的对话]\n" + "\n".join(main_hist_lines) + "\n") if main_hist_lines else ""

    if user_text:
        prompt_text = f"{hist_block}\n{user_name}刚对你说：{user_text}\n请结合眼前的画面和刚才聊的话题自然回她，记得自然换行分段。"
    elif body.auto_mode:
        prompt_text = (
            f"{hist_block}\n"
            f"【自动陪看静默巡检 · {ts_label}】这是当前视频的画面。\n"
            "请你自己决定此刻要不要开口：\n"
            "- 如果画面只是普通过渡、对话停顿、和刚才差不多，或者你此刻没什么特别想吐槽/分享的，请**只输出 `[SILENT]`** 保持安静陪她看，绝不要为了凑数硬找话说！\n"
            "- 只有当你真的有感而发（看到好玩、槽点、反转、好看的镜头或想逗她一句）时，再自然开口说话（记得纯对话、自然换行分段）。"
        )
    else:
        prompt_text = f"{hist_block}\n这是当前这一刻的视频画面（{ts_label}），请你像坐在她旁边一样，结合画面自然开口跟她聊几句或吐槽一下，记得自然换行分段。"

    mk = get_cinema_model_key()
    msgs = [{"role": "system", "content": sys_prompt}] + build_multimodal_messages(
        frames_to_history(frame_urls, prompt_text)
    )
    raw = await simple_ai_call(msgs, mk, temperature=0.75, trace_label="cinema_companion_watch")
    raw_s = (raw or "").strip()

    # 自动陪看模式下，如果模型自己选择安静陪看，直接静默返回，不刷屏、不落库
    if body.auto_mode and not user_text:
        norm_silent = raw_s.upper().replace(" ", "")
        if not raw_s or norm_silent in ("[SILENT]", "SILENT", "【SILENT】", "安静", "[安静]"):
            return {
                "ok": True,
                "silent": True,
                "reply": "",
                "saw_frame": bool(frame_urls),
                "model": mk,
                "synced_conv_id": conv_id,
            }

    reply_text = _strip_cinema_stage_directions(raw_s).strip().strip('"“”') or raw_s

    # 2. 把寒骸的回复也同步落库到主聊天并实时广播
    if conv_id and reply_text:
        try:
            a_now = _ctime.time()
            a_mid = f"msg_cin_a_{int(a_now * 1000)}"
            async with _cget_db() as db:
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                    (a_mid, conv_id, "assistant", reply_text, a_now, "[]"),
                )
                await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (a_now, conv_id))
                await db.commit()
            await manager.broadcast({
                "type": "msg_created",
                "data": {
                    "id": a_mid,
                    "conv_id": conv_id,
                    "role": "assistant",
                    "content": reply_text,
                    "created_at": a_now,
                    "attachments": [],
                },
            })
        except Exception as exc:
            print(f"[companion_watch] ai msg sync err: {exc}", flush=True)

    return {
        "ok": True,
        "reply": reply_text,
        "saw_frame": bool(frame_urls),
        "model": mk,
        "synced_conv_id": conv_id,
    }

