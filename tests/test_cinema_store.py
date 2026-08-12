"""cinema_store 数据层。每个用例一个独立临时库，patch DB_PATH。"""

import os
import tempfile
import time
import unittest
from unittest import mock

import aiosqlite

import cinema_store as store
import database


def _video(video_id="a" * 16, rel_path="movie.mp4", **kw):
    now = time.time()
    row = {
        "video_id": video_id,
        "rel_path": rel_path,
        "display_name": rel_path,
        "size_bytes": 1024,
        "duration_sec": 600.0,
        "container": ".mp4",
        "playable": "ok",
        "first_seen_at": now,
        "updated_at": now,
    }
    row.update(kw)
    return row


class StoreTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        # cinema_store 走 database.get_db()，而它读的是 database 模块里的 DB_PATH
        patcher = mock.patch.object(database, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        async with aiosqlite.connect(self.db_path) as db:
            await store.ensure_cinema_tables(db)
            await db.commit()

    async def raw(self, sql, params=()):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    async def add_video(self, **kw):
        row = _video(**kw)
        async with aiosqlite.connect(self.db_path) as db:
            await store.upsert_video(db, row)
            await db.commit()
        return row


class TestVideos(StoreTestCase):
    async def test_upsert_twice_updates_path_keeps_one_row(self):
        """内容指纹相同、路径变了（用户改了片名）——只能有一行，且路径要更新。"""
        await self.add_video(rel_path="原名.mp4")
        await self.add_video(rel_path="改过的名字.mp4")
        rows = await self.raw("SELECT * FROM cinema_videos")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "改过的名字.mp4")

    async def test_get_and_list(self):
        await self.add_video(video_id="a" * 16, rel_path="a.mp4")
        await self.add_video(video_id="b" * 16, rel_path="b.mp4")
        got = await store.get_video("a" * 16)
        self.assertEqual(got["rel_path"], "a.mp4")
        self.assertIsNone(await store.get_video("nope"))
        self.assertEqual({v["video_id"] for v in await store.list_videos()},
                         {"a" * 16, "b" * 16})

    async def test_missing_videos_hidden_but_rows_kept(self):
        """文件不在了弹幕也不能删——用户可能只是把硬盘拔了。"""
        await self.add_video(video_id="a" * 16)
        await self.add_video(video_id="b" * 16, rel_path="b.mp4")
        async with aiosqlite.connect(self.db_path) as db:
            gone = await store.mark_videos_missing(db, {"a" * 16})
            await db.commit()
        self.assertEqual(gone, 1)
        self.assertEqual([v["video_id"] for v in await store.list_videos()], ["a" * 16])
        self.assertEqual(len(await store.list_videos(include_missing=True)), 2)
        self.assertEqual(len(await self.raw("SELECT * FROM cinema_videos")), 2)

    async def test_update_video_fields(self):
        await self.add_video()
        await store.update_video_fields("a" * 16, duration_sec=1234.5, pregen_status="running")
        got = await store.get_video("a" * 16)
        self.assertAlmostEqual(got["duration_sec"], 1234.5)
        self.assertEqual(got["pregen_status"], "running")

    async def test_update_video_fields_rejects_unknown_column(self):
        """字段名拼进 SQL，必须走白名单，否则是注入面。"""
        await self.add_video()
        with self.assertRaises(ValueError):
            await store.update_video_fields("a" * 16, **{"duration_sec=0; DROP TABLE x --": 1})


