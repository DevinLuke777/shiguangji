#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wm_detect 纯判据单元测试（仅测 badge_ok 与 sample_times）"""
import unittest

from wm_detect import SAMPLE_FRACTIONS, badge_ok, sample_times


class TestBadgeOk(unittest.TestCase):
    def test_valid_pills_pass(self):
        # 底部右侧典型小红书药丸（宽约 12% 画幅）
        self.assertTrue(badge_ok(58, 22, 480, 0.85, 0.22, 400, 457))
        # 顶部左侧典型小红书药丸
        self.assertTrue(badge_ok(58, 22, 480, 0.85, 0.22, 20, 77))

    def test_inclusive_boundaries_pass(self):
        # 宽高比边界：1.55 与 4.5
        self.assertTrue(badge_ok(31, 20, 480, 0.80, 0.20, 400, 430))
        self.assertTrue(badge_ok(45, 10, 480, 0.80, 0.20, 400, 444))
        # 宽度占比边界：0.035*bw 与 0.16*bw（bw=1000）
        self.assertTrue(badge_ok(35, 15, 1000, 0.80, 0.20, 700, 734))
        self.assertTrue(badge_ok(160, 50, 1000, 0.80, 0.20, 700, 859))
        # 填充率边界：0.55 与 0.98
        self.assertTrue(badge_ok(58, 22, 480, 0.55, 0.20, 400, 457))
        self.assertTrue(badge_ok(58, 22, 480, 0.98, 0.20, 400, 457))
        # 深色比例边界：0.08 与 0.45
        self.assertTrue(badge_ok(58, 22, 480, 0.85, 0.08, 400, 457))
        self.assertTrue(badge_ok(58, 22, 480, 0.85, 0.45, 400, 457))
        # 左右位置严格边界外 1px
        self.assertTrue(badge_ok(60, 20, 1000, 0.85, 0.20, 681, 740))
        self.assertTrue(badge_ok(60, 20, 1000, 0.85, 0.20, 260, 319))

    def test_reject_too_wide_or_too_narrow(self):
        # 太宽（字幕白框超过 16% 画幅）
        self.assertFalse(badge_ok(80, 25, 480, 0.85, 0.20, 380, 459))
        self.assertFalse(badge_ok(161, 50, 1000, 0.85, 0.20, 700, 860))
        # 太窄（低于 3.5% 画幅）
        self.assertFalse(badge_ok(34, 15, 1000, 0.85, 0.20, 700, 733))

    def test_reject_bad_aspect_ratio(self):
        # 太扁（cw/ch > 4.5）
        self.assertFalse(badge_ok(46, 10, 480, 0.85, 0.20, 400, 445))
        # 太方/过短（cw/ch < 1.55）
        self.assertFalse(badge_ok(30, 20, 480, 0.85, 0.20, 400, 429))

    def test_reject_bad_fill(self):
        self.assertFalse(badge_ok(58, 22, 480, 0.54, 0.20, 400, 457))
        self.assertFalse(badge_ok(58, 22, 480, 0.99, 0.20, 400, 457))

    def test_reject_centered_position(self):
        # 居中字幕框
        self.assertFalse(badge_ok(58, 22, 480, 0.85, 0.20, 210, 267))
        # 恰好落在 0.68*bw / 0.32*bw 上（严格不等式拒绝）
        self.assertFalse(badge_ok(60, 20, 1000, 0.85, 0.20, 680, 739))
        self.assertFalse(badge_ok(60, 20, 1000, 0.85, 0.20, 261, 320))

    def test_reject_bad_dark_ratio(self):
        # 字太少（近纯白框）
        self.assertFalse(badge_ok(58, 22, 480, 0.85, 0.07, 400, 457))
        # 深色过多
        self.assertFalse(badge_ok(58, 22, 480, 0.85, 0.46, 400, 457))

    def test_reject_non_positive_dims(self):
        self.assertFalse(badge_ok(0, 20, 480, 0.85, 0.20, 400, 400))
        self.assertFalse(badge_ok(58, 0, 480, 0.85, 0.20, 400, 457))
        self.assertFalse(badge_ok(58, 22, 0, 0.85, 0.20, 400, 457))
        self.assertFalse(badge_ok(-58, 22, 480, 0.85, 0.20, 400, 457))


class TestSampleTimes(unittest.TestCase):
    def test_default_six_fractions(self):
        ts = sample_times(10.0, 6)
        self.assertEqual(ts, [0.8, 2.5, 4.2, 5.8, 7.5, 9.2])
        self.assertEqual(len(ts), len(SAMPLE_FRACTIONS))

    def test_max_six_frames_and_subset(self):
        self.assertEqual(len(sample_times(60.0, 10)), 6)
        self.assertEqual(sample_times(10.0, 3), [0.8, 2.5, 4.2])

    def test_never_exceeds_duration(self):
        for dur in (0.01, 0.05, 0.06, 0.3, 1.0, 3.5, 30.0, 3600.0):
            ts = sample_times(dur, 6)
            self.assertEqual(len(ts), 6)
            for t in ts:
                self.assertGreaterEqual(t, 0.0)
                self.assertLess(t, dur)

    def test_invalid_duration_or_frame_count(self):
        self.assertEqual(sample_times(0.0, 6), [])
        self.assertEqual(sample_times(-5.0, 6), [])
        self.assertEqual(sample_times(10.0, 0), [])
        self.assertEqual(sample_times(10.0, -2), [])


if __name__ == "__main__":
    unittest.main()
