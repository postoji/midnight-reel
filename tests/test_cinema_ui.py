"""前端静态断言。这些坑只在安卓 WebView 上炸，本地浏览器测不出来，
所以只能锁源码。"""

import json
import re
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent
if not (BASE / "static" / "cinema.html").is_file():
    BASE = BASE.parent
HTML = (BASE / "static" / "cinema.html").read_text(encoding="utf-8")
JS = (BASE / "static" / "cinema_danmaku.js").read_text(encoding="utf-8")


def _strip_comments(src: str) -> str:
    """注释里写「不用 requestFullscreen」「await 之后手势就丢了」是好事，
    但会让 assertNotIn 假失败。断言真实代码就得先把注释剥掉。"""
    src = re.sub(r"/\*[\s\S]*?\*/", " ", src)
    return re.sub(r"(?m)^\s*//.*$|(?<=[;\{\}\)\s])//[^\n]*", " ", src)


HTML_CODE = _strip_comments(HTML)
JS_CODE = _strip_comments(JS)


def _video_tag() -> str:
    m = re.search(r"<video\b[^>]*>", HTML)
    assert m, "cinema.html 里找不到 <video> 标签"
    return m.group(0)


class TestImpressionUI(unittest.TestCase):
    def test_pagehide_ends_session_via_beacon(self):
        """直接关标签页时 fetch 会被浏览器掐掉，只有 sendBeacon 还能发出去。
        少了这个，关页面走掉的场次永远不会有观后感。"""
        self.assertIn("pagehide", HTML_CODE)
        self.assertIn("navigator.sendBeacon", HTML_CODE)
        m = re.search(r"function endSessionOnUnload[\s\S]{0,600}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 endSessionOnUnload")
        body = m.group(0)
        self.assertIn("/end", body)
        # 进 bfcache 时页面可能被恢复回来接着看，那时不能算看完
        self.assertIn("persisted", body)

    def test_impression_card_rendered_as_text_not_html(self):
        """观后感是模型生成的自由文本，用 innerHTML 就是 XSS。"""
        m = re.search(r"function showImpression[\s\S]{0,500}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 showImpression")
        body = m.group(0)
        self.assertIn("textContent", body)
        self.assertNotIn("innerHTML", body)

    def test_memory_added_filtered_to_cinema_type(self):
        """主聊天写的记忆也会广播 memory_added，不过滤就会在片库页弹出
        跟看电影无关的记忆。"""
        m = re.search(r"case 'memory_added':[\s\S]{0,300}?break;", HTML_CODE)
        self.assertIsNotNone(m, "cinema.html 没有处理 memory_added")
        self.assertIn("'cinema'", m.group(0))


class TestVideoTag(unittest.TestCase):
    def test_both_playsinline_attributes_present(self):
        """少了任一个，某些安卓 WebView 会强制接管成全屏原生播放器，
        弹幕层被整个盖住。"""
        tag = _video_tag()
        self.assertIn("playsinline", tag)
        self.assertIn("webkit-playsinline", tag)

    def test_no_crossorigin_attribute(self):
        """加了会切到 CORS 模式，cookie 可能不带，AuthMiddleware 直接 303 跳
        /login，表现是视频加载失败但看不出原因。"""
        self.assertNotIn("crossorigin", _video_tag())

    def test_preload_metadata_not_auto(self):
        """preload=auto 会在打开列表时就开始下整部电影。"""
        self.assertIn('preload="metadata"', _video_tag())


