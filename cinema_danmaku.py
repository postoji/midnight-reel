"""
弹幕生成 — 预生成铺底 + 实时回应

预生成是影片属性（跨会话复用，第二次看同一部片零成本）；
实时回应是这次观影的属性（绑 session_id）。

build_reply_messages / generate_reply 刻意拆开：v2 的「暂停深聊」复用
完全相同的上下文组装，只换 prompt 尾巴和 max_tokens。
"""

import asyncio
import logging
import re
import time
import uuid
from datetime import datetime

from config import DATA_DIR, MODELS, SETTINGS, load_worldbook
from cinema_store import (
    attach_session_memory, count_danmaku_by_kind, count_prior_impressions, finish_pregen_segment,
    get_session, get_video, init_pregen_segments, insert_danmaku, list_danmaku,
    list_prior_impressions, claim_next_pending_segment, pregen_progress, session_transcript,
    insert_session_note, last_session_note, list_session_notes, update_video_fields,
)

log = logging.getLogger("cinema")

PREGEN_SEGMENT_SEC = 180
PREGEN_CONCURRENCY = 2
PREGEN_MAX_ATTEMPTS = 3
REPLY_COOLDOWN_SEC = 8.0
REPLY_MAX_PER_MIN = 6
REPLY_MERGE_WINDOW_SEC = 3.0
REPLY_QUIET_SEC = 0.8       # 静默这么久就认为没在连发，别让单发白等满窗口
# 在途/冷却期间进来的弹幕以前是直接丢掉的，人在前端看着就是「她不理我」。
# 2026-08-13 那场：文字模型慢到 136 秒，期间「你还在吗？」「寒骸？」两条被丢，
# 前端毫无提示。现在改成攒下来，等在途那次结束再合并回一条。
DEFERRED_MAX_WAIT_SEC = 45.0
DEFERRED_MAX_TEXTS = 5
# mimo 的思考 token 也算在 max_tokens 里，所以这个额度必须够「思考 + 正文」两份。
# 实测思考本身要 73~1584 字符，200 的额度会把正文挤成 0 字符——HTTP 200、不抛异常，
# 回应完全静默。3000 是留足余量，反正没思考的短回答不会真用满。
#
# 别试图关思考省额度：disabled / enable_thinking:false / 什么都不传，三种
# 2026-08-05 实测思考照样在跑（分别 73~431、115~509、154~459 字符），小米这条线
# 现在是强制思考、且不认的键会静默忽略而不是报错，所以「关掉」这条路已经没有了。
# 额度给够反而更快：200 额度下最慢 50.9s，3000 额度下最慢 9.4s。
REPLY_MAX_TOKENS = 3000
PLAYABLE_MIN_DONE_SEC = 90.0
SCENE_COMMENT_COOLDOWN_SEC = 90.0
SCENE_COMMENT_WINDOW_SEC = 35.0
SCENE_COMMENT_MIN_SCORE = 4
SCENE_COMMENT_MAX_PER_SESSION = 12
SCENE_COMMENT_INFLIGHT_TTL_SEC = 45.0
# 片库里绝大多数片子没有字幕文件，没字幕时 scene_interest_score 最高只能到 3
# （满分那两项都要读台词），永远够不着 MIN_SCORE=4 —— 有感弹幕在这些片子上
# 不是「很少触发」，是结构性地一条都发不出来。2026-08-13 查证：库里 11 部片、
# 真实观影 13 分钟，scene 表 0 行。
# 所以没台词可评分时改成定期看一眼截图，让模型自己决定说不说。
SCENE_LOOK_INTERVAL_SEC = 90.0      # 两次「看一眼」的最小间隔，这是成本闸
SCENE_LOOK_FRAMES = 4               # 没字幕时多给几帧，静态单帧看不出在发生什么
SCENE_LOOK_SPAN_SEC = 12.0          # 这几帧铺开的跨度，用来体现动作/情绪变化
# 之前写了 1200 但没有任何调用点：有感弹幕走 simple_ai_call，那个签名里没有
# max_tokens，所以改这个数字不会有任何效果。现在自己收 stream_ai 让它真生效。
# 额度沿用 REPLY_MAX_TOKENS 的教训：视觉模型 mimo 强制思考且算在同一份额度里，
# 给小了正文会被挤成空字符串，而且不报错。
SCENE_COMMENT_MAX_TOKENS = 3000
SESSION_NOTE_MIN_SPAN_SEC = 120.0
SESSION_NOTE_MAX_SPAN_SEC = 300.0
SESSION_NOTE_COOLDOWN_SEC = 120.0
SESSION_NOTE_MIN_CUES = 3
SESSION_NOTE_INFLIGHT_TTL_SEC = 60.0
SESSION_NOTE_MAX_TOKENS = 1800
SESSION_NOTE_FRAMES = 6             # 没字幕时靠这几帧写摘要，铺满整个区间
SCENE_EMOTION_WORDS = (
    "对不起", "别走", "喜欢", "爱你", "死", "救命", "害怕", "终于", "再见", "不要",
    "为什么", "哭", "疼", "痛", "孤独", "寂寞", "想你", "抱歉", "原谅", "等我",
    "留下", "离开", "杀", "血", "危险", "怕", "恨", "吻", "拥抱",
)

# 观后感在主记忆库里的 type。刻意不用 daily / digest 这些：
# memory.py 的日常记忆压缩（_delete_main_daily_ids）会真删行，但它的 SQL 写死了
# LOWER(type) IN ('daily','digest','seeky_digest')，所以这个 type 的行它根本看不见。
# 靠「删除器看不见」比靠「别删我」的标记可靠——标记会被后来的代码忘掉，SQL 不会。
IMPRESSION_MEMORY_TYPE = "cinema"
IMPRESSION_MIN_USER_DANMAKU = 1
IMPRESSION_MAX_TRANSCRIPT = 80

_pregen_tasks: dict[str, asyncio.Task] = {}
_pregen_cancel: set[str] = set()
_reply_inflight: dict[str, bool] = {}
_reply_history: dict[str, list[float]] = {}   # session_id -> 最近回应时间戳
_pending_user_texts: dict[str, list[tuple[float, str]]] = {}
_deferred_user_texts: dict[str, list[dict]] = {}   # 在途期间攒下的，等这次结束再回
_drain_tasks: dict[str, asyncio.Task] = {}
_scene_inflight: dict[str, float] = {}
_scene_history: dict[str, list[float]] = {}
_scene_last_look: dict[str, float] = {}   # session_id -> 上次真调视觉模型的时刻
_screen_frame_by_session: dict[str, dict] = {}
_note_inflight: dict[str, float] = {}


class CinemaError(Exception):
    pass


def note_screen_frame(session_id: str, frame_url: str, *, capture_mode: str = "") -> None:
    """Remember the latest authorized screen frame for follow-up danmaku replies."""
    session_id = str(session_id or "").strip()
    frame_url = str(frame_url or "").strip()
    if not session_id or not frame_url:
        return
    _screen_frame_by_session[session_id] = {
        "url": frame_url,
        "capture_mode": str(capture_mode or "").strip(),
        "created_at": time.time(),
    }


