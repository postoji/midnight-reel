"""弹幕 JSON 解析 + 分段规划。纯函数，不碰网络不碰库。"""

import unittest

from cinema_danmaku import PREGEN_SEGMENT_SEC, parse_danmaku_json, plan_segments


class TestParseDanmakuJson(unittest.TestCase):
    def test_extract_array_from_fenced_and_noisy(self):
        fenced = '```json\n[{"t": 12, "text": "第一条"}, {"t": 45, "text": "第二条"}]\n```'
        noisy = '好的，这是弹幕：[{"t": 12, "text": "第一条"}, {"t": 45, "text": "第二条"}] 希望你喜欢'
        for raw in (fenced, noisy):
            out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
            self.assertEqual(len(out), 2, raw[:30])
            self.assertEqual([o["text"] for o in out], ["第一条", "第二条"])

    def test_dict_extractor_silently_returns_first_item_only(self):
        """锁死「别用 memory._parse_json_response 解数组」。

        喂它一个 JSON 数组，它不返回 None，而是静默返回数组里的第一个元素——
        结果每段只拿到 1 条弹幕且完全不报错，比返回 None 难查得多。
        """
        from memory import _parse_json_response
        raw = '[{"t":1,"text":"a"},{"t":2,"text":"b"}]'
        self.assertEqual(_parse_json_response(raw), {"t": 1, "text": "a"})

        out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
        self.assertEqual(len(out), 2)

    def test_dict_wrapper_forms_unwrapped(self):
        for key in ("danmaku", "items", "list", "comments", "弹幕"):
            raw = '{"%s": [{"t": 5, "text": "包了一层"}]}' % key
            out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
            self.assertEqual(len(out), 1, key)
            self.assertEqual(out[0]["text"], "包了一层")

    def test_single_object_without_wrapper(self):
        out = parse_danmaku_json('{"t": 5, "text": "就一条"}', start_sec=0.0, end_sec=180.0, max_items=10)
        self.assertEqual([o["text"] for o in out], ["就一条"])

    def test_out_of_range_t_is_clamped_not_dropped(self):
        """模型算错时间但吐槽内容往往是对的，夹住而不是丢掉。"""
        raw = '[{"t": 9999, "text": "越界了"}, {"t": -50, "text": "负数"}]'
        out = parse_danmaku_json(raw, start_sec=180.0, end_sec=360.0, max_items=10)
        self.assertEqual(len(out), 2)
        by_text = {o["text"]: o["t_sec"] for o in out}
        self.assertAlmostEqual(by_text["越界了"], 360.0, places=3)
        self.assertAlmostEqual(by_text["负数"], 180.0, places=3)

    def test_segment_relative_t_becomes_absolute(self):
        out = parse_danmaku_json('[{"t": 30, "text": "x"}]', start_sec=540.0, end_sec=720.0, max_items=10)
        self.assertAlmostEqual(out[0]["t_sec"], 570.0, places=3)

    def test_duplicate_and_overlong_filtered(self):
        raw = ('[{"t":1,"text":"一样的话"},{"t":2,"text":"一样的话"},'
               '{"t":3,"text":"%s"},{"t":4,"text":"留下来"}]' % ("长" * 61))
        out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
        self.assertEqual([o["text"] for o in out], ["一样的话", "留下来"])

    def test_string_timestamp_forms(self):
        raw = '[{"t":"12","text":"a"},{"t":"00:12","text":"b"},{"t":12.5,"text":"c"},{"t":"01:05","text":"d"}]'
        out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
        got = {o["text"]: o["t_sec"] for o in out}
        self.assertAlmostEqual(got["a"], 12.0, places=3)
        self.assertAlmostEqual(got["b"], 12.0, places=3)
        self.assertAlmostEqual(got["c"], 12.5, places=3)
        self.assertAlmostEqual(got["d"], 65.0, places=3)

    def test_missing_or_bad_fields_skipped(self):
        raw = '[{"text":"没有t"},{"t":1},{"t":2,"text":"   "},"我是字符串",{"t":3,"text":"好的"}]'
        out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10)
        self.assertEqual([o["text"] for o in out], ["好的"])

    def test_max_items_respected_and_sorted(self):
        raw = '[{"t":50,"text":"晚"},{"t":10,"text":"早"},{"t":30,"text":"中"}]'
        out = parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=2)
        self.assertEqual(len(out), 2)
        self.assertLess(out[0]["t_sec"], out[1]["t_sec"])

    def test_newline_in_text_flattened(self):
        out = parse_danmaku_json('[{"t":1,"text":"上一行\\n下一行"}]',
                                 start_sec=0.0, end_sec=180.0, max_items=10)
        self.assertEqual(out[0]["text"], "上一行 下一行")

    def test_garbage_returns_empty(self):
        for raw in ("", "完全不是 JSON", "[]", "{}", "null", "[1,2,3]"):
            self.assertEqual(parse_danmaku_json(raw, start_sec=0.0, end_sec=180.0, max_items=10), [],
                             repr(raw))


class TestPlanSegments(unittest.TestCase):
    def test_two_hour_film_segment_count(self):
        segs = plan_segments(7200.0)
        self.assertEqual(len(segs), 40)          # 7200 / 180
        self.assertEqual(segs[0]["seg_index"], 0)
        self.assertAlmostEqual(segs[0]["start_sec"], 0.0)
        self.assertAlmostEqual(segs[0]["end_sec"], 180.0)
        self.assertAlmostEqual(segs[-1]["end_sec"], 7200.0)

    def test_segments_are_contiguous(self):
        segs = plan_segments(1000.0)
        for prev, nxt in zip(segs, segs[1:]):
            self.assertAlmostEqual(prev["end_sec"], nxt["start_sec"])
        self.assertAlmostEqual(segs[0]["start_sec"], 0.0)
        self.assertAlmostEqual(segs[-1]["end_sec"], 1000.0)

    def test_short_tail_merged_into_previous(self):
        """182 秒不该切出一个 2 秒的尾巴段——那一段生成不出有意义的弹幕。"""
        segs = plan_segments(PREGEN_SEGMENT_SEC + 2.0)
        self.assertEqual(len(segs), 1)
        self.assertAlmostEqual(segs[0]["end_sec"], PREGEN_SEGMENT_SEC + 2.0)

    def test_long_tail_kept(self):
        segs = plan_segments(PREGEN_SEGMENT_SEC + 100.0)
        self.assertEqual(len(segs), 2)
        self.assertAlmostEqual(segs[1]["end_sec"], PREGEN_SEGMENT_SEC + 100.0)

    def test_zero_or_negative_duration(self):
        self.assertEqual(plan_segments(0), [])
        self.assertEqual(plan_segments(-5), [])

    def test_total_segs_recorded(self):
        segs = plan_segments(600.0)
        self.assertTrue(all(s["total_segs"] == len(segs) for s in segs))


if __name__ == "__main__":
    unittest.main()
