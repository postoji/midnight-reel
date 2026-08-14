"""片库扫描 / 探测 / 路径安全。测试视频用 cv2.VideoWriter 现造，不依赖真电影。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

import cinema_library as lib


def make_test_video(path: Path, *, seconds=6, fps=10, size=(320, 240)):
    """帧上烧时间戳文字，抽帧测试才能验证「抽的是不是那一刻」。"""
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, size)
    assert w.isOpened(), "VideoWriter 打不开，测试环境缺 codec"
    for i in range(seconds * fps):
        frame = np.full((size[1], size[0], 3), (i * 3 % 256), dtype=np.uint8)
        cv2.putText(frame, f"t={i / fps:.1f}", (10, 120),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        w.write(frame)
    w.release()


class RootedTestCase(unittest.TestCase):
    """把 CINEMA_ROOT 指到临时目录。get_cinema_root 每次读 SETTINGS，patch 它最直接。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        patcher = mock.patch.object(lib, "get_cinema_root", lambda: self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)


class TestPathSafety(RootedTestCase):
    def test_resolve_video_path_rejects_traversal(self):
        (self.root / "sub").mkdir()
        real = self.root / "sub" / "movie.mp4"
        real.write_bytes(b"x" * 32)

        for bad in ("../../windows/win.ini", "..\\..\\x.mp4", "D:/other/x.mp4",
                    "a.mp4:stream", "/etc/passwd", "", "   "):
            self.assertIsNone(lib.resolve_video_path(bad), f"应拒绝: {bad!r}")

        self.assertIsNotNone(lib.resolve_video_path("sub/movie.mp4"))
        self.assertEqual(lib.resolve_video_path("sub/movie.mp4").name, "movie.mp4")

    def test_resolve_video_path_rejects_non_video_extension(self):
        (self.root / "note.txt").write_text("x", encoding="utf-8")
        self.assertIsNone(lib.resolve_video_path("note.txt"))

    def test_resolve_subtitle_path_only_allows_subtitle_exts(self):
        (self.root / "a.srt").write_text("x", encoding="utf-8")
        (self.root / "b.mp4").write_bytes(b"x")
        self.assertIsNotNone(lib.resolve_subtitle_path("a.srt"))
        self.assertIsNone(lib.resolve_subtitle_path("b.mp4"))

    def test_resolve_returns_none_without_root(self):
        with mock.patch.object(lib, "get_cinema_root", lambda: None):
            self.assertIsNone(lib.resolve_video_path("movie.mp4"))


class TestVideoId(RootedTestCase):
    def test_video_id_is_content_addressed(self):
        """锁住「改名不丢弹幕」：id 必须来自内容，不能来自路径。"""
        payload = os.urandom(4096)
        a = self.root / "原名.mp4"
        b = self.root / "改过的名字.mp4"
        a.write_bytes(payload)
        b.write_bytes(payload)
        self.assertEqual(lib.compute_video_id(a), lib.compute_video_id(b))

        changed = bytearray(payload)
        changed[100] ^= 0xFF
        c = self.root / "c.mp4"
        c.write_bytes(bytes(changed))
        self.assertNotEqual(lib.compute_video_id(a), lib.compute_video_id(c))

    def test_video_id_changes_with_size(self):
        base = os.urandom(2048)
        a = self.root / "a.mp4"
        b = self.root / "b.mp4"
        a.write_bytes(base)
        b.write_bytes(base + b"tail")
        self.assertNotEqual(lib.compute_video_id(a), lib.compute_video_id(b))

    def test_video_id_is_short_hex(self):
        p = self.root / "a.mp4"
        p.write_bytes(b"x" * 128)
        vid = lib.compute_video_id(p)
        self.assertEqual(len(vid), 16)
        int(vid, 16)   # 必须是纯 hex，抽帧文件名直接拿它当 ASCII 用


class TestPlayability(unittest.TestCase):
    def test_playability_verdicts(self):
        cases = {
            (".mkv", "avc1"): "remux",
            (".avi", "avc1"): "remux",
            (".mp4", "hvc1"): "risky",
            (".mp4", "hev1"): "risky",
            (".mp4", "avc1"): "ok",
            (".mp4", ""): "ok",          # fourcc 未知不该降级
            (".webm", "vp09"): "ok",
            (".mov", "avc1"): "risky",
            (".flv", "avc1"): "no",      # 不在白名单里
        }
        for (container, fourcc), expect in cases.items():
            verdict, reason = lib.judge_playability(container, fourcc)
            self.assertEqual(verdict, expect, f"{container}/{fourcc} → {verdict}（{reason}）")

    def test_media_type_never_uses_mimetypes(self):
        """这台机器注册表被污染，mimetypes 会把 .ass 说成 audio/aac。"""
        self.assertEqual(lib.media_type_for(Path("a.mp4")), "video/mp4")
        self.assertEqual(lib.media_type_for(Path("a.mkv")), "video/x-matroska")
        self.assertEqual(lib.media_type_for(Path("a.webm")), "video/webm")

    def test_fourcc_to_str(self):
        code = cv2.VideoWriter_fourcc(*"avc1")
        self.assertEqual(lib.fourcc_to_str(code), "avc1")
        self.assertEqual(lib.fourcc_to_str(0), "")


