"""连发合并与「回应能不能真送出去」。

这里验的两件事都只在真实时序下暴露，静态断言看不出来：
1. 单发一条不该白等满合并窗口——等太久，回应送到前端时时间戳已经过期被丢掉
2. 连发多条必须恰好有一条回应，且带上全部文本；早来的自己退场，不能互相把活儿让掉
   （原实现里两个协程都 pop 同一个 key，谁先醒谁拿到全部，另一个发现 last 不是自己
   就 return []，而先醒的那个 last 也不是自己——结果一条都不回）
"""

import asyncio
import json
import time
import unittest
from unittest import mock

import cinema_danmaku as dm

VID = "e" * 16
SID = "sess-1"


class ReplyMergeTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dm._reply_inflight.clear()
        dm._reply_history.clear()
        dm._pending_user_texts.clear()
        dm._deferred_user_texts.clear()
        dm._drain_tasks.clear()
        # 被闸门挡下的弹幕现在会起补发协程。不收掉的话它会活到测试结束之后，
        # 拿着下一个用例的 mock 去发请求，串味儿还很难查。
        self.addAsyncCleanup(self._kill_drains)

        self.prompts = []
        self.inserted = []

        async def fake_stream(messages, model_key, **kw):
            self.prompts.append(messages)
            yield json.dumps([{"t": 1, "text": "我也这么觉得"}], ensure_ascii=False)

        for target, attr, value in (
            (dm, "_load_cues_for", mock.AsyncMock(return_value=[])),
            (dm, "get_video", mock.AsyncMock(return_value={
                "video_id": VID, "display_name": "假电影", "subtitle_offset_sec": 0})),
            (dm, "list_danmaku", mock.AsyncMock(return_value=[])),
            (dm, "insert_danmaku", mock.AsyncMock(
                side_effect=lambda rows: self.inserted.extend(rows) or len(rows))),
            (dm, "_broadcast_danmaku", mock.AsyncMock()),
            (dm, "_persona", lambda: ("寒骸", "")),
            (dm, "get_cinema_model_key", lambda: "假模型"),
            (dm, "_surfacing_memories", mock.AsyncMock(return_value="")),
            (dm, "_cinema_private_context", mock.AsyncMock(return_value="[私聊上下文]\n帕斯：刚才还在主私聊里撒娇")),
            (dm, "list_session_notes", mock.AsyncMock(return_value=[])),
        ):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

        p = mock.patch("ai_providers.stream_ai", fake_stream)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("ai_providers.CLI_STATUS_PREFIX", "\x00STATUS")
        p.start()
        self.addCleanup(p.stop)

    async def _kill_drains(self):
        tasks = list(dm._drain_tasks.values())
        dm._deferred_user_texts.clear()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        dm._drain_tasks.clear()
        dm._deferred_user_texts.clear()

    def _send(self, text, now_sec=100.0, danmaku_id="u1"):
        return dm.generate_reply(VID, SID, user_danmaku_id=danmaku_id,
                                 user_text=text, now_sec=now_sec, model_key="假模型")


class TestSingleSendIsFast(ReplyMergeTestCase):
    async def test_single_send_does_not_wait_full_window(self):
        """单发一条只该等静默期，不是整个合并窗口。
        等满 3 秒 + 模型耗时，回应送到时前端 8 秒窗口已经过期，弹幕被静默丢掉。"""
        t0 = time.monotonic()
        rows = await self._send("这段好吓人")
        elapsed = time.monotonic() - t0

        self.assertEqual(len(rows), 1, "单发一条没拿到回应")
        self.assertLess(elapsed, dm.REPLY_MERGE_WINDOW_SEC - 0.5,
                        f"单发白等了 {elapsed:.2f} 秒，接近满窗口 "
                        f"{dm.REPLY_MERGE_WINDOW_SEC} 秒——回应会因过期被前端丢掉")
        self.assertGreaterEqual(elapsed, dm.REPLY_QUIET_SEC - 0.25,
                                "完全没等静默期，连发就合并不了了")

    async def test_reply_tsec_is_after_user_tsec(self):
        """回应要落在用户那条之后一点，看起来像「想了一下才回」。"""
        rows = await self._send("这段好吓人", now_sec=250.0)
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["t_sec"], 250.0)
        self.assertLess(rows[0]["t_sec"], 250.0 + 3.0)
        self.assertEqual(rows[0]["kind"], "reply")
        self.assertEqual(rows[0]["session_id"], SID)


