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
        self.assertEqual(ms.parse_sources("rustxng"), ["rustxng"])
        self.assertIn("rustxng", ms.ENGINE_FETCH)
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

    def test_search_topic_profile(self):
        items = [
            ms.make_item("bing", 1, "Открытый метапоиск SearXNG для веба",
                         "https://example.org/searxng", "поисковый движок метапоиск по поисковым системам"),
            ms.make_item("bing", 2, "Рецепт кофе",
                         "https://example.org/coffee", "как варить кофе дома"),
        ]
        kept, dropped = ms.apply_topic(ms.merge_results(items), "search", "открытый метапоиск SearXNG")
        self.assertEqual([x["title"] for x in kept], ["Открытый метапоиск SearXNG для веба"])
        self.assertEqual(dropped, 1)
        self.assertIn("search", ms.TOPICS)

    def test_rerank_reorders_and_sets_score(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"ok": True, "scores": [0.1, 0.9, 0.5],
                                   "model": "test-model", "ms": 12}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = "http://127.0.0.1:%d" % srv.server_address[1]
            res = [{"title": "A", "snippet": "a"}, {"title": "B", "snippet": "b"},
                   {"title": "C", "snippet": "c"}, {"title": "D", "snippet": "d"}]
            info = ms.rerank_results("q", res, depth=3, timeout=2.0, url=url)
            self.assertTrue(info["ok"], info)
            self.assertEqual(info["depth"], 3)
            self.assertEqual([x["title"] for x in res], ["B", "C", "A", "D"])
            self.assertEqual(res[0]["rerank_score"], 0.9)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rerank_fallback_on_unreachable(self):
        res = [{"title": "A", "snippet": "a"}, {"title": "B", "snippet": "b"}]
        info = ms.rerank_results("q", res, depth=2, timeout=0.5, url="http://127.0.0.1:9")
        self.assertFalse(info["ok"])
        self.assertTrue(info.get("error"))
        self.assertEqual([x["title"] for x in res], ["A", "B"])
        self.assertNotIn("rerank_score", res[0])

    def test_apply_topic_search_narrow_profile(self):
        bad = [ms.make_item("bing", 1, "152-audit.ru — Проверка сайта на соответствие 152-ФЗ",
                            "https://152-audit.ru/", "Проверка сайтов по 152-ФЗ")]
        kept, dropped = ms.apply_topic(ms.merge_results(bad), "search", "проверка сайта 152-фз")
        self.assertEqual((len(kept), dropped), (0, 1))
        good = [ms.make_item("searx", 1, "Полнотекстовый поиск и ранжирование",
                             "https://example.org/engine", "поисковый движок и ранжирование")]
        kept2, dropped2 = ms.apply_topic(ms.merge_results(good), "search", "поисковый движок ранжирование")
        self.assertEqual((len(kept2), dropped2), (1, 0))

    def test_web_result_needs_two_query_terms(self):
        items = [ms.make_item("searx", 1, "Яндекс — быстрый поиск в интернете", "https://ya.ru/",
                              "поиск в интернете")]
        kept, dropped = ms.apply_topic(ms.merge_results(items), "any", "поисковый движок для сайта")
        self.assertEqual((len(kept), dropped), (0, 1))

    def test_rerank_url_from_env(self):
        import os
        old = os.environ.get("METASEARCH_RERANK_URL")
        os.environ["METASEARCH_RERANK_URL"] = "http://127.0.0.1:9876/"
        try:
            self.assertEqual(ms.rerank_url(), "http://127.0.0.1:9876")
        finally:
            if old is None:
                os.environ.pop("METASEARCH_RERANK_URL", None)
            else:
                os.environ["METASEARCH_RERANK_URL"] = old

    def test_rerank_sends_url_only_for_top_text_depth(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = {"bodies": []}

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                seen["body"] = body
                seen["bodies"].append(body)
                k = len(body["docs"])
                body = json.dumps({"ok": True, "scores": [0.1] * k, "model": "test-model",
                                   "ms": 5, "total_ms": 20, "fetched": 2}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = "http://127.0.0.1:%d" % srv.server_address[1]
            res = [{"title": "T%d" % i, "snippet": "s%d" % i,
                    "url": "https://example.org/%d" % i} for i in range(12)]
            info = ms.rerank_results("q", res, depth=12, timeout=2.0, url=url, text_depth=3)
            self.assertTrue(info["ok"], info)
            docs = seen["body"]["docs"]
            self.assertEqual(len(docs), 12)
            self.assertEqual([("url" in d) for d in docs], [True] * 3 + [False] * 9)
            self.assertEqual(docs[0]["url"], "https://example.org/0")
            self.assertEqual(info.get("fetched"), 2)
            self.assertEqual(info.get("text_depth"), 3)
            self.assertEqual(info.get("server_total_ms"), 20)
            # по умолчанию (text_depth=0) url не передаётся — только сниппеты
            info2 = ms.rerank_results("q", res, depth=5, timeout=2.0, url=url, text_depth=0)
            self.assertTrue(info2["ok"], info2)
            self.assertFalse(any("url" in d for d in seen["bodies"][-1]["docs"]))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
