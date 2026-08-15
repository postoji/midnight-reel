import unittest
from unittest import mock

from routes import cinema as cinema_routes
from routes.cinema import BilibiliBody, _parse_bilibili_ref


class TestBilibiliOnlineRef(unittest.TestCase):
    def test_parse_bvid_url_to_official_embed(self):
        out = _parse_bilibili_ref("https://www.bilibili.com/video/BV1xx411c7mD/?p=2")
        self.assertEqual(out["bvid"], "BV1xx411c7mD")
        self.assertEqual(out["page"], 2)
        self.assertIn("player.bilibili.com/player.html", out["embed_url"])
        self.assertIn("bvid=BV1xx411c7mD", out["embed_url"])
        self.assertTrue(out["rel_path"].startswith("online:bilibili:"))

    def test_parse_plain_bvid(self):
        out = _parse_bilibili_ref("BV1xx411c7mD", page=3)
        self.assertEqual(out["bvid"], "BV1xx411c7mD")
        self.assertEqual(out["page"], 3)

    def test_parse_aid_without_video_stream_url(self):
        out = _parse_bilibili_ref("https://www.bilibili.com/video/av170001")
        self.assertEqual(out["aid"], "170001")
        self.assertIn("aid=170001", out["embed_url"])
        self.assertNotIn("/api/cinema/stream", out["embed_url"])

    def test_parse_bangumi_ep_to_official_embed(self):
        out = _parse_bilibili_ref(
            "https://www.bilibili.com/bangumi/play/ep285026?vd_source=abc")
        self.assertEqual(out["ep_id"], "285026")
        self.assertEqual(out["watch_url"], "https://www.bilibili.com/bangumi/play/ep285026")
        self.assertIn("player.bilibili.com/player.html", out["embed_url"])
        self.assertIn("episodeId=285026", out["embed_url"])
        self.assertTrue(out["rel_path"].startswith("online:bilibili:ep285026"))
        self.assertNotIn("/api/cinema/stream", out["embed_url"])

    def test_parse_bangumi_season_to_official_embed(self):
        out = _parse_bilibili_ref("https://www.bilibili.com/bangumi/play/ss12345")
        self.assertEqual(out["season_id"], "12345")
        self.assertIn("seasonId=12345", out["embed_url"])


class TestBilibiliOnlineRoute(unittest.IsolatedAsyncioTestCase):
    async def test_library_hides_online_bilibili_records(self):
        rows = [
            {
                "video_id": "local1",
                "rel_path": "movie.mp4",
                "display_name": "本地影片",
            },
            {
                "video_id": "bili1",
                "rel_path": "online:bilibili:ep285026:p1",
                "display_name": "B 站临时陪看",
            },
        ]
        with mock.patch.object(cinema_routes, "get_cinema_root", return_value=None), \
             mock.patch.object(cinema_routes, "list_videos", mock.AsyncMock(return_value=rows)), \
             mock.patch.object(cinema_routes, "count_danmaku_by_kind", mock.AsyncMock(return_value={})), \
             mock.patch.object(cinema_routes, "ffmpeg_status", return_value={}):
            out = await cinema_routes.cinema_library()

        self.assertEqual([v["video_id"] for v in out["videos"]], ["local1"])

    async def test_public_info_updates_local_video_metadata(self):
        class DummyDb:
            async def commit(self):
                pass

        class DummyContext:
            async def __aenter__(self):
                return DummyDb()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        info = {
            "title": "公开标题",
            "owner": "UP 主",
            "duration": 300,
            "pages": [
                {"page": 1, "part": "上集", "duration": 120},
                {"page": 2, "part": "下集", "duration": 180},
            ],
        }
        inserted = {}

        async def fake_upsert(db, video):
            inserted.update(video)

        with mock.patch.object(cinema_routes, "_fetch_bilibili_public_info", mock.AsyncMock(return_value=info)), \
             mock.patch.object(cinema_routes, "get_db", return_value=DummyContext()), \
             mock.patch.object(cinema_routes, "upsert_video", mock.AsyncMock(side_effect=fake_upsert)):
            out = await cinema_routes.cinema_bilibili_online(
                BilibiliBody(url="https://www.bilibili.com/video/BV1xx411c7mD/?p=2")
            )

        self.assertTrue(out["ok"])
        self.assertEqual(inserted["display_name"], "公开标题 · 下集")
        self.assertEqual(inserted["duration_sec"], 180)
        self.assertEqual(inserted["container"], "bilibili")
        self.assertTrue(inserted["rel_path"].startswith("online:bilibili:"))
        self.assertNotIn("/api/cinema/stream", out["embed_url"])

    async def test_public_info_failure_falls_back_to_request_title(self):
        class DummyDb:
            async def commit(self):
                pass

        class DummyContext:
            async def __aenter__(self):
                return DummyDb()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        inserted = {}

        async def fake_upsert(db, video):
            inserted.update(video)

        with mock.patch.object(cinema_routes, "_fetch_bilibili_public_info", mock.AsyncMock(return_value={})), \
             mock.patch.object(cinema_routes, "get_db", return_value=DummyContext()), \
             mock.patch.object(cinema_routes, "upsert_video", mock.AsyncMock(side_effect=fake_upsert)):
            out = await cinema_routes.cinema_bilibili_online(
                BilibiliBody(url="BV1xx411c7mD", title="本地标题")
            )

        self.assertTrue(out["ok"])
        self.assertEqual(inserted["display_name"], "本地标题")
        self.assertEqual(inserted["duration_sec"], 0)
        self.assertEqual(out["info"], {})


if __name__ == "__main__":
    unittest.main()