class TestProbe(RootedTestCase):
    def test_probe_duration_within_tolerance(self):
        p = self.root / "movie.mp4"
        make_test_video(p, seconds=6, fps=10)
        info = lib.probe_video(p)
        # 容差必要（FRAME_COUNT 是估算），但要小到能抓出「忘了除 fps」
        self.assertAlmostEqual(info["duration_sec"], 6.0, delta=1.0)
        self.assertEqual(info["width"], 320)
        self.assertEqual(info["height"], 240)
        self.assertAlmostEqual(info["fps"], 10.0, delta=0.5)

    def test_probe_broken_file_returns_zeros(self):
        p = self.root / "broken.mp4"
        p.write_bytes(b"not a video at all" * 100)
        info = lib.probe_video(p)
        self.assertEqual(info["duration_sec"], 0)


class TestFindSubtitle(RootedTestCase):
    def test_finds_same_name_srt(self):
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie.srt").write_text("x", encoding="utf-8")
        path, kind = lib.find_subtitle(v)
        self.assertIsNotNone(path)
        self.assertEqual(kind, "srt")

    def test_finds_language_variant(self):
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie.zh.srt").write_text("x", encoding="utf-8")
        path, kind = lib.find_subtitle(v)
        self.assertIsNotNone(path)
        self.assertEqual(path.name, "movie.zh.srt")

    def test_prefers_vtt_or_srt_over_nothing(self):
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        path, kind = lib.find_subtitle(v)
        self.assertIsNone(path)
        self.assertEqual(kind, "")

    def test_chinese_wins_over_english_underscore_separator(self):
        """JJdown 下 B 站视频给的就是 `_zh.srt` + `_en.srt` 两份。
        下划线不在变体表里时会落到兜底的字母序分支，`_en` 排在 `_zh` 前面，
        于是选中英文——模型看英文台词，弹幕直接崩。这是实测踩到的。"""
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie_en.srt").write_text("x", encoding="utf-8")
        (self.root / "movie_zh.srt").write_text("x", encoding="utf-8")
        path, _ = lib.find_subtitle(v)
        self.assertEqual(path.name, "movie_zh.srt", "有中文字幕却选了英文的")

    def test_chinese_wins_over_english_dot_separator(self):
        """点号形式同理。`.en` 字母序也在 `.zh` 前面。"""
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie.en.srt").write_text("x", encoding="utf-8")
        (self.root / "movie.zh.srt").write_text("x", encoding="utf-8")
        path, _ = lib.find_subtitle(v)
        self.assertEqual(path.name, "movie.zh.srt")

    def test_bilingual_beats_chinese_only(self):
        """双语字幕中英都有，比纯中文更有用（模型能对照专有名词）。"""
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie.zh.srt").write_text("x", encoding="utf-8")
        (self.root / "movie.简体&英文.srt").write_text("x", encoding="utf-8")
        path, _ = lib.find_subtitle(v)
        self.assertEqual(path.name, "movie.简体&英文.srt")

    def test_english_only_still_returned(self):
        """只有英文字幕时还得用它——总比没有强，不能因为扣分就返回 None。"""
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie_en.srt").write_text("x", encoding="utf-8")
        path, kind = lib.find_subtitle(v)
        self.assertIsNotNone(path)
        self.assertEqual(path.name, "movie_en.srt")
        self.assertEqual(kind, "srt")

    def test_exact_name_beats_english_variant(self):
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "movie.srt").write_text("x", encoding="utf-8")
        (self.root / "movie_en.srt").write_text("x", encoding="utf-8")
        path, _ = lib.find_subtitle(v)
        self.assertEqual(path.name, "movie.srt")

    def test_other_movie_subtitle_not_picked_up(self):
        """前缀匹配不能把别的片子的字幕认进来。"""
        v = self.root / "movie.mp4"
        v.write_bytes(b"x" * 64)
        (self.root / "another_zh.srt").write_text("x", encoding="utf-8")
        path, _ = lib.find_subtitle(v)
        self.assertIsNone(path)


class TestScanIteration(RootedTestCase):
    def test_scan_skips_proxy_dir(self):
        make_test_video(self.root / "real.mp4", seconds=2)
        proxy = self.root / lib.PROXY_SUBDIR
        proxy.mkdir()
        make_test_video(proxy / "deadbeef.mp4", seconds=2)
        found = {p.name for p in lib._iter_video_files(self.root)}
        self.assertEqual(found, {"real.mp4"})

    def test_scan_skips_dotdirs_and_non_video(self):
        make_test_video(self.root / "real.mp4", seconds=2)
        (self.root / ".hidden").mkdir()
        make_test_video(self.root / ".hidden" / "x.mp4", seconds=2)
        (self.root / "readme.txt").write_text("x", encoding="utf-8")
        found = {p.name for p in lib._iter_video_files(self.root)}
        self.assertEqual(found, {"real.mp4"})

    def test_scan_walks_subdirectories(self):
        (self.root / "剧集" / "第一季").mkdir(parents=True)
        make_test_video(self.root / "剧集" / "第一季" / "ep01.mp4", seconds=2)
        found = {p.name for p in lib._iter_video_files(self.root)}
        self.assertEqual(found, {"ep01.mp4"})


if __name__ == "__main__":
    unittest.main()
