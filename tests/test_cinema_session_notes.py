import json
import unittest
from dataclasses import dataclass
from pathlib import Path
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
        self.prompts = []
        self.model_keys = []
        self.frame_times = []

        def fake_extract(path, ts, *, video_id):
            self.frame_times.append(list(ts))
            return [{"url": f"/uploads/cinema_frames/n{i}.jpg", "path": f"n{i}.jpg", "t_sec": t}
                    for i, t in enumerate(ts)]

        async def fake_stream(messages, model_key, **kw):
            self.stream_calls += 1
            self.prompts.append(messages)
            self.model_keys.append(model_key)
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
            mock.patch.object(dm, "get_cinema_model_key", lambda: "vision-model"),
            mock.patch.object(dm, "model_has_vision", lambda key: key == "vision-model"),
            mock.patch("cinema_library.video_playback_path", mock.AsyncMock(return_value=(
                Path(__file__), {"video_id": VID},
            ))),
            mock.patch("cinema_frames.extract_frames", fake_extract),
            mock.patch("ai_providers.stream_ai", fake_stream),
            mock.patch("ai_providers.CLI_STATUS_PREFIX", "\x00STATUS"),
            mock.patch("ai_providers.build_multimodal_messages",
                       lambda history: [{"role": "user", "content": history[0]["content"],
                                         "attachments": history[0].get("attachments", [])}]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestSessionNotes(SessionNoteTestCase):
    async def test_gives_up_when_there_is_neither_cues_nor_frames(self):
        """既读不到台词、也抽不出画面，才是真的没东西可写。"""
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])), \
                mock.patch("cinema_frames.extract_frames", lambda path, ts, *, video_id: []):
            out = await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertEqual(out["ok"], False)
        self.assertEqual(out["skipped"], "no_cues_no_frames")
        self.assertEqual(self.stream_calls, 0)
        self.assertEqual(self.inserted, [])

    async def test_no_vision_model_means_no_note_instead_of_a_made_up_one(self):
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])), \
                mock.patch.object(dm, "model_has_vision", lambda key: False):
            out = await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertEqual(out["skipped"], "no_cues_no_vision")
        self.assertEqual(self.stream_calls, 0, "没画面也没台词却还在调模型，写出来的只能是编的")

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

    async def test_note_is_written_from_frames_when_there_are_no_subtitles(self):
        """摘要是回应「前面演了什么」的唯一来源。片库里绝大多数片子没有字幕文件，
        原来这里直接 return，于是这些片子上摘要一条都写不出来。"""
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])):
            out = await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertTrue(out["ok"], f"没字幕就写不出摘要：{out}")
        self.assertEqual(len(self.inserted), 1)
        self.assertEqual(self.model_keys[0], "vision-model",
                         "靠截图写摘要却发给了纯文字模型，画面会被丢掉")

    async def test_frames_cover_the_whole_span_not_just_one_moment(self):
        """摘要要概括整个区间，几帧挤在一处只能看到一个瞬间。"""
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])):
            await dm.maybe_write_session_note(SID, 180.0, force=True)
        ts = self.frame_times[0]
        self.assertGreaterEqual(len(ts), 5, "帧太少，写不出剧情推进")
        self.assertGreater(max(ts) - min(ts), 100.0,
                           f"帧只铺开了 {max(ts) - min(ts):.0f} 秒，覆盖不了 180 秒的区间")
        self.assertGreaterEqual(min(ts), 0.0)
        self.assertLessEqual(max(ts), 180.0, "抽到区间之外去了")

    async def test_frame_prompt_forbids_inventing_names_and_dialogue(self):
        """摘要会被喂进后面的回应 prompt。编出来的人名和情节会一路污染到弹幕里，
        比没有摘要更糟。"""
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=[])):
            await dm.maybe_write_session_note(SID, 180.0, force=True)
        sys_prompt = self.prompts[0][0]["content"]
        self.assertIn("没有字幕", sys_prompt)
        self.assertIn("不要编造", sys_prompt)

    async def test_subtitled_video_still_uses_the_text_model(self):
        """有字幕就别浪费视觉调用。"""
        cues = [FakeCue(10, 12, "一"), FakeCue(30, 32, "二"), FakeCue(70, 72, "三")]
        with mock.patch.object(dm, "_load_cues_for", mock.AsyncMock(return_value=cues)):
            await dm.maybe_write_session_note(SID, 180.0, force=True)
        self.assertEqual(self.model_keys[0], "text-model")
        self.assertEqual(self.frame_times, [], "有字幕还去抽帧，白花钱")

    async def test_reply_prompt_can_include_temporary_plot_context(self):
        messages = dm.build_reply_messages(
            ai_name="寒骸", ai_persona="", video_title="假电影",
            now_sec=200, user_text="刚才那张照片是不是伏笔？",
            nearby_cues=[], recent_danmaku=[], plot_context="00:00-03:00：照片被动过，主角起疑。",
        )
        self.assertIn("[本场临时剧情摘要]", messages[0]["content"])
        self.assertIn("照片被动过", messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
