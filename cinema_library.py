"""
片库扫描 / 元数据探测 / 路径安全

影片身份是内容指纹而不是路径：改名、移动文件后已生成的弹幕不会丢。
"""

import asyncio
import hashlib
import logging
import os
import re
import time
from pathlib import Path

import aiosqlite

from config import DB_PATH, SETTINGS
from cinema_store import mark_videos_missing, upsert_video, get_video

log = logging.getLogger("cinema")

VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi"}
SUBTITLE_EXTS = (".srt", ".vtt")     # 按后缀白名单，绝不用 mimetypes
PROXY_SUBDIR = "_aion_proxy"
CINEMA_DEFAULT_ROOT = Path("D:/Movies")

_FINGERPRINT_BYTES = 1024 * 1024

_MEDIA_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
}

# fourcc 只做降级提示不硬拦——cv2 报的 fourcc 不总可信，硬拦会把能播的片子拦掉
_CONTAINER_VERDICT = {
    ".mp4": "ok", ".m4v": "ok", ".webm": "ok",
    ".mkv": "remux", ".avi": "remux",
    ".mov": "risky",
}
_RISKY_FOURCC = {"hvc1", "hev1", "hevc", "h265"}     # 安卓靠硬解，不可靠
_OK_FOURCC = {"avc1", "h264", "x264", "vp08", "vp09", "vp8", "vp9", "av01", "mp4v", "fmp4"}


def get_cinema_root() -> Path | None:
    """每次读 SETTINGS 不缓存（设置页可改）。目录不存在返回 None，让 UI 明确提示。"""
    raw = str(SETTINGS.get("cinema_root") or "").strip()
    root = Path(raw) if raw else CINEMA_DEFAULT_ROOT
    try:
        return root if root.is_dir() else None
    except OSError:
        return None


def media_type_for(path: Path) -> str:
    """按后缀白名单硬编码，不走 mimetypes——这台机器的注册表被污染过。"""
    return _MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def compute_video_id(path: Path) -> str:
    """sha256(前 1MB + b"|" + 文件大小)[:16]。读 1MB 很快，比整文件 hash 现实。"""
    path = Path(path)
    size = path.stat().st_size
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read(_FINGERPRINT_BYTES))
    h.update(b"|")
    h.update(str(size).encode("ascii"))
    return h.hexdigest()[:16]


def _resolve_under_root(rel_path: str, *, allowed_exts: set[str] | None) -> Path | None:
    root = get_cinema_root()
    if not root:
        return None
    raw = str(rel_path or "").replace("\\", "/").strip().lstrip("/")
    if not raw or ":" in raw:      # 挡 "D:/x" 和 NTFS 数据流 "a.mp4:x"
        return None
    try:
        resolved = (root / raw).resolve(strict=False)
        root_resolved = root.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    # Windows 上 relative_to 有大小写和 8.3 短名问题，规范化字符串前缀比更稳
    prefix = str(root_resolved).rstrip("\\/").lower() + os.sep
    if not str(resolved).lower().startswith(prefix):
        return None
    if allowed_exts is not None and resolved.suffix.lower() not in allowed_exts:
        return None
    return resolved


def resolve_video_path(rel_path: str) -> Path | None:
    return _resolve_under_root(rel_path, allowed_exts=VIDEO_EXTS)


def resolve_proxy_path(rel_path: str) -> Path | None:
    return _resolve_under_root(rel_path, allowed_exts={".mp4"})


def resolve_subtitle_path(rel_path: str) -> Path | None:
    return _resolve_under_root(rel_path, allowed_exts=set(SUBTITLE_EXTS))


def fourcc_to_str(code: float) -> str:
    try:
        n = int(code)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    chars = [chr((n >> (8 * i)) & 0xFF) for i in range(4)]
    out = "".join(c for c in chars if c.isprintable())
    return out.strip().lower()


