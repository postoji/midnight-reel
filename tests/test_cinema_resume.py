"""「继续铺底」不能把已完成段的弹幕生成第二遍。

旧实现里 init_pregen_segments 无条件 DELETE 整个分段表重排成 pending，而
force=False 又不删弹幕，于是「继续」会把做完的段重跑一遍叠上去——同一时间点
两条不同的弹幕，且两轮文本不同所以按文本查重查不出来。

断言都用精确条数，不用「>0」——数量错一半这种 bug 只有精确值抓得住。
"""

import os
import tempfile
import time
import unittest

import aiosqlite

import cinema_store as store
import database


def _segs(n, span=180.0):
    return [{"seg_index": i, "start_sec": i * span, "end_sec": (i + 1) * span}
            for i in range(n)]


class ResumeTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self._orig = database.DB_PATH
        database.DB_PATH = self.db_path
        self.addCleanup(lambda: setattr(database, "DB_PATH", self._orig))
        async with aiosqlite.connect(self.db_path) as db:
            await store.ensure_cinema_tables(db)
            await db.commit()
        self.vid = "v" * 16

    async def raw(self, sql, params=()):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    async def _add_danmaku(self, seg_index, texts, kind="pregen"):
        await store.insert_danmaku([
            {"video_id": self.vid, "t_sec": seg_index * 180.0 + i, "kind": kind,
             "text": t, "seg_index": seg_index,
             "session_id": "" if kind == "pregen" else "s1"}
            for i, t in enumerate(texts)
        ])

    async def _finish(self, seg_index, n_danmaku, status="done"):
        await self._add_danmaku(seg_index, [f"seg{seg_index}第{i}条" for i in range(n_danmaku)])
        await store.finish_pregen_segment(self.vid, seg_index, status=status,
                                         danmaku_count=n_danmaku, model_key="m1")

    async def _seed(self, total=5, done_upto=3):
        """前 done_upto 段做完，其余留 pending。"""
        await store.init_pregen_segments(self.vid, _segs(total))
        for i in range(done_upto):
            await self._finish(i, 7)


class TestResumeKeepsDoneWork(ResumeTestCase):
    async def test_resume_does_not_touch_done_segments_danmaku(self):
        await self._seed(total=5, done_upto=3)
        before = await self.raw("SELECT id, text, seg_index FROM cinema_danmaku ORDER BY id")
        self.assertEqual(len(before), 21)          # 3 段 × 7 条

        stats = await store.init_pregen_segments(self.vid, _segs(5), resume=True)

        self.assertFalse(stats["rebuilt"])
        self.assertEqual(stats["kept"], 3)
        self.assertEqual(stats["requeued"], 2)
        self.assertEqual(stats["danmaku_removed"], 0)   # pending 段本来就没弹幕

        after = await self.raw("SELECT id, text, seg_index FROM cinema_danmaku ORDER BY id")
        self.assertEqual(before, after, "已完成段的弹幕被动过了")
        rows = await self.raw("SELECT seg_index, status, danmaku_count, model_key "
                              "FROM cinema_pregen_segments ORDER BY seg_index")
        self.assertEqual([r["status"] for r in rows],
                         ["done", "done", "done", "pending", "pending"])
        # done 段的记账不能被抹掉，否则进度显示会回退
        self.assertEqual([r["danmaku_count"] for r in rows[:3]], [7, 7, 7])
        self.assertEqual([r["model_key"] for r in rows[:3]], ["m1", "m1", "m1"])

    async def test_resume_requeues_failed_segment(self):
        await store.init_pregen_segments(self.vid, _segs(4))
        await self._finish(0, 7)
        await store.finish_pregen_segment(self.vid, 1, status="failed", error="模型超时")
        await self._finish(2, 7)

        stats = await store.init_pregen_segments(self.vid, _segs(4), resume=True)

        self.assertEqual(stats["kept"], 2)              # seg0 seg2
        self.assertEqual(stats["requeued"], 2)          # seg1(失败) seg3(未做)
        rows = await self.raw("SELECT seg_index, status, attempts, error "
                              "FROM cinema_pregen_segments ORDER BY seg_index")
        self.assertEqual([r["status"] for r in rows],
                         ["done", "pending", "done", "pending"])
        # 重排时要把上次的错误和尝试次数清掉，否则新一轮一上来就被当成试过 N 次
        self.assertEqual(rows[1]["error"], "")
        self.assertEqual(rows[1]["attempts"], 0)

    async def test_resume_deletes_danmaku_of_interrupted_running_segment(self):
        """running 段可能在被打断前已经写进了一部分弹幕，重排必须连它一起删，
        不然那半截会和重跑的结果叠在一起。"""
        await store.init_pregen_segments(self.vid, _segs(3))
        await self._finish(0, 7)
        await self._add_danmaku(1, ["半截甲", "半截乙"])
        await store.finish_pregen_segment(self.vid, 1, status="running", danmaku_count=2)

        stats = await store.init_pregen_segments(self.vid, _segs(3), resume=True)

        self.assertEqual(stats["danmaku_removed"], 2)
        texts = [r["text"] for r in await self.raw("SELECT text FROM cinema_danmaku")]
        self.assertNotIn("半截甲", texts)
        self.assertNotIn("半截乙", texts)
        self.assertEqual(len(texts), 7, "只该剩 seg0 那 7 条")

    async def test_resume_never_deletes_user_or_reply_danmaku(self):
        """观影对话不是铺底的产物，重排铺底绝不能碰它。"""
        await store.init_pregen_segments(self.vid, _segs(3))
        await self._finish(0, 7)
        await self._add_danmaku(1, ["我发的"], kind="user")
        await self._add_danmaku(1, ["他回的"], kind="reply")

        await store.init_pregen_segments(self.vid, _segs(3), resume=True)

        kinds = await store.count_danmaku_by_kind(self.vid)
        self.assertEqual(kinds.get("user"), 1)
        self.assertEqual(kinds.get("reply"), 1)


