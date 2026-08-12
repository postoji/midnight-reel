import json
import unittest
from dataclasses import dataclass
from unittest import mock

import cinema_danmaku as dm

VID = "n" * 16
SID = "note-session"


@dataclass(frozen=True)
class FakeCue:
    start: float
    end: float
    text: str


class SessionNoteTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dm._note_inflight.clear()
        self.inserted = []
        self.stream_calls = 0

        async def fake_stream(messages, model_key, **kw):
            self.stream_calls += 1
            yield json.dumps({
                "summary": "主角发现照片被动过，却没有立刻说破，气氛从暧昧转成紧张。",
                "characters": "主角起疑；对方回避",
                "mood": "压抑紧张",
                "open_threads": "照片是谁动过",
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
            mock.patch.object(dm, "last_session_note", mock.AsyncMock(return_value=None)),
            mock.patch.object(dm, "list_session_notes", mock.AsyncMock(return_value=[])),
            mock.patch.object(dm, "insert_session_note", mock.AsyncMock(
                side_effect=lambda note: self.inserted.append(note) or "note-1")),
            mock.patch.object(dm, "get_cinema_text_model_key", lambda: "text-model"),
            mock.patch("ai_providers.stream_ai", fake_stream),
            mock.patch("ai_providers.CLI_STATUS_PREFIX", "\x00STATUS"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestSessionNotes(SessionNoteTestCase):
    async def test_low_information_span_is_skipped_before_model(self):
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])):
            out = await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertEqual(out["ok"], False)
        self.assertEqual(out["skipped"], "not_enough_cues")
        self.assertEqual(self.stream_calls, 0)
        self.assertEqual(self.inserted, [])

    async def test_valid_note_is_written_to_cinema_note_store(self):
        cues = [
            FakeCue(10, 12, "这张照片是谁放在这里的？"),
            FakeCue(30, 32, "我不知道。"),
            FakeCue(70, 72, "你在骗我。"),
        ]
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=cues)):
            out = await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertTrue(out["ok"])
        self.assertEqual(len(self.inserted), 1)
        note = self.inserted[0]
        self.assertEqual(note["session_id"], SID)
        self.assertEqual(note["video_id"], VID)
        self.assertEqual(note["start_sec"], 0.0)
        self.assertEqual(note["end_sec"], 180.0)
        self.assertIn("照片", note["summary"])

    async def test_reply_prompt_can_include_temporary_plot_context(self):
        messages = dm.build_reply_messages(
            ai_name="AI", ai_persona="", video_title="假电影",
            now_sec=200, user_text="刚才那张照片是不是伏笔？",
            nearby_cues=[], recent_danmaku=[], plot_context="00:00-03:00：照片被动过，主角起疑。",
        )
        self.assertIn("[本场临时剧情摘要]", messages[0]["content"])
        self.assertIn("照片被动过", messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
