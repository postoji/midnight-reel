"""
关键帧抽取

帧文件必须落在 UPLOADS_DIR 之下、URL 形如 /uploads/cinema_frames/xxx.jpg。
原因：ai_providers._resolve_attachment_path 只认 /cr-uploads/ 和 /uploads/ 两个前缀，
其他一律 return UPLOADS_DIR / Path(att).name。换个目录会解析到不存在的路径 →
图片静默丢失 → 模型收到没有画面的 prompt 开始瞎编，而你查不出弹幕为什么差。
"""

import logging
import time
from pathlib import Path

from config import UPLOADS_DIR

log = logging.getLogger("cinema")

FRAME_SUBDIR = "cinema_frames"
FRAME_KEEP_HOURS = 12


def frames_dir() -> Path:
    d = UPLOADS_DIR / FRAME_SUBDIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def extract_frames(video_path, timestamps, *, video_id: str,
                   max_width: int = 640, jpeg_quality: int = 78) -> list[dict]:
    """返回 [{"t_sec": 实际位置, "url": "/uploads/cinema_frames/xxx.jpg", "path": str}]。

    cv2 的 CAP_PROP_POS_MSEC seek 是关键帧近似，H.264 上误差可达数秒，
    所以记 seek 后读回来的实际位置，不记请求值，否则时间轴会漂。
    """
    import cv2
    out: list[dict] = []
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        cap.release()
        return out
    target = frames_dir()
    try:
        for i, ts in enumerate(timestamps or []):
            try:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(ts)) * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                actual = float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0) / 1000.0
                if actual <= 0:
                    actual = float(ts)
                h, w = frame.shape[:2]
                if w > max_width and w > 0:
                    scale = max_width / float(w)
                    frame = cv2.resize(frame, (max_width, max(1, int(h * scale))),
                                       interpolation=cv2.INTER_AREA)
                # 文件名用 video_id（hex，纯 ASCII）——cv2.imwrite 在 Windows 上
                # 路径含中文会静默失败，所以绝不用片名
                name = f"{video_id}_{int(float(ts))}_{i}.jpg"
                path = target / name
                if not cv2.imwrite(str(path), frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)]):
                    continue
                out.append({
                    "t_sec": actual,
                    "url": f"/uploads/{FRAME_SUBDIR}/{name}",
                    "path": str(path),
                })
            except Exception as e:
                log.warning("cinema frame extract failed at %.1fs: %s", float(ts or 0), type(e).__name__)
    finally:
        cap.release()
    return out


def frames_to_history(frame_urls: list[str], text: str) -> list[dict]:
    """包成 build_multimodal_messages 认得的单条 user 消息。"""
    return [{"role": "user", "content": text, "attachments": list(frame_urls or [])}]


def cleanup_old_frames(keep_hours: int = FRAME_KEEP_HOURS) -> int:
    """关键帧是一次性中间产物。print 里绝不放文件名——控制台是 GBK，
    片名里一个 emoji 就能把清理线程搞死（已踩过两次）。"""
    d = UPLOADS_DIR / FRAME_SUBDIR
    if not d.is_dir():
        return 0
    cutoff = time.time() - max(1, int(keep_hours)) * 3600
    removed = 0
    try:
        entries = list(d.iterdir())
    except OSError:
        return 0
    for p in entries:
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        log.info("cinema frames cleaned: %d", removed)
    return removed
