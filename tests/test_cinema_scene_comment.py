import json
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import cinema_danmaku as dm

VID = "c" * 16
SID = "scene-session"


@dataclass(frozen=True)
class FakeCue:
    start: float
    end: float
    text: str


class SceneCommentTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dm._scene_inflight.clear()
        dm._scene_history.clear()
        dm._scene_last_look.clear()
        self.inserted = []
        self.broadcasted = []
        self.model_calls = 0
        self.prompts = []
        self.frame_times = []

        async def fake_stream(messages, model_key, **kw):
            self.model_calls += 1
            self.prompts.append(messages)
            yield json.dumps({
                "should_comment": True,
                "feeling": "心疼",
                "comment": "她这个停顿好难过",
            }, ensure_ascii=False)

        def fake_extract(path, ts, *, video_id):
            self.frame_times.append(list(ts))
            return [{"url": f"/uploads/cinema_frames/f{i}.jpg", "path": f"f{i}.jpg", "t_sec": t}
                    for i, t in enumerate(ts)]

        patches = [
            mock.patch.object(dm, "get_session", mock.AsyncMock(return_value={
                "session_id": SID, "video_id": VID,
            })),
            mock.patch.object(dm, "get_video", mock.AsyncMock(return_value={
                "video_id": VID,
                "display_name": "假电影",
                "subtitle_path": "fake.srt",
                "subtitle_offset_sec": 0,
            })),
            mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[
                FakeCue(98, 100, "你为什么要离开我？"),
                FakeCue(101, 103, "对不起。"),
            ])),
            mock.patch.object(dm, "list_danmaku", mock.AsyncMock(return_value=[])),
            mock.patch.object(dm, "list_session_notes", mock.AsyncMock(return_value=[])),
            mock.patch.object(dm, "insert_danmaku", mock.AsyncMock(
                side_effect=lambda rows: self.inserted.extend(rows) or len(rows))),
            mock.patch.object(dm, "_broadcast_danmaku", mock.AsyncMock(
                side_effect=lambda video_id, rows, session_id="": self.broadcasted.extend(rows))),
            mock.patch.object(dm, "_cinema_private_context", mock.AsyncMock(return_value="")),
            mock.patch.object(dm, "_persona", lambda: ("寒骸", "")),
            mock.patch.object(dm, "get_cinema_model_key", lambda: "vision-model"),
            mock.patch.object(dm, "model_has_vision", lambda key: True),
            mock.patch("cinema_library.video_playback_path", mock.AsyncMock(return_value=(
                Path(__file__), {"video_id": VID},
            ))),
            mock.patch("cinema_frames.extract_frames", fake_extract),
            mock.patch("ai_providers.stream_ai", fake_stream),
            mock.patch("ai_providers.CLI_STATUS_PREFIX", "\x00STATUS"),
            mock.patch("ai_providers.build_multimodal_messages",
                       lambda history: [{"role": "user", "content": history[0]["content"],
                                         "attachments": history[0].get("attachments", [])}]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestSceneComment(SceneCommentTestCase):
    async def test_low_score_right_after_a_look_stays_silent(self):
        """刚看过又分数不够，就不该再花一次视觉调用。间隔是唯一的成本闸：
        心跳 15 秒一次，不挡就是每小时 240 次。"""
        dm._load_cues_for.return_value = []
        dm._scene_last_look[SID] = time.time()
        rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(rows, [])
        self.assertEqual(self.model_calls, 0, "刚看过还在调模型，成本会失控")
        self.assertEqual(self.inserted, [])

    async def test_model_can_choose_silence(self):
        async def silence(messages, model_key, **kw):
            self.model_calls += 1
            yield json.dumps({"should_comment": False, "feeling": "无", "comment": ""},
                             ensure_ascii=False)

        with mock.patch("ai_providers.stream_ai", silence):
            rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(rows, [])
        self.assertEqual(self.model_calls, 1, "前提没成立：模型根本没被调到")
        self.assertEqual(self.inserted, [])

    async def test_token_budget_actually_reaches_the_model(self):
        """以前走 simple_ai_call，那个签名里没有 max_tokens，
        所以 SCENE_COMMENT_MAX_TOKENS 是个改了也没用的死常量。
        额度不生效时视觉模型的思考会把正文挤成空字符串，而且不报错。"""
        seen = {}

        async def capture(messages, model_key, **kw):
            seen.update(kw)
            yield json.dumps({"should_comment": False, "feeling": "无", "comment": ""},
                             ensure_ascii=False)

        with mock.patch("ai_providers.stream_ai", capture):
            await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(seen.get("max_tokens"), dm.SCENE_COMMENT_MAX_TOKENS,
                         "token 额度没透到模型层，改这个常量等于没改")

    async def test_valid_scene_comment_is_inserted_and_broadcast(self):
        rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "scene")
        self.assertEqual(rows[0]["session_id"], SID)
        self.assertEqual(rows[0]["text"], "她这个停顿好难过")
        self.assertEqual(self.inserted, rows)
        self.assertEqual(self.broadcasted, rows)

    async def test_cooldown_blocks_second_scene_comment(self):
        first = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        second = await dm.maybe_generate_scene_comment(VID, SID, 110.0)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])