class TestResumeIsIdempotent(ResumeTestCase):
    async def test_repeated_resume_does_not_accumulate(self):
        """连点三次「继续」，弹幕总数必须不变。"""
        await self._seed(total=5, done_upto=3)
        for _ in range(3):
            await store.init_pregen_segments(self.vid, _segs(5), resume=True)
        n = (await self.raw("SELECT COUNT(*) c FROM cinema_danmaku"))[0]["c"]
        self.assertEqual(n, 21)

    async def test_progress_survives_resume(self):
        """continuous done_sec 不能因为重排而回退。"""
        await self._seed(total=5, done_upto=3)
        before = (await store.pregen_progress(self.vid))["done_sec"]
        await store.init_pregen_segments(self.vid, _segs(5), resume=True)
        after = await store.pregen_progress(self.vid)
        self.assertEqual(before, 540.0)
        self.assertEqual(after["done_sec"], 540.0)
        self.assertEqual(after["done"], 3)


class TestForceStillWipes(ResumeTestCase):
    async def test_no_resume_rebuilds_everything_to_pending(self):
        await self._seed(total=5, done_upto=3)
        stats = await store.init_pregen_segments(self.vid, _segs(5))
        self.assertTrue(stats["rebuilt"])
        self.assertEqual(stats["kept"], 0)
        self.assertEqual(stats["requeued"], 5)
        rows = await self.raw("SELECT status FROM cinema_pregen_segments")
        self.assertEqual({r["status"] for r in rows}, {"pending"})


class TestPlanChangeFallsBackToRebuild(ResumeTestCase):
    async def test_segment_count_change_forces_rebuild(self):
        """时长回填后段数变了，旧的 done 描述的是另一套切分，不能留。"""
        await self._seed(total=5, done_upto=3)
        stats = await store.init_pregen_segments(self.vid, _segs(8), resume=True)
        self.assertTrue(stats["rebuilt"])
        self.assertEqual(stats["kept"], 0)
        rows = await self.raw("SELECT status FROM cinema_pregen_segments")
        self.assertEqual(len(rows), 8)
        self.assertEqual({r["status"] for r in rows}, {"pending"})

    async def test_boundary_shift_forces_rebuild(self):
        """段数一样但边界挪了，同样不能对齐。"""
        await self._seed(total=4, done_upto=2)
        shifted = [{"seg_index": i, "start_sec": i * 200.0, "end_sec": (i + 1) * 200.0}
                   for i in range(4)]
        stats = await store.init_pregen_segments(self.vid, shifted, resume=True)
        self.assertTrue(stats["rebuilt"])
        rows = await self.raw("SELECT start_sec FROM cinema_pregen_segments "
                              "ORDER BY seg_index")
        self.assertEqual([r["start_sec"] for r in rows], [0.0, 200.0, 400.0, 600.0])

    async def test_tiny_float_drift_is_tolerated(self):
        """时长回填带来的浮点毛刺不该被当成边界变化，否则每次继续都全片重来。"""
        await self._seed(total=4, done_upto=2)
        drifted = [{"seg_index": i, "start_sec": i * 180.0 + 0.001,
                    "end_sec": (i + 1) * 180.0 - 0.002} for i in range(4)]
        stats = await store.init_pregen_segments(self.vid, drifted, resume=True)
        self.assertFalse(stats["rebuilt"], "浮点毛刺触发了整片重建")
        self.assertEqual(stats["kept"], 2)


class TestRunPregenWiring(ResumeTestCase):
    """路由传下来的 force 必须映射成 resume=not force。这一环断了修复就白做。"""

    async def test_force_false_maps_to_resume_true(self):
        import inspect

        import cinema_danmaku as dm
        src = inspect.getsource(dm.run_pregen)
        self.assertIn("resume=not force", src,
                      "run_pregen 没把 force 映射成 resume，「继续」还是会全片重跑")

    async def test_pregen_main_accepts_resume(self):
        import inspect

        import cinema_danmaku as dm
        sig = inspect.signature(dm._pregen_main)
        self.assertIn("resume", sig.parameters)
        src = inspect.getsource(dm._pregen_main)
        self.assertIn("resume=resume", src, "resume 没传给 init_pregen_segments")


if __name__ == "__main__":
    unittest.main()