def judge_playability(container: str, fourcc: str) -> tuple[str, str]:
    """返回 (verdict, reason)。verdict ∈ ok/risky/remux/no。"""
    ext = str(container or "").lower()
    if not ext.startswith("."):
        ext = "." + ext
    verdict = _CONTAINER_VERDICT.get(ext)
    if verdict is None:
        return "no", f"不支持的容器 {ext}"
    code = str(fourcc or "").lower().strip()
    if verdict == "remux":
        return "remux", f"{ext} 容器浏览器播不了，需要转封装成 MP4"
    if code in _RISKY_FOURCC:
        return "risky", f"{code.upper()} 编码依赖手机硬解，可能播不了"
    if verdict == "risky":
        return "risky", f"{ext} 容器在部分浏览器上不稳定"
    if code and code not in _OK_FOURCC:
        return "risky", f"编码 {code} 未知，可能播不了"
    return "ok", ""


def probe_video(path: Path) -> dict:
    """阻塞调用，用 cv2 取时长/帧率/分辨率/fourcc。FRAME_COUNT 是估算值不能当权威。"""
    import cv2
    out = {"duration_sec": 0.0, "fps": 0.0, "width": 0, "height": 0, "fourcc": ""}
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        cap.release()
        return out
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        out["fps"] = fps if fps > 0 else 0.0
        out["width"] = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        out["height"] = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        out["fourcc"] = fourcc_to_str(cap.get(cv2.CAP_PROP_FOURCC))
        # 任一 ≤0 就返回 0，让前端用 video.duration 回填
        out["duration_sec"] = (frames / fps) if (fps > 0 and frames > 0) else 0.0
    finally:
        cap.release()
    return out


# 语言标记。中文的分数高，英文的倒扣——同一部片子常常两种都有
# （JJdown 下 B 站视频就是 _zh.srt + _en.srt），选错了模型看不懂剧情，
# 弹幕会变成英文或者干脆瞎编。
_ZH_MARKERS = ("zh", "chs", "cht", "chi", "chinese", "zh-cn", "zh_cn", "zh-hans",
               "cn", "sc", "tc", "简体", "繁体", "中文", "中字")
_EN_MARKERS = ("en", "eng", "english", "英文")
_LANG_SEPS = (".", "_", "-", " ")


def _subtitle_lang_score(name_tail: str) -> int:
    """name_tail 是去掉片名和扩展名之后剩下的部分，如 "_zh"、".简体&英文"。"""
    tail = name_tail.strip().strip("".join(_LANG_SEPS)).lower()
    if not tail:
        return 5                       # 完全同名，最省事的情况
    parts = [p for p in re.split(r"[._\-\s&+,\[\]()]+", tail) if p]
    has_zh = any(p in _ZH_MARKERS for p in parts) or any(m in tail for m in ("简体", "繁体", "中文", "中字"))
    has_en = any(p in _EN_MARKERS for p in parts)
    if has_zh:
        return 12 if has_en else 10    # 双语字幕比纯中文还好一点，中英都有
    if has_en:
        return -5
    return 1


def find_subtitle(video_path: Path) -> tuple[Path | None, str]:
    """找同名字幕，同名的有多个时优先中文。

    分隔符点号和下划线都要认：`片名.zh.srt` 和 `片名_zh.srt` 都常见，
    只认点号会让 `_zh.srt` 落到兜底分支里去，和 `_en.srt` 拼字母序——
    `_en` 排在前面，于是选中英文字幕。
    """
    video_path = Path(video_path)
    stem = video_path.stem
    parent = video_path.parent
    best: tuple[int, int, Path] | None = None
    try:
        entries = sorted(parent.iterdir())
    except OSError:
        return None, ""
    for cand in entries:
        suf = cand.suffix.lower()
        if suf not in SUBTITLE_EXTS or not cand.name.startswith(stem):
            continue
        if not cand.is_file():
            continue
        score = _subtitle_lang_score(cand.name[len(stem):-len(suf)])
        # 扩展名顺序也算一档权重，SUBTITLE_EXTS 在前的优先
        rank = (score, -SUBTITLE_EXTS.index(suf))
        if best is None or rank > best[:2]:
            best = (rank[0], rank[1], cand)
    if best:
        return best[2], best[2].suffix.lower().lstrip(".")
    return None, ""


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _iter_video_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        # 跳过转封装产物目录，不然会把代理文件当成新影片收录
        dirnames[:] = [d for d in dirnames if d != PROXY_SUBDIR and not d.startswith(".")]
        for name in filenames:
            p = Path(dirpath) / name
            if p.suffix.lower() in VIDEO_EXTS:
                yield p


