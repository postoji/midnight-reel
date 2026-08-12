import json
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
        self.inserted = []
        self.broadcasted = []
        self.model_calls = 0

        async def fake_simple_ai_call(messages, model_key, **kw):
            self.model_calls += 1
            return json.dumps({
                "should_comment": True,
                "feeling": "心疼",
                "comment": "她这个停顿好难过",
            }, ensure_ascii=False)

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
            mock.patch.object(dm, "_persona", lambda: ("AI", "")),
            mock.patch.object(dm, "get_cinema_model_key", lambda: "vision-model"),
            mock.patch.object(dm, "model_has_vision", lambda key: True),
            mock.patch("cinema_library.video_playback_path", mock.AsyncMock(return_value=(
                Path(__file__), {"video_id": VID},
            ))),
            mock.patch("cinema_frames.extract_frames", lambda path, ts, *, video_id: [
                {"url": "/uploads/cinema_frames/f1.jpg", "path": "f1.jpg", "t_sec": 99},
            ]),
            mock.patch("ai_providers.simple_ai_call", fake_simple_ai_call),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestSceneComment(SceneCommentTestCase):
    async def test_low_score_stays_silent_before_model(self):
        dm._load_cues_for.return_value = []
        rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(rows, [])
        self.assertEqual(self.model_calls, 0)
        self.assertEqual(self.inserted, [])

    async def test_model_can_choose_silence(self):
        async def silence(messages, model_key, **kw):
            self.model_calls += 1
            return json.dumps({"should_comment": False, "feeling": "无", "comment": ""}, ensure_ascii=False)

        with mock.patch("ai_providers.simple_ai_call", silence):
            rows = await dm.maybe_generate_scene_comment(VID, SID, 100.0)
        self.assertEqual(rows, [])
        self.assertEqual(self.inserted, [])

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


if __name__ == "__main__":
    unittest.main()