class TestDanmaku(StoreTestCase):
    async def _seed(self):
        await self.add_video()
        vid = "a" * 16
        await store.insert_danmaku([
            {"id": "d1", "video_id": vid, "t_sec": 10.0, "kind": "pregen", "text": "铺底1"},
            {"id": "d2", "video_id": vid, "t_sec": 95.0, "kind": "pregen", "text": "铺底2"},
            {"id": "d3", "video_id": vid, "t_sec": 100.0, "kind": "user", "text": "我说的", "session_id": "s1"},
            {"id": "d4", "video_id": vid, "t_sec": 102.0, "kind": "reply", "text": "回应", "session_id": "s1"},
            {"id": "d5", "video_id": vid, "t_sec": 500.0, "kind": "user", "text": "很晚说的", "session_id": "s1"},
            {"id": "d6", "video_id": vid, "t_sec": 103.0, "kind": "scene", "text": "她有点心疼", "session_id": "s1"},
        ])
        return vid

    async def test_bucket_computed_from_t_sec(self):
        """算错 bucket 会让窗口查询静默漏数据，集成层面看不出来。"""
        vid = await self._seed()
        rows = await self.raw("SELECT id, t_sec, bucket FROM cinema_danmaku ORDER BY t_sec")
        by_id = {r["id"]: r["bucket"] for r in rows}
        self.assertEqual(by_id["d1"], 0)     # 10 // 30
        self.assertEqual(by_id["d2"], 3)     # 95 // 30
        self.assertEqual(by_id["d5"], 16)    # 500 // 30

    async def test_list_danmaku_window_and_kind_filter(self):
        vid = await self._seed()
        got = await store.list_danmaku(vid, 90.0, 110.0)
        self.assertEqual({d["id"] for d in got}, {"d2", "d3", "d4", "d6"})
        self.assertEqual([d["t_sec"] for d in got], sorted(d["t_sec"] for d in got))

        users = await store.list_danmaku(vid, 0.0, 600.0, kinds=("user",))
        self.assertEqual({d["id"] for d in users}, {"d3", "d5"})

    async def test_window_across_bucket_boundary(self):
        """bucket 只是粗筛，跨桶的窗口不能漏。"""
        vid = await self._seed()
        got = await store.list_danmaku(vid, 0.0, 120.0)
        self.assertEqual({d["id"] for d in got}, {"d1", "d2", "d3", "d4", "d6"})

    async def test_pregen_never_bound_to_session(self):
        """pregen 是影片属性、跨会话共享。绑了 session，v2 的记忆就废了。"""
        await self.add_video()
        await store.insert_danmaku([
            {"id": "p1", "video_id": "a" * 16, "t_sec": 1.0, "kind": "pregen",
             "text": "铺底", "session_id": "s1"},   # 故意传了 session
        ])
        rows = await self.raw("SELECT session_id FROM cinema_danmaku WHERE id='p1'")
        self.assertEqual(rows[0]["session_id"], "")

    async def test_scene_bound_to_session(self):
        """scene 是这次观影里 AI 被触动的主动话，不该像铺底一样跨场次共享。"""
        await self.add_video()
        await store.insert_danmaku([
            {"id": "s1", "video_id": "a" * 16, "t_sec": 8.0, "kind": "scene",
             "text": "她这里好难过", "session_id": "sess-1"},
        ])
        rows = await self.raw("SELECT session_id FROM cinema_danmaku WHERE id='s1'")
        self.assertEqual(rows[0]["session_id"], "sess-1")

    async def test_delete_pregen_keeps_user_and_reply(self):
        vid = await self._seed()
        removed = await store.delete_danmaku_by_kind(vid, "pregen")
        self.assertEqual(removed, 2)
        self.assertEqual(await store.count_danmaku_by_kind(vid), {"user": 2, "reply": 1, "scene": 1})

    async def test_count_by_kind_zero_fills(self):
        await self.add_video()
        self.assertEqual(await store.count_danmaku_by_kind("a" * 16), {})

    async def test_duplicate_id_does_not_create_second_row(self):
        """id 由服务端 uuid4 生成、客户端不可控，所以这里只要求不长出第二行。"""
        vid = await self._seed()
        before = len(await self.raw("SELECT id FROM cinema_danmaku"))
        await store.insert_danmaku([
            {"id": "d1", "video_id": vid, "t_sec": 10.0, "kind": "pregen", "text": "重复"},
        ])
        self.assertEqual(len(await self.raw("SELECT id FROM cinema_danmaku")), before)


class TestPregenSegments(StoreTestCase):
    async def _init_segments(self, count=4):
        await self.add_video()
        vid = "a" * 16
        segs = [{"seg_index": i, "start_sec": i * 180.0, "end_sec": (i + 1) * 180.0}
                for i in range(count)]
        await store.init_pregen_segments(vid, segs)
        return vid

    async def test_claim_advances_and_returns_none_when_exhausted(self):
        vid = await self._init_segments(2)
        first = await store.claim_next_pending_segment(vid)
        second = await store.claim_next_pending_segment(vid)
        third = await store.claim_next_pending_segment(vid)
        self.assertEqual(first["seg_index"], 0)
        self.assertEqual(second["seg_index"], 1)
        self.assertIsNone(third)
        rows = await self.raw("SELECT status FROM cinema_pregen_segments")
        self.assertTrue(all(r["status"] == "running" for r in rows))

    async def test_pregen_done_sec_stops_at_gap(self):
        """「已连续铺底到第几秒」：中间有段没成，就停在那段的开头。"""
        vid = await self._init_segments(4)
        for i in (0, 1, 3):
            await store.finish_pregen_segment(vid, i, status="done", danmaku_count=8)
        await store.finish_pregen_segment(vid, 2, status="failed", error="模型抽风")

        prog = await store.pregen_progress(vid)
        self.assertEqual(prog["total"], 4)
        self.assertEqual(prog["done"], 3)
        self.assertEqual(prog["failed"], 1)
        # 段 2 的 start_sec = 360，不是段 3 的 end_sec = 720
        self.assertAlmostEqual(prog["done_sec"], 360.0, places=3)

    async def test_done_sec_covers_whole_film_when_all_done(self):
        vid = await self._init_segments(3)
        for i in range(3):
            await store.finish_pregen_segment(vid, i, status="done", danmaku_count=6)
        prog = await store.pregen_progress(vid)
        self.assertAlmostEqual(prog["done_sec"], 540.0, places=3)
        self.assertEqual(prog["failed"], 0)

    async def test_done_sec_zero_when_first_segment_pending(self):
        vid = await self._init_segments(3)
        await store.finish_pregen_segment(vid, 1, status="done", danmaku_count=6)
        prog = await store.pregen_progress(vid)
        self.assertAlmostEqual(prog["done_sec"], 0.0, places=3)

    async def test_attempts_counts_claim_as_first_try(self):
        """claim 本身就算第一次尝试，bump 补后续。三次尝试后库里必须是 3，
        因为 worker 用 attempts>=3 判定放弃——差一就会多跑或少跑一轮。"""
        vid = await self._init_segments(1)
        seg = await store.claim_next_pending_segment(vid)
        self.assertEqual(seg["attempts"], 1)
        self.assertEqual(await store.bump_pregen_attempt(vid, 0), 2)
        self.assertEqual(await store.bump_pregen_attempt(vid, 0), 3)
        rows = await self.raw("SELECT attempts FROM cinema_pregen_segments WHERE seg_index=0")
        self.assertEqual(rows[0]["attempts"], 3)

    async def test_init_replaces_old_plan(self):
        vid = await self._init_segments(4)
        await store.init_pregen_segments(vid, [{"seg_index": 0, "start_sec": 0.0, "end_sec": 90.0}])
        rows = await self.raw("SELECT * FROM cinema_pregen_segments")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["end_sec"], 90.0)


