"""自己发的弹幕不能出现两次。

根因是个时序竞争，不是逻辑写错：路由先 `await manager.broadcast(...)` 再 `return`，
所以广播必然比 HTTP 响应先到浏览器。前端乐观渲染时用的是本地 id `local-xxx`，
要等 HTTP 响应才知道服务端 uuid——而广播那时已经到了。一条弹幕两个身份，
按 id 去重就必然漏掉自己那条，于是飞两遍、侧栏也重两条。

解法是让它只有一个身份：前端把 client_id 一起发过去，后端在广播里回显。
"""

import unittest
from unittest import mock

import routes.cinema as rc

VID = "f" * 16
SID = "sess-echo"


class TestBroadcastEchoesClientId(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []          # 广播出去的消息
        self.rows = []          # 真正入库的行

        async def fake_broadcast(msg):
            self.sent.append(msg)

        self.manager = mock.Mock()
        self.manager.broadcast = fake_broadcast

        for target, attr, value in (
            (rc, "get_video", mock.AsyncMock(return_value={"video_id": VID})),
            (rc, "get_session", mock.AsyncMock(return_value={"session_id": SID})),
            (rc, "insert_danmaku", mock.AsyncMock(
                side_effect=lambda rows: self.rows.extend(rows) or len(rows))),
            (rc, "get_cinema_model_key", lambda: "假模型"),
            # 回应生成是 create_task 起的后台任务，这里不验它
            (rc, "generate_reply", mock.AsyncMock(return_value=[])),
        ):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

        p = mock.patch.dict("sys.modules", {"ws": mock.Mock(manager=self.manager)})
        p.start()
        self.addCleanup(p.stop)

    def _body(self, **kw):
        data = {"video_id": VID, "session_id": SID, "t_sec": 100.0, "text": "好吓人"}
        data.update(kw)
        return rc.DanmakuBody(**data)

    async def test_client_id_present_in_broadcast(self):
        """广播里必须带 client_id，否则前端认不出这是自己刚发的那条。"""
        res = await rc.cinema_post_danmaku(self._body(client_id="local-999"))
        self.assertEqual(len(self.sent), 1, "没广播")
        data = self.sent[0]["data"]
        self.assertEqual(data.get("client_id"), "local-999",
                         "广播没回显 client_id，自己的弹幕会渲染两遍")
        # 服务端 id 仍然要给，前端拿它去标记后续的历史拉取
        self.assertTrue(data.get("id"))
        self.assertNotEqual(data["id"], "local-999", "服务端 id 不该被前端的顶掉")
        self.assertEqual(res["item"]["id"], data["id"])

    async def test_client_id_not_persisted(self):
        """client_id 是前端的临时产物，入库就污染了数据。
        而且它会被写进 v2 的观影记忆里。"""
        await rc.cinema_post_danmaku(self._body(client_id="local-999"))
        self.assertEqual(len(self.rows), 1)
        self.assertNotIn("client_id", self.rows[0],
                         "client_id 被写进库里了")

    async def test_absent_client_id_omits_key(self):
        """别的客户端不传 client_id 时不能塞个空字符串——
        前端判的是 `if (msg.data.client_id && ...)`，空串虽然也是假值，
        但广播里多个恒空的字段是噪音。"""
        await rc.cinema_post_danmaku(self._body())
        self.assertNotIn("client_id", self.sent[0]["data"])

    async def test_broadcast_happens_before_return(self):
        """这条锁住整个问题的前提。哪天有人把广播挪到 return 之后
        （或者改成 create_task），前端的 client_id 逻辑就成了多余代码,
        但更可能的是有人「优化」成不回显 client_id 而重复又出现。"""
        order = []

        async def track_broadcast(msg):
            order.append("broadcast")
            self.sent.append(msg)

        self.manager.broadcast = track_broadcast
        await rc.cinema_post_danmaku(self._body(client_id="local-1"))
        order.append("return")
        self.assertEqual(order, ["broadcast", "return"],
                         "广播不再先于响应，说明前提变了，去复查前端去重逻辑")

    async def test_overlong_client_id_truncated(self):
        """client_id 来自前端，是不可信输入，会被广播给所有连着的客户端。"""
        await rc.cinema_post_danmaku(self._body(client_id="x" * 500))
        self.assertLessEqual(len(self.sent[0]["data"]["client_id"]), 64)


if __name__ == "__main__":
    unittest.main()