class TestWorksWithoutSubtitles(SceneCommentTestCase):
    """片库里绝大多数片子没有字幕文件。没字幕时 scene_interest_score 最高只能到 3
    （满分那两项都要读台词），够不着 MIN_SCORE=4——有感弹幕在这些片子上不是
    「很少触发」，是一条都发不出来。2026-08-13 查证：11 部片、真实观影 13 分钟，
    scene 表 0 行。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        dm._load_cues_for.return_value = []      # 没有字幕文件

    async def test_no_subtitles_still_produces_a_scene_comment(self):
        rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(len(rows), 1, "没字幕的片子发不出有感弹幕，这个功能等于不存在")
        self.assertEqual(rows[0]["kind"], "scene")
        self.assertEqual(self.inserted, rows)

    async def test_score_alone_cannot_reach_the_threshold_without_cues(self):
        """这是上一条为什么必须存在的证明。没有台词时评分永远不够，
        所以不能只靠分数当闸门。"""
        score, _reasons = dm.scene_interest_score(
            nearby_cues=[], recent_danmaku=[{"kind": "user", "text": "啊", "t_sec": 100}],
            now_ts=time.time(), last_pos_sec=100.0,
        )
        self.assertLess(score, dm.SCENE_COMMENT_MIN_SCORE,
                        "没台词也能到线的话，说明评分逻辑变了，本组测试的前提要重写")

    async def test_frames_are_spread_out_when_there_is_nothing_to_read(self):
        """只有画面时，三帧挤在同一秒看不出在发生什么。要铺开一段。"""
        await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertTrue(self.frame_times, "没抽帧")
        ts = self.frame_times[0]
        self.assertGreaterEqual(len(ts), 4, "没字幕时给的帧太少")
        self.assertGreater(max(ts) - min(ts), 5.0,
                           f"几帧挤在 {max(ts) - min(ts):.1f} 秒里，看不出动作变化")

    async def test_prompt_forbids_inventing_dialogue(self):
        """没字幕时模型只有画面。不禁止的话它会编人名和台词，弹幕就一眼假。"""
        await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        sys_prompt = self.prompts[0][0]["content"]
        self.assertIn("没有字幕", sys_prompt)
        self.assertIn("猜", sys_prompt)

    async def test_no_subtitle_prompt_invites_visible_scene_reactions(self):
        """无字幕时不能把模型训得过分沉默；只要画面有可见变化，就允许轻声说一句。"""
        await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        sys_prompt = self.prompts[0][0]["content"]
        self.assertIn("不要因为没有台词就一直沉默", sys_prompt)
        self.assertIn("动作变化", sys_prompt)
        self.assertIn("光线氛围", sys_prompt)

    async def test_interval_is_respected_so_cost_stays_bounded(self):
        """定期看一眼必须真的按间隔来。心跳 15 秒一次，
        间隔失效就是每小时 240 次视觉调用。"""
        await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(self.model_calls, 1)
        dm._scene_history.clear()        # 排除冷却的干扰，单独验间隔
        await dm.maybe_generate_scene_comment(VID, SID, 115.0)
        self.assertEqual(self.model_calls, 1, "间隔没生效，每次心跳都在调视觉模型")

        dm._scene_last_look[SID] = time.time() - dm.SCENE_LOOK_INTERVAL_SEC - 1
        await dm.maybe_generate_scene_comment(VID, SID, 200.0)
        self.assertEqual(self.model_calls, 2, "间隔过了却不看了")

    async def test_a_look_counts_even_if_the_model_blows_up(self):
        """模型超时也算「看过了」。不记的话一部读不出画面的片子会让心跳
        每 15 秒重试一次。"""
        async def boom(messages, model_key, **kw):
            raise TimeoutError("线路超时")
            yield ""

        with mock.patch("ai_providers.stream_ai", boom):
            rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(rows, [])
        self.assertGreater(dm._scene_last_look.get(SID, 0), 0,
                           "失败没记时间，会变成每次心跳都重试")


class TestOnlineScreenLook(SceneCommentTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        dm.get_video.return_value = {
            "video_id": VID,
            "display_name": "Bilibili online",
            "subtitle_path": "",
            "subtitle_offset_sec": 0,
            "rel_path": "online:bilibili:BV1xx411c7mD:p1",
        }

    async def test_screen_crop_can_generate_scene_comment(self):
        rows = await dm.maybe_generate_screen_comment(
            VID, SID, 100.0, frame_url="/uploads/cinema_frames/screen.jpg")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "scene")
        self.assertEqual(rows[0]["session_id"], SID)
        self.assertEqual(self.inserted, rows)
        self.assertEqual(self.broadcasted, rows)

    async def test_official_page_capture_mode_is_accepted(self):
        rows = await dm.maybe_generate_screen_comment(
            VID, SID, 100.0, frame_url="/uploads/cinema_frames/screen.jpg",
            capture_mode="official_page")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "scene")

    async def test_screen_prompt_knows_it_only_sees_video_crop(self):
        await dm.maybe_generate_screen_comment(
            VID, SID, 100.0, frame_url="/uploads/cinema_frames/screen.jpg")
        sys_prompt = self.prompts[0][0]["content"]
        self.assertIn("用户主动授权", sys_prompt)
        self.assertIn("Bilibili 播放器画面", sys_prompt)
        self.assertIn("不是完整屏幕", sys_prompt)
        self.assertIn("看不到声音", sys_prompt)
        self.assertIn("弹幕区或聊天区", sys_prompt)
        self.assertIn("不要编台词", sys_prompt)

    async def test_screen_look_requires_vision_model(self):
        with mock.patch.object(dm, "model_has_vision", lambda key: False):
            with self.assertRaises(dm.CinemaError):
                await dm.maybe_generate_screen_comment(
                    VID, SID, 100.0, frame_url="/uploads/cinema_frames/screen.jpg")


class TestLookGate(unittest.TestCase):
    """闸门单独拆出来，不用起整条链路就能验。"""

    def test_high_score_looks_immediately(self):
        look, _ = dm.should_look_at_scene(
            score=dm.SCENE_COMMENT_MIN_SCORE, has_cues=True,
            last_look_ts=time.time(), now_ts=time.time())
        self.assertTrue(look, "台词有戏时该立刻看，不该等下一个定期时点")

    def test_low_score_waits_for_the_interval(self):
        now = time.time()
        look, _ = dm.should_look_at_scene(
            score=0, has_cues=False, last_look_ts=now - 1, now_ts=now)
        self.assertFalse(look)

    def test_never_looked_yet_looks_now(self):
        look, why = dm.should_look_at_scene(
            score=0, has_cues=False, last_look_ts=0.0, now_ts=time.time())
        self.assertTrue(look, "一次都还没看过就该看，否则整场都不会开口")
        self.assertIn("字幕", why)


if __name__ == "__main__":
    unittest.main()