class TestSessions(StoreTestCase):
    async def test_session_lifecycle_and_counts(self):
        await self.add_video()
        vid = "a" * 16
        sid = await store.create_session(vid)
        self.assertTrue(sid)
        self.assertIsNotNone(await store.get_session(sid))

        await store.insert_danmaku([
            {"id": "u1", "video_id": vid, "t_sec": 5.0, "kind": "user", "text": "我说", "session_id": sid},
            {"id": "r1", "video_id": vid, "t_sec": 7.0, "kind": "reply", "text": "他回", "session_id": sid},
            {"id": "p1", "video_id": vid, "t_sec": 8.0, "kind": "pregen", "text": "铺底"},
        ])
        await store.touch_session(sid, 123.5)
        ended = await store.end_session(sid)
        self.assertEqual(ended["user_count"], 1)
        self.assertEqual(ended["reply_count"], 1)
        self.assertAlmostEqual(ended["last_pos_sec"], 123.5, places=3)

    async def test_session_transcript_excludes_pregen(self):
        """v2「看完写记忆」的入口：铺底吐槽不能混进「我们俩聊了什么」。"""
        await self.add_video()
        vid = "a" * 16
        sid = await store.create_session(vid)
        other = await store.create_session(vid)
        await store.insert_danmaku([
            {"id": "u1", "video_id": vid, "t_sec": 5.0, "kind": "user", "text": "我说", "session_id": sid},
            {"id": "r1", "video_id": vid, "t_sec": 7.0, "kind": "reply", "text": "他回", "session_id": sid},
            {"id": "p1", "video_id": vid, "t_sec": 6.0, "kind": "pregen", "text": "铺底"},
            {"id": "u2", "video_id": vid, "t_sec": 9.0, "kind": "user", "text": "别的场次", "session_id": other},
        ])
        rows = await store.session_transcript(sid)
        self.assertEqual([r["text"] for r in rows], ["我说", "他回"])

    async def test_end_missing_session_returns_falsy(self):
        """路由按 falsy 兜成「会话不存在」，所以不能返回带内容的 dict。"""
        self.assertFalse(await store.end_session("nope"))


class TestSessionNotes(StoreTestCase):
    async def test_session_notes_are_local_to_cinema_tables(self):
        await self.add_video()
        vid = "a" * 16
        sid = await store.create_session(vid)
        note_id = await store.insert_session_note({
            "session_id": sid,
            "video_id": vid,
            "start_sec": 0,
            "end_sec": 180,
            "summary": "两个人第一次正面冲突，A 明显在隐瞒什么。",
            "characters": "A 隐瞒；B 起疑",
            "mood": "紧张",
            "open_threads": "钥匙是谁放的",
        })
        self.assertTrue(note_id)
        notes = await store.list_session_notes(sid, limit=3)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["summary"], "两个人第一次正面冲突，A 明显在隐瞒什么。")
        self.assertEqual((await store.last_session_note(sid))["note_id"], note_id)
        tables = await self.raw(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
        )
        self.assertEqual(tables, [], "剧情摘要不应该为了工作上下文创建/写入主 memories 表")

    async def test_list_session_notes_before_sec_and_order(self):
        await self.add_video()
        vid = "a" * 16
        sid = await store.create_session(vid)
        for i, end in enumerate((120, 240, 360)):
            await store.insert_session_note({
                "session_id": sid, "video_id": vid,
                "start_sec": end - 120, "end_sec": end,
                "summary": f"第{i}段剧情推进",
            })
        notes = await store.list_session_notes(sid, before_sec=250, limit=3)
        self.assertEqual([n["end_sec"] for n in notes], [120.0, 240.0])


if __name__ == "__main__":
    unittest.main()
