"""字幕解析：真实世界脏数据。期望值全部手算，不从被测代码反推。"""

import tempfile
import unittest
from pathlib import Path

from cinema_subtitles import (
    Cue, cues_to_prompt_block, detect_encoding, load_subtitle,
    parse_srt, parse_vtt, slice_cues,
)


class TestParseSrt(unittest.TestCase):
    def test_srt_parses_bom_crlf_and_missing_index(self):
        raw = (
            "﻿1\r\n"
            "00:12:34,500 --> 00:12:37,000\r\n"
            "你怎么还在这儿\r\n"
            "\r\n"
            "00:12:38,000 --> 00:12:40,250\r\n"      # 缺序号
            "我等的人还没来\r\n"
            "\r\n"
            "3\r\n"
            "00:12:41.000 --> 00:12:43,000\r\n"      # 点号当毫秒分隔
            "第一行\r\n第二行\r\n"
        )
        cues = parse_srt(raw)
        self.assertEqual(len(cues), 3)
        # 12*60+34.5 = 754.5
        self.assertAlmostEqual(cues[0].start, 754.5, places=3)
        self.assertAlmostEqual(cues[0].end, 757.0, places=3)
        self.assertEqual(cues[0].text, "你怎么还在这儿")
        self.assertAlmostEqual(cues[1].start, 758.0, places=3)
        self.assertEqual(cues[2].text, "第一行 第二行")

    def test_srt_missing_blank_line_does_not_absorb_next_index(self):
        """块之间漏空行时，下一块的序号不能粘进上一条台词。"""
        raw = ("1\n00:00:01,000 --> 00:00:02,000\n第一句\n"
               "2\n00:00:03,000 --> 00:00:04,000\n第二句\n")
        cues = parse_srt(raw)
        self.assertEqual([c.text for c in cues], ["第一句", "第二句"])

    def test_srt_keeps_pure_digit_line_that_is_real_dialogue(self):
        """台词本身就是数字时不能被当成序号丢掉。"""
        raw = ("1\n00:00:01,000 --> 00:00:02,000\n倒计时\n3\n\n"
               "2\n00:00:05,000 --> 00:00:06,000\n下一句\n")
        cues = parse_srt(raw)
        self.assertEqual([c.text for c in cues], ["倒计时 3", "下一句"])

    def test_srt_strips_ass_override_and_html_tags(self):
        raw = ("1\n00:00:01,000 --> 00:00:02,000\n"
               "{\\an8}<i>被标记的台词</i>\n")
        cues = parse_srt(raw)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, "被标记的台词")


class TestParseVtt(unittest.TestCase):
    def test_vtt_parses_hour_omitted_timestamp(self):
        raw = ("WEBVTT\n\n"
               "01:02.500 --> 01:05.000\n"
               "省略小时位\n")
        cues = parse_vtt(raw)
        self.assertEqual(len(cues), 1)
        # 1*60+2.5 = 62.5，不是 1*3600+2*60
        self.assertAlmostEqual(cues[0].start, 62.5, places=3)
        self.assertAlmostEqual(cues[0].end, 65.0, places=3)

    def test_vtt_skips_header_note_and_cue_id(self):
        raw = ("WEBVTT - 某某字幕组\n"
               "Kind: captions\n\n"
               "NOTE 这是一段注释\n"
               "注释正文不该变成弹幕素材\n\n"
               "STYLE\n::cue { color: white }\n\n"
               "cue-1\n"
               "00:00:01.000 --> 00:00:02.000\n"
               "第一句\n\n"
               "00:00:03.000 --> 00:00:04.000\n"
               "第二句\n")
        cues = parse_vtt(raw)
        self.assertEqual(len(cues), 2)
        joined = " ".join(c.text for c in cues)
        self.assertNotIn("NOTE", joined)
        self.assertNotIn("cue-1", joined)
        self.assertNotIn("注释正文", joined)
        self.assertEqual([c.text for c in cues], ["第一句", "第二句"])


