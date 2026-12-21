# -*- coding: utf-8 -*-
"""textutil 行为基线。"""

import unittest

from monitor import textutil as T


class TextUtilTests(unittest.TestCase):
    def test_normalize_fullwidth_dots(self):
        self.assertEqual(T.normalize_url_dots("biligame。com/x"), "biligame.com/x")

    def test_match_key_uses_url_placeholder(self):
        a = T.match_key("前往下载：https://t.cn/AXOWwrR7")
        b = T.match_key("前往下载：t.cn/AXQWwrR8")
        self.assertEqual(a, b)
        self.assertIn(T.URL_PLACEHOLDER, a)

    def test_first_urls_and_blank_url_only(self):
        self.assertEqual(T.first_urls("a t.cn/A1\nb https://e.test/x"), {"t.cn/A1", "https://e.test/x"})
        self.assertTrue(T.is_blank_or_url_only("http://t.cn/A1"))
        self.assertFalse(T.is_blank_or_url_only("正文 http://t.cn/A1"))

    def test_separator_and_tag_only(self):
        self.assertTrue(T.is_separator("————————"))
        self.assertTrue(T.is_separator("____"))
        self.assertFalse(T.is_separator("---"))
        self.assertTrue(T.is_tag_only("#a##b#"))
        self.assertFalse(T.is_tag_only("#a# 正文"))

    def test_zero_width_removed_in_key(self):
        self.assertEqual(T.match_key("a\u200bb"), "ab")


if __name__ == "__main__":
    unittest.main()