def _scan_sync(root: Path, *, reprobe: bool, known: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """阻塞部分：遍历 + 指纹 + probe + 找字幕。返回 (要写库的行, 错误列表)。"""
    from cinema_subtitles import load_subtitle
    rows: list[dict] = []
    errors: list[str] = []
    for path in _iter_video_files(root):
        try:
            stat = path.stat()
            video_id = compute_video_id(path)
        except OSError as e:
            errors.append(f"{path.name}: {type(e).__name__}")
            continue
        prev = known.get(video_id) or {}
        row = {
            "video_id": video_id,
            "rel_path": _rel_posix(path, root),
            "display_name": path.stem,
            "size_bytes": int(stat.st_size),
            "container": path.suffix.lower(),
            "missing": 0,
        }
        need_probe = reprobe or not prev or not prev.get("fourcc") or not float(prev.get("duration_sec") or 0)
        if need_probe:
            try:
                info = probe_video(path)
            except Exception as e:
                info = {}
                errors.append(f"{path.name}: probe {type(e).__name__}")
            row.update({
                "duration_sec": float(info.get("duration_sec") or prev.get("duration_sec") or 0),
                "fps": float(info.get("fps") or 0),
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "fourcc": str(info.get("fourcc") or ""),
            })
        verdict, reason = judge_playability(row["container"], row.get("fourcc") or prev.get("fourcc") or "")
        if verdict == "remux":
            from cinema_transcode import has_ffmpeg
            if has_ffmpeg():
                row["playable"] = "remux"
                row["playable_reason"] = reason
                if str(prev.get("proxy_status") or "") not in ("done", "running"):
                    row["proxy_status"] = "pending"
            else:
                row["playable"] = "no"
                row["playable_reason"] = f"{row['container']} 容器浏览器播不了，装 ffmpeg 后可自动转换"
        else:
            row["playable"] = verdict
            row["playable_reason"] = reason
        # 内嵌字幕抠出来的优先保留，不被外挂扫描覆盖
        if str(prev.get("subtitle_source") or "") == "embedded" and prev.get("subtitle_path"):
            pass
        else:
            sub, kind = find_subtitle(path)
            if sub:
                row["subtitle_path"] = _rel_posix(sub, root)
                row["subtitle_kind"] = kind
                row["subtitle_source"] = "external"
                try:
                    row["subtitle_cues"] = len(load_subtitle(sub))
                except Exception as e:
                    row["subtitle_cues"] = 0
                    errors.append(f"{path.name}: 字幕解析 {type(e).__name__}")
            else:
                row["subtitle_path"] = ""
                row["subtitle_kind"] = ""
                row["subtitle_source"] = ""
                row["subtitle_cues"] = 0
        rows.append(row)
    return rows, errors


async def scan_library(*, reprobe: bool = False) -> dict:
    root = get_cinema_root()
    if not root:
        return {
            "ok": False,
            "root": str(SETTINGS.get("cinema_root") or CINEMA_DEFAULT_ROOT),
            "error": "片库目录不存在，请先在设置页填写路径并手动创建该目录",
            "found": 0, "missing": 0, "errors": [],
        }
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM cinema_videos")
        known = {r["video_id"]: dict(r) for r in await cur.fetchall()}

    started = time.time()
    rows, errors = await asyncio.to_thread(_scan_sync, root, reprobe=reprobe, known=known)

    async with aiosqlite.connect(DB_PATH) as db:
        for row in rows:
            await upsert_video(db, row)
        gone = await mark_videos_missing(db, {r["video_id"] for r in rows})
        await db.commit()
    log.info("cinema scan done: found=%d missing=%d cost=%.1fs", len(rows), gone, time.time() - started)
    return {
        "ok": True,
        "root": str(root),
        "found": len(rows),
        "missing": gone,
        "errors": errors[:20],
        "cost_sec": round(time.time() - started, 2),
    }


async def video_playback_path(video_id: str) -> tuple[Path | None, dict | None]:
    """有转封装代理就优先播代理，否则播原片。"""
    row = await get_video(video_id)
    if not row:
        return None, None
    if row.get("proxy_rel_path") and row.get("proxy_status") == "done":
        p = resolve_proxy_path(row["proxy_rel_path"])
        if p and p.is_file():
            return p, row
    p = resolve_video_path(row["rel_path"])
    if p and p.is_file():
        return p, row
    return None, row