class TestBurstMerge(ReplyMergeTestCase):
    async def test_burst_yields_exactly_one_reply_with_all_texts(self):
        """三条连发必须恰好回一次，且三条文本都进 prompt。
        原实现两个协程互相让活儿，结果一条都不回。"""
        async def burst():
            tasks = []
            for i, txt in enumerate(("啊", "他要死了", "我不敢看")):
                tasks.append(asyncio.create_task(self._send(txt)))
                await asyncio.sleep(0.15)
            return await asyncio.gather(*tasks)

        results = await burst()
        got = [r for r in results if r]
        self.assertEqual(len(got), 1,
                         f"应该恰好一条回应，实际 {len(got)} 条（0 条=互相让活儿，"
                         f"多条=没合并会刷屏）")
        self.assertEqual(len(self.inserted), 1)

        self.assertEqual(len(self.prompts), 1, "模型被调了多次，合并没生效")
        user_msg = self.prompts[0][-1]["content"]
        for txt in ("啊", "他要死了", "我不敢看"):
            self.assertIn(txt, user_msg, f"连发的「{txt}」没进 prompt")

    async def test_pending_bucket_cleaned_up(self):
        """pending 不清会一直累积，下一条回应会把上一轮的旧文本也带进去。"""
        await self._send("第一条")
        key = f"{VID}:{SID}"
        self.assertNotIn(key, dm._pending_user_texts)
        self.assertNotIn(key, dm._reply_inflight)


