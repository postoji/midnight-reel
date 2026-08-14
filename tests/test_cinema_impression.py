"""观影观后感：结束观影 → 总结弹幕 → 写进主记忆库。

三条产品要求各自对应的断言：
  1 点结束就自动写   → 有用户弹幕的场次必须落一条 memories 行
  2 观后感不能被删   → 拿 memory.py 真正那句 DELETE 打过去，必须删不掉
  3 重看要分场次     → 换清晰度重下（video_id 变了）仍然认得出「第二次」
"""

import asyncio
import os
import tempfile
import time
import unittest
from unittest import mock

import aiosqlite

import cinema_danmaku as dm
import cinema_store as store
import database
import memory

VID = "a" * 16
TITLE = "扯淡地球史"

_MEMORIES_DDL = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    type TEXT DEFAULT 'event',
    created_at REAL NOT NULL,
    source_conv TEXT,
    embedding BLOB,
    keywords TEXT DEFAULT '',
    importance REAL DEFAULT 0.5,
    source_start_ts REAL,
    source_end_ts REAL,
    evidence_summary TEXT DEFAULT '',
    evidence_detail_level TEXT DEFAULT 'summary',
    compression_stage INTEGER DEFAULT 0,
    archive_state TEXT DEFAULT 'active'
)
"""

_SYNC_EVENTS_DDL = """
CREATE TABLE sync_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
)
"""


class ImpressionTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self._patch(database, "DB_PATH", self.db_path)

        async with aiosqlite.connect(self.db_path) as db:
            await store.ensure_cinema_tables(db)
            await db.execute(_MEMORIES_DDL)
            await db.execute(_SYNC_EVENTS_DDL)
            await self._add_video(db, VID, TITLE)
            await db.commit()

        # 人设固定，让 prompt 可断言；不然会去读真实 worldbook
        self._patch(dm, "_persona", lambda: ("寒骸", "话不多但护着人"))
        self._patch(dm, "_cinema_private_context",
                    mock.AsyncMock(return_value="[私聊上下文]\n帕斯：今天有点累"))
        self._patch(dm, "get_cinema_model_key", lambda: "fake-model")
        self.ai_calls = []
        self._patch_ai("看完了。他一直在骂那个反派，我在旁边笑他。")
        self._patch(memory, "get_embedding", mock.AsyncMock(return_value=[0.1] * 8))
        self.broadcasts = []
        fake_mgr = mock.MagicMock()
        fake_mgr.broadcast = mock.AsyncMock(
            side_effect=lambda msg: self.broadcasts.append(msg))
        p = mock.patch.dict("sys.modules", {"ws": mock.MagicMock(manager=fake_mgr)})
        p.start()
        self.addCleanup(p.stop)

    async def asyncTearDown(self):
        # 观后感是 create_task 后台写的，不等它收尾就删临时库会撞 WinError 32
        for _ in range(200):
            pending = [t for t in asyncio.all_tasks()
                       if t is not asyncio.current_task() and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=2.0)

    def _patch(self, target, attr, value):
        p = mock.patch.object(target, attr, value)
        p.start()
        self.addCleanup(p.stop)

    def _patch_ai(self, *replies):
        """记下每次调用的 messages，好断言 prompt 里到底喂了什么。"""
        queue = list(replies)

        async def fake(messages, model_key, temperature=None, *, trace_label=""):
            self.ai_calls.append(messages)
            return queue.pop(0) if len(queue) > 1 else queue[0]

        p = mock.patch("ai_providers.simple_ai_call", mock.AsyncMock(side_effect=fake))
        self.ai = p.start()
        self.addCleanup(p.stop)

    async def _add_video(self, db, video_id, title):
        now = time.time()
        await store.upsert_video(db, {
            "video_id": video_id, "rel_path": f"{video_id}.mp4", "display_name": title,
            "size_bytes": 1024, "duration_sec": 600.0, "container": ".mp4",
            "playable": "ok", "first_seen_at": now, "updated_at": now,
        })

    async def raw(self, sql, params=()):
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    async def _watch(self, video_id=VID, title=TITLE, *, user_texts=("这反派好烦",),
                     reply_texts=("嗯，我也想打他",), pregen_texts=()):
        """跑一场完整观影：建会话、塞弹幕、结束、写观后感。"""
        sid = await store.create_session(video_id, title)
        items = []
        for i, t in enumerate(user_texts):
            items.append({"video_id": video_id, "t_sec": 30.0 + i * 10, "kind": "user",
                          "text": t, "session_id": sid})
        for i, t in enumerate(reply_texts):
            items.append({"video_id": video_id, "t_sec": 32.0 + i * 10, "kind": "reply",
                          "text": t, "session_id": sid})
        for i, t in enumerate(pregen_texts):
            items.append({"video_id": video_id, "t_sec": 40.0 + i * 10, "kind": "pregen",
                          "text": t, "session_id": ""})
        if items:
            await store.insert_danmaku(items)
        await store.touch_session(sid, 590.0)
        await store.end_session(sid)
        return sid, await dm.write_session_impression(sid)


class TestWritesImpression(ImpressionTestCase):
    async def test_session_with_user_danmaku_writes_one_memory(self):
        sid, out = await self._watch()
        self.assertTrue(out["ok"], out)
        rows = await self.raw("SELECT * FROM memories")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "看完了。他一直在骂那个反派，我在旁边笑他。")
        self.assertEqual(rows[0]["type"], dm.IMPRESSION_MEMORY_TYPE)
        self.assertEqual(rows[0]["id"], out["memory_id"])
        # 会话要指回记忆，否则「第几次看」数不出来
        sess = await store.get_session(sid)
        self.assertEqual(sess["memory_id"], out["memory_id"])

    async def test_embedding_written_so_it_can_surface(self):
        # embedding 为空的记忆 recall_memories / build_surfacing_memories 都会跳过，
        # 那观后感就永远不会在主聊天里被想起来
        await self._watch()
        rows = await self.raw("SELECT embedding FROM memories")
        self.assertIsNotNone(rows[0]["embedding"])
        self.assertEqual(len(rows[0]["embedding"]), 8 * 4)   # 8 个 float32

    async def test_silent_session_writes_nothing(self):
        _sid, out = await self._watch(user_texts=(), reply_texts=())
        self.assertEqual(out.get("skipped"), "no_user_danmaku")
        self.assertEqual(await self.raw("SELECT * FROM memories"), [])
        self.assertEqual(self.ai.await_count, 0)   # 连模型都不该调

    async def test_second_end_is_idempotent(self):
        sid, first = await self._watch()
        again = await dm.write_session_impression(sid)
        self.assertEqual(again.get("skipped"), "already_written")
        self.assertEqual(again["memory_id"], first["memory_id"])
        self.assertEqual(len(await self.raw("SELECT * FROM memories")), 1)
        self.assertEqual(self.ai.await_count, 1)

    async def test_pregen_danmaku_excluded_from_prompt(self):
        # 铺底弹幕是影片属性、跨会话共享，混进来观后感就变成 AI 自言自语的摘要
        await self._watch(user_texts=("这反派好烦",),
                          pregen_texts=("铺底吐槽甲", "铺底吐槽乙"))
        body = self.ai_calls[0][1]["content"]
        self.assertIn("这反派好烦", body)
        self.assertNotIn("铺底吐槽甲", body)
        self.assertNotIn("铺底吐槽乙", body)

    async def test_impression_prompt_injects_private_chat_context(self):
        await self._watch()
        self.assertIn("[私聊上下文]", self.ai_calls[0][0]["content"])
        self.assertIn("今天有点累", self.ai_calls[0][0]["content"])


class TestImpressionSurvivesDeletion(ImpressionTestCase):
    """要求 2：影片会被删掉腾空间，观后感不能跟着没。"""

    async def test_real_delete_query_cannot_see_impression(self):
        # 不是自己重写一遍 SQL 来自我验证，是直接调 memory.py 生产环境那个删除函数
        _sid, out = await self._watch()
        mem_id = out["memory_id"]
        await self.raw("SELECT 1")  # 确保上面的写入已提交

        deleted = await memory._delete_main_daily_ids({mem_id})
        self.assertEqual(deleted, 0)
        self.assertEqual(len(await self.raw("SELECT * FROM memories WHERE id=?", (mem_id,))), 1)

    async def test_same_delete_query_does_remove_a_daily_row(self):
        """反向对照：同一个函数对 daily 行是真的会删。

        没有这条，上一条可能只是因为函数本身坏了（比如永远删 0 行）而侥幸通过。
        """
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO memories (id, content, type, created_at, compression_stage) "
                "VALUES ('mem_daily','今天的日常','daily',?,0)", (time.time(),))
            await db.commit()
        deleted = await memory._delete_main_daily_ids({"mem_daily"})
        self.assertEqual(deleted, 1)
        self.assertEqual(await self.raw("SELECT * FROM memories WHERE id='mem_daily'"), [])

    async def test_impression_type_not_in_summary_types(self):
        # 删除条件写死了 LOWER(type) IN SUMMARY_MEMORY_TYPES - {seeky_compressed}，
        # 所以「不在这个集合里」就是免疫的充分条件。哪天有人把 cinema 加进去，这条会炸
        self.assertNotIn(dm.IMPRESSION_MEMORY_TYPE, memory.SUMMARY_MEMORY_TYPES)
        self.assertEqual(memory.memory_kind_for_type(dm.IMPRESSION_MEMORY_TYPE), "long_term")

    async def test_impression_survives_video_row_gone(self):
        # 片子被删了、影片行被标 missing，甚至整行没了，观后感照样在
        _sid, out = await self._watch()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM cinema_videos WHERE video_id=?", (VID,))
            await db.commit()
        rows = await self.raw("SELECT * FROM memories WHERE id=?", (out["memory_id"],))
        self.assertEqual(len(rows), 1)


class TestWatchOrdinal(ImpressionTestCase):
    """要求 3：重复看同一部片，每场留下不同的记忆，且认得出是第几次。"""

    async def test_second_watch_prompt_says_second_time(self):
        await self._watch()
        _sid, out = await self._watch(user_texts=("又看一遍",))
        self.assertEqual(out["watch_index"], 2)
        sys_prompt = self.ai_calls[1][0]["content"]
        self.assertIn("第二次", sys_prompt)
        # 第一次那篇要喂进来做对比，否则「和上次不一样」无从谈起
        self.assertIn("他一直在骂那个反派", sys_prompt)

    async def test_first_watch_prompt_has_no_comparison(self):
        _sid, out = await self._watch()
        self.assertEqual(out["watch_index"], 1)
        sys_prompt = self.ai_calls[0][0]["content"]
        self.assertIn("第一次", sys_prompt)
        self.assertNotIn("第二次", sys_prompt)
        self.assertNotIn("以前看这部片子留下的记忆", sys_prompt)

    async def test_ordinal_counts_by_title_across_video_id_change(self):
        """同一部片换清晰度重新下载 → video_id（内容指纹）变了。

        按 video_id 数会把真实的重看误报成第一次；按片名数才对。
        """
        await self._watch()
        new_vid = "b" * 16
        async with aiosqlite.connect(self.db_path) as db:
            await self._add_video(db, new_vid, TITLE)
            await db.commit()
        _sid, out = await self._watch(video_id=new_vid, user_texts=("重下了个高清的",))
        self.assertEqual(out["watch_index"], 2)
        self.assertIn("第二次", self.ai_calls[1][0]["content"])

    async def test_different_title_starts_over_at_one(self):
        await self._watch()
        other = "c" * 16
        async with aiosqlite.connect(self.db_path) as db:
            await self._add_video(db, other, "夜班老司机")
            await db.commit()
        _sid, out = await self._watch(video_id=other, title="夜班老司机",
                                      user_texts=("换片了",))
        self.assertEqual(out["watch_index"], 1)

    async def test_each_watch_gets_its_own_memory_row(self):
        self._patch_ai("第一场的观后感", "第二场的观后感")
        await self._watch()
        await self._watch(user_texts=("又看一遍",))
        rows = await self.raw("SELECT content FROM memories ORDER BY created_at")
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["content"], rows[1]["content"])

    async def test_silent_session_does_not_consume_an_ordinal(self):
        # 中途开了又关、一句没说的场次不写记忆，也就不该占掉一个场次编号
        await self._watch()
        await self._watch(user_texts=(), reply_texts=())
        _sid, out = await self._watch(user_texts=("这次认真看",))
        self.assertEqual(out["watch_index"], 2)


class TestEndSessionRouteTriggersWrite(ImpressionTestCase):
    """要求 1：点「结束观影」就自动写。这一环断了功能会静默失效。"""

    async def test_route_fires_impression_in_background(self):
        import routes.cinema as rc
        sid = await store.create_session(VID, TITLE)
        await store.insert_danmaku([{"video_id": VID, "t_sec": 10.0, "kind": "user",
                                     "text": "开场就这么猛", "session_id": sid}])
        out = await rc.cinema_end_session(sid)
        self.assertTrue(out.get("impression_pending"))
        # 后台任务：让出一次事件循环等它跑完
        for _ in range(50):
            await asyncio.sleep(0)
            if (await store.get_session(sid))["memory_id"]:
                break
        sess = await store.get_session(sid)
        self.assertTrue(sess["memory_id"], "结束观影没写出观后感")
        rows = await self.raw("SELECT type FROM memories")
        self.assertEqual([r["type"] for r in rows], [dm.IMPRESSION_MEMORY_TYPE])

    async def test_route_does_not_block_on_model(self):
        """HTTP 响应不能等模型。这里让模型卡住，结束观影仍须立刻返回。"""
        import routes.cinema as rc
        gate = asyncio.Event()

        async def slow(messages, model_key, temperature=None, *, trace_label=""):
            await gate.wait()
            return "写完了"

        with mock.patch("ai_providers.simple_ai_call", mock.AsyncMock(side_effect=slow)):
            sid = await store.create_session(VID, TITLE)
            await store.insert_danmaku([{"video_id": VID, "t_sec": 10.0, "kind": "user",
                                         "text": "等等", "session_id": sid}])
            before = set(asyncio.all_tasks())
            out = await asyncio.wait_for(rc.cinema_end_session(sid), timeout=1.0)
            self.assertTrue(out.get("impression_pending"))
            gate.set()
            # 必须在 with 块内等它跑完：patch 撤了之后它一恢复就会去打真实网络
            spawned = [t for t in asyncio.all_tasks() if t not in before and not t.done()]
            if spawned:
                await asyncio.wait(spawned, timeout=5.0)
        self.assertTrue((await store.get_session(sid))["memory_id"])

    async def test_route_can_opt_out(self):
        import routes.cinema as rc
        sid = await store.create_session(VID, TITLE)
        await store.insert_danmaku([{"video_id": VID, "t_sec": 10.0, "kind": "user",
                                     "text": "不写", "session_id": sid}])
        out = await rc.cinema_end_session(sid, impression=False)
        self.assertNotIn("impression_pending", out)
        await asyncio.sleep(0.05)
        self.assertEqual(await self.raw("SELECT * FROM memories"), [])

    async def test_missing_session_returns_error_and_writes_nothing(self):
        import routes.cinema as rc
        out = await rc.cinema_end_session("nope")
        self.assertFalse(out.get("ok"))
        await asyncio.sleep(0.05)
        self.assertEqual(await self.raw("SELECT * FROM memories"), [])


if __name__ == "__main__":
    unittest.main()
