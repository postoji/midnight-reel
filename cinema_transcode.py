"""
ffmpeg 换饭盒 + 抠内嵌字幕

只换容器不重新编码（-c copy），一部片子几十秒、画质无损。
ffmpeg 不存在时所有函数返回失败原因，调用方降级，不崩。

安全：参数一律 list 传给 subprocess，绝不拼字符串、绝不 shell=True——
片名可能含空格、引号、&。
"""

import asyncio
import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

from cinema_library import PROXY_SUBDIR, get_cinema_root, resolve_video_path
from cinema_store import get_video, update_video_fields

log = logging.getLogger("cinema")

_ffmpeg_path: str | None = None
_ffprobe_path: str | None = None
_probed = False

_CN_HINTS = ("chi", "zho", "zh", "chs", "cht", "中文", "简体", "繁体", "中英")

_running: dict[str, bool] = {}


def _probe_tools() -> None:
    global _ffmpeg_path, _ffprobe_path, _probed
    if _probed:
        return
    _ffmpeg_path = shutil.which("ffmpeg")
    _ffprobe_path = shutil.which("ffprobe")
    _probed = True


def has_ffmpeg() -> bool:
    _probe_tools()
    return bool(_ffmpeg_path)


def ffmpeg_status() -> dict:
    _probe_tools()
    return {"ffmpeg": bool(_ffmpeg_path), "ffprobe": bool(_ffprobe_path), "path": _ffmpeg_path or ""}


def reset_ffmpeg_cache() -> None:
    """装完 ffmpeg 不用重启服务。"""
    global _probed
    _probed = False


def proxy_dir() -> Path | None:
    root = get_cinema_root()
    if not root:
        return None
    d = root / PROXY_SUBDIR
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return d


def _timeout_for(path: Path) -> int:
    """每 GB 给 180 秒，下限 300 秒。"""
    try:
        gb = path.stat().st_size / (1024 ** 3)
    except OSError:
        gb = 1.0
    return max(300, int(gb * 180))


