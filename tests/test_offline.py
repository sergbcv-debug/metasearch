# ﻿-*- coding: utf-8 -*-
"""Офлайн-проверки helpers metasearch.py (без сети)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import metasearch as ms  # noqa: E402


class TestHelpers(unittest.TestCase):
    def test_canonical_url_drops_tracking(self):
        a = ms.canonical_url("HTTPS://www.Example.com/page/?utm_source=x&b=2&a=1#frag")
        b = ms.canonical_url("https://example.com/page?b=2&a=1")
        self.assertEqual(a, b)
        self.assertEqual(a, "https://example.com/page?a=1&b=2")

    def test_parse_sources(self):
        self.assertEqual(ms.parse_sources("web"), ["tavily", "ddg", "bing"])
        self.assertEqual(ms.parse_sources("searx"), ["searx"])
        self.assertEqual(ms.parse_sources("github,hf,hn"), ["github", "hf", "hn"])
        self.assertEqual(ms.parse_sources("tavily,ddg"), ["tavily", "ddg"])
        with self.assertRaises(ValueError):
            ms.parse_sources("nosuch")

    def test_feedback_record_stats_and_validation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "usage.jsonl")
            e1 = ms.record_feedback("https://habr.com/ru/articles/966846/?utm_source=x",
                                    "useful", query="OCR", note="сравнение", path=p)
            ms.record_feedback("https://spam.example/b", "junk", query="OCR", path=p)
            self.assertEqual(e1["domain"], "habr.com")
            self.assertEqual(e1["canonical"], ms.canonical_url("https://habr.com/ru/articles/966846/?utm_source=x"))
            self.assertEqual(len(ms.load_feedback(p)), 2)
            st = ms.feedback_stats(path=p)
            self.assertEqual(st["total"], 2)
            self.assertEqual(st["by_verdict"]["useful"], 1)
            self.assertEqual(st["by_domain"]["habr.com"]["useful"], 1)
            self.assertEqual(st["by_domain"]["spam.example"]["junk"], 1)
            with self.assertRaises(ValueError):
                ms.record_feedback("https://x.example", "bad", path=p)
            with self.assertRaises(ValueError):
                ms.record_feedback("ftp://x.example", "useful", path=p)

    def test_query_terms_skips_year(self):
        terms = ms.query_terms("152-ФЗ согласие на обработку персональных данных сайт 2026 штрафы")
        self.assertNotIn("2026", terms)
        self.assertTrue(any(t.startswith("перс") for t in terms))

    def test_query_keywords(self):
        kw = ms.query_keywords("whisper альтернатива распознавание русской речи офлайн", 3)
        self.assertEqual(kw[0], "whisper")
        kw2 = ms.query_keywords("open source OCR таблицы документы", 3)
        self.assertEqual(kw2[0], "OCR")

    def test_merge_rrf_and_dedupe(self):
        items = [
            ms.make_item("tavily", 1, "Page A", "https://www.example.com/a/?utm_source=1", "s1", "2026-12-20"),
            ms.make_item("ddg", 1, "Page A", "https://example.com/a", "s2"),
            ms.make_item("github", 1, "repo/x", "https://github.com/repo/x", "desc"),
        ]
        res = ms.merge_results(items)
        self.assertEqual(len(res), 2)
        top = res[0]
        self.assertEqual(top["engines"], ["tavily", "ddg"])
        self.assertEqual(top["source"], "tavily+ddg")
        self.assertAlmostEqual(top["score"], round(2 / 61, 5), places=5)
        self.assertEqual(top["date"], "2026-12-20")

    def test_apply_topic_filters_irrelevant_web(self):
        items = [
            ms.make_item("bing", 1, "Как получить доступ к другому компьютеру", "https://support.google.com/chrome/answer/1", "Google удаленный рабочий стол"),
            ms.make_item("github", 1, "addyosmani/web-quality-skills", "https://github.com/addyosmani/web-quality-skills", "Core Web Vitals skills"),
        ]
        merged = ms.merge_results(items)
        kept, dropped = ms.apply_topic(merged, "sites")
        self.assertEqual(dropped, 1)
        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0]["topic_hit"])

    def test_apply_topic_any_keeps_all(self):
        items = [ms.make_item("bing", 1, "Anything", "https://example.com/x", "text")]
        kept, dropped = ms.apply_topic(ms.merge_results(items), "any")
        self.assertEqual(dropped, 0)
        self.assertEqual(len(kept), 1)

    def test_web_result_without_query_terms_dropped(self):
        items = [
            ms.make_item("bing", 1, "Форум-заглушка", "https://example.org/forum",
                         "Мы хотели бы показать здесь описание, но сайт этого не позволяет"),
            ms.make_item("tavily", 1, "Изменения 152-ФЗ в 2026 году",
                         "https://example.org/152fz", "что проверить на сайте"),
        ]
        kept, dropped = ms.apply_topic(ms.merge_results(items), "sites",
                                       "152-ФЗ изменения декабрь 2026")
        self.assertEqual([x["title"] for x in kept], ["Изменения 152-ФЗ в 2026 году"])
        self.assertEqual(dropped, 1)
        self.assertTrue(kept[0]["query_hit"])


if __name__ == "__main__":
    unittest.main()
