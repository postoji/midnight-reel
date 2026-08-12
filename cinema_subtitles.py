"""
字幕解析 — SRT / VTT，纯函数无 IO 依赖

手写不装依赖：SRT/VTT 的时间轴就一行 `HH:MM:SS,mmm --> HH:MM:SS,mmm`，
但这是整个功能里唯一要处理真实世界脏数据的地方（BOM、GB18030、CRLF、
缺序号、`.` 和 `,` 混用、VTT 省略小时位），装库反而要去摸它的容错边界。
"""

import re
from dataclasses import dataclass
from pathlib import Path

_ARROW = re.compile(r"(-{1,2}>|→)")
# 允许 HH:MM:SS,mmm / HH:MM:SS.mmm / MM:SS.mmm（VTT 省略小时位）/ 无毫秒
_TS = re.compile(r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?")
_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_ASS_BRACE = re.compile(r"\{[^}]*\}")


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


def _parse_timestamp(raw: str) -> float | None:
    m = _TS.fullmatch(raw.strip())
    if not m:
        m = _TS.search(raw.strip())
        if not m:
            return None
    hh, mm, ss, ms = m.groups()
    # 省略小时位时 hh 为 None，此时 mm:ss 就是分:秒
    hours = int(hh) if hh is not None else 0
    total = hours * 3600 + int(mm) * 60 + int(ss)
    if ms:
        total += int(ms.ljust(3, "0")) / 1000.0
    return float(total)


def _split_time_line(line: str) -> tuple[float, float] | None:
    if not _ARROW.search(line):
        return None
    left, _, right = _ARROW.split(line, maxsplit=1)
    start = _parse_timestamp(left)
    # VTT 的 cue setting 跟在结束时间后面："00:05.000 align:start line:90%"
    end = _parse_timestamp(right.strip().split()[0] if right.strip() else "")
    if start is None or end is None:
        return None
    return start, end


def _clean_text(lines: list[str]) -> str:
    text = " ".join(ln.strip() for ln in lines if ln.strip())
    text = _ASS_BRACE.sub("", text)
    text = _TAG.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_blocks(raw: str, *, skip_vtt_header: bool) -> list[Cue]:
    text = raw.replace("﻿", "").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[Cue] = []
    pending: tuple[float, float] | None = None
    buf: list[str] = []

    def flush():
        nonlocal pending, buf
        if pending is not None:
            body = _clean_text(buf)
            if body:
                cues.append(Cue(start=pending[0], end=max(pending[1], pending[0]), text=body))
        pending = None
        buf = []

    lines = text.split("\n")
    idx = 0
    if skip_vtt_header:
        # 跳过 "WEBVTT ..." 头和紧随其后的元数据块
        while idx < len(lines) and lines[idx].strip():
            idx += 1

    def _next_nonblank_is_timeline(pos: int) -> bool:
        for nxt in lines[pos + 1:]:
            if not nxt.strip():
                return False
            return _split_time_line(nxt.strip()) is not None
        return False

    in_note = False
    for pos in range(idx, len(lines)):
        line = lines[pos]
        stripped = line.strip()
        upper = stripped.upper()
        if in_note:
            if not stripped:
                in_note = False
            continue
        if upper.startswith("NOTE") and pending is None:
            in_note = True
            continue
        if upper.startswith(("STYLE", "REGION")) and pending is None:
            in_note = True
            continue
        span = _split_time_line(stripped) if stripped else None
        if span:
            flush()
            pending = span
            continue
        if not stripped:
            flush()
            continue
        if pending is None:
            # 序号行 / cue id 行，丢掉
            continue
        # 有些字幕块之间漏了空行，下一块的序号会粘进上一条台词里。
        # 纯数字行且紧跟着时间轴，就当成新块的序号提前收尾。
        if stripped.isdigit() and _next_nonblank_is_timeline(pos):
            flush()
            continue
        buf.append(stripped)
    flush()
    return cues


def parse_srt(raw: str) -> list[Cue]:
    return _parse_blocks(raw, skip_vtt_header=False)


def parse_vtt(raw: str) -> list[Cue]:
    return _parse_blocks(raw, skip_vtt_header=True)


_WESTERN_MISREPORTS = ("cp1252", "latin_1", "iso8859_1", "ascii", "windows_1252")
_GB_FAMILY = ("gb18030", "gbk", "gb2312")


def detect_encoding(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        data.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    # 整份 UTF-8 只有个别字节坏掉（截断的多字节字符最常见）时，
    # charset_normalizer 会返回 None 或猜成别的编码，那会把整个文件变成乱码。
    # 坏字节占比极低就仍按 UTF-8 处理，交给 errors="replace" 吞掉那几个字节。
    probe = data.decode("utf-8", errors="replace")
    if probe and probe.count("�") / len(probe) < 0.01:
        return "utf-8"

    candidates: list[str] = []
    try:
        from charset_normalizer import from_bytes
        results = from_bytes(data)
        best = results.best()
        candidates = [str(m.encoding or "") for m in results]
        enc = (best.encoding if best else "") or "gb18030"
    except Exception:
        enc = "gb18030"

    norm = enc.lower().replace("-", "_")
    # charset_normalizer 有时误报 cp1252；中文字幕基本都是 GBK 系
    if norm in _WESTERN_MISREPORTS:
        return "gb18030"
    # 短样本（几十字节的小字幕）它常把 GB18030 猜成 big5/cp949 等同族编码。
    # gb18030 也在候选里就优先它——真 Big5 文件的候选里不会出现 gb18030。
    if norm not in _GB_FAMILY:
        for cand in candidates:
            if cand.lower().replace("-", "_") in _GB_FAMILY:
                return "gb18030"
    return enc


def load_subtitle(path: Path, *, offset_sec: float = 0.0) -> list[Cue]:
    """字幕里一个坏字节不该让整部片子的弹幕生成失败，所以一律 errors='replace'。"""
    path = Path(path)
    data = path.read_bytes()
    raw = data.decode(detect_encoding(data), errors="replace")
    cues = parse_vtt(raw) if path.suffix.lower() == ".vtt" else parse_srt(raw)
    if offset_sec:
        cues = [
            Cue(start=max(0.0, c.start + offset_sec), end=max(0.0, c.end + offset_sec), text=c.text)
            for c in cues
        ]
    return cues


def slice_cues(cues: list[Cue], start: float, end: float) -> list[Cue]:
    """交叠即保留：跨段边界的台词两段都能看到，避免话被切一半喂给模型。"""
    return [c for c in (cues or []) if c.end > start and c.start < end]


def cues_to_prompt_block(cues: list[Cue], *, base_sec: float = 0.0, max_chars: int = 2600) -> str:
    """压缩成 `[mm:ss] 台词` 一行一条。时间戳用段内相对时间——
    模型对 7245 这种绝对秒经常算错，相对时间让每段 prompt 结构完全一致。"""
    out: list[str] = []
    used = 0
    for c in cues or []:
        rel = max(0.0, c.start - base_sec)
        line = f"[{int(rel) // 60:02d}:{int(rel) % 60:02d}] {c.text}"
        if used + len(line) + 1 > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)