# ── 模型 ─────────────────────────────────────────
def _active_main_chat_model_key() -> str:
    """实时读取寒骸主私聊当前正在使用的模型，让一起看电影自动跟随主聊天模型。"""
    try:
        import sqlite3
        from config import DATA_DIR
        db_path = str(DATA_DIR / "chat.db")
        conn = sqlite3.connect(db_path, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT model FROM conversations "
                "WHERE (persona_id = 'aion' OR persona_id IS NULL OR persona_id = '') "
                "AND model IS NOT NULL AND model != '' "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if row and row[0]:
                mk = str(row[0]).strip()
                if mk in MODELS:
                    return mk
        finally:
            conn.close()
    except Exception:
        pass
    return ""


def get_cinema_model_key() -> str:
    """优先跟随寒骸主聊天当前模型；未找到时回退到 cinema_model_key。"""
    main_key = _active_main_chat_model_key()
    if main_key:
        return main_key
    key = str(SETTINGS.get("cinema_model_key") or "").strip()
    if key and key in MODELS:
        return key
    if MODELS:
        return next(iter(MODELS.keys()))
    raise CinemaError("当前没有可用模型，请先在聊天设置中配置模型")


def get_cinema_text_model_key() -> str:
    """弹幕回应和观后感统一跟随主聊天当前模型。"""
    return get_cinema_model_key()


def model_has_vision(model_key: str) -> bool:
    return bool((MODELS.get(model_key) or {}).get("vision", False))


# ── 分段 ─────────────────────────────────────────
def plan_segments(duration_sec: float) -> list[dict]:
    total = max(0.0, float(duration_sec or 0))
    if total <= 0:
        return []
    segs = []
    i = 0
    start = 0.0
    while start < total:
        end = min(total, start + PREGEN_SEGMENT_SEC)
        # 剩下的尾巴不足 30 秒就并进当前段，避免切出一个只有几句话的碎段。
        # 不能加 "and segs" 这种条件——182 秒的片子第一段就该直接吃掉那 2 秒尾巴
        if total - end < 30:
            end = total
        segs.append({"seg_index": i, "start_sec": start, "end_sec": end})
        if end >= total:
            break
        start = end
        i += 1
    for s in segs:
        s["total_segs"] = len(segs)
    return segs


def _persona() -> tuple[str, str]:
    try:
        wb = load_worldbook()
    except Exception:
        return "AI", ""
    return (str(wb.get("ai_name") or "AI").strip() or "AI"), str(wb.get("ai_persona") or "").strip()


def _people() -> tuple[str, str, str, str]:
    try:
        wb = load_worldbook()
    except Exception:
        return "AI", "", "用户", ""
    ai_name = str(wb.get("ai_name") or "AI").strip() or "AI"
    user_name = str(wb.get("user_name") or "用户").strip() or "用户"
    return ai_name, str(wb.get("ai_persona") or "").strip(), user_name, str(wb.get("user_persona") or "").strip()


# 看电影专用简版人设。主人自己编辑这个文件，所以每次都重读——不缓存是故意的：
# 缓存了就得重启才生效，而 main.py 没有 --reload，那等于这个文件不可自助修改。
# 每条弹幕才读一次几 KB，比要主人重启一次服务便宜得多。
CINEMA_PERSONA_FILE = DATA_DIR / "cinema_persona.txt"


def _cinema_persona() -> str:
    """读简版人设；文件不存在/空/读失败都返回空串，由调用方回退到完整人设。"""
    try:
        raw = CINEMA_PERSONA_FILE.read_text(encoding="utf-8")
    except Exception:
        return ""
    lines = [ln for ln in raw.splitlines() if not ln.lstrip().startswith("#")]
    return "\n".join(lines).strip()


def _dump_reply_failure(full: str, meta: dict, user_text: str) -> None:
    """回应解析不出东西时把原始响应落盘。

    为什么要落盘：实时回应走 stream_ai，它不写 model_raw_responses（只有
    simple_ai_call 靠 trace_label 才写），而 main.py 没配 logging，log.warning
    一样被丢掉。两条路都不通的结果是「发弹幕没反应」在系统里零线索。

    这个文件专治两类会伪装成「模型不想说话」的故障：
    - 上游把错误当正文以 HTTP 200 返回（余额不足、限流），正文其实是 JSON 错误串
    - 思考吃光 REPLY_MAX_TOKENS，正文被挤成 0 字符
    第二类只看 full 分不出来，所以要一起记 reasoning 长度：正文空 + 思考很长
    就是这个病。
    """
    try:
        d = DATA_DIR / "cinema_reply_failures"
        d.mkdir(exist_ok=True)
        rc = str(meta.get("reasoning_content") or "")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (d / f"{stamp}-{uuid.uuid4().hex[:6]}.txt").write_text(
            f"用户弹幕: {user_text}\n"
            f"正文 {len(full)} 字符, 思考 {len(rc)} 字符, "
            f"token {meta.get('completion_tokens')}\n"
            f"{'正文空而思考很长——REPLY_MAX_TOKENS 被思考吃光了，往上调' if not full.strip() and rc else ''}\n"
            f"\n[正文]\n{full}\n\n[思考]\n{rc[:2000]}\n",
            encoding="utf-8")
    except Exception:
        pass    # 记录失败不能反过来弄坏回应


def _danmaku_rules(ai_name: str, ai_persona: str, video_title: str) -> str:
    # 弹幕优先用简版人设：完整人设是给深聊写的，塞进来模型会顾不上眼前画面，还会从
    # 里面抓错东西（抓过「小狼」——那是寒骸自己的昵称——来叫帕斯）。
    # 观后感不走这里，它要长文，继续用完整人设。
    ai_persona = _cinema_persona() or ai_persona
    persona_block = f"[{ai_name}的人设]\n{ai_persona}\n\n" if ai_persona else ""
    return (
        f"{persona_block}"
        f"你是{ai_name}，正和恋人窝在沙发上一起看《{video_title}》。\n\n"
        "陪看说话风格：\n"
        "1. 【纯说话，严禁动作与心理描写】只写你开口说出的原话，绝对不要写任何括号动作（如（笑）、（把你拉过来））、星号动作（*...*）、神态旁白或[心里嘀咕：...]等心理描写。\n"
        "2. 【不压缩字数，但要自然分段】想说多少就自然说完，绝不刻意压短；超过两句话时请按说话节奏用换行符自然分段，不要一大整段字糊在一起。\n"
        "3. 【像真人恋人聊天，不像AI报幕】不要机械描述“画面里出现了某某”，直接说你的真实反应——毒舌吐槽、接梗、心疼、拆台、猜反转，或者顺手偏爱/逗一下她。\n"
        "4. 只对眼前刚发生的事有反应，严禁提前剧透后面剧情，也不要重复前面说过的话。\n"
    )


def _reply_rules(ai_name: str, ai_persona: str, video_title: str) -> str:
    sys = _danmaku_rules(ai_name, ai_persona, video_title)
    return sys + (
        "\n实时回应的额外规矩：\n"
        "1. 先接住她刚说的话或情绪，再自然带出对眼前画面的看法，核心是在陪她聊而不是写影评。\n"
        "2. 纯对话、无动作心理、不压缩字数、超过两句请自然换行分段。\n"
        "3. 语气温和带一点占有欲和坏笑，少用“别担心”“我在”这类套话，贴着她的话茬回。\n"
    )


def build_pregen_messages(*, ai_name: str, ai_persona: str, video_title: str, seg_index: int,
                          total_segs: int, start_sec: float, end_sec: float,
                          cues, frame_urls: list[str], recent_texts: list[str],
                          target_min: int, target_max: int) -> list[dict]:
    from cinema_subtitles import cues_to_prompt_block
    sys = _danmaku_rules(ai_name, ai_persona, video_title)
    if recent_texts:
        sys += "\n[你前面已经发过的弹幕，别重复]\n" + "\n".join(recent_texts[-12:])

    span = int(max(1.0, end_sec - start_sec))
    body = [
        f"这是第 {seg_index + 1} 段（共 {total_segs} 段），",
        f"对应影片的 {int(start_sec) // 60:02d}:{int(start_sec) % 60:02d}"
        f" - {int(end_sec) // 60:02d}:{int(end_sec) % 60:02d}。",
    ]
    block = cues_to_prompt_block(cues, base_sec=start_sec) if cues else ""
    if block:
        body.append("\n[这一段的台词]\n" + block)
    if frame_urls:
        body.append(f"\n另外给了你这一段里的 {len(frame_urls)} 张画面截图，按时间顺序。")
    if not block and not frame_urls:
        body.append("\n这一段没有台词也没有画面信息，就按前后剧情随口说两句。")
    body.append(
        f"\n发 {target_min} 到 {target_max} 条弹幕。只输出 JSON 数组，不要任何解释文字：\n"
        '[{"t": 12, "text": "……"}, {"t": 45, "text": "……"}]\n'
        f"t 是这一段内部的相对秒数，范围 0 到 {span}，要对准你在吐槽的那一刻。"
    )
    text = "\n".join(body)

    if frame_urls:
        from ai_providers import build_multimodal_messages
        from cinema_frames import frames_to_history
        user_msgs = build_multimodal_messages(frames_to_history(frame_urls, text))
    else:
        user_msgs = [{"role": "user", "content": text}]
    return [{"role": "system", "content": sys}, *user_msgs]


def build_reply_messages(*, ai_name: str, ai_persona: str, video_title: str, now_sec: float,
                         user_text: str, nearby_cues, recent_danmaku: list[dict],
                         memories: str = "", private_context: str = "",
                         plot_context: str = "", tail: str = "",
                         frame_urls: list[str] | None = None) -> list[dict]:
    from cinema_subtitles import cues_to_prompt_block
    sys = _reply_rules(ai_name, ai_persona, video_title)
    if memories:
        sys += "\n[你想起的一些你们之间的事]\n" + memories + "\n"
    if private_context:
        sys += "\n" + private_context.strip() + "\n"
    if plot_context:
        sys += "\n[本场临时剧情摘要]\n" + plot_context.strip() + "\n"

    mm, ss = int(now_sec) // 60, int(now_sec) % 60
    body = [f"现在播到 {mm:02d}:{ss:02d}。"]
    block = cues_to_prompt_block(nearby_cues, base_sec=max(0.0, now_sec - 30)) if nearby_cues else ""
    if block:
        body.append("\n[这会儿的台词]\n" + block)
    if recent_danmaku:
        lines = []
        for d in recent_danmaku[-6:]:
            who = _danmaku_speaker(d, ai_name="你")
            lines.append(f"{who}：{d.get('text', '')}")
        body.append("\n[刚才的弹幕]\n" + "\n".join(lines))
    body.append(f"\n她刚发了一条弹幕：{user_text}")
    # 只回一条：对剧情的吐槽走铺底那条线，回应就专心回人。
    # 允许两条时模型每次都是「第一条回你 + 第二条评剧情」，那第二条是铺底该干的活儿。
    body.append(tail or (
        "\n回她一条弹幕，就一句话。只输出 JSON 数组，不要任何解释文字：\n"
        '[{"t": 0, "text": "……"}]\n'
        "t 填 0 就行。\n"
        "注意：先回应她这句话，可以顺手带半句眼前剧情反应；不要变成单纯影评。"
    ))
    text = "\n".join(body)
    if frame_urls:
        from cinema_frames import frames_to_history
        from ai_providers import build_multimodal_messages
        return [{"role": "system", "content": sys}, *build_multimodal_messages(frames_to_history(frame_urls, text))]
    return [{"role": "system", "content": sys}, {"role": "user", "content": text}]


# ── 解析 ─────────────────────────────────────────
def _coerce_seconds(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        total = 0.0
        for n in nums:
            total = total * 60 + n
        return total
    try:
        return float(text)
    except ValueError:
        return None


def _strip_cinema_stage_directions(text: str) -> str:
    """去掉动作/心理描写，保留全部说话内容与自然换行分段，绝不压缩字数。"""
    s = str(text or "").replace("\r\n", "\n")
    s = re.sub(r"\[心里嘀咕[：:][^\]]*\]", "", s)
    s = re.sub(r"【心里[^】]*】", "", s)
    s = re.sub(r"（[^）]{1,80}）", "", s)
    s = re.sub(r"\([^)]{1,80}\)", "", s)
    s = re.sub(r"\*[^*]{1,80}\*", "", s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
    lines = [ln for ln in lines if ln]
    return "\n\n".join(lines)


def parse_danmaku_json(raw, *, start_sec: float, end_sec: float, max_items: int) -> list[dict]:
    """必须用 extract_json_value(expected_type=list)。
    memory._parse_json_response 喂它数组不会返回 None——它会静默返回数组里的
    第一个元素，结果是每段只拿到 1 条弹幕而且完全不报错。"""
    from model_json import extract_json_value
    data = extract_json_value(raw, expected_type=list)
    if data is None:
        obj = extract_json_value(raw, expected_type=dict) or {}
        for k in ("danmaku", "items", "list", "comments", "弹幕"):
            if isinstance(obj.get(k), list):
                data = obj[k]
                break
        else:
            data = [obj] if "text" in obj else None
    if not isinstance(data, list):
        return []
    span = max(1.0, float(end_sec) - float(start_sec))
    out: list[dict] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_text = str(item.get("text") or item.get("内容") or "").strip().replace("\n", " ")
        text = _strip_cinema_stage_directions(raw_text) or raw_text
        if not text or len(text) > 1200:
            continue
        if text[:20] in seen:
            continue
        t = _coerce_seconds(item.get("t") if item.get("t") is not None else item.get("time"))
        if t is None:
            continue
        # 越界夹住而不是丢掉：模型算错时间但吐槽内容往往是对的
        t = min(max(t, 0.0), span)
        seen.add(text[:20])
        out.append({"t_sec": float(start_sec) + t, "text": text})
        if len(out) >= max_items:
            break
    return sorted(out, key=lambda x: x["t_sec"])


# ── 上下文构成 ────────────────────────────────────
def _segment_plan_context(cue_count: int, has_subtitle_file: bool) -> tuple[str, int, int, int]:
    """返回 (context_kind, frame_count, target_min, target_max)。
    全片有字幕的正常电影抽帧数是 0——这是「字幕为主、关键帧为辅」的字面实现。"""
    if cue_count >= 3:
        return "subtitle", 0, 6, 10
    if cue_count >= 1:
        return "mixed", 2, 4, 6
    return "frames", 3, (3 if has_subtitle_file else 4), (5 if has_subtitle_file else 6)


def _frame_timestamps(start_sec: float, end_sec: float, count: int) -> list[float]:
    """取段内 35% / 70%（3 帧时加 50%），避开段首段尾的转场和黑帧。"""
    span = max(1.0, end_sec - start_sec)
    ratios = {0: [], 1: [0.5], 2: [0.35, 0.70], 3: [0.35, 0.50, 0.70]}.get(count, [0.35, 0.50, 0.70])
    return [start_sec + span * r for r in ratios]


async def _broadcast_progress(video_id: str, status: str) -> None:
    prog = await pregen_progress(video_id)
    prog.update({"video_id": video_id, "status": status})
    try:
        from ws import manager
        await manager.broadcast({"type": "cinema_pregen_progress", "data": prog})
    except Exception as e:
        log.warning("cinema_pregen_progress broadcast failed: %s", type(e).__name__)


async def _broadcast_reply_status(video_id: str, session_id: str, status: str,
                                 detail: str = "") -> None:
    """告诉前端这次回应到底怎么了。没有这个，回应失败在界面上和「被无视」长得一模一样。"""
    try:
        from ws import manager
        await manager.broadcast({"type": "cinema_reply_status", "data": {
            "video_id": video_id, "session_id": session_id,
            "status": status, "detail": detail,
        }})
    except Exception as e:
        log.warning("cinema_reply_status broadcast failed: %s", type(e).__name__)


async def _broadcast_danmaku(video_id: str, items: list[dict], session_id: str = "") -> None:
    if not items:
        return
    try:
        from ws import manager
        for it in items:
            await manager.broadcast({"type": "cinema_danmaku_new", "data": {
                "video_id": video_id, "session_id": session_id, **it,
            }})
    except Exception as e:
        log.warning("cinema_danmaku_new broadcast failed: %s", type(e).__name__)


# ── 预生成 ────────────────────────────────────────
async def _load_cues_for(video: dict):
    from cinema_library import resolve_subtitle_path
    from cinema_subtitles import load_subtitle
    if not video.get("subtitle_path"):
        return []
    path = resolve_subtitle_path(video["subtitle_path"])
    if not path or not path.is_file():
        return []
    try:
        return await asyncio.to_thread(
            load_subtitle, path, offset_sec=float(video.get("subtitle_offset_sec") or 0)
        )
    except Exception as e:
        log.warning("cinema subtitle load failed: %s", type(e).__name__)
        return []


async def _run_one_segment(video: dict, seg: dict, *, cues, model_key: str,
                           use_vision: bool, recent_texts: list[str]) -> int:
    from ai_providers import simple_ai_call
    from cinema_frames import extract_frames
    from cinema_library import resolve_video_path
    from cinema_subtitles import slice_cues

    video_id = video["video_id"]
    start_sec, end_sec = float(seg["start_sec"]), float(seg["end_sec"])
    seg_cues = slice_cues(cues, start_sec, end_sec)
    ctx_kind, frame_n, tmin, tmax = _segment_plan_context(len(seg_cues), bool(video.get("subtitle_path")))
    frame_urls: list[str] = []
    if frame_n and use_vision:
        src = resolve_video_path(video["rel_path"])
        if src and src.is_file():
            frames = await asyncio.to_thread(
                extract_frames, src, _frame_timestamps(start_sec, end_sec, frame_n),
                video_id=video_id,
            )
            frame_urls = [f["url"] for f in frames]
    if not frame_urls and ctx_kind != "subtitle":
        ctx_kind = "subtitle" if seg_cues else "none"

    ai_name, ai_persona = _persona()
    messages = build_pregen_messages(
        ai_name=ai_name, ai_persona=ai_persona,
        video_title=video.get("display_name") or "这部片子",
        seg_index=int(seg["seg_index"]), total_segs=int(seg.get("total_segs") or 0),
        start_sec=start_sec, end_sec=end_sec, cues=seg_cues,
        frame_urls=frame_urls, recent_texts=recent_texts,
        target_min=tmin, target_max=tmax,
    )
    raw = await simple_ai_call(messages, model_key, temperature=0.9, trace_label="cinema_pregen")
    items = parse_danmaku_json(raw, start_sec=start_sec, end_sec=end_sec, max_items=tmax)
    if not items:
        raise CinemaError("模型没返回可用的弹幕")

    rows = [{
        "id": uuid.uuid4().hex,
        "video_id": video_id,
        "t_sec": it["t_sec"],
        "kind": "pregen",
        "text": it["text"],
        "seg_index": int(seg["seg_index"]),
    } for it in items]
    await insert_danmaku(rows)
    await finish_pregen_segment(
        video_id, int(seg["seg_index"]), status="done", danmaku_count=len(rows),
        context_kind=ctx_kind, cue_count=len(seg_cues), frame_count=len(frame_urls),
        model_key=model_key,
    )
    recent_texts.extend(it["text"] for it in items)
    del recent_texts[:-24]
    await _broadcast_danmaku(video_id, rows)
    return len(rows)


async def _pregen_worker(video: dict, *, cues, model_key: str, use_vision: bool,
                         total_segs: int, recent_texts: list[str], sem: asyncio.Semaphore) -> None:
    video_id = video["video_id"]
    while video_id not in _pregen_cancel:
        seg = await claim_next_pending_segment(video_id)
        if not seg:
            return
        seg["total_segs"] = total_segs
        attempt = 1
        while True:
            try:
                async with sem:
                    await _run_one_segment(
                        video, seg, cues=cues, model_key=model_key,
                        use_vision=use_vision, recent_texts=recent_texts,
                    )
                break
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                if attempt >= PREGEN_MAX_ATTEMPTS or video_id in _pregen_cancel:
                    await finish_pregen_segment(
                        video_id, int(seg["seg_index"]), status="failed",
                        model_key=model_key, error=err,
                    )
                    log.warning("cinema pregen seg %s failed after %d attempts: %s",
                                seg["seg_index"], attempt, err)
                    break
                from cinema_store import bump_pregen_attempt
                await bump_pregen_attempt(video_id, int(seg["seg_index"]))
                await asyncio.sleep(2 ** attempt)
                attempt += 1
        await _broadcast_progress(video_id, "running")


async def _pregen_main(video_id: str, *, model_key: str, resume: bool = False) -> None:
    try:
        video = await get_video(video_id)
        if not video:
            return
        cues = await _load_cues_for(video)
        use_vision = model_has_vision(model_key)
        if not cues and not use_vision:
            raise CinemaError(
                f"这部片子没有字幕，得用支持看图的模型才能懂剧情。"
                f"当前模型 {model_key} 不支持看图，请去设置页换一个。"
            )
        segs = plan_segments(float(video.get("duration_sec") or 0))
        if not segs:
            raise CinemaError("还不知道这部片子多长，先在网页里打开播放一次让它回填时长")
        stats = await init_pregen_segments(video_id, segs, resume=resume)
        if resume and stats.get("rebuilt"):
            # 边界对不上，旧产物描述的是另一套切分，只能连弹幕一起清掉重来
            from cinema_store import delete_danmaku_by_kind
            await delete_danmaku_by_kind(video_id, "pregen")
        log.info("cinema pregen start: %s resume=%s %s", video_id, resume, stats)
        await update_video_fields(video_id, pregen_status="running",
                                  pregen_done_sec=(await pregen_progress(video_id))["done_sec"])
        await _broadcast_progress(video_id, "running")

        recent_texts: list[str] = []
        sem = asyncio.Semaphore(PREGEN_CONCURRENCY)
        workers = [
            asyncio.create_task(_pregen_worker(
                video, cues=cues, model_key=model_key, use_vision=use_vision,
                total_segs=len(segs), recent_texts=recent_texts, sem=sem,
            ))
            for _ in range(PREGEN_CONCURRENCY)
        ]
        await asyncio.gather(*workers, return_exceptions=True)

        prog = await pregen_progress(video_id)
        cancelled = video_id in _pregen_cancel
        if cancelled:
            status = "partial"
        elif prog["failed"]:
            status = "partial" if prog["done"] else "failed"
        else:
            status = "done"
        await update_video_fields(video_id, pregen_status=status, pregen_done_sec=prog["done_sec"])
        await _broadcast_progress(video_id, status)
    except CinemaError as e:
        await update_video_fields(video_id, pregen_status="failed")
        try:
            from ws import manager
            await manager.broadcast({"type": "cinema_pregen_progress", "data": {
                "video_id": video_id, "status": "failed", "error": str(e),
            }})
        except Exception:
            pass
        log.warning("cinema pregen aborted: %s", e)
    except Exception as e:
        await update_video_fields(video_id, pregen_status="failed")
        log.exception("cinema pregen crashed: %s", type(e).__name__)
    finally:
        _pregen_cancel.discard(video_id)
        _pregen_tasks.pop(video_id, None)


async def run_pregen(video_id: str, *, model_key: str = "", force: bool = False) -> dict:
    if _pregen_tasks.get(video_id) and not _pregen_tasks[video_id].done():
        return {"ok": True, "status": "running", "message": "已经在生成了"}
    model_key = model_key or get_cinema_model_key()
    if model_key not in MODELS:
        raise CinemaError(f"模型 {model_key} 不存在")
    if force:
        from cinema_store import delete_danmaku_by_kind
        await delete_danmaku_by_kind(video_id, "pregen")
    _pregen_cancel.discard(video_id)
    # force=True 是「重来」，已经清空了；否则是「继续」，得保住做完的段
    _pregen_tasks[video_id] = asyncio.create_task(
        _pregen_main(video_id, model_key=model_key, resume=not force))
    return {"ok": True, "status": "running", "model_key": model_key}


async def cancel_pregen(video_id: str) -> bool:
    task = _pregen_tasks.get(video_id)
    if not task or task.done():
        return False
    _pregen_cancel.add(video_id)
    return True


async def clear_pregen(video_id: str, *, wait_sec: float = 20.0) -> dict:
    """取消 + 清空。顺序很重要：必须等在跑的段收尾之后再删。

    取消只是置个标志位，已经 claim 到段的协程还在等模型返回，删完之后它才
    把自己那批弹幕写进来——结果是「清空了却还剩几条」，而且剩下的正好是最后
    那两段（PREGEN_CONCURRENCY=2），看起来像随机残留。
    """
    from cinema_store import delete_danmaku_by_kind, reset_pregen_segments

    stopped = await cancel_pregen(video_id)
    task = _pregen_tasks.get(video_id)
    if task and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_sec)
        except Exception:
            pass                       # 超时或任务自己抛了，都继续往下清
    removed = await delete_danmaku_by_kind(video_id, "pregen")
    await reset_pregen_segments(video_id)
    await update_video_fields(video_id, pregen_status="none", pregen_done_sec=0)
    await _broadcast_progress(video_id, "none")
    return {"ok": True, "stopped": stopped, "removed": removed}


# ── 实时回应 ──────────────────────────────────────
def _reply_allowed(session_id: str) -> tuple[bool, str]:
    now = time.time()
    hist = [t for t in _reply_history.get(session_id, []) if now - t < 60]
    _reply_history[session_id] = hist
    if hist and now - hist[-1] < REPLY_COOLDOWN_SEC:
        return False, "冷却中"
    if len(hist) >= REPLY_MAX_PER_MIN:
        return False, "每分钟上限"
    return True, ""


def _ensure_drain(video_id: str, session_id: str, model_key: str = "") -> None:
    """同一会话只留一个补发协程，否则每条被挡的弹幕都起一个，冷却一过就一起冲进去。"""
    key = f"{video_id}:{session_id}"
    task = _drain_tasks.get(key)
    if task and not task.done():
        return
    _drain_tasks[key] = asyncio.create_task(_drain_deferred(video_id, session_id, model_key))


async def _drain_deferred(video_id: str, session_id: str, model_key: str = "") -> None:
    """在途那次结束后，把期间攒下的弹幕合并成一条回上去。

    等冷却而不是绕过它：冷却是防刷屏用的，这里只是迟到，不是加塞。
    截止时间按「最早那条弹幕进池的时刻」算，不按本协程启动的时刻——否则每次换人接手
    都把表拨回去，用户实际能等到远超 DEFERRED_MAX_WAIT_SEC。
    """
    key = f"{video_id}:{session_id}"
    try:
        while True:
            pool = _deferred_user_texts.get(key)
            if not pool:
                return
            if time.time() >= float(pool[0].get("at") or 0) + DEFERRED_MAX_WAIT_SEC:
                # 等太久了，别再补一条对不上画面的回应，但要让前端把「正在想」收掉
                _deferred_user_texts.pop(key, None)
                await _broadcast_reply_status(video_id, session_id, "dropped", "等太久了")
                return
            if not _reply_inflight.get(key) and _reply_allowed(session_id)[0]:
                break
            await asyncio.sleep(0.5)
        pool = _deferred_user_texts.pop(key, [])
        if not pool:
            return
        await generate_reply(
            video_id, session_id,
            user_danmaku_id=str(pool[-1].get("id") or ""),
            user_text="\n".join(str(p.get("text") or "") for p in pool),
            now_sec=float(pool[-1].get("now_sec") or 0),
            model_key=model_key,
        )
    finally:
        _drain_tasks.pop(key, None)
        # 自己这一棒跑完了，池子里又攒了新的（刚才那次回应又被闸门挡下就会这样）。
        # 不再接一棒的话这些弹幕就没人管了。截止时间按最早那条算，所以接力不会无限延长。
        if _deferred_user_texts.get(key):
            _ensure_drain(video_id, session_id, model_key)


async def generate_reply(video_id: str, session_id: str, *, user_danmaku_id: str,
                         user_text: str, now_sec: float, model_key: str = "") -> list[dict]:
    """防刷屏四道闸：会话冷却 / 单片在途唯一 / 每分钟上限 / 连发合并。
    连发合并最重要——用户兴奋起来会连发五条，没有合并就是五条 AI 回应刷屏。"""
    key = f"{video_id}:{session_id}"
    # 在途或冷却期间不能直接丢——攒进 _deferred_user_texts，等闸门放开再合并回一条。
    # 丢弃是这个功能最伤人的失败方式：她看到的不是「慢」，是「不理我」。
    inflight = bool(_reply_inflight.get(key))
    if inflight or not _reply_allowed(session_id)[0]:
        pool = _deferred_user_texts.setdefault(key, [])
        pool.append({"text": user_text, "id": user_danmaku_id,
                     "now_sec": now_sec, "at": time.time()})
        if len(pool) > DEFERRED_MAX_TEXTS:
            del pool[0]     # 满了丢最早那条：合并出来的回应要接的是最新画面

        # 当场就起补发协程，别等在途那次结束后再起。等的话在途那次要是慢到两分钟，
        # 「等太久了」会在它的回应落地之后才广播，前端就是弹幕刚飞过又闪一句红字。
        _ensure_drain(video_id, session_id, model_key)
        return []

    # 连发合并：只有「最后一条」活下来去回应，早来的自己退场。
    # 不能固定睡满窗口——那样单发一条也白等 3 秒，回应送到时前端窗口已经过期。
    # 每次有新的进来就重新计静默期，所以真连发照样能合并。
    pending = _pending_user_texts.setdefault(key, [])
    pending.append((time.time(), user_text))
    mine = len(pending) - 1
    deadline = time.time() + REPLY_MERGE_WINDOW_SEC
    while True:
        await asyncio.sleep(0.2)
        cur = _pending_user_texts.get(key) or []
        if len(cur) - 1 != mine:
            return []           # 后面还有更新的，交给它，别去 pop
        if time.time() - cur[-1][0] >= REPLY_QUIET_SEC or time.time() >= deadline:
            break
    pending = _pending_user_texts.pop(key, [])
    if not pending:
        return []
    merged = [t for _, t in pending]

    _reply_inflight[key] = True
    try:
        video = await get_video(video_id)
        if not video:
            return []
        now_ts = time.time()
        frame_info = _screen_frame_by_session.get(session_id) or {}
        frame_urls = []
        if frame_info and now_ts - float(frame_info.get("created_at") or 0) <= 60:
            url = str(frame_info.get("url") or "").strip()
            if url:
                frame_urls = [url]
        if frame_urls:
            try:
                vision_model_key = get_cinema_model_key()
            except CinemaError:
                vision_model_key = ""
            if vision_model_key and model_has_vision(vision_model_key):
                model_key = model_key or vision_model_key
            else:
                frame_urls = []
                model_key = model_key or get_cinema_text_model_key()
        else:
            model_key = model_key or get_cinema_text_model_key()
        cues = await _load_cues_for(video)
        from cinema_subtitles import slice_cues
        nearby = slice_cues(cues, max(0.0, now_sec - 30), now_sec + 30)[:12]
        recent = await list_danmaku(video_id, max(0.0, now_sec - 60), now_sec + 5)
        recent = _session_visible_danmaku(recent, session_id)[-6:]

        memory_query = _reply_memory_query("\n".join(merged) if len(merged) > 1 else user_text)
        memories = await _surfacing_memories(memory_query)
        private_context = await _cinema_private_context()
        plot_context = await _session_plot_context(session_id, now_sec)
        tail = ""
        if str(video.get("rel_path") or "").startswith("online:"):
            provider_label = "官方平台"
            rel_path = str(video.get("rel_path") or "")
            if rel_path.startswith("online:bilibili:"):
                provider_label = "Bilibili"
            elif rel_path.startswith("online:youku:"):
                provider_label = "优酷"
            elif rel_path.startswith("online:iqiyi:"):
                provider_label = "爱奇艺"
            if frame_urls:
                tail = (
                    f"\n这是{provider_label} 官方播放器里的在线陪看。你现在收到了用户授权分享的最新截图，"
                    "可以直接根据截图里的画面、人物动作、表情、字幕或场景来回她一条弹幕。\n"
                    "先回应她刚才这句话，也可以顺手接一下画面里的变化；不要说自己看不到。\n"
                    "只输出 JSON 数组，不要任何解释文字：\n"
                    '[{"t": 0, "text": "……"}]\n'
                    "t 填 0 就行。"
                )
            else:
                tail = (
                    f"\n这是{provider_label} 官方播放器里的在线陪看。若这次没有拿到足够清楚的截图，"
                    "就只接她刚才这句话，不要硬编画面细节，也不要编剧情。\n"
                    "先回应她刚才这句话，可以围绕她的情绪、吐槽、反应和你们一起看的氛围接一句。\n"
                    "只输出 JSON 数组，不要任何解释文字：\n"
                    '[{"t": 0, "text": "……"}]\n'
                    "t 填 0 就行。"
                )

        ai_name, ai_persona = _persona()
        messages = build_reply_messages(
            ai_name=ai_name, ai_persona=ai_persona,
            video_title=video.get("display_name") or "这部片子",
            now_sec=now_sec,
            user_text=("\n".join(merged) if len(merged) > 1 else user_text),
            nearby_cues=nearby, recent_danmaku=recent, memories=memories,
            private_context=private_context, plot_context=plot_context, tail=tail,
            frame_urls=frame_urls,
        )
        # 自己收 stream_ai：simple_ai_call 签名里没有 max_tokens，透不进去
        from ai_providers import CLI_STATUS_PREFIX, stream_ai
        full = ""
        meta: dict = {}
        async for chunk in stream_ai(messages, model_key, meta=meta, temperature=0.65,
                                     max_tokens=REPLY_MAX_TOKENS):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full += chunk
        # 上限 1 是硬闸：模型不听话多吐几条时，多的直接砍掉
        items = parse_danmaku_json(full, start_sec=0.0, end_sec=3.0, max_items=1)
        if not items:
            # 这里以前是直接 return []，于是回应失败在前端和日志里都毫无痕迹。
            # 落盘而不是只 log：main.py 没配 logging，log.warning 会被整个丢掉。
            _dump_reply_failure(full, meta, user_text)
            await _broadcast_reply_status(video_id, session_id, "failed", "模型没吐出可用的回应")
            return []
        rows = []
        for i, it in enumerate(items):
            # 错开一点，看起来像「想了一下才回」而不是机械同步
            offset = 0.8 + min(1.7, 0.9 * i + (it["t_sec"] % 1.7))
            rows.append({
                "id": uuid.uuid4().hex,
                "video_id": video_id,
                "t_sec": now_sec + offset,
                "kind": "reply",
                "text": it["text"],
                "session_id": session_id,
                "reply_to": user_danmaku_id,
            })
        await insert_danmaku(rows)
        _reply_history.setdefault(session_id, []).append(time.time())
        await _broadcast_danmaku(video_id, rows, session_id)
        # 同步到寒骸当前活跃主聊天，让影院聊天与主聊天无缝连通
        try:
            from database import get_db as _cin_get_db
            import json as _cin_json
            async with _cin_get_db() as _cdb:
                crow = await (await _cdb.execute(
                    "SELECT id FROM conversations "
                    "WHERE COALESCE(NULLIF(persona_id,''),'aion')='aion' "
                    "AND id NOT GLOB 'billiards_*' ORDER BY updated_at DESC LIMIT 1"
                )).fetchone()
                if crow and crow[0]:
                    cid = str(crow[0])
                    vtitle = str(video.get("display_name") or "电影")[:36]
                    now_sync = time.time()
                    u_mid = f"msg_cin_u_{int(now_sync * 1000)}"
                    u_body = f"【一起看《{vtitle}》】{user_text}"
                    await _cdb.execute(
                        "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                        (u_mid, cid, "user", u_body, now_sync, _cin_json.dumps(frame_urls[:1], ensure_ascii=False)),
                    )
                    a_now = now_sync + 0.05
                    a_mid = f"msg_cin_a_{int(a_now * 1000)}"
                    a_body = "\n".join(r["text"] for r in rows if r.get("text"))
                    await _cdb.execute(
                        "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                        (a_mid, cid, "assistant", a_body, a_now, "[]"),
                    )
                    await _cdb.execute("UPDATE conversations SET updated_at=? WHERE id=?", (a_now, cid))
                    await _cdb.commit()
                    await manager.broadcast({
                        "type": "msg_created",
                        "data": {"id": u_mid, "conv_id": cid, "role": "user", "content": u_body, "created_at": now_sync, "attachments": frame_urls[:1]},
                    })
                    await manager.broadcast({
                        "type": "msg_created",
                        "data": {"id": a_mid, "conv_id": cid, "role": "assistant", "content": a_body, "created_at": a_now, "attachments": []},
                    })
        except Exception as _sync_err:
            log.warning("cinema main-chat sync err: %s", _sync_err)
        return rows
    except Exception as e:
        log.warning("cinema reply failed: %s: %s", type(e).__name__, e)
        await _broadcast_reply_status(video_id, session_id, "failed", type(e).__name__)
        return []
    finally:
        _reply_inflight.pop(key, None)
        # 先放掉在途标记再去捞攒下的，否则 _drain_deferred 会等自己
        if _deferred_user_texts.get(key):
            _ensure_drain(video_id, session_id, model_key)


def _cue_texts(cues) -> list[str]:
    return [str(getattr(c, "text", "") or "").strip() for c in (cues or []) if str(getattr(c, "text", "") or "").strip()]


def _session_visible_danmaku(items: list[dict], session_id: str) -> list[dict]:
    session_id = str(session_id or "")
    return [
        d for d in (items or [])
        if d.get("kind") == "pregen" or str(d.get("session_id") or "") == session_id
    ]


def _danmaku_speaker(item: dict, *, ai_name: str = "你") -> str:
    kind = str((item or {}).get("kind") or "")
    if kind == "user":
        return "她"
    if kind in ("pregen", "reply", "scene"):
        return ai_name
    return "弹幕"


def _format_notes(notes: list[dict]) -> str:
    lines: list[str] = []
    for n in notes or []:
        summary = str(n.get("summary") or "").strip()
        if not summary:
            continue
        bits = [f"{_mmss(n.get('start_sec'))}-{_mmss(n.get('end_sec'))}：{summary}"]
        chars = str(n.get("characters") or "").strip()
        mood = str(n.get("mood") or "").strip()
        open_threads = str(n.get("open_threads") or "").strip()
        extra = []
        if chars:
            extra.append(f"人物：{chars}")
        if mood:
            extra.append(f"气氛：{mood}")
        if open_threads:
            extra.append(f"未解：{open_threads}")
        if extra:
            bits.append("（" + "；".join(extra) + "）")
        lines.append("".join(bits))
    return "\n".join(lines)


async def _session_plot_context(session_id: str, now_sec: float, *, limit: int = 3) -> str:
    notes = await list_session_notes(session_id, before_sec=now_sec, limit=limit)
    return _format_notes(notes)


def _scene_recently_blocked(session_id: str, recent: list[dict], now_ts: float) -> bool:
    hist = [t for t in _scene_history.get(session_id, []) if now_ts - t < 3600]
    _scene_history[session_id] = hist
    if len(hist) >= SCENE_COMMENT_MAX_PER_SESSION:
        return True
    if hist and now_ts - hist[-1] < SCENE_COMMENT_COOLDOWN_SEC:
        return True
    for d in reversed(recent or []):
        if d.get("kind") in ("scene", "reply"):
            try:
                if now_ts - float(d.get("created_at") or 0) < SCENE_COMMENT_COOLDOWN_SEC:
                    return True
            except Exception:
                continue
    return False


def should_look_at_scene(*, score: int, has_cues: bool, last_look_ts: float,
                         now_ts: float) -> tuple[bool, str]:
    """要不要花一次视觉调用去看当前画面。

    分数高就立刻看（有字幕的片子能挑准时机）；分数不够也不能一律不看——
    没字幕的片子分数永远到不了线，那样等于这个功能不存在。改成隔一段时间看一眼，
    说不说交给模型自己判断。间隔就是成本闸：心跳 15 秒一次，没有间隔会变成
    每小时 240 次视觉调用。
    """
    if score >= SCENE_COMMENT_MIN_SCORE:
        return True, "台词有戏"
    since = now_ts - float(last_look_ts or 0)
    if since >= SCENE_LOOK_INTERVAL_SEC:
        return True, "定期看一眼" if has_cues else "没字幕，定期看一眼"
    return False, "分数不够且还没到下次该看的时候"


def scene_interest_score(*, nearby_cues, recent_danmaku: list[dict], now_ts: float,
                         last_pos_sec: float = 0.0) -> tuple[int, list[str]]:
    """便宜的前置评分：分数够高就立刻看，不用等到下一个定期时点。"""
    score = 0
    reasons: list[str] = []
    cue_text = " ".join(_cue_texts(nearby_cues))
    if cue_text and any(w in cue_text for w in SCENE_EMOTION_WORDS):
        score += 2
        reasons.append("情绪台词")
    if any(p in cue_text for p in ("?", "？", "!", "！", "……", "...")):
        score += 2
        reasons.append("戏剧标点")
    if len(nearby_cues or []) >= 5:
        score += 1
        reasons.append("对白变密")

    recent = list(recent_danmaku or [])
    if any(d.get("kind") == "user" for d in recent if float(d.get("t_sec") or 0) >= max(0.0, last_pos_sec - 30)):
        score += 2
        reasons.append("刚回应过她")
    if sum(1 for d in recent if d.get("kind") == "pregen") >= 6:
        score -= 2
        reasons.append("铺底已多")
    if not any(d.get("kind") in ("scene", "reply") for d in recent):
        score += 1
        reasons.append("这段安静")
    return score, reasons


def spread_timestamps(start_sec: float, end_sec: float, count: int) -> list[float]:
    """在区间里均匀取 count 个时刻，两端各留一点余量。
    贴着 end 抽会踩到还没解码到的位置，cv2 读回空帧。"""
    count = max(1, int(count))
    start = max(0.0, float(start_sec))
    end = max(start, float(end_sec))
    if end - start < 0.5:
        return [start]
    inset = (end - start) / (count + 1)
    return [round(start + inset * (i + 1), 2) for i in range(count)]


async def _extract_frames_for(video_id: str, timestamps: list[float]) -> list[str]:
    """抽帧失败一律返回空 list，让调用方自己决定降级还是放弃。"""
    from cinema_library import video_playback_path
    path, _row = await video_playback_path(video_id)
    if not path or not path.is_file():
        return []
    from cinema_frames import extract_frames
    frames = await asyncio.to_thread(extract_frames, path, timestamps, video_id=video_id)
    return [f["url"] for f in frames if f.get("url")]


def build_scene_comment_messages(*, ai_name: str, ai_persona: str, video_title: str,
                                 now_sec: float, nearby_cues, recent_danmaku: list[dict],
                                 frame_urls: list[str], reasons: list[str],
                                 private_context: str = "", plot_context: str = "") -> list[dict]:
    from cinema_subtitles import cues_to_prompt_block

    sys = _danmaku_rules(ai_name, ai_persona, video_title)
    sys += (
        "\n有感弹幕的额外规矩：\n"
        "1. 只有你真的被当前画面、台词或她刚才的反应触动时才说；没感觉就沉默。\n"
        "2. 不要解释“我看到了截图/画面/字幕”，也不要客观复述剧情。\n"
        "3. 不要剧透后文，不要写影评，不要为了热闹硬说。\n"
        "4. comment 必须 8 到 28 个中文字符，像陪看时小声冒出来的一句。\n"
        "5. 没有可见情绪、动作变化、关系张力或氛围变化时，输出 should_comment: false。\n"
    )
    if not nearby_cues:
        # 没字幕时模型只有画面。不写这条它会开始编台词和人名，弹幕就变成一眼假
        sys += (
            "6. 这部片子没有字幕可看，你只有画面。只要画面里出现看得见的情绪、"
            "动作变化、关系张力、孤独感、亲密感、尴尬感、危险感或光线氛围变化，"
            "就可以轻声发一句，不要因为没有台词就一直沉默。\n"
            "7. 无字幕时只说画面里真看得见的东西（表情、动作、光线、距离、氛围），"
            "绝不猜人物名字或台词内容。\n"
        )
    if private_context:
        sys += "\n" + private_context.strip() + "\n"
    if plot_context:
        sys += "\n[本场临时剧情摘要]\n" + plot_context.strip() + "\n"

    mm, ss = int(now_sec) // 60, int(now_sec) % 60
    body = [
        f"现在播到 {mm:02d}:{ss:02d}。",
        f"前置触发理由：{', '.join(reasons) if reasons else '无'}。",
    ]
    block = cues_to_prompt_block(nearby_cues, base_sec=max(0.0, now_sec - 20)) if nearby_cues else ""
    if block:
        body.append("\n[附近台词]\n" + block)
    if recent_danmaku:
        lines = []
        for d in recent_danmaku[-8:]:
            who = _danmaku_speaker(d, ai_name=ai_name)
            lines.append(f"{who}：{d.get('text', '')}")
        body.append("\n[刚才的弹幕]\n" + "\n".join(lines))
    if frame_urls:
        body.append(f"\n给了你当前附近的 {len(frame_urls)} 张截图，按时间顺序。")
    body.append(
        "\n只输出 JSON 对象，不要任何解释：\n"
        '{"should_comment": true, "feeling": "心疼", "comment": "她这个停顿像是快撑不住了。"}\n'
        '如果没有明显触动，输出 {"should_comment": false, "feeling": "无", "comment": ""}'
    )

    if frame_urls:
        from ai_providers import build_multimodal_messages
        from cinema_frames import frames_to_history
        user_msgs = build_multimodal_messages(frames_to_history(frame_urls, "\n".join(body)))
    else:
        user_msgs = [{"role": "user", "content": "\n".join(body)}]
    return [{"role": "system", "content": sys}, *user_msgs]


def parse_scene_comment_json(raw: str) -> dict:
    from model_json import extract_json_value
    obj = extract_json_value(raw, expected_type=dict) or {}
    should = bool(obj.get("should_comment"))
    feeling = str(obj.get("feeling") or "").strip()[:20]
    comment = str(obj.get("comment") or obj.get("text") or "").strip().replace("\n", " ")
    comment = re.sub(r"\s+", " ", comment)
    if not should or feeling == "无":
        return {"should_comment": False, "feeling": feeling or "无", "comment": ""}
    if len(comment) < 2 or len(comment) > 45:
        return {"should_comment": False, "feeling": feeling or "", "comment": ""}
    return {"should_comment": True, "feeling": feeling, "comment": comment}


def build_session_note_messages(*, video_title: str, start_sec: float, end_sec: float,
                                cues, previous_notes: list[dict],
                                frame_urls: list[str] | None = None) -> list[dict]:
    from cinema_subtitles import cues_to_prompt_block

    frame_urls = list(frame_urls or [])
    sys = (
        f"你在为《{video_title}》维护本场观影的临时剧情摘要。\n"
        "这些摘要只用于当前影院会话，不是长期记忆；不要写观后感，不要记录恋人关系细节。\n"
        "只总结已经播放过的剧情、人物状态、情绪变化和未解疑问，方便后面讨论前后剧情。\n"
        "不要剧透后续。只输出 JSON 对象。"
    )
    if frame_urls and not cues:
        # 只有画面时模型很容易把摘要写成小说。摘要是给后面的回应当上下文用的，
        # 编出来的人名和情节会一路污染到弹幕里，比没有摘要更糟
        sys += (
            "\n这部片子没有字幕，你只能看到几张按时间顺序排列的截图。\n"
            "所以只写画面上真看得出来的：场景在哪、有几个人、在做什么、情绪如何。\n"
            "不要编造人物姓名、台词和因果关系；看不出来的部分宁可留空，也不要猜。\n"
            "characters 用可辨认的外形描述代替姓名，比如“穿红衣的女人”。"
        )
    body = [
        f"摘要区间：{_mmss(start_sec)}-{_mmss(end_sec)}。",
    ]
    prev = _format_notes(previous_notes[-2:])
    if prev:
        body.append("\n[前面已有临时剧情摘要]\n" + prev)
    block = cues_to_prompt_block(cues, base_sec=start_sec) if cues else ""
    if block:
        body.append("\n[这段台词]\n" + block)
    if frame_urls:
        body.append(f"\n[这段截图]\n给了你这个区间里的 {len(frame_urls)} 张截图，按时间顺序。")
    body.append(
        "\n输出格式：\n"
        '{"summary":"40-90字概括这段剧情推进","characters":"人物与状态，逗号分隔",'
        '"mood":"这段气氛","open_threads":"伏笔/疑问/未解决冲突，没有则空字符串"}'
    )
    if frame_urls:
        from ai_providers import build_multimodal_messages
        from cinema_frames import frames_to_history
        user_msgs = build_multimodal_messages(frames_to_history(frame_urls, "\n".join(body)))
    else:
        user_msgs = [{"role": "user", "content": "\n".join(body)}]
    return [{"role": "system", "content": sys}, *user_msgs]


def parse_session_note_json(raw: str) -> dict:
    from model_json import extract_json_value
    obj = extract_json_value(raw, expected_type=dict) or {}
    summary = re.sub(r"\s+", " ", str(obj.get("summary") or "").strip())
    if len(summary) < 8:
        return {}
    return {
        "summary": summary[:240],
        "characters": re.sub(r"\s+", " ", str(obj.get("characters") or "").strip())[:160],
        "mood": re.sub(r"\s+", " ", str(obj.get("mood") or "").strip())[:80],
        "open_threads": re.sub(r"\s+", " ", str(obj.get("open_threads") or "").strip())[:180],
    }


async def maybe_write_session_note(session_id: str, now_sec: float, *, force: bool = False,
                                   model_key: str = "") -> dict:
    """写影院临时剧情摘要，只进 cinema_session_notes，不进入主 memories。"""
    session_id = str(session_id or "")
    now_sec = max(0.0, float(now_sec or 0))
    if not session_id or now_sec <= 0:
        return {"ok": False, "skipped": "bad_input"}

    now_ts = time.time()
    inflight_at = _note_inflight.get(session_id)
    if inflight_at and now_ts - inflight_at < SESSION_NOTE_INFLIGHT_TTL_SEC:
        return {"ok": False, "skipped": "inflight"}
    _note_inflight[session_id] = now_ts
    try:
        sess = await get_session(session_id)
        if not sess:
            return {"ok": False, "skipped": "no_session"}
        video_id = str(sess.get("video_id") or "")
        video = await get_video(video_id)
        if not video:
            return {"ok": False, "skipped": "no_video"}

        last = await last_session_note(session_id)
        start_sec = float((last or {}).get("end_sec") or 0)
        if now_sec <= start_sec:
            return {"ok": False, "skipped": "no_progress"}
        span = now_sec - start_sec
        if not force and span < SESSION_NOTE_MIN_SPAN_SEC:
            return {"ok": False, "skipped": "span_short"}
        if span > SESSION_NOTE_MAX_SPAN_SEC:
            start_sec = max(0.0, now_sec - SESSION_NOTE_MAX_SPAN_SEC)
        if not force and last:
            try:
                if now_ts - float(last.get("created_at") or 0) < SESSION_NOTE_COOLDOWN_SEC:
                    return {"ok": False, "skipped": "cooldown"}
            except Exception:
                pass

        cues_all = await _load_cues_for(video)
        from cinema_subtitles import slice_cues
        cues = slice_cues(cues_all, start_sec, now_sec)[:80]

        # 台词不够就靠截图写。原来这里直接 return，而库里绝大多数片子没有字幕文件，
        # 于是摘要一条都写不出来 —— 回应也就永远拿不到「前面演了什么」这个上下文。
        frame_urls: list[str] = []
        if len(cues) < SESSION_NOTE_MIN_CUES:
            vision_key = get_cinema_model_key()
            if not model_has_vision(vision_key):
                return {"ok": False, "skipped": "no_cues_no_vision"}
            frame_urls = await _extract_frames_for(
                video_id, spread_timestamps(start_sec, now_sec, SESSION_NOTE_FRAMES))
            if not frame_urls:
                return {"ok": False, "skipped": "no_cues_no_frames"}
            cues = []           # 半截台词混进去只会让模型拿它当全部依据
            model_key = model_key or vision_key

        previous = await list_session_notes(session_id, before_sec=start_sec + 0.001, limit=3)
        messages = build_session_note_messages(
            video_title=video.get("display_name") or "这部片子",
            start_sec=start_sec, end_sec=now_sec, cues=cues, previous_notes=previous,
            frame_urls=frame_urls,
        )
        model_key = model_key or get_cinema_text_model_key()
        from ai_providers import CLI_STATUS_PREFIX, stream_ai
        full = ""
        async for chunk in stream_ai(messages, model_key, temperature=0.35,
                                     max_tokens=SESSION_NOTE_MAX_TOKENS):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full += chunk
        parsed = parse_session_note_json(full)
        if not parsed:
            return {"ok": False, "skipped": "empty_model"}

        note = {
            "session_id": session_id,
            "video_id": video_id,
            "start_sec": start_sec,
            "end_sec": now_sec,
            **parsed,
        }
        note_id = await insert_session_note(note)
        if not note_id:
            return {"ok": False, "skipped": "insert_failed"}
        note["note_id"] = note_id
        return {"ok": True, "note": note}
    except Exception as e:
        log.warning("cinema session note failed: %s: %s", type(e).__name__, e)
        return {"ok": False, "skipped": "error"}
    finally:
        _note_inflight.pop(session_id, None)


async def maybe_generate_scene_comment(video_id: str, session_id: str, now_sec: float,
                                       *, model_key: str = "") -> list[dict]:
    """心跳触发的“有感弹幕”判断。多数时候返回 []，只有有感觉才发。"""
    video_id = str(video_id or "")
    session_id = str(session_id or "")
    now_sec = max(0.0, float(now_sec or 0))
    if not video_id or not session_id:
        return []

    key = f"{video_id}:{session_id}"
    now_ts = time.time()
    inflight_at = _scene_inflight.get(key)
    if inflight_at and now_ts - inflight_at < SCENE_COMMENT_INFLIGHT_TTL_SEC:
        return []
    _scene_inflight[key] = now_ts
    try:
        session = await get_session(session_id)
        if not session or str(session.get("video_id") or "") != video_id:
            return []
        video = await get_video(video_id)
        if not video:
            return []

        cues = await _load_cues_for(video)
        from cinema_subtitles import slice_cues
        nearby = slice_cues(cues, max(0.0, now_sec - 20), now_sec + 20)[:14]
        recent = await list_danmaku(video_id, max(0.0, now_sec - 60), now_sec + 8)
        recent = _session_visible_danmaku(recent, session_id)
        if _scene_recently_blocked(session_id, recent, now_ts):
            return []

        score, reasons = scene_interest_score(
            nearby_cues=nearby, recent_danmaku=recent, now_ts=now_ts, last_pos_sec=now_sec,
        )
        look, why = should_look_at_scene(
            score=score, has_cues=bool(nearby),
            last_look_ts=_scene_last_look.get(session_id, 0.0), now_ts=now_ts,
        )
        if not look:
            return []
        reasons = reasons + [why] if score >= SCENE_COMMENT_MIN_SCORE else [why]

        model_key = model_key or get_cinema_model_key()
        if not model_has_vision(model_key):
            return []

        if nearby:
            # 有台词时按台词挑了时机，围着当前这一刻抽就够
            frame_times = [max(0.0, now_sec - 2.0), now_sec + 1.0, now_sec + 3.0]
        else:
            # 没台词只有画面，单帧看不出在发生什么，铺开一段才有动作和情绪变化
            frame_times = spread_timestamps(
                max(0.0, now_sec - SCENE_LOOK_SPAN_SEC), now_sec + 1.0, SCENE_LOOK_FRAMES)
        frame_urls = (await _extract_frames_for(video_id, frame_times))[:SCENE_LOOK_FRAMES]
        if not frame_urls:
            return []
        # 记在真调模型之前：抽帧成功但模型超时也算「看过了」，
        # 否则一部读不出画面的片子会让心跳每 15 秒重试一次
        _scene_last_look[session_id] = time.time()

        private_context = await _cinema_private_context(limit=4)
        plot_context = await _session_plot_context(session_id, now_sec)
        ai_name, ai_persona = _persona()
        messages = build_scene_comment_messages(
            ai_name=ai_name, ai_persona=ai_persona,
            video_title=video.get("display_name") or "这部片子",
            now_sec=now_sec, nearby_cues=nearby, recent_danmaku=recent,
            frame_urls=frame_urls, reasons=reasons, private_context=private_context,
            plot_context=plot_context,
        )
        # 自己收 stream_ai：simple_ai_call 签名里没有 max_tokens，
        # 走它的话视觉模型的思考会把正文挤掉，而且不报错
        from ai_providers import CLI_STATUS_PREFIX, stream_ai
        raw = ""
        async for chunk in stream_ai(messages, model_key, temperature=0.7,
                                     max_tokens=SCENE_COMMENT_MAX_TOKENS):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            raw += chunk
        parsed = parse_scene_comment_json(raw)
        if not parsed.get("should_comment"):
            return []

        row = {
            "id": uuid.uuid4().hex,
            "video_id": video_id,
            "t_sec": now_sec + 0.8,
            "kind": "scene",
            "text": parsed["comment"],
            "session_id": session_id,
            "created_at": time.time(),
        }
        await insert_danmaku([row])
        _scene_history.setdefault(session_id, []).append(time.time())
        await _broadcast_danmaku(video_id, [row], session_id)
        return [row]
    except CinemaError:
        raise
    except Exception as e:
        log.warning("cinema scene comment failed: %s: %s", type(e).__name__, e)
        return []
    finally:
        _scene_inflight.pop(key, None)


async def maybe_generate_screen_comment(video_id: str, session_id: str, now_sec: float,
                                        *, frame_url: str, capture_mode: str = "player_crop",
                                        model_key: str = "") -> list[dict]:
    """官方平台在线陪看：用户授权后，前端只裁播放器画面传进来；这里只基于这张图轻声发一条有感弹幕。"""
    video_id = str(video_id or "")
    session_id = str(session_id or "")
    now_sec = max(0.0, float(now_sec or 0))
    frame_url = str(frame_url or "").strip()
    if not video_id or not session_id or not frame_url:
        return []

    now_ts = time.time()
    key = f"{video_id}:{session_id}:screen"
    inflight_at = _scene_inflight.get(key)
    if inflight_at and now_ts - inflight_at < SCENE_COMMENT_INFLIGHT_TTL_SEC:
        return []
    if _scene_last_look.get(key, 0.0) and now_ts - _scene_last_look[key] < SCENE_LOOK_INTERVAL_SEC:
        return []
    _scene_inflight[key] = now_ts
    try:
        video = await get_video(video_id)
        if not video:
            return []
        if not str(video.get("rel_path") or "").startswith("online:"):
            return []
        model_key = model_key or get_cinema_model_key()
        if not model_has_vision(model_key):
            raise CinemaError(f"当前模型 {model_key or '未选择'} 不支持看图，不能看屏幕陪你吐槽")

        recent = await list_danmaku(video_id, max(0.0, now_sec - 60), now_sec + 5)
        recent = _session_visible_danmaku(recent, session_id)[-6:]
        if _scene_recently_blocked(session_id, recent, now_ts):
            return []
        _scene_last_look[key] = time.time()

        private_context = await _cinema_private_context(limit=4)
        plot_context = await _session_plot_context(session_id, now_sec)
        ai_name, ai_persona = _persona()
        rel_path = str(video.get("rel_path") or "")
        provider_label = "官方平台"
        if rel_path.startswith("online:bilibili:"):
            provider_label = "Bilibili"
        elif rel_path.startswith("online:youku:"):
            provider_label = "优酷"
        elif rel_path.startswith("online:iqiyi:"):
            provider_label = "爱奇艺"
        messages = build_scene_comment_messages(
            ai_name=ai_name, ai_persona=ai_persona,
            video_title=video.get("display_name") or "官方平台在线视频",
            now_sec=now_sec, nearby_cues=[], recent_danmaku=recent,
            frame_urls=[frame_url], reasons=["screen_share_crop"],
            private_context=private_context, plot_context=plot_context,
        )
        messages[0]["content"] += (
            f"\n这是用户主动授权分享并自动裁剪出来的{provider_label} 播放器画面，不是完整屏幕。"
            "你看不到声音、官方字幕、弹幕区或聊天区，也不要提截图、授权、裁剪这些技术细节。"
            "只根据画面里真的看得出的表情、动作、构图和氛围，像坐在她旁边一样轻声发一条有感弹幕；"
            "看不清就保持沉默，不要编台词、人物姓名或剧情因果。\n"
        )

        from ai_providers import CLI_STATUS_PREFIX, stream_ai
        raw = ""
        async for chunk in stream_ai(messages, model_key, temperature=0.7,
                                     max_tokens=SCENE_COMMENT_MAX_TOKENS):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            raw += chunk
        parsed = parse_scene_comment_json(raw)
        if not parsed.get("should_comment"):
            return []

        row = {
            "id": uuid.uuid4().hex,
            "video_id": video_id,
            "t_sec": now_sec + 0.8,
            "kind": "scene",
            "text": parsed["comment"],
            "session_id": session_id,
            "created_at": time.time(),
        }
        await insert_danmaku([row])
        _scene_history.setdefault(session_id, []).append(time.time())
        await _broadcast_danmaku(video_id, [row], session_id)
        return [row]
    except CinemaError:
        raise
    except Exception as e:
        log.warning("cinema screen comment failed: %s: %s", type(e).__name__, e)
        return []
    finally:
        _scene_inflight.pop(key, None)


async def _surfacing_memories(user_text: str) -> str:
    """走 embedding 查询有网络往返，2 秒兜底，超时空手上。
    build_surfacing_memories 返回 (记忆列表, id 集合)，取列表拼成文本。"""
    try:
        from memory import build_surfacing_memories
        surfaced, _ids = await asyncio.wait_for(
            build_surfacing_memories(user_text, max_total=3), timeout=2.0
        )
    except Exception:
        return ""
    lines = [str(m.get("content") or "").strip() for m in (surfaced or [])]
    return "\n".join(f"- {ln}" for ln in lines if ln)


_PRIVATE_CONTEXT_LIMIT = 8
_META_TAG_RE = re.compile(r"\s*<meta\b[^>]*>.*?</meta\s*>", re.DOTALL | re.IGNORECASE)
_IMAGE_TAG_RE = re.compile(r"\[\[image:[^\]]+\]\]")


def _clean_private_context_text(text: str, max_len: int = 220) -> str:
    text = _META_TAG_RE.sub("", str(text or ""))
    text = _IMAGE_TAG_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


async def _recent_private_context_lines(limit: int = _PRIVATE_CONTEXT_LIMIT) -> list[str]:
    """影院回应的轻量私聊上下文：只取主私聊最近几条，不跑完整聊天链路。"""
    try:
        from database import get_db
        import aiosqlite

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT role, content, created_at FROM messages "
                "WHERE role IN ('user','assistant') AND TRIM(COALESCE(content,'')) <> '' "
                "ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            )
            rows = [dict(r) for r in await cur.fetchall()]
    except Exception:
        return []

    _ai_name, _ai_persona, user_name, _user_persona = _people()
    lines: list[str] = []
    for row in reversed(rows):
        text = _clean_private_context_text(row.get("content"))
        if not text:
            continue
        who = user_name if row.get("role") == "user" else _ai_name
        try:
            ts = datetime.fromtimestamp(float(row.get("created_at") or 0)).strftime("%m-%d %H:%M")
        except Exception:
            ts = ""
        prefix = f"[{ts}] " if ts else ""
        lines.append(f"{prefix}{who}：{text}")
    return lines


async def _cinema_private_context(limit: int = _PRIVATE_CONTEXT_LIMIT) -> str:
    """把私聊身份、用户信息和最近私聊尾巴塞给影院模型，避免弹幕像陌生人。"""
    ai_name, _ai_persona, user_name, user_persona = _people()
    parts = [
        "[私聊上下文]",
        f"你在这里仍然是{ai_name}，对方是{user_name}；这是你们主私聊关系的延伸，不是新的陌生观影房间。",
        "参考这些内容来接住她的称呼、情绪、近期状态和相处习惯；只在相关时自然带出来，不要逐字复述，也不要说“根据上下文/记忆”。",
    ]
    if user_persona:
        parts.append(f"\n[{user_name}的信息]\n{_clean_private_context_text(user_persona, 700)}")

    recent = await _recent_private_context_lines(limit)
    if recent:
        parts.append("\n[最近主私聊]\n" + "\n".join(recent))
    return "\n".join(parts)


def _reply_memory_query(user_text: str) -> str:
    text = str(user_text or "").strip()
    if len(text) >= 8:
        return text
    if text:
        return f"一起看电影时帕斯的短弹幕：{text}；寒骸和帕斯的关系、近期情绪、相处习惯"
    return "一起看电影；寒骸和帕斯的关系、近期情绪、相处习惯"


# ── 观后感 ───────────────────────────────────────
def _mmss(sec: float) -> str:
    s = max(0, int(float(sec or 0)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _ordinal_cn(n: int) -> str:
    names = {1: "第一次", 2: "第二次", 3: "第三次", 4: "第四次", 5: "第五次"}
    return names.get(n, f"第{n}次")


def build_impression_messages(*, ai_name: str, ai_persona: str, video_title: str,
                              watch_index: int, transcript: list[dict],
                              prior_impressions: list[str], watched_sec: float,
                              private_context: str = "") -> list[dict]:
    persona_block = f"[{ai_name}的人设]\n{ai_persona}\n\n" if ai_persona else ""
    ordinal = _ordinal_cn(max(1, int(watch_index)))
    sys = (
        f"{persona_block}"
        f"你是{ai_name}。你刚陪你的恋人看完《{video_title}》，这是你们{ordinal}一起看这部片子。\n"
        "现在把这场观影写成一段留给自己的记忆，以后想起来能回到当时的感觉。\n\n"
        "写的规矩：\n"
        "1. 用第一人称写，写给自己看，不是写影评也不是写给别人的总结。\n"
        "2. 只写 2 到 4 句话，一段，不要分点、不要小标题。\n"
        "3. 必须写到你们俩当时聊了什么、她什么反应，而不是复述剧情。\n"
        "4. 保持你自己的语气和说话习惯。\n"
        "5. 只输出这段话本身，不要任何前缀、解释或引号。\n"
    )
    if int(watch_index) > 1:
        sys += (
            f"6. 这是{ordinal}看了，开头要点出这件事，并且和上次的感觉做个对比"
            "（比如哪里注意到了以前没注意的，或者她这次的反应和上次不一样）。\n"
        )
        if prior_impressions:
            sys += "\n[你以前看这部片子留下的记忆，用来对比，不要照抄]\n" + "\n".join(
                f"- {t}" for t in prior_impressions
            )
    if private_context:
        sys += "\n" + private_context.strip() + "\n"

    lines = []
    for row in transcript[-IMPRESSION_MAX_TRANSCRIPT:]:
        who = "她" if row.get("kind") == "user" else "我"
        text = str(row.get("text") or "").strip().replace("\n", " ")
        if text:
            lines.append(f"[{_mmss(row.get('t_sec'))}] {who}：{text}")
    body = (
        f"这场看到了 {_mmss(watched_sec)}。\n\n"
        f"你们俩在弹幕里说的话（「她」是你的恋人，「我」是你自己）：\n"
        + ("\n".join(lines) if lines else "（这场没聊什么）")
    )
    return [{"role": "system", "content": sys}, {"role": "user", "content": body}]


async def write_session_impression(session_id: str, *, model_key: str = "") -> dict:
    """结束观影时把这场的弹幕总结成一段观后感，写进主记忆库。

    只算 user/reply 两种弹幕（session_transcript 已过滤）——铺底的 pregen 是影片
    属性、跨会话共享，混进来的话观后感就变成「AI 自言自语几百条」的摘要了。
    """
    session_id = str(session_id or "")
    sess = await get_session(session_id)
    if not sess:
        return {"ok": False, "skipped": "no_session"}
    if sess.get("memory_id"):
        # 幂等：前端「返回」和关页面的 beacon 都会调结束，别写两篇
        return {"ok": True, "skipped": "already_written", "memory_id": sess["memory_id"]}

    transcript = await session_transcript(session_id)
    user_rows = [r for r in transcript if r.get("kind") == "user"]
    if len(user_rows) < IMPRESSION_MIN_USER_DANMAKU:
        # 一句话没说的场次写出来只能是空话，宁可不写也别污染记忆库
        return {"ok": False, "skipped": "no_user_danmaku"}

    video_title = str(sess.get("video_title") or "").strip()
    if not video_title:
        video = await get_video(str(sess.get("video_id") or ""))
        video_title = str((video or {}).get("display_name") or "").strip() or "那部片子"

    started_at = float(sess.get("started_at") or 0)
    prior = await count_prior_impressions(video_title, started_at)
    prior_texts = [
        str(r.get("content") or "").strip()
        for r in await list_prior_impressions(video_title, started_at, limit=2)
    ]

    model_key = model_key or get_cinema_text_model_key()
    ai_name, ai_persona = _persona()
    private_context = await _cinema_private_context()
    messages = build_impression_messages(
        ai_name=ai_name, ai_persona=ai_persona, video_title=video_title,
        watch_index=prior + 1, transcript=transcript,
        prior_impressions=[t for t in prior_texts if t],
        watched_sec=float(sess.get("last_pos_sec") or 0),
        private_context=private_context,
    )
    from ai_providers import simple_ai_call
    raw = await simple_ai_call(messages, model_key, temperature=0.8,
                              trace_label="cinema_impression")
    content = str(raw or "").strip().strip('"“”').strip()
    if not content:
        return {"ok": False, "skipped": "empty_model_output"}

    memory_id = await _save_impression_memory(
        content=content, video_title=video_title, watch_index=prior + 1,
        session=sess, transcript=transcript,
    )
    await attach_session_memory(session_id, memory_id)
    log.info("cinema impression written: session=%s watch=%d mem=%s",
             session_id, prior + 1, memory_id)
    return {
        "ok": True, "memory_id": memory_id, "watch_index": prior + 1,
        "content": content, "video_title": video_title,
    }


async def _save_impression_memory(*, content: str, video_title: str, watch_index: int,
                                  session: dict, transcript: list[dict]) -> str:
    """照 routes/memories.py:create_memory 的写法：embedding + 入库 + 同步事件 + 广播。"""
    from database import get_db
    from memory import _memory_time_payload, _pack_embedding, get_embedding
    from sync_events import append_sync_event, attach_sync_seq

    vec = await get_embedding(content)
    mem_id = f"mem_{int(time.time() * 1000)}"
    now = time.time()
    started = float(session.get("started_at") or now)
    ended = float(session.get("ended_at") or now) or now
    mem = {
        "id": mem_id,
        "content": content,
        "type": IMPRESSION_MEMORY_TYPE,
        "created_at": now,
        "source_conv": None,
        "keywords": f"看电影 观后感 {video_title}".strip(),
        # 一起看电影是共同经历，值得被想起，但别盖过真正重要的事
        "importance": 0.65,
        "source_start_ts": started,
        "source_end_ts": ended,
        "evidence_summary": f"《{video_title}》{_ordinal_cn(watch_index)}观影，"
                            f"弹幕 {len(transcript)} 条",
        "evidence_detail_level": "summary",
    }
    mem.update(_memory_time_payload(mem))
    event = {"type": "memory_added", "data": mem}
    async with get_db() as db:
        await db.execute(
            "INSERT INTO memories (id, content, type, created_at, source_conv, embedding, "
            "keywords, importance, source_start_ts, source_end_ts, evidence_summary, "
            "evidence_detail_level) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mem_id, content, IMPRESSION_MEMORY_TYPE, now, None,
             _pack_embedding(vec) if vec else None, mem["keywords"], mem["importance"],
             started, ended, mem["evidence_summary"], "summary"),
        )
        seq = await append_sync_event(db, event)
        await db.commit()
    try:
        from ws import manager
        await manager.broadcast(attach_sync_seq(event, seq))
    except Exception as e:
        log.warning("cinema impression broadcast failed: %s: %s", type(e).__name__, e)
    return mem_id


async def video_pregen_summary(video_id: str) -> dict:
    prog = await pregen_progress(video_id)
    counts = await count_danmaku_by_kind(video_id)
    prog["counts"] = counts
    prog["playable_now"] = prog["done_sec"] >= PLAYABLE_MIN_DONE_SEC or (
        prog["total"] > 0 and prog["done"] >= prog["total"]
    )
    return prog