class TestAutoplayGesture(unittest.TestCase):
    def test_play_called_before_any_await_in_handler(self):
        """自动播放必须在用户手势的同步调用栈里调 play()。
        await 之后手势上下文已丢失，play() 返回 rejected promise。"""
        m = re.search(r"function openPlayer\s*\([^)]*\)\s*\{", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openPlayer")
        body = HTML_CODE[m.end():m.end() + 2500]
        play_at = body.find(".play()")
        self.assertGreater(play_at, -1, "openPlayer 里没有 play() 调用")
        before = body[:play_at]
        self.assertNotIn("await ", before,
                         "play() 前面有 await，手势上下文已丢失，自动播放会被拦")

    def test_play_rejection_is_caught(self):
        """浏览器策略拦下时 play() 返回 rejected promise，不 catch 会在
        控制台刷 unhandled rejection。"""
        self.assertRegex(HTML, r"\.play\(\)[\s\S]{0,200}?\.catch\(")


class TestFullscreen(unittest.TestCase):
    def test_uses_pseudo_fullscreen_not_request_fullscreen(self):
        """原生全屏依赖宿主实现 WebChromeClient.onShowCustomView，
        壳 APP 不一定实现了。伪全屏弹幕层跟着一起走且不依赖宿主。"""
        self.assertNotIn("requestFullscreen", HTML_CODE)
        self.assertIn("position: fixed", HTML)

    def test_orientation_lock_failure_swallowed(self):
        """桌面浏览器上 lock() 必然 reject，不 catch 会报错中断后续逻辑。"""
        self.assertRegex(HTML, r"orientation\.lock\([^)]*\)\s*\.catch\(")

    def test_safe_area_insets_used(self):
        self.assertIn("safe-area-inset", HTML)


class TestWebSocket(unittest.TestCase):
    def test_uses_common_ws_helper(self):
        """connectCommonWS 免费带了重连、sync_seq 记录、断线补齐。
        手搓 new WebSocket 这些全都得自己写。"""
        self.assertIn("connectCommonWS", HTML_CODE)
        self.assertNotIn("new WebSocket(", HTML_CODE)

    def test_handles_three_cinema_events(self):
        for ev in ("cinema_danmaku_new", "cinema_pregen_progress", "cinema_proxy_progress"):
            self.assertIn(ev, HTML, ev)

    def test_does_not_redefine_common_js_helpers(self):
        """common.js 里 $ / api / escHtml 是 const，同一个全局词法作用域再
        function $ 是 SyntaxError，不是遮蔽。"""
        for name in ("$", "api", "escHtml", "showToast"):
            self.assertNotRegex(HTML_CODE, r"function\s+" + re.escape(name) + r"\s*\(",
                                f"重复定义了 common.js 的 {name}")


class TestBilibiliCompanionMode(unittest.TestCase):
    def test_bilibili_uses_official_iframe(self):
        self.assertIn("biliPlayer", HTML)
        self.assertIn("/api/cinema/online/bilibili", HTML_CODE)

    def test_bilibili_does_not_route_through_local_stream(self):
        m = re.search(r"function openBilibiliPlayer\s*\([^)]*\)\s*\{[\s\S]{0,2200}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openBilibiliPlayer")
        body = m.group(0)
        self.assertIn("frame.src = info.embed_url", body)
        self.assertNotIn("/api/cinema/stream", body)

    def test_bilibili_keeps_local_danmaku_session(self):
        self.assertIn("source: 'bilibili'", HTML_CODE)
        self.assertIn("makeOnlineClock", HTML_CODE)
        self.assertIn("startSession(info.video_id)", HTML_CODE)

    def test_bilibili_has_local_clock_controls(self):
        self.assertIn("onlineClockbar", HTML)
        self.assertIn("onlineClockText", HTML)
        self.assertIn("onlineClockToggle", HTML)
        self.assertIn("onlineClockInput", HTML)
        self.assertIn("overlayBtn", HTML)
        self.assertIn("overlayStopBtn", HTML)
        self.assertIn("toggleOnlineClock", HTML_CODE)
        self.assertIn("applyOnlineClock", HTML_CODE)
        self.assertIn("resetOnlineClock", HTML_CODE)
        self.assertIn("parseClockInput", HTML_CODE)

    def test_bilibili_has_desktop_overlay_entry(self):
        self.assertIn("悬浮弹幕", HTML)
        self.assertIn("startOverlay", HTML_CODE)
        self.assertIn("stopOverlay", HTML_CODE)
        self.assertIn("/api/cinema/overlay/start", HTML_CODE)
        self.assertIn("/api/cinema/overlay/stop", HTML_CODE)
        m = re.search(r"async function startOverlay\s*\([^)]*\)\s*\{[\s\S]{0,1200}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 startOverlay")
        body = m.group(0)
        self.assertIn("video_id: currentVideo.video_id", body)
        self.assertIn("session_id: sessionId", body)
        self.assertIn("t_sec: getCurrentTime()", body)
        self.assertIn("height: 110", body)
        self.assertNotIn("height: 220", body)

    def test_desktop_overlay_has_page_side_stop_button(self):
        self.assertIn("关悬浮窗", HTML)
        m = re.search(r"async function stopOverlay\s*\([^)]*\)\s*\{[\s\S]{0,500}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 stopOverlay")
        self.assertIn("/api/cinema/overlay/stop", m.group(0))

    def test_bilibili_hint_mentions_local_companion_time(self):
        m = re.search(r"function openBilibiliPlayer\s*\([^)]*\)\s*\{[\s\S]{0,2600}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openBilibiliPlayer")
        body = m.group(0)
        self.assertIn("本地陪看时间", body)
        self.assertIn("showOnlineClockBar(true)", body)

    def test_bilibili_screen_look_crops_only_player_rect(self):
        self.assertIn("screenLookBtn", HTML)
        self.assertIn("getDisplayMedia", HTML_CODE)
        self.assertIn("/screen-look", HTML_CODE)
        m = re.search(r"async function captureScreenLookFrame\s*\([^)]*\)\s*\{[\s\S]{0,2200}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 captureScreenLookFrame")
        body = m.group(0)
        self.assertIn("$('biliPlayer').getBoundingClientRect()", body)
        self.assertIn("ctx.drawImage(screenLookVideo", body)
        self.assertNotIn("chatPanel", body)
        self.assertNotIn("chatScroll", body)

    def test_screen_look_requires_user_permission(self):
        m = re.search(r"async function toggleScreenLook\s*\([^)]*\)\s*\{[\s\S]{0,2200}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 toggleScreenLook")
        body = m.group(0)
        self.assertIn("navigator.mediaDevices.getDisplayMedia", body)
        self.assertIn("请选择", body)
        self.assertIn("当前标签页", body)

    def test_bangumi_opens_official_companion_mode(self):
        self.assertIn("officialCompanion", HTML)
        self.assertIn("openBilibiliOfficialCompanion", HTML_CODE)
        m = re.search(r"async function openBilibiliFromInput\s*\([^)]*\)\s*\{[\s\S]{0,900}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openBilibiliFromInput")
        body = m.group(0)
        self.assertIn("res.ep_id || res.season_id", body)
        self.assertIn("openBilibiliOfficialCompanion(res)", body)

    def test_official_watch_button_starts_overlay_before_jump(self):
        self.assertIn("打开 B 站并悬浮弹幕", HTML)
        m = re.search(r"function openOfficialWatchPage\s*\([^)]*\)\s*\{[\s\S]{0,700}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openOfficialWatchPage")
        body = m.group(0)
        self.assertIn("startOverlay({ quiet: true })", body)
        self.assertIn("window.open(currentVideo.watch_url", body)

    def test_official_screen_look_uses_shared_page_not_private_chat(self):
        m = re.search(r"async function captureScreenLookFrame\s*\([^)]*\)\s*\{[\s\S]{0,2600}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 captureScreenLookFrame")
        body = m.group(0)
        self.assertIn("official_page", body)
        self.assertIn("player_crop", body)
        self.assertIn("capture_mode: mode", body)
        self.assertNotIn("chatPanel", body)
        self.assertNotIn("chatScroll", body)


class TestDanmakuEngine(unittest.TestCase):
    def test_position_derives_from_current_time(self):
        """位置必须是 video.currentTime 的纯函数。这样暂停、seek、倍速、
        后台切回来全部自动正确，不需要任何同步逻辑。自增计数器实现
        在 WebView 里必然和视频错开。"""
        self.assertIn("requestAnimationFrame", JS_CODE)
        # rAF 每帧调 render，位置必须在 render 里从 currentTime 算出来，
        # 而不是 render 外面维护一个自增的偏移量
        m = re.search(r"prototype\.render\s*=\s*function[\s\S]{0,1200}", JS_CODE)
        self.assertIsNotNone(m, "找不到 render 方法")
        render_body = m.group(0)
        self.assertIn("currentTime", render_body)
        self.assertRegex(render_body, r"(now|elapsed)\s*[-+]")

    def test_no_setinterval_driven_animation(self):
        """setInterval 驱动的动画在后台标签页会被节流到 1Hz，切回来位置全错。"""
        self.assertNotIn("setInterval", JS_CODE)

    def test_layer_sized_from_video_rect(self):
        """竖屏时视频上下有黑边，用容器尺寸会让弹幕飞到黑边上。"""
        self.assertIn("getBoundingClientRect", JS)

    def test_over_cap_culling_protects_user_and_reply(self):
        """同屏超上限时优先丢 pregen。用户自己发的和 AI 回应的永远不能
        被铺底弹幕挤掉。"""
        self.assertRegex(JS, r"kind\s*!==\s*['\"]pregen['\"]")
        self.assertIn("MAX_ON_SCREEN", JS)

    def test_seek_backward_resets_state(self):
        """往回拖进度条时，已经飞过去的弹幕节点必须清掉重排。"""
        self.assertRegex(JS, r"(reset|_lanes\s*=|clear)")


class TestOptimisticSend(unittest.TestCase):
    def test_local_push_before_await(self):
        """乐观渲染：先本地 push 让弹幕立刻飞出去，不等 HTTP 返回。
        这是体感延迟的关键。"""
        m = re.search(r"function sendDanmaku\s*\([^)]*\)\s*\{", HTML_CODE)
        self.assertIsNotNone(m, "找不到 sendDanmaku")
        body = HTML_CODE[m.end():m.end() + 1800]
        push_at = body.find("danmaku.push")
        api_at = body.find("api(")
        self.assertGreater(push_at, -1)
        self.assertGreater(api_at, -1)
        self.assertLess(push_at, api_at, "先发请求后渲染，用户会先看到卡顿")

    def test_dedupes_server_echo_by_id(self):
        """后端广播回来的同一条要按 id 去重，不然自己的弹幕会飞两遍。"""
        self.assertIn("markSeen", HTML)
        self.assertIn("markSeen", JS)


class TestLiveArrivalNotDropped(unittest.TestCase):
    """AI 回应的 t_sec 是按「用户点发送那一刻」算的，但生成要好几秒。
    送到时 currentTime 已经往前跑过了 TRAVEL_SEC，render 的
    「now - t_sec > TRAVEL_SEC 就跳过」会把它静默丢掉——库里有记录，屏幕上没有。
    实测就是这个原因导致「发了弹幕看不到它回」。"""

    def test_ws_arrival_goes_through_pushlive(self):
        """WS 分支必须走 pushLive。直接 push 会沿用过期时间戳被 render 跳过。"""
        # 卡到下一个 case，别用固定字数窗口：往分支里加几行就会扫不到，
        # 那时报的是「找不到分支」，看着像 UI 被删了，很误导
        m = re.search(r"case\s*'cinema_danmaku_new'\s*:([\s\S]*?)\n\s*case\s*'", HTML_CODE)
        self.assertIsNotNone(m, "找不到 cinema_danmaku_new 分支")
        body = m.group(1)
        self.assertIn("danmaku.pushLive(", body,
                      "WS 收到的弹幕没走 pushLive，过期的 AI 回应会被静默丢掉")

    def test_pushlive_restamps_using_travel_sec(self):
        """过期判定必须拿 TRAVEL_SEC 比，不能写死一个魔法数字——
        TRAVEL_SEC 改了判定也得跟着改。"""
        m = re.search(r"prototype\.pushLive\s*=\s*function[\s\S]{0,600}?\n  \};", JS_CODE)
        self.assertIsNotNone(m, "找不到 pushLive")
        body = m.group(0)
        self.assertIn("currentTime", body, "pushLive 没读 currentTime，没法判断是否过期")
        self.assertIn("TRAVEL_SEC", body, "过期阈值没用 TRAVEL_SEC")
        self.assertRegex(body, r"t_sec\s*:\s*now\s*\+",
                         "没把 t_sec 改成「现在」，过期的还是会被丢")

    def test_history_pull_keeps_original_timestamp(self):
        """列表拉取必须走 push 而不是 pushLive。历史 reply 若也被重新打时间戳，
        重看这部片时几百条会全挤在片头。"""
        m = re.search(r"function pullDanmaku\s*\([^)]*\)\s*\{[\s\S]{0,900}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 pullDanmaku")
        body = m.group(0)
        self.assertIn("pushMany(", body)
        self.assertNotIn("pushLive", body, "历史弹幕不能重新打时间戳")

    def test_pushmany_does_not_restamp(self):
        m = re.search(r"prototype\.pushMany\s*=\s*function[\s\S]{0,400}?\n  \};", JS_CODE)
        self.assertIsNotNone(m, "找不到 pushMany")
        self.assertNotIn("pushLive", m.group(0), "pushMany 走了 pushLive，历史弹幕会被重新打戳")


class TestChatPanel(unittest.TestCase):
    """侧栏聊天流。飞过画面的弹幕会过期消失，侧栏这份不会——
    「刚才那条我没看见」和「想回头翻」都靠它。"""

    def test_panel_fed_from_all_three_sources(self):
        """三个入口都得往侧栏记一份：历史拉取、WS 实时、自己发的乐观渲染。
        漏掉任一个，侧栏就和画面上飞的对不上。"""
        for func, call in (
            (r"function pullDanmaku\s*\([^)]*\)\s*\{[\s\S]{0,1200}?\n\}", "chatEnqueue("),
            (r"case\s*'cinema_danmaku_new'\s*:([\s\S]{0,700}?)break\s*;", "chatAdd("),
            (r"function sendDanmaku\s*\([^)]*\)\s*\{[\s\S]{0,2200}", "chatAdd("),
        ):
            m = re.search(func, HTML_CODE)
            self.assertIsNotNone(m, func)
            self.assertIn(call, m.group(0), f"{func} 里没往侧栏记")

    def test_scene_comment_has_own_style_and_label(self):
        """有感弹幕是寒骸主动被剧情触动，不该混成铺底或普通回应。"""
        self.assertIn(".dm-scene", HTML_CODE)
        self.assertIn(".chat-av.scene", HTML_CODE)
        self.assertIn(".chat-row.scene", HTML_CODE)
        self.assertIn("寒骸有感", HTML_CODE)
        self.assertIn("kind === 'scene' ? 'scene'", HTML_CODE)

    def test_bubble_text_never_built_as_html(self):
        """弹幕文本来自用户输入和模型输出，拼进 innerHTML 就是 XSS。
        气泡必须走 textContent。"""
        m = re.search(r"function chatRowNode\s*\([^)]*\)\s*\{[\s\S]{0,2000}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 chatRowNode")
        body = m.group(0)
        self.assertIn("textContent", body)
        self.assertNotIn("innerHTML", body,
                         "侧栏气泡拼了 innerHTML，弹幕里的 <script> 会被执行")

    def test_ws_echo_recognized_by_client_id(self):
        """路由先 await broadcast 再 return，所以广播比 HTTP 响应先到浏览器——
        那时前端还不知道服务端 id，只认得自己的 local-xxx。必须靠回显的
        client_id 把两个 id 认成同一条，否则自己发的弹幕会飞两遍、侧栏重两条。
        注意这个判断要在 pushLive/chatAdd 之前，判完了才渲染就晚了。"""
        m = re.search(r"case\s*'cinema_danmaku_new'\s*:([\s\S]{0,900}?)break\s*;", HTML_CODE)
        self.assertIsNotNone(m, "找不到 cinema_danmaku_new 分支")
        body = m.group(1)
        self.assertIn("client_id", body, "WS 分支没认 client_id，自己的弹幕会重复")
        guard_at = body.find("client_id")
        push_at = body.find("pushLive(")
        self.assertGreater(push_at, -1)
        self.assertLess(guard_at, push_at, "client_id 判断在渲染之后，拦不住重复")

    def test_send_passes_client_id_to_backend(self):
        """前端不把本地 id 发过去，后端就没法回显。"""
        m = re.search(r"function sendDanmaku\s*\([^)]*\)\s*\{[\s\S]{0,2400}", HTML_CODE)
        self.assertIsNotNone(m)
        body = m.group(0)
        local_at = body.find("localId")
        api_at = body.find("api(")
        self.assertGreater(local_at, -1, "没有本地 id")
        self.assertRegex(body[api_at:api_at + 400], r"client_id\s*:\s*localId",
                         "POST 请求没带 client_id")

    def test_optimistic_echo_deduped_in_panel(self):
        """乐观渲染用 local- 前缀 id，广播回来是服务端 id。
        飞行层 markSeen 了但侧栏没标，侧栏就会出现两条一样的。"""
        m = re.search(r"function sendDanmaku\s*\([^)]*\)\s*\{[\s\S]{0,2200}", HTML_CODE)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertIn("markSeen", body)
        self.assertRegex(body, r"chatSeen\[",
                         "只标了飞行层，侧栏会重复渲染自己发的那条")

    def test_panel_reset_on_open_player(self):
        """换片不清侧栏，上一部的弹幕会串进来。"""
        m = re.search(r"function openPlayer\s*\([^)]*\)\s*\{[\s\S]{0,2000}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 openPlayer")
        self.assertIn("chatReset()", m.group(0))

    def test_seek_target_is_before_the_danmaku(self):
        """点侧栏跳转要落在弹幕出现之前，正好跳到 t_sec 会卡在它即将消失的边缘。"""
        m = re.search(r"function seekTo\s*\([^)]*\)\s*\{[\s\S]{0,600}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 seekTo")
        self.assertRegex(m.group(0), r"tSec\s*-\s*[0-9.]+",
                         "跳转没往前留余量，弹幕不会重新飞进来")

    def test_narrow_screen_falls_back_to_drawer(self):
        """320px 一列在手机竖屏（约 400pt 宽）上没法看，窄屏必须改成底部抽屉。"""
        self.assertRegex(HTML, r"@media[^{]*max-width[^{]*\)\s*\{[\s\S]{0,400}?\.chat-panel",
                         "没有窄屏降级，手机上侧栏会挤掉视频")

    def test_toggle_remeasures_danmaku_layer(self):
        """收起侧栏后视频区变宽，弹幕层是按 getBoundingClientRect 定位的，
        不重新 measure 就会错位。"""
        m = re.search(r"function toggleChatPanel\s*\([^)]*\)\s*\{[\s\S]{0,700}?\n\}", HTML_CODE)
        self.assertIsNotNone(m, "找不到 toggleChatPanel")
        self.assertIn("measure()", m.group(0))

    def test_flying_layer_still_present(self):
        """选的是「两个都留」，不是拿侧栏换掉飞行弹幕。"""
        self.assertIn('id="dmLayer"', HTML)
        self.assertIn("dm-layer", HTML)


class TestAssetRegistration(unittest.TestCase):
    def test_danmaku_js_is_top_level_in_static(self):
        """asset_manifest._iter_client_assets 用的是 static_dir.iterdir()（非递归），
        放 vendor/ 子目录里进不了资产清单，安卓 APP 的版本化就不覆盖它。"""
        self.assertTrue((BASE / "static" / "cinema_danmaku.js").is_file())
        self.assertFalse((BASE / "static" / "vendor" / "cinema_danmaku.js").exists())

    def test_cinema_route_in_document_routes(self):
        manifest = BASE / "asset_manifest.py"
        if not manifest.is_file():
            self.skipTest("plugin package does not include host asset_manifest.py")
        src = manifest.read_text(encoding="utf-8")
        self.assertRegex(src, r"['\"]/cinema['\"]\s*:\s*['\"]cinema\.html['\"]")

    def test_html_references_danmaku_js(self):
        self.assertIn("cinema_danmaku.js", HTML)


class TestHomeEntry(unittest.TestCase):
    def test_cinema_app_registered_once(self):
        home_path = BASE / "static" / "home.html"
        if not home_path.is_file():
            self.skipTest("plugin package does not include host static/home.html")
        home = home_path.read_text(encoding="utf-8")
        hits = re.findall(r"id:\s*'cinema'", home)
        self.assertEqual(len(hits), 1, "桌面入口重复或缺失")
        self.assertRegex(home, r"id:\s*'cinema'[^}]*url:\s*'/cinema'")


class TestNoLongPressMenu(unittest.TestCase):
    def test_touch_callout_disabled(self):
        """长按会弹出 WebView 的「保存视频」菜单。"""
        self.assertIn("-webkit-touch-callout", HTML)


if __name__ == "__main__":
    unittest.main()
