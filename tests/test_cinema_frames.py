"""抽帧：落盘位置必须能被 ai_providers 解析回来，时间戳必须是实际 seek 位置。"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import cinema_frames as frames
from test_cinema_library import make_test_video


class FramesTestCase(unittest.TestCase):
    """把 UPLOADS_DIR 指到临时目录。cinema_frames 和 ai_providers 各自 from config import，
    两边都要 patch，否则测的不是同一个目录。"""

    def setUp(self):
        import ai_providers

        self._tmp = tempfile.TemporaryDirectory()
        self.uploads = Path(self._tmp.name) / "uploads"
        self.uploads.mkdir(parents=True)
        for mod in (frames, ai_providers):
            p = mock.patch.object(mod, "UPLOADS_DIR", self.uploads)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

        self.video = Path(self._tmp.name) / "movie.mp4"
        make_test_video(self.video, seconds=8, fps=10)


class TestExtractFrames(FramesTestCase):
    def test_frames_written_under_uploads(self):
        out = frames.extract_frames(self.video, [2.0], video_id="a" * 16)
        self.assertEqual(len(out), 1)
        p = Path(out[0]["path"])
        self.assertTrue(p.is_file())
        self.assertEqual(p.parent.name, "cinema_frames")
        self.assertEqual(p.parent.parent, self.uploads)
        self.assertGreater(p.stat().st_size, 0)

    def test_frame_urls_resolve_through_ai_providers(self):
        """唯一能抓住「换目录 → 图片静默丢失」的测试。那个 bug 在集成层面
        只表现为「弹幕质量差」，根本定位不到。"""
        import ai_providers

        out = frames.extract_frames(self.video, [1.0, 3.0], video_id="b" * 16)
        self.assertEqual(len(out), 2)
        for item in out:
            self.assertTrue(item["url"].startswith("/uploads/cinema_frames/"), item["url"])
            resolved = ai_providers._resolve_attachment_path(item["url"])
            self.assertIsNotNone(resolved)
            self.assertTrue(resolved.is_file(), f"解析到了不存在的路径: {resolved}")
            self.assertEqual(resolved, Path(item["path"]))

    def test_returns_actual_seek_position(self):
        """cv2 的 POS_MSEC seek 落在帧边界上，必须记读回来的实际位置，
        原样回传请求值会让时间轴慢慢漂。

        请求 4.37 秒故意不落在 10fps 的帧边界上——实测读回来是 4.4，
        所以「返回值 != 请求值」在这里能真正区分两种实现。
        """
        out = frames.extract_frames(self.video, [4.37], video_id="c" * 16)
        self.assertEqual(len(out), 1)
        got = out[0]["t_sec"]
        self.assertNotAlmostEqual(got, 4.37, places=3)
        self.assertAlmostEqual(got, 4.4, places=2)

    def test_resize_respects_max_width(self):
        import cv2

        out = frames.extract_frames(self.video, [2.0], video_id="d" * 16, max_width=160)
        img = cv2.imread(out[0]["path"])
        self.assertEqual(img.shape[1], 160)
        self.assertEqual(img.shape[0], 120)   # 320x240 等比缩到 160 宽

    def test_no_resize_when_already_narrow(self):
        import cv2

        out = frames.extract_frames(self.video, [2.0], video_id="e" * 16, max_width=1024)
        img = cv2.imread(out[0]["path"])
        self.assertEqual(img.shape[1], 320)

    def test_broken_video_returns_empty_not_raises(self):
        bad = Path(self._tmp.name) / "broken.mp4"
        bad.write_bytes(b"not a video" * 100)
        self.assertEqual(frames.extract_frames(bad, [1.0], video_id="f" * 16), [])

    def test_empty_timestamps_creates_no_files(self):
        self.assertEqual(frames.extract_frames(self.video, [], video_id="g" * 16), [])
        self.assertEqual(list((self.uploads / "cinema_frames").iterdir()), [])

    def test_filename_is_ascii_only(self):
        """cv2.imwrite 在 Windows 上路径含中文会静默失败，所以文件名只能用 video_id。"""
        out = frames.extract_frames(self.video, [2.0], video_id="0123456789abcdef")
        name = Path(out[0]["path"]).name
        name.encode("ascii")   # 非 ASCII 直接抛
        self.assertTrue(name.startswith("0123456789abcdef_"))


class TestFramesToHistory(FramesTestCase):
    def test_wraps_into_single_user_message(self):
        urls = ["/uploads/cinema_frames/a.jpg", "/uploads/cinema_frames/b.jpg"]
        hist = frames.frames_to_history(urls, "这段发生了什么")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["role"], "user")
        self.assertEqual(hist[0]["content"], "这段发生了什么")
        self.assertEqual(hist[0]["attachments"], urls)

    def test_none_urls_becomes_empty_list(self):
        hist = frames.frames_to_history(None, "x")
        self.assertEqual(hist[0]["attachments"], [])


class TestCleanup(FramesTestCase):
    def test_cleanup_respects_keep_hours(self):
        d = frames.frames_dir()
        old1, old2, fresh = d / "old1.jpg", d / "old2.jpg", d / "fresh.jpg"
        for p in (old1, old2, fresh):
            p.write_bytes(b"x" * 16)
        stale = time.time() - 13 * 3600
        os.utime(old1, (stale, stale))
        os.utime(old2, (stale, stale))

        self.assertEqual(frames.cleanup_old_frames(keep_hours=12), 2)
        self.assertFalse(old1.exists())
        self.assertFalse(old2.exists())
        self.assertTrue(fresh.exists())

    def test_cleanup_keeps_everything_within_window(self):
        d = frames.frames_dir()
        (d / "a.jpg").write_bytes(b"x")
        self.assertEqual(frames.cleanup_old_frames(keep_hours=12), 0)

    def test_cleanup_missing_dir_returns_zero(self):
        self.assertEqual(frames.cleanup_old_frames(keep_hours=12), 0)


if __name__ == "__main__":
    unittest.main()