def _run(args: list[str], timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return -1, f"超时（>{timeout}s）"
    except OSError as e:
        return -1, f"{type(e).__name__}"
    err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
    return proc.returncode, err[-800:]


def remux_to_mp4(src: Path, video_id: str) -> tuple[Path | None, str]:
    """只换容器不重编码。+faststart 把索引挪到文件头，网络播放才能立刻 seek。"""
    _probe_tools()
    if not _ffmpeg_path:
        return None, "未安装 ffmpeg"
    out_dir = proxy_dir()
    if not out_dir:
        return None, "片库目录不可用"
    out = out_dir / f"{video_id}.mp4"
    tmp = out_dir / f"{video_id}.part.mp4"
    tmp.unlink(missing_ok=True)
    code, err = _run([
        _ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-movflags", "+faststart",
        str(tmp),
    ], _timeout_for(src))
    if code != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return None, err or f"ffmpeg 退出码 {code}"
    try:
        out.unlink(missing_ok=True)
        tmp.replace(out)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        return None, f"写入失败 {type(e).__name__}"
    return out, ""


def list_subtitle_streams(src: Path) -> list[dict]:
    _probe_tools()
    if not _ffprobe_path:
        return []
    code, _ = 0, ""
    try:
        proc = subprocess.run([
            _ffprobe_path, "-v", "error", "-select_streams", "s",
            "-show_entries", "stream=index:stream_tags=language,title",
            "-of", "json", str(src),
        ], capture_output=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads((proc.stdout or b"").decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError:
        return []
    out = []
    for i, st in enumerate(data.get("streams") or []):
        tags = st.get("tags") or {}
        out.append({
            "sub_index": i,                      # -map 0:s:<i> 用的是字幕流内序号
            "stream_index": st.get("index"),
            "language": str(tags.get("language") or ""),
            "title": str(tags.get("title") or ""),
        })
    return out


def _pick_chinese_stream(streams: list[dict]) -> int | None:
    for st in streams:
        blob = f"{st.get('language','')} {st.get('title','')}".lower()
        if any(h in blob for h in _CN_HINTS):
            return int(st["sub_index"])
    return int(streams[0]["sub_index"]) if streams else None


def extract_embedded_subtitle(src: Path, video_id: str) -> tuple[Path | None, str]:
    """挑第一条中文轨，没有就挑第一条。"""
    _probe_tools()
    if not _ffmpeg_path:
        return None, "未安装 ffmpeg"
    streams = list_subtitle_streams(src)
    idx = _pick_chinese_stream(streams)
    if idx is None:
        return None, "文件里没有内嵌字幕轨"
    out_dir = proxy_dir()
    if not out_dir:
        return None, "片库目录不可用"
    out = out_dir / f"{video_id}.srt"
    code, err = _run([
        _ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-map", f"0:s:{idx}", str(out),
    ], 600)
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        return None, err or f"ffmpeg 退出码 {code}"
    return out, ""


async def _broadcast(video_id: str, status: str, message: str = "") -> None:
    try:
        from ws import manager
        await manager.broadcast({"type": "cinema_proxy_progress", "data": {
            "video_id": video_id, "status": status, "message": message,
        }})
    except Exception as e:
        log.warning("cinema_proxy_progress broadcast failed: %s", type(e).__name__)


async def ensure_proxy(video_id: str) -> dict:
    """幂等：已转过直接返回。转封装是长任务，走 to_thread 不堵事件循环。"""
    row = await get_video(video_id)
    if not row:
        return {"ok": False, "error": "影片不存在"}
    if row.get("proxy_status") == "done" and row.get("proxy_rel_path"):
        return {"ok": True, "status": "done", "proxy_rel_path": row["proxy_rel_path"]}
    if not has_ffmpeg():
        return {"ok": False, "error": "未安装 ffmpeg，无法转换"}
    if _running.get(video_id):
        return {"ok": True, "status": "running"}
    src = resolve_video_path(row["rel_path"])
    if not src or not src.is_file():
        return {"ok": False, "error": "源文件已移动或删除"}

    _running[video_id] = True
    await update_video_fields(video_id, proxy_status="running", proxy_error="")
    await _broadcast(video_id, "running", "正在转换容器…")
    started = time.time()
    try:
        out, err = await asyncio.to_thread(remux_to_mp4, src, video_id)
        if not out:
            await update_video_fields(video_id, proxy_status="failed", proxy_error=err)
            await _broadcast(video_id, "failed", err)
            return {"ok": False, "error": err}
        root = get_cinema_root()
        rel = out.relative_to(root).as_posix() if root else out.name
        fields = {"proxy_rel_path": rel, "proxy_status": "done", "proxy_error": "",
                  "playable": "ok", "playable_reason": ""}
        # 顺手抠内嵌字幕，抠到了就当字幕源用
        if not row.get("subtitle_path"):
            sub, sub_err = await asyncio.to_thread(extract_embedded_subtitle, src, video_id)
            if sub:
                from cinema_subtitles import load_subtitle
                try:
                    cues = len(await asyncio.to_thread(load_subtitle, sub))
                except Exception:
                    cues = 0
                if cues > 0 and root:
                    fields.update({
                        "subtitle_path": sub.relative_to(root).as_posix(),
                        "subtitle_kind": "srt",
                        "subtitle_source": "embedded",
                        "subtitle_cues": cues,
                    })
                else:
                    sub.unlink(missing_ok=True)
            else:
                log.info("cinema embedded subtitle skipped: %s", sub_err)
        await update_video_fields(video_id, **fields)
        await _broadcast(video_id, "done", f"转换完成，用了 {int(time.time() - started)} 秒")
        return {"ok": True, "status": "done", "proxy_rel_path": rel,
                "subtitle_source": fields.get("subtitle_source", "")}
    finally:
        _running.pop(video_id, None)
