"""预生成全流程。mock 掉 simple_ai_call，跑一部 3 段的假影片。

这里验的是「段内相对秒 → 绝对秒」的加法、重试计数、失败不毁全片、
以及没字幕没视觉时必须报错而不是静默生成幻觉弹幕。
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import aiosqlite

import cinema_danmaku as dm
import cinema_store as store
import database

VID = "f" * 16


def _fake_reply(n=3):
    return json.dumps([{"t": 10 + i * 20, "text": f"第{i}条"} for i in range(n)],
                      ensure_ascii=False)


class PregenTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        for target, attr, value in (
            (database, "DB_PATH", self.db_path),
            (dm, "PREGEN_CONCURRENCY", 1),   # 串行，让 recent_texts 的传递可断言
        ):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

        async with aiosqlite.connect(self.db_path) as db:
            await store.ensure_cinema_tables(db)
            now = time.time()
            await store.upsert_video(db, {
                "video_id": VID, "rel_path": "movie.mp4", "display_name": "假电影",
                "size_bytes": 1024, "duration_sec": 540.0, "container": ".mp4",
                "playable": "ok", "subtitle_path": "movie.srt", "subtitle_cues": 30,
                "first_seen_at": now, "updated_at": now,
            })
            await db.commit()

        # 基线是「有字幕的正常电影」：每段都有台词 → 走 subtitle 档、抽帧数 0。
        # 不给 cue 的话会撞上「没字幕又不能看图」那道闸，所有用例都被拦。
        from cinema_subtitles import Cue
        cues = [Cue(start=float(t), end=float(t) + 2.0, text=f"台词{t}")
                for t in range(5, 540, 20)]
        self._broadcasts = []
        p = mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=cues))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(dm, "model_has_vision", lambda k: False)
        p.start()
        self.addCleanup(p.stop)

        fake_mgr = mock.MagicMock()
        fake_mgr.broadcast = mock.AsyncMock(
            side_effect=lambda msg: self._broadcasts.append(msg)
        )
        p = mock.patch.dict("sys.modules", {"ws": mock.MagicMock(manager=fake_mgr)})
        p.start()
        self.addCleanup(p.stop)

    def _patch_ai(self, side_effect):
        p = mock.patch("ai_providers.simple_ai_call", mock.AsyncMock(side_effect=side_effect))
        self.ai = p.start()
        self.addCleanup(p.stop)
        return self.ai

    async def raw(self, sql, params=()):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]


class TestHappyPath(PregenTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 有字幕文件但整片没 cue → 走 frames 档；model 没视觉 → frame_urls 空
        self._patch_ai(lambda *a, **kw: _fake_reply(3))
        await dm._pregen_main(VID, model_key="任意")

    async def test_all_segments_done(self):
        rows = await self.raw("SELECT seg_index, status, danmaku_count FROM cinema_pregen_segments "
                              "ORDER BY seg_index")
        self.assertEqual(len(rows), 3)          # 540 / 180
        self.assertEqual([r["status"] for r in rows], ["done"] * 3)
        self.assertEqual([r["danmaku_count"] for r in rows], [3, 3, 3])

    async def test_danmaku_t_sec_inside_own_segment(self):
        """验证「段内相对秒 → 绝对秒」的加法。忘了加 start_sec，
        所有弹幕都会挤在片头，播放时后半段一条都没有。"""
        rows = await self.raw("SELECT t_sec, seg_index FROM cinema_danmaku ORDER BY t_sec")
        self.assertEqual(len(rows), 9)
        for r in rows:
            lo = r["seg_index"] * 180.0
            self.assertGreaterEqual(r["t_sec"], lo)
            self.assertLessEqual(r["t_sec"], lo + 180.0)
        # 段 2 的弹幕必须真的在 360 秒之后，不是全挤在 0-180
        seg2 = [r["t_sec"] for r in rows if r["seg_index"] == 2]
        self.assertTrue(all(t >= 360.0 for t in seg2), seg2)

    async def test_all_pregen_kind_with_empty_session(self):
        """pregen 绑了 session，v2 的记忆就废了。"""
        rows = await self.raw("SELECT DISTINCT kind, session_id FROM cinema_danmaku")
        self.assertEqual(rows, [{"kind": "pregen", "session_id": ""}])

    async def test_video_marked_done_and_done_sec_covers_film(self):
        v = await store.get_video(VID)
        self.assertEqual(v["pregen_status"], "done")
        self.assertAlmostEqual(v["pregen_done_sec"], 540.0, places=3)

    async def test_progress_broadcast_sent(self):
        kinds = [b["type"] for b in self._broadcasts]
        self.assertIn("cinema_pregen_progress", kinds)
        self.assertIn("cinema_danmaku_new", kinds)


class TestRecentTexts(PregenTestCase):
    async def test_previous_segment_texts_reach_next_prompt(self):
        """防重复的关键：上一段生成的弹幕要出现在下一段的 system prompt 里。
        没有它，模型会在第 3 段和第 20 段发出几乎一样的话。"""
        seen_prompts = []

        async def fake(messages, model_key, **kw):
            seen_prompts.append(messages[0]["content"])
            n = len(seen_prompts)
            return json.dumps([{"t": 5, "text": f"第{n}段独有的话"}], ensure_ascii=False)

        self._patch_ai(fake)
        await dm._pregen_main(VID, model_key="任意")

        self.assertEqual(len(seen_prompts), 3)
        self.assertNotIn("第1段独有的话", seen_prompts[0])   # 第一段还没有历史
        self.assertIn("第1段独有的话", seen_prompts[1])
        self.assertIn("第2段独有的话", seen_prompts[2])


class TestFailureIsolation(PregenTestCase):
    async def test_failed_segment_retries_then_next_continues(self):
        """一段失败不该毁掉整片。"""
        calls = {"n": 0}

        async def fake(messages, model_key, **kw):
            calls["n"] += 1
            if "第 2 段" in messages[1]["content"]:
                raise RuntimeError("模型抽风")
            return _fake_reply(2)

        self._patch_ai(fake)
        with mock.patch.object(dm.asyncio, "sleep", mock.AsyncMock()):   # 别真等退避
            await dm._pregen_main(VID, model_key="任意")

        rows = await self.raw("SELECT seg_index, status, attempts FROM cinema_pregen_segments "
                              "ORDER BY seg_index")
        by_idx = {r["seg_index"]: r for r in rows}
        self.assertEqual(by_idx[1]["status"], "failed")
        self.assertEqual(by_idx[1]["attempts"], 3)     # claim 算第一次 + bump 两次
        self.assertEqual(by_idx[0]["status"], "done")
        self.assertEqual(by_idx[2]["status"], "done")

        v = await store.get_video(VID)
        self.assertEqual(v["pregen_status"], "partial")
        # 「已连续铺底到第几秒」停在失败段的开头
        self.assertAlmostEqual(v["pregen_done_sec"], 180.0, places=3)

    async def test_empty_model_output_counts_as_failure(self):
        """模型返回空数组不能当成功——那样段标 done 但一条弹幕都没有。"""
        self._patch_ai(lambda *a, **kw: "[]")
        with mock.patch.object(dm.asyncio, "sleep", mock.AsyncMock()):
            await dm._pregen_main(VID, model_key="任意")
        rows = await self.raw("SELECT status FROM cinema_pregen_segments")
        self.assertEqual({r["status"] for r in rows}, {"failed"})
        self.assertEqual((await store.get_video(VID))["pregen_status"], "failed")


class TestGuards(PregenTestCase):
    async def test_no_subtitle_no_vision_fails_with_model_name(self):
        """最坏情况是「看起来能用其实全是幻觉」。没字幕又不能看图，
        必须明确报错并说清是哪个模型的问题。"""
        self._patch_ai(lambda *a, **kw: _fake_reply(3))
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])):
            await dm._pregen_main(VID, model_key="没视觉的模型")

        self.assertEqual((await store.get_video(VID))["pregen_status"], "failed")
        self.ai.assert_not_awaited()    # 一次模型调用都不该发生
        errs = [b["data"].get("error", "") for b in self._broadcasts
                if b["type"] == "cinema_pregen_progress"]
        self.assertTrue(any("没视觉的模型" in e for e in errs), errs)

    async def test_zero_duration_fails_before_calling_model(self):
        self._patch_ai(lambda *a, **kw: _fake_reply(3))
        await store.update_video_fields(VID, duration_sec=0)
        await dm._pregen_main(VID, model_key="任意")
        self.assertEqual((await store.get_video(VID))["pregen_status"], "failed")
        self.ai.assert_not_awaited()

    async def test_force_clears_old_pregen_only(self):
        """重新生成只清铺底，用户和 AI 回应的弹幕不能被清掉。"""
        await store.insert_danmaku([
            {"id": "u1", "video_id": VID, "t_sec": 5.0, "kind": "user", "text": "我说的", "session_id": "s1"},
            {"id": "p1", "video_id": VID, "t_sec": 6.0, "kind": "pregen", "text": "旧铺底"},
        ])
        with mock.patch.object(dm, "MODELS", {"任意": {"vision": False}}), \
             mock.patch.object(dm, "_pregen_main", mock.AsyncMock()):
            await dm.run_pregen(VID, model_key="任意", force=True)
            await asyncio.sleep(0)
        left = await self.raw("SELECT id, kind FROM cinema_danmaku ORDER BY id")
        self.assertEqual(left, [{"id": "u1", "kind": "user"}])


class TestClearPregen(PregenTestCase):
    """「清空铺底」必须把弹幕、分段状态、影片状态三处一起清干净。

    实测踩过的坑：在生成过程中点清空，已经 claim 到段的协程还在等模型返回，
    删完之后它才把自己那批写进来——结果清空了却剩下最后两段（并发数）的弹幕，
    看起来像随机残留。而且段状态留在 done 时，进度只看分段表，界面会一直显示
    「已铺到 9:00」、进度条不消失，而弹幕数是 0。
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._patch_ai(lambda *a, **kw: _fake_reply(3))
        await dm._pregen_main(VID, model_key="任意")

    async def test_clears_danmaku_and_resets_segments(self):
        res = await dm.clear_pregen(VID)
        self.assertEqual(res["removed"], 9)
        rows = await self.raw("SELECT status, danmaku_count, attempts, model_key "
                              "FROM cinema_pregen_segments ORDER BY seg_index")
        self.assertEqual([r["status"] for r in rows], ["pending"] * 3,
                         "段状态没打回 pending，下次不带 force 的生成会整片跳过")
        self.assertEqual([r["danmaku_count"] for r in rows], [0] * 3)
        self.assertEqual([r["model_key"] for r in rows], [""] * 3)
        video = await store.get_video(VID)
        self.assertEqual(video["pregen_status"], "none")
        self.assertEqual(video["pregen_done_sec"], 0)

    async def test_progress_reports_zero_after_clear(self):
        """进度只读分段表，不看弹幕表。段不重置就会出现「已铺到 9:00、
        可以开播」而库里一条弹幕都没有——开播后整片是安静的。"""
        before = await dm.video_pregen_summary(VID)
        self.assertTrue(before["playable_now"])          # 前置：确实是满的
        await dm.clear_pregen(VID)
        after = await dm.video_pregen_summary(VID)
        self.assertEqual(after["done"], 0)
        self.assertEqual(after["done_sec"], 0.0, "清空后还报「已铺到」")
        self.assertFalse(after["playable_now"], "一条弹幕都没有却说可以开播")
        self.assertEqual(after["counts"].get("pregen", 0), 0)

    async def test_user_and_reply_survive_clear(self):
        await store.insert_danmaku([
            {"id": "u1", "video_id": VID, "t_sec": 5.0, "kind": "user",
             "text": "我说的", "session_id": "s1"},
            {"id": "r1", "video_id": VID, "t_sec": 6.0, "kind": "reply",
             "text": "他回的", "session_id": "s1"},
        ])
        await dm.clear_pregen(VID)
        left = await self.raw("SELECT id FROM cinema_danmaku ORDER BY id")
        self.assertEqual([r["id"] for r in left], ["r1", "u1"])

    async def test_waits_for_inflight_segment_before_deleting(self):
        """在途的段必须先收尾再删，否则它写进来的弹幕会活过清空。

        构造：让模型调用卡住，清空发起时段 0 正在等返回；放开之后它会
        insert 一批。如果 clear 不等这个任务，那批就留在库里。
        """
        await dm.clear_pregen(VID)          # 先回到干净状态
        gate = asyncio.Event()
        calls = []

        async def slow_ai(*a, **kw):
            calls.append(1)
            await gate.wait()
            return _fake_reply(3)

        p = mock.patch("ai_providers.simple_ai_call", mock.AsyncMock(side_effect=slow_ai))
        p.start()
        self.addCleanup(p.stop)

        with mock.patch.object(dm, "MODELS", {"任意": {"vision": False}}):
            await dm.run_pregen(VID, model_key="任意")
        while not calls:                     # 等第一段真的进到模型调用里
            await asyncio.sleep(0.01)

        clear_task = asyncio.create_task(dm.clear_pregen(VID, wait_sec=5.0))
        await asyncio.sleep(0.05)
        gate.set()                           # 放开在途的段，它会 insert
        res = await clear_task

        left = await self.raw("SELECT COUNT(*) c FROM cinema_danmaku WHERE kind='pregen'")
        self.assertEqual(left[0]["c"], 0,
                         f"在途段的弹幕活过了清空（removed={res['removed']}）")
        rows = await self.raw("SELECT status FROM cinema_pregen_segments")
        self.assertEqual({r["status"] for r in rows}, {"pending"})

    async def test_clear_does_not_hang_forever_on_stuck_task(self):
        """模型卡死时清空也得在 wait_sec 之后返回，不能把请求挂住。

        必须等模型调用真的进去了再清——取消只是置标志位，worker 在循环开头
        就检查它，没 claim 到段的话会立刻退出，那样任务秒结束，等多久都无所谓，
        这条测试就成了空跑。
        """
        await dm.clear_pregen(VID)
        never = asyncio.Event()
        self.addCleanup(never.set)
        entered = asyncio.Event()

        async def stuck_ai(*a, **kw):
            entered.set()
            await never.wait()
            return _fake_reply(1)

        p = mock.patch("ai_providers.simple_ai_call", mock.AsyncMock(side_effect=stuck_ai))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch.object(dm, "MODELS", {"任意": {"vision": False}}):
            await dm.run_pregen(VID, model_key="任意")
        await asyncio.wait_for(entered.wait(), timeout=5.0)

        t0 = asyncio.get_running_loop().time()
        await asyncio.wait_for(dm.clear_pregen(VID, wait_sec=0.3), timeout=5.0)
        elapsed = asyncio.get_running_loop().time() - t0
        self.assertLess(elapsed, 2.0, f"清空等了 {elapsed:.1f} 秒还没返回")

        never.set()
        task = dm._pregen_tasks.get(VID)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