class TestEncoding(unittest.TestCase):
    def test_gb18030_subtitle_decodes_chinese(self):
        text = "你怎么还在这儿"
        body = f"1\n00:00:01,000 --> 00:00:02,000\n{text}\n"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "movie.srt"
            p.write_bytes(body.encode("gb18030"))
            cues = load_subtitle(p)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, text)

    def test_detect_encoding_bom_and_utf8(self):
        self.assertEqual(detect_encoding("啊".encode("utf-8-sig")), "utf-8-sig")
        self.assertEqual(detect_encoding("啊".encode("utf-8")), "utf-8")

    def test_load_subtitle_applies_offset(self):
        body = "1\n00:00:10,000 --> 00:00:12,000\n台词\n"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "movie.srt"
            p.write_text(body, encoding="utf-8")
            cues = load_subtitle(p, offset_sec=-2.5)
        self.assertAlmostEqual(cues[0].start, 7.5, places=3)
        self.assertAlmostEqual(cues[0].end, 9.5, places=3)

    def test_truncated_utf8_still_decodes_as_utf8(self):
        """整份 UTF-8 只坏了末尾一个多字节字符时，不能把整个文件当成 GBK 解，
        否则每一行都变乱码——弹幕质量崩掉却不报错。"""
        block = ("1\n00:00:01,000 --> 00:00:02,000\n可用台词\n\n"
                 "2\n00:00:03,000 --> 00:00:04,000\n第二句台词\n\n")
        body = block * 4
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "movie.srt"
            p.write_bytes(body.encode("utf-8") + b"\xe4\xbd")   # 截断的“你”
            cues = load_subtitle(p)                              # 不该抛异常
        self.assertEqual(len(cues), 8)
        self.assertEqual(cues[0].text, "可用台词")
        self.assertEqual(cues[1].text, "第二句台词")

    def test_real_big5_is_not_forced_to_gb18030(self):
        """兜到 gb18030 的规则不能把真正的繁体 Big5 字幕也一起吞掉。"""
        body = ("1\n00:00:01,000 --> 00:00:02,000\n你怎麼還在這兒\n\n"
                "2\n00:00:03,000 --> 00:00:04,000\n我等的人還沒來\n") * 4
        self.assertEqual(detect_encoding(body.encode("big5")), "big5")


class TestSliceAndPrompt(unittest.TestCase):
    def _cues(self):
        # id 用 text 表示，方便断言精确集合
        return [
            Cue(0.0, 5.0, "1"),
            Cue(9.0, 11.0, "2"),      # 与 [10,20) 交叠
            Cue(12.0, 14.0, "3"),     # 完全在内
            Cue(19.0, 25.0, "4"),     # 与 [10,20) 交叠
            Cue(30.0, 32.0, "5"),
        ]

    def test_slice_cues_keeps_overlapping(self):
        got = {c.text for c in slice_cues(self._cues(), 10.0, 20.0)}
        self.assertEqual(got, {"2", "3", "4"})

    def test_slice_cues_empty_range(self):
        self.assertEqual(slice_cues(self._cues(), 26.0, 29.0), [])

    def test_prompt_block_uses_segment_relative_mmss(self):
        cues = [Cue(190.0, 192.0, "第一句"), Cue(245.5, 247.0, "第二句")]
        block = cues_to_prompt_block(cues, base_sec=180.0)
        # 190-180=10 秒 → [00:10]；245.5-180=65.5 → [01:05]
        self.assertIn("[00:10] 第一句", block)
        self.assertIn("[01:05] 第二句", block)
        self.assertNotIn("190", block)

    def test_prompt_block_respects_max_chars(self):
        cues = [Cue(float(i), float(i) + 1, "台词" * 20) for i in range(200)]
        block = cues_to_prompt_block(cues, max_chars=300)
        self.assertLessEqual(len(block), 300)
        self.assertTrue(block)


if __name__ == "__main__":
    unittest.main()
