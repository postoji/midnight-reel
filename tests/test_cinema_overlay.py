import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

from routes import cinema as cinema_routes
from routes.cinema import OverlaySendBody, OverlayStartBody


BASE = Path(__file__).resolve().parent
ROOT = BASE.parent if (BASE.parent / "tools" / "cinema_overlay.py").is_file() else BASE
INSTALL = (ROOT / "install.py").read_text(encoding="utf-8")
OVERLAY_PATH = ROOT / "tools" / "cinema_overlay.py"
OVERLAY_SRC = OVERLAY_PATH.read_text(encoding="utf-8")
SPEC = importlib.util.spec_from_file_location("cinema_overlay_tool", OVERLAY_PATH)
overlay = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = overlay
SPEC.loader.exec_module(overlay)


class TestOverlayTool(unittest.TestCase):
    def test_due_items_filters_future_and_seen(self):
        seen = {"old"}
        items = [
            {"id": "old", "t_sec": 1, "text": "seen"},
            {"id": "now", "t_sec": 10.4, "text": "now"},
            {"id": "future", "t_sec": 12, "text": "later"},
            {"id": "bad", "t_sec": "x", "text": "bad"},
        ]
        out = overlay.due_items(items, 10.0, seen)
        self.assertEqual([x["id"] for x in out], ["now"])
        self.assertIn("now", seen)

    def test_due_items_keeps_delayed_ai_reply(self):
        seen = set()
        items = [
            {"id": "p", "kind": "pregen", "t_sec": 20, "created_at": 90, "text": "old pregen"},
            {"id": "r", "kind": "reply", "t_sec": 20, "created_at": 130, "text": "late reply"},
        ]
        out = overlay.due_items(items, 100.0, seen, started_wall=120.0)
        self.assertEqual([x["id"] for x in out], ["r"])
        self.assertIn("p", seen)
        self.assertIn("r", seen)

    def test_unknown_kind_uses_plain_color(self):
        self.assertEqual(overlay.item_color("reply"), overlay.COLORS["reply"])
        self.assertEqual(overlay.item_color("whatever"), overlay.COLORS["pregen"])

    def test_overlay_has_sender_window(self):
        self.assertIn("create_sender_window", OVERLAY_SRC)
        self.assertIn("/api/cinema/overlay/send", OVERLAY_SRC)
        self.assertIn("<Return>", OVERLAY_SRC)
        self.assertIn("私有玫瑰", OVERLAY_SRC)
        self.assertIn("对这一幕说点什么", OVERLAY_SRC)
        self.assertIn("已发送", OVERLAY_SRC)
        self.assertIn("没发出去", OVERLAY_SRC)
        self.assertIn("overrideredirect(True)", OVERLAY_SRC)
        self.assertIn('entry.bind("<KeyPress>", clear_placeholder)', OVERLAY_SRC)
        self.assertIn("typed_text", OVERLAY_SRC)


class TestOverlayRoute(unittest.IsolatedAsyncioTestCase):
    async def test_overlay_danmaku_reuses_session_filter(self):
        rows = [
            {"id": "p", "kind": "pregen", "session_id": "other"},
            {"id": "r", "kind": "reply", "session_id": "s1"},
            {"id": "x", "kind": "reply", "session_id": "s2"},
        ]
        with mock.patch.object(cinema_routes, "list_danmaku", mock.AsyncMock(return_value=rows)):
            out = await cinema_routes.cinema_overlay_danmaku("v1", start=0, end=30, session_id="s1")
        self.assertEqual([x["id"] for x in out["items"]], ["p", "r"])

    async def test_start_overlay_uses_localhost_feed(self):
        proc = mock.Mock()
        proc.pid = 4321
        popen = mock.Mock(return_value=proc)
        with mock.patch.object(cinema_routes, "get_video", mock.AsyncMock(return_value={"video_id": "v1"})), \
             mock.patch.object(cinema_routes, "get_session", mock.AsyncMock(return_value={"session_id": "s1"})), \
             mock.patch.object(cinema_routes.subprocess, "Popen", popen):
            out = await cinema_routes.cinema_start_overlay(
                OverlayStartBody(video_id="v1", session_id="s1", t_sec=12.5, width=800, height=180)
            )
        self.assertTrue(out["ok"])
        args = popen.call_args.args[0]
        self.assertIn("http://127.0.0.1:8080", args)
        self.assertIn("--video-id", args)
        self.assertIn("v1", args)
        self.assertIn("--session-id", args)
        self.assertIn("s1", args)
        self.assertIn("--offset", args)
        self.assertIn("12.5", args)
        self.assertIn("--font-size", args)
        self.assertIn("18", args)
        self.assertNotIn("--click-through", args)

    async def test_stop_overlay_route_reports_stopped_count(self):
        with mock.patch.object(cinema_routes, "_stop_overlay_processes", return_value=2):
            out = await cinema_routes.cinema_stop_overlay()
        self.assertEqual(out, {"ok": True, "stopped": 2})

    async def test_overlay_send_reuses_normal_danmaku_flow(self):
        expected = {"ok": True, "item": {"id": "d1"}}
        with mock.patch.object(cinema_routes, "cinema_post_danmaku", mock.AsyncMock(return_value=expected)) as post:
            out = await cinema_routes.cinema_overlay_send(
                OverlaySendBody(video_id="v1", session_id="s1", t_sec=12.0, text="这里好看")
            )
        self.assertEqual(out, expected)
        body = post.call_args.args[0]
        self.assertEqual(body.video_id, "v1")
        self.assertEqual(body.session_id, "s1")
        self.assertEqual(body.t_sec, 12.0)
        self.assertEqual(body.text, "这里好看")

    def test_overlay_poll_path_is_local_public_only(self):
        self.assertIn('"/api/cinema/overlay/danmaku"', INSTALL)
        self.assertIn('"/api/cinema/overlay/send"', INSTALL)
        self.assertNotIn('"/api/cinema/overlay/start"', INSTALL)
        self.assertNotIn('"/api/cinema/overlay/stop"', INSTALL)

    def test_overlay_defaults_to_low_profile_window(self):
        self.assertEqual(overlay.parse_args.__module__, "cinema_overlay_tool")
        self.assertEqual(overlay.LANE_HEIGHT, 24)


if __name__ == "__main__":
    unittest.main()
