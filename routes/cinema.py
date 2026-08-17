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
    maybe_write_session_note, run_pregen,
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
