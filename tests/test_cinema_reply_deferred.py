"""被闸门挡下的弹幕必须迟到，不能消失。

2026-08-13 那场真实的失败：文字模型慢到 136 秒，期间主人连发「你还在吗？」「寒骸？」
两条，都在 generate_reply 开头被在途闸门 `return []` 掉了，前端也没有任何提示。
她看到的不是「慢」，是「不理我」——这是这个功能最伤人的失败方式。

所以这里验的都是时序行为，静态断言看不出来：
1. 在途期间进来的弹幕，等在途那次结束后要真的被回上
2. 只被冷却挡下的（没有在途）也得有人补发——这条最容易漏，因为没有「在途那次」去捞它
3. 挡下多条只能合成一条回上去，不能一起冲进去刷屏
4. 失败和超时要广播出去，否则前端的「正在想…」会一直转
"""

import asyncio
import json
import time
import unittest
from unittest import mock

import cinema_danmaku as dm
from test_cinema_reply_merge import SID, VID, ReplyMergeTestCase

KEY = f"{VID}:{SID}"


class DeferredTestCase(ReplyMergeTestCase):
    """真实常数太慢（冷却 8 秒、超时 45 秒），这里全部压小，只保留时序关系。"""

    COOLDOWN = 0.1
    MAX_WAIT = 3.0

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.statuses = []

        async def fake_status(video_id, session_id, status, detail=""):
            self.statuses.append({"video_id": video_id, "session_id": session_id,
                                  "status": status, "detail": detail})

        for attr, value in (
            ("REPLY_COOLDOWN_SEC", self.COOLDOWN),
            ("REPLY_QUIET_SEC", 0.05),
            ("REPLY_MERGE_WINDOW_SEC", 0.3),
            ("DEFERRED_MAX_WAIT_SEC", self.MAX_WAIT),
            ("_broadcast_reply_status", fake_status),
            ("_dump_reply_failure", lambda *a, **kw: None),
        ):
            p = mock.patch.object(dm, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def _gate_stream(self):
        """让模型卡住不返回，用来稳定造出「在途」这个状态。"""
        gate = asyncio.Event()

        async def slow_stream(messages, model_key, **kw):
            self.prompts.append(messages)
            await gate.wait()
            yield json.dumps([{"t": 1, "text": "我在呢"}], ensure_ascii=False)

        p = mock.patch("ai_providers.stream_ai", slow_stream)
        p.start()
        self.addCleanup(p.stop)
        return gate

    async def _wait_inflight(self, timeout=2.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if dm._reply_inflight.get(KEY):
                return True
            await asyncio.sleep(0.02)
        self.fail("等不到在途状态，测试前提就没成立")

    async def _wait_drained(self, timeout=8.0):
        """等补发跑完：池子空 + 没有在跑的补发协程。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            task = dm._drain_tasks.get(KEY)
            if not dm._deferred_user_texts.get(KEY) and (task is None or task.done()):
                if task is not None:
                    await task
                return
            await asyncio.sleep(0.05)
        self.fail(f"补发没跑完：池子={dm._deferred_user_texts.get(KEY)!r} "
                  f"任务={dm._drain_tasks.get(KEY)!r}")


class TestDeferredWhileInflight(DeferredTestCase):
    async def test_danmaku_during_inflight_is_answered_not_dropped(self):
        """在途期间发的那条，等在途结束后必须真的回上去。
        原实现直接 return []，这条弹幕就永远没有回应。"""
        gate = self._gate_stream()
        first = asyncio.create_task(self._send("这段看不明白", danmaku_id="d1"))
        await self._wait_inflight()

        second = await self._send("你还在吗？", danmaku_id="d2")
        self.assertEqual(second, [], "在途期间应该先攒着，不该当场生成")
        self.assertEqual(len(dm._deferred_user_texts.get(KEY) or []), 1,
                         "被挡下的弹幕没进队列——这就是被丢了")

        gate.set()
        self.assertEqual(len(await first), 1, "在途那次自己的回应丢了")
        await self._wait_drained()

        self.assertEqual(len(self.inserted), 2,
                         f"应该有 2 条回应（在途那次 + 迟到那次），实际 {len(self.inserted)} 条")
        self.assertIn("你还在吗？", self.prompts[-1][-1]["content"],
                      "迟到的回应没带上被挡下的那条弹幕")
        self.assertEqual(self.inserted[-1]["reply_to"], "d2",
                         "迟到的回应该挂在被挡下那条弹幕上")

    async def test_no_dropped_status_when_it_eventually_lands(self):
        """真回上去了就不能广播失败，否则前端会显示「她没接上话」但弹幕又飞出来了。"""
        gate = self._gate_stream()
        first = asyncio.create_task(self._send("这段看不明白"))
        await self._wait_inflight()
        await self._send("你还在吗？")
        gate.set()
        await first
        await self._wait_drained()
        self.assertEqual(len(self.inserted), 2, "前提没成立：迟到那条根本没回上")
        self.assertEqual([s["status"] for s in self.statuses], [],
                         f"回上去了却广播了状态：{self.statuses}")


class TestDeferredByCooldownOnly(DeferredTestCase):
    """只被冷却挡下、没有在途的那条。这条路径没有「在途那次」去捞它，
    所以必须在挡下的当场就起补发协程——写这组测试时才发现原来漏了。"""

    async def test_cooldown_blocked_danmaku_still_gets_answered(self):
        rows1 = await self._send("第一条", danmaku_id="d1")
        self.assertEqual(len(rows1), 1)
        self.assertFalse(dm._reply_inflight.get(KEY), "在途标记该已经放掉了")

        rows2 = await self._send("紧接着第二条", danmaku_id="d2")
        self.assertEqual(rows2, [], "冷却期内不该当场生成")
        self.assertIsNotNone(dm._drain_tasks.get(KEY),
                             "冷却挡下后没人补发，这条弹幕会烂在池子里")

        await self._wait_drained()
        self.assertEqual(len(self.inserted), 2,
                         "冷却过后没把攒下的那条回上去")
        self.assertIn("紧接着第二条", self.prompts[-1][-1]["content"])

    async def test_drain_waits_for_cooldown_instead_of_bypassing_it(self):
        """补发要等冷却，不能绕过——冷却是防刷屏用的，迟到不等于可以加塞。"""
        await self._send("第一条")
        t0 = time.monotonic()
        await self._send("紧接着第二条")
        await self._wait_drained()
        self.assertGreaterEqual(time.monotonic() - t0, self.COOLDOWN,
                                "补发绕过了冷却，两条回应会挤在一起")


class TestDeferredMerge(DeferredTestCase):
    async def test_multiple_blocked_danmaku_merge_into_one_reply(self):
        """挡下三条只能补一条。每条各回一条就是当场刷屏，
        比丢掉还糟——她会看到寒骸突然连吼三句。"""
        gate = self._gate_stream()
        first = asyncio.create_task(self._send("这段看不明白"))
        await self._wait_inflight()
        for txt in ("你还在吗？", "寒骸？", "喂"):
            await self._send(txt)
        self.assertEqual(len(dm._deferred_user_texts.get(KEY) or []), 3)

        gate.set()
        await first
        await self._wait_drained()

        self.assertEqual(len(self.inserted), 2,
                         f"应该是 1 条在途回应 + 1 条合并补发，实际 {len(self.inserted)} 条")
        merged = self.prompts[-1][-1]["content"]
        for txt in ("你还在吗？", "寒骸？", "喂"):
            self.assertIn(txt, merged, f"合并时漏了「{txt}」")

    async def test_only_one_drain_coroutine_per_session(self):
        """每条被挡的弹幕各起一个协程的话，冷却一过它们会同时冲进去。"""
        gate = self._gate_stream()
        first = asyncio.create_task(self._send("这段看不明白"))
        await self._wait_inflight()
        for txt in ("一", "二", "三"):
            await self._send(txt)
        live = [t for t in dm._drain_tasks.values() if not t.done()]
        self.assertLessEqual(len(live), 1, f"起了 {len(live)} 个补发协程")
        gate.set()
        await first
        await self._wait_drained()

    async def test_pool_is_capped_and_keeps_the_newest(self):
        """池子有上限，满了丢最早那条——补发要接的是最新画面。"""
        with mock.patch.object(dm, "DEFERRED_MAX_TEXTS", 2):
            dm._reply_inflight[KEY] = True   # 卡住不放，让补发协程一直等
            try:
                for txt in ("一", "二", "三", "四"):
                    await self._send(txt)
                pool = dm._deferred_user_texts.get(KEY) or []
                self.assertEqual([p["text"] for p in pool], ["三", "四"],
                                 "上限没生效，或者丢错了方向（该丢最早的）")
            finally:
                dm._reply_inflight.pop(KEY, None)


class TestDeferredGivesUpLoudly(DeferredTestCase):
    MAX_WAIT = 0.4

    async def test_timeout_broadcasts_dropped(self):
        """等太久了就别再补一条对不上画面的回应，但必须让前端把「正在想」收掉，
        否则那三个点会一直转到用户离开播放页。"""
        dm._reply_inflight[KEY] = True       # 永远不放，逼补发协程超时
        try:
            await self._send("你还在吗？")
            end = time.monotonic() + 5.0
            while time.monotonic() < end and not self.statuses:
                await asyncio.sleep(0.05)
        finally:
            dm._reply_inflight.pop(KEY, None)

        self.assertTrue(self.statuses, "超时了却没广播，前端会一直转")
        self.assertEqual(self.statuses[-1]["status"], "dropped")
        self.assertEqual(self.statuses[-1]["session_id"], SID)
        self.assertEqual(self.inserted, [], "超时后不该再补回应")
        self.assertFalse(dm._deferred_user_texts.get(KEY), "超时后池子没清")

    async def test_deadline_counts_from_the_danmaku_not_the_coroutine(self):
        """截止时间按弹幕进池的时刻算。按协程启动时刻算的话，每次换人接手
        都把表拨回去，用户实际能等到远超上限。"""
        dm._deferred_user_texts[KEY] = [{
            "text": "很久以前那条", "id": "old",
            "now_sec": 10.0, "at": time.time() - (self.MAX_WAIT + 1.0),
        }]
        await dm._drain_deferred(VID, SID, "假模型")
        self.assertEqual([s["status"] for s in self.statuses], ["dropped"],
                         "早就该放弃的弹幕又被补发了")
        self.assertEqual(self.inserted, [])


class TestModelFailureIsVisible(DeferredTestCase):
    async def test_unusable_model_output_broadcasts_failed(self):
        """模型吐了但解析不出弹幕——原来是静默 return []，
        前端和「被无视」长得一模一样。"""
        async def junk(messages, model_key, **kw):
            self.prompts.append(messages)
            yield "抱歉，我无法完成这个请求。"

        with mock.patch("ai_providers.stream_ai", junk):
            rows = await self._send("这段看不明白")
        self.assertEqual(rows, [])
        self.assertEqual([s["status"] for s in self.statuses], ["failed"],
                         "生成失败没广播出去")

    async def test_exception_broadcasts_failed(self):
        """线路超时、连接断这类异常也要让前端知道。"""
        async def boom(messages, model_key, **kw):
            raise TimeoutError("线路超时")
            yield ""    # noqa: 让它成为 async generator

        with mock.patch("ai_providers.stream_ai", boom):
            rows = await self._send("这段看不明白")
        self.assertEqual(rows, [])
        self.assertEqual([s["status"] for s in self.statuses], ["failed"])
        self.assertEqual(self.statuses[-1]["detail"], "TimeoutError")


if __name__ == "__main__":
    unittest.main()