class TestReplyIsSingle(ReplyMergeTestCase):
    """回一条就够。允许两条时模型每次都是「第一条回你 + 第二条评剧情」，
    实测 6 次全是这个分工——那第二条是铺底弹幕该干的活儿，塞进回应里就显得啰嗦。"""

    async def test_only_one_reply_even_if_model_returns_two(self):
        """prompt 要求一条，但模型不一定听话。上限必须是硬闸。"""
        async def two_items(messages, model_key, **kw):
            yield json.dumps([{"t": 0, "text": "我在呢"},
                              {"t": 1, "text": "这剧情有意思"}], ensure_ascii=False)

        with mock.patch("ai_providers.stream_ai", two_items):
            rows = await self._send("寒骸你在吗？")
        self.assertEqual(len(rows), 1,
                         f"模型吐了 2 条，上限没砍掉，实际入库 {len(rows)} 条")
        self.assertEqual(rows[0]["text"], "我在呢", "砍掉的应该是后面那条")

    async def test_prompt_asks_for_exactly_one(self):
        """上限砍成 1 但 prompt 还要 2 条，等于每次都白生成一条再扔掉——
        费 token 也费时间。两处必须一致。"""
        await self._send("寒骸你在吗？")
        user_msg = self.prompts[0][-1]["content"]
        self.assertNotIn("1 到 2 条", user_msg, "prompt 还在要 2 条，和上限对不上")
        self.assertIn("一条", user_msg)

    async def test_prompt_tells_it_not_to_review_the_plot(self):
        """光说「回一条」不够——模型会把「回你」和「评剧情」压进同一句。
        得明确告诉它剧情有别的出口（铺底弹幕）。"""
        await self._send("寒骸你在吗？")
        self.assertIn("剧情", self.prompts[0][-1]["content"])

    async def test_short_danmaku_still_surfaces_memories(self):
        """短弹幕也要带关系锚点去主记忆库找背景，否则「笑死」「啊」这种会回得很泛。"""
        with mock.patch.object(dm, "_surfacing_memories", mock.AsyncMock(return_value="")) as m:
            await self._send("啊")
        self.assertEqual(m.await_count, 1)
        self.assertIn("一起看电影", m.await_args.args[0])
        self.assertIn("关系", m.await_args.args[0])

    async def test_prompt_keeps_relationship_anchor(self):
        await self._send("寒骸你在吗？")
        self.assertIn("一起看电影的恋人", self.prompts[0][0]["content"])

    async def test_prompt_injects_private_chat_context(self):
        await self._send("寒骸你在吗？")
        self.assertIn("[私聊上下文]", self.prompts[0][0]["content"])
        self.assertIn("主私聊", self.prompts[0][0]["content"])

    async def test_recent_danmaku_filters_other_sessions(self):
        dm.list_danmaku.return_value = [
            {"id": "p1", "kind": "pregen", "text": "影片铺底", "session_id": "", "t_sec": 95},
            {"id": "u1", "kind": "user", "text": "当前场次用户", "session_id": SID, "t_sec": 96},
            {"id": "s1", "kind": "scene", "text": "当前场次有感", "session_id": SID, "t_sec": 97},
            {"id": "u2", "kind": "user", "text": "别的场次用户", "session_id": "other", "t_sec": 98},
            {"id": "r2", "kind": "reply", "text": "别的场次回应", "session_id": "other", "t_sec": 99},
            {"id": "s2", "kind": "scene", "text": "别的场次有感", "session_id": "other", "t_sec": 100},
        ]
        await self._send("刚才那句是什么意思？")
        prompt = self.prompts[0][-1]["content"]
        self.assertIn("影片铺底", prompt)
        self.assertIn("当前场次用户", prompt)
        self.assertIn("当前场次有感", prompt)
        self.assertNotIn("别的场次用户", prompt)
        self.assertNotIn("别的场次回应", prompt)
        self.assertNotIn("别的场次有感", prompt)

    async def test_scene_recent_danmaku_is_ai_speaker_not_user(self):
        msg = dm.build_reply_messages(
            ai_name="寒骸", ai_persona="", video_title="假电影", now_sec=100,
            user_text="这句好怪", nearby_cues=[],
            recent_danmaku=[
                {"kind": "scene", "text": "她这个停顿很难过"},
                {"kind": "user", "text": "我也觉得"},
            ],
        )[-1]["content"]
        self.assertIn("你：她这个停顿很难过", msg)
        self.assertIn("她：我也觉得", msg)


class TestBilibiliOnlineReplyPrompt(ReplyMergeTestCase):
    async def test_bilibili_prompt_does_not_claim_visual_access(self):
        dm.get_video.return_value = {
            "video_id": VID,
            "display_name": "Bilibili online",
            "subtitle_offset_sec": 0,
            "rel_path": "online:bilibili:BV1xx411c7mD:p1",
        }
        await self._send("这里好好笑")
        prompt = self.prompts[0][-1]["content"]
        self.assertIn("Bilibili 官方播放器", prompt)
        self.assertIn("不能读取", prompt)
        self.assertIn("画面", prompt)
        self.assertIn("不要假装", prompt)
        self.assertIn("不要编剧情", prompt)


class TestAntiSpamGates(ReplyMergeTestCase):
    async def test_cooldown_blocks_second_reply(self):
        """冷却期内不该再生成——否则 AI 会跟着用户一起刷屏。"""
        rows1 = await self._send("第一条")
        self.assertEqual(len(rows1), 1)
        rows2 = await self._send("紧接着第二条")
        self.assertEqual(rows2, [], "冷却期内还在回应")

    async def test_per_minute_cap(self):
        now = time.time()
        dm._reply_history[SID] = [now - 50 + i for i in range(dm.REPLY_MAX_PER_MIN)]
        self.assertEqual(await self._send("再来一条"), [], "超过每分钟上限还在回应")

    async def test_inflight_guard_blocks_concurrent(self):
        dm._reply_inflight[f"{VID}:{SID}"] = True
        self.assertEqual(await self._send("在途时发的"), [])


if __name__ == "__main__":
    unittest.main()
