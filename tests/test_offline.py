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
        self.assertEqual(ms.parse_sources("web"),
                         ["tavily", "ddg", "bing", "firecrawl", "mwmbl", "bingnews"])
        self.assertEqual(ms.parse_sources("searx"), ["searx"])
        self.assertEqual(ms.parse_sources("github,hf,hn"), ["github", "hf", "hn"])
        self.assertEqual(ms.parse_sources("rustxng"), ["rustxng"])
        self.assertIn("rustxng", ms.ENGINE_FETCH)
        for e in ("firecrawl", "mwmbl", "bingnews"):
            self.assertIn(e, ms.ENGINE_FETCH)
        self.assertEqual(ms.parse_sources("firecrawl,mwmbl,bingnews"), ["firecrawl", "mwmbl", "bingnews"])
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
        # взвешенный RRF по кластерам: tavily 1.2 + bing_cluster (ddg) 1.0; консенсус n=2: ×1.25
        exp_rrf = (ms.SOURCE_WEIGHTS["tavily"] + ms.SOURCE_WEIGHTS["bing_cluster"]) / 61.0
        self.assertAlmostEqual(top["score_rrf"], round(exp_rrf, 5), places=5)
        self.assertAlmostEqual(top["score"], round(exp_rrf * 1.25, 5), places=5)
        self.assertEqual(top["consensus"], 2)
        self.assertEqual(sorted(top["cluster_names"]), ["bing_cluster", "tavily"])
        self.assertEqual(top["date"], "2026-12-20")

    def test_native_score_dbsf_fusion(self):
        items = [
            ms.make_item("github", 1, "Repo A", "https://github.com/a/a", "d", native_score=10),
            ms.make_item("github", 2, "Repo B", "https://github.com/b/b", "d", native_score=50000),
            ms.make_item("npm", 1, "pkg", "https://www.npmjs.com/package/pkg", "d", native_score=0.9),
        ]
        self.assertEqual(items[0]["native_score"], 10.0)
        self.assertNotIn("native_score", ms.make_item("github", 1, "x", "https://github.com/x/y"))
        plain = ms.merge_results(items, native_alpha=0)
        self.assertEqual(plain[0]["url"], "https://github.com/a/a")
        self.assertEqual(plain[0]["score_native"], 0.0)
        self.assertAlmostEqual(plain[0]["score"],
                               round(plain[0]["score_rrf"] * plain[0]["consensus_mult"], 5), places=5)
        fused = ms.merge_results(items, native_alpha=0.05)
        b = next(r for r in fused if r["url"].endswith("/b/b"))
        a = next(r for r in fused if r["url"].endswith("/a/a"))
        self.assertEqual(fused[0]["url"], "https://github.com/b/b")
        self.assertGreater(b["native_norm"], a["native_norm"])
        self.assertGreater(b["score_native"], 0.0)
        self.assertAlmostEqual(b["score"], b["score_rrf"] * b["consensus_mult"] + b["score_native"],
                               places=3)
        self.assertEqual(b["native_scores"], {"github": 50000.0})

    def test_authority_prior_docs_above_forum(self):
        items = [
            ms.make_item("searx", 1, "Форум: как настроить", "https://forum.example.com/t/1", "s"),
            ms.make_item("searx", 2, "Документация: настройка", "https://docs.example.com/setup.html", "s"),
            ms.make_item("searx", 3, "GitHub репозиторий", "https://github.com/org/repo", "s"),
        ]
        merged = ms.merge_results(items)
        self.assertEqual(merged[0]["url"], "https://forum.example.com/t/1")
        res = ms.apply_authority([dict(r) for r in merged])
        self.assertEqual(res[0]["url"], "https://docs.example.com/setup.html")
        self.assertEqual(res[0]["authority_multiplier"], 1.1)
        self.assertEqual(ms.authority_multiplier("forum.example.com"), 0.9)
        self.assertEqual(ms.authority_multiplier("otvet.mail.ru"), 0.9)
        self.assertEqual(ms.authority_multiplier("example.org"), 1.0)
        self.assertEqual(ms.authority_multiplier("github.com"), 1.06)
        self.assertEqual(ms.authority_multiplier("docs.searxng.org"), 1.1)

    def test_staged_skips_slow_sources_when_fast_enough(self):
        orig_gh = ms.ENGINE_FETCH["github"]
        orig_cr = ms.ENGINE_FETCH["crossref"]
        calls = {"crossref": 0}

        def fake_gh(q, t, l):
            return [ms.make_item("github", i + 1, "test repo %d" % i,
                                 "https://github.com/x/repo%d" % i, "test searxng engine") for i in range(5)]

        def fake_cr(q, t, l):
            calls["crossref"] += 1
            return [ms.make_item("crossref", 1, "test paper", "https://doi.org/10.1/x", "test searxng paper")]

        ms.ENGINE_FETCH["github"] = fake_gh
        ms.ENGINE_FETCH["crossref"] = fake_cr
        try:
            rep = ms.search("test searxng engine", sources="github,crossref", topic="any",
                            limit=5, timeout=1.0, cooldown=False)
            self.assertEqual(calls["crossref"], 0)
            self.assertTrue(rep["engines"]["crossref"].get("staged"))
            self.assertTrue(rep["engines"]["crossref"].get("skipped"))
            rep2 = ms.search("test searxng engine", sources="github,crossref", topic="any",
                             limit=10, timeout=1.0, cooldown=False)
            self.assertEqual(calls["crossref"], 1)
            self.assertEqual(rep2["engines"]["crossref"]["n"], 1)
            ms.search("test searxng engine", sources="github,crossref", topic="any",
                      limit=5, timeout=1.0, cooldown=False, staged=False)
            self.assertEqual(calls["crossref"], 2)
        finally:
            ms.ENGINE_FETCH["github"] = orig_gh
            ms.ENGINE_FETCH["crossref"] = orig_cr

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


    # ---------- шаг 1 механики (25.12.2026): кластеры, веса, кулдауны, дедуп, кап, explain ----------

    def test_cluster_ddg_bing_single_vote(self):
        items = [
            ms.make_item("ddg", 1, "Page X", "https://example.com/x", "s1"),
            ms.make_item("bing", 2, "Page X", "https://example.com/x", "s2"),
        ]
        res = ms.merge_results(items)
        self.assertEqual(len(res), 1)
        r = res[0]
        self.assertEqual(r["engines"], ["ddg", "bing"])
        self.assertEqual(r["cluster_names"], ["bing_cluster"])
        self.assertEqual(r["clusters"], {"bing_cluster": 1})  # лучший ранг кластера
        self.assertEqual(r["consensus"], 1)
        self.assertAlmostEqual(r["score"], round(1.0 / 61.0, 5), places=5)

    def test_weighted_rrf_consensus(self):
        items = [
            ms.make_item("searx", 1, "Page Y", "https://example.com/y", "s1"),
            ms.make_item("github", 1, "Page Y", "https://example.com/y", "s2"),
        ]
        r = ms.merge_results(items)[0]
        exp_rrf = (ms.SOURCE_WEIGHTS["searx"] + ms.SOURCE_WEIGHTS["github"]) / 61.0
        self.assertEqual(r["consensus"], 2)
        self.assertAlmostEqual(r["score_rrf"], round(exp_rrf, 5), places=5)
        self.assertAlmostEqual(r["consensus_mult"], 1.25, places=4)
        self.assertAlmostEqual(r["score"], round(exp_rrf * 1.25, 5), places=5)

    def test_near_duplicate_titles_merged(self):
        t = "Open source metasearch engine guide"
        items = [
            ms.make_item("searx", 1, t, "https://example.com/a", "s"),
            ms.make_item("searx", 2, t, "https://example.com/b", "s"),
            ms.make_item("searx", 3, "Another completely different topic", "https://example.com/c", "s"),
        ]
        res = ms.merge_results(items)
        self.assertEqual(len(res), 2)
        top = res[0]
        self.assertEqual(top["url"], "https://example.com/a")
        self.assertIn("https://example.com/b", top["merged_urls"])
        self.assertGreaterEqual(ms.title_dice(t, t), ms.NEAR_DUP_DICE)

    def test_canonical_amp_mobile(self):
        self.assertEqual(ms.canonical_url("https://m.example.com/post/amp/?utm_source=x"),
                         ms.canonical_url("https://example.com/post/"))
        self.assertEqual(ms.canonical_url("http://example.com:80/a/?amp=1#frag"),
                         ms.canonical_url("https://example.com/a"))

    def test_diversity_cap(self):
        res = [{"url": "https://same.example/%d" % i, "engines": ["searx"]} for i in range(5)]
        res.append({"url": "https://github.com/a/b", "engines": ["github"]})
        out = ms.diversity_cap(res, 3)
        self.assertEqual(len(out), 6)
        self.assertEqual([r["url"] for r in out[:3]],
                         ["https://same.example/0", "https://same.example/1", "https://same.example/2"])
        self.assertIn("https://github.com/a/b", [r["url"] for r in out[:4]])
        self.assertTrue(out[4].get("diversity_moved"))
        self.assertEqual(ms.diversity_cap(res, 0), res)

    def test_cooldown_classes_and_state(self):
        self.assertEqual(ms.error_class("Tavily HTTP 429"), "rate_limit")
        self.assertEqual(ms.error_class("DDG не отдал выдачу (антибот/202)"), "blocked")
        self.assertEqual(ms.error_class("капча Select all squares"), "captcha")
        self.assertEqual(ms.error_class("таймаут"), "timeout")
        self.assertEqual(ms.error_class("прокси 7890 закрыт"), "network")
        st = {"engines": {}}
        e1 = ms.record_engine_error(st, "ddg", "DDG не отдал выдачу (антибот/202)", now=1000)
        self.assertEqual(e1["class"], "blocked")
        self.assertEqual(e1["cooldown_until"], 1000 + 3600)
        self.assertEqual(ms.cooldown_remaining(st, "ddg", now=1000), 3600)
        self.assertEqual(ms.cooldown_remaining(st, "ddg", now=4600), 0)
        ms.record_engine_error(st, "bing", "Tavily HTTP 429", now=1000)
        e2 = ms.record_engine_error(st, "bing", "Tavily HTTP 429", now=1000)
        self.assertEqual(e2["failures"], 2)
        self.assertEqual(e2["cooldown_until"], 1000 + 7200)  # backoff ×2
        ms.record_engine_ok(st, "ddg", now=2000)
        self.assertEqual(ms.cooldown_remaining(st, "ddg", now=2000), 0)
        self.assertEqual(st["engines"]["ddg"]["failures"], 0)

    def test_search_skips_cooled_down_engine(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            st = {"engines": {}}
            ms.record_engine_error(st, "ddg", "DDG не отдал выдачу (антибот/202)")
            ms.save_source_state(st, p)
            old = os.environ.get("METASEARCH_STATE_PATH")
            os.environ["METASEARCH_STATE_PATH"] = p
            try:
                rep = ms.search("test", sources="ddg", topic="any", timeout=1.0, cooldown=True)
            finally:
                if old is None:
                    os.environ.pop("METASEARCH_STATE_PATH", None)
                else:
                    os.environ["METASEARCH_STATE_PATH"] = old
            self.assertEqual(rep["count"], 0)
            self.assertTrue(rep["engines"]["ddg"].get("skipped"))
            self.assertEqual(rep["unresponsive"][0]["engine"], "ddg")
            self.assertTrue(rep["unresponsive"][0]["skipped"])
            self.assertEqual(rep["unresponsive"][0]["error_class"], "blocked")

    def test_search_explain_and_merged_fields(self):
        orig = ms.ENGINE_FETCH["ddg"]
        ms.ENGINE_FETCH["ddg"] = lambda q, t, l: [
            ms.make_item("ddg", 1, "Open source search engine", "https://example.com/a",
                         "search engine for sites"),
            ms.make_item("bing", 2, "Open source search engine", "https://example.com/a",
                         "search engine for sites"),
        ]
        try:
            rep = ms.search("open source search engine", sources="ddg", topic="any",
                            timeout=1.0, cooldown=False, explain=True)
        finally:
            ms.ENGINE_FETCH["ddg"] = orig
        self.assertEqual(rep["count"], 1)
        r = rep["results"][0]
        self.assertIn("breakdown", r)
        for key in ("rrf", "consensus", "consensus_mult", "topic_mult", "final"):
            self.assertIn(key, r["breakdown"])
        self.assertEqual(r["engines"], ["ddg", "bing"])
        self.assertEqual(r["breakdown"]["consensus"], 1)
        self.assertTrue(rep["explain"])
        self.assertEqual(rep["unresponsive"], [])


    # ---------- шаг 2: DSL операторов, intent, свежесть, пассажи, фичед-ответ, bangs ----------

    def test_parse_query_dsl_and_filters(self):
        clean, f = ms.parse_query_dsl(
            "searxng site:github.com -site:gist.github.com filetype:md intitle:searx after:2026-01-01")
        self.assertEqual(clean, "searxng")
        self.assertEqual(f["site"], ["github.com"])
        self.assertEqual(f["exclude_site"], ["gist.github.com"])
        self.assertEqual(f["filetype"], ["md"])
        self.assertEqual(f["intitle"], ["searx"])
        self.assertEqual(f["after"], "2026-01-01")
        self.assertTrue(ms.filters_active(f))
        clean2, f2 = ms.parse_query_dsl('"local llm" guide')
        self.assertEqual(clean2, '"local llm" guide')
        self.assertFalse(ms.filters_active(f2))
        clean3, f3 = ms.parse_query_dsl("date:>20260101 searx")
        self.assertEqual(clean3, "searx")
        self.assertEqual(f3["after"], "2026-01-01")

    def test_apply_dsl_filters(self):
        fs = ms.parse_query_dsl("site:github.com filetype:md intitle:searx after:2026-01-01")[1]
        results = [
            ms.make_item("searx", 1, "SearXNG guide", "https://github.com/searxng/searxng/README.md", "x", "2026-12-20"),
            ms.make_item("searx", 2, "SearXNG old", "https://github.com/a/b/README.md", "x", "2025-01-01"),
            ms.make_item("searx", 3, "SearXNG other", "https://example.org/x.md", "x", "2026-12-20"),
            ms.make_item("searx", 4, "SearXNG no date", "https://github.com/c/d/README.md", "x"),
        ]
        kept, dropped = ms.apply_dsl_filters(results, fs)
        self.assertEqual(sorted(r["url"] for r in kept),
                         ["https://github.com/c/d/README.md",
                          "https://github.com/searxng/searxng/README.md"])
        self.assertEqual(dropped, 2)

    def test_bangs_in_search(self):
        orig = ms.ENGINE_FETCH["github"]
        seen = {}

        def fake(q, t, l):
            seen["q"] = q
            return [ms.make_item("github", 1, "searxng/searxng", "https://github.com/searxng/searxng",
                                 "repo", "2026-12-20")]

        ms.ENGINE_FETCH["github"] = fake
        try:
            rep = ms.search("!gh searxng", topic="any", timeout=1.0, cooldown=False)
        finally:
            ms.ENGINE_FETCH["github"] = orig
        self.assertEqual(rep["bang"], "github")
        self.assertEqual(rep["query"], "searxng")
        self.assertEqual(seen["q"], "searxng")
        self.assertEqual(list(rep["engines"].keys()), ["github"])
        self.assertEqual(rep["count"], 1)
        self.assertEqual(ms.parse_bang("!nosuch x"), (None, "!nosuch x"))

    def test_detect_intent_and_freshness(self):
        self.assertEqual(ms.detect_intent("что такое SearXNG?")["primary"], "question")
        self.assertEqual(ms.detect_intent("новости ИИ за неделю")["primary"], "news")
        self.assertEqual(ms.detect_intent("A или B сравнение")["primary"], "comparison")
        self.assertEqual(ms.detect_intent("кафе рядом")["primary"], "local")
        self.assertEqual(ms.detect_intent("qwen gguf")["primary"], "general")
        from datetime import date
        today = date(2026, 12, 25)
        res = [
            {"title": "Old", "url": "https://e.org/old", "engines": ["searx"], "date": "2026-12-01", "score": 0.1},
            {"title": "New", "url": "https://e.org/new", "engines": ["searx"], "date": "2026-12-24", "score": 0.1},
        ]
        out = ms.freshness_boost(res, today=today)
        self.assertEqual(out[0]["title"], "New")
        self.assertAlmostEqual(out[0]["freshness_multiplier"], 1.25, places=4)
        self.assertAlmostEqual(out[0]["score"], 0.125, places=5)
        self.assertNotIn("freshness_multiplier", out[1])
        self.assertAlmostEqual(out[1]["score"], 0.1, places=5)

    def test_pick_passage(self):
        txt = "Дом и семья. Здесь описано сравнение реранкеров для поиска. Третье предложение о погоде."
        p = ms.pick_passage(txt, "реранкер поиска")
        self.assertIn("реранкеров", p)
        self.assertNotIn("погоде", p)
        self.assertEqual(ms.pick_passage("Просто текст", ""), "Просто текст")
        cleaned = ms._clean_markdown("## Title\n\n[link](https://example.com/x) and **bold**")
        self.assertIn("link", cleaned)
        self.assertNotIn("https://example.com/x", cleaned)
        self.assertNotIn("**", cleaned)

    def test_build_featured_answer(self):
        res = [
            {"url": "https://a", "snippet": "SearXNG is a free metasearch engine for sites. Second sentence."},
            {"url": "https://b", "snippet": "SearXNG is a free metasearch engine for local queries."},
        ]
        fa = ms.build_featured_answer(res, "что такое SearXNG metasearch?")
        self.assertEqual(fa["confidence"], "consensus")
        self.assertEqual(len(fa["sources"]), 2)
        self.assertIn("SearXNG", fa["text"])
        one = ms.build_featured_answer(res[:1], "что такое SearXNG metasearch?")
        self.assertEqual(one["confidence"], "single")
        self.assertIsNone(ms.build_featured_answer([{"url": "https://a", "snippet": "ничего"}],
                                                   "searxng metasearch"))
        md = ms.build_featured_answer(
            [{"url": "https://a", "snippet": "## Рецепт борща\n\n**Борщ** приготовить просто: варят из свёклы и капусты."}],
            "как приготовить борщ")
        self.assertIsNotNone(md)
        self.assertNotIn("#", md["text"])
        self.assertNotIn("**", md["text"])

    def test_search_step2_question_dsl_featured(self):
        from datetime import date, timedelta
        orig = ms.ENGINE_FETCH["searx"]
        today = date.today().isoformat()
        fresh = (date.today() - timedelta(days=1)).isoformat()

        def fake(q, t, l):
            return [
                ms.make_item("searx", 1, "SearXNG overview", "https://docs.example.com/a",
                             "SearXNG is a free metasearch engine for sites. Other info.", fresh),
                ms.make_item("searx", 2, "SearXNG guide", "https://docs.example.com/b",
                             "SearXNG is a free metasearch engine for local queries.", fresh),
                ms.make_item("searx", 3, "SearXNG other", "https://other.example.org/c",
                             "SearXNG is a free metasearch engine.", fresh),
            ]

        ms.ENGINE_FETCH["searx"] = fake
        try:
            rep = ms.search("что такое SearXNG metasearch site:docs.example.com", sources="searx",
                            topic="any", timeout=1.0, cooldown=False)
        finally:
            ms.ENGINE_FETCH["searx"] = orig
        self.assertEqual(rep["query"], "что такое SearXNG metasearch")
        self.assertEqual(rep["filters"]["site"], ["docs.example.com"])
        self.assertEqual(rep["dsl_filtered_out"], 1)
        self.assertEqual(rep["intent"]["primary"], "question")
        self.assertEqual(rep["count"], 2)
        fa = rep["featured_answer"]
        self.assertIsNotNone(fa)
        self.assertEqual(fa["confidence"], "consensus")
        self.assertEqual(len(fa["sources"]), 2)
        self.assertTrue(any(r.get("snippet_passage") for r in rep["results"]))

    def test_search_step2_news_freshness(self):
        from datetime import date, timedelta
        orig = ms.ENGINE_FETCH["searx"]
        fresh = (date.today() - timedelta(days=1)).isoformat()
        old = (date.today() - timedelta(days=40)).isoformat()

        def fake(q, t, l):
            return [
                ms.make_item("searx", 1, "Old SearXNG news", "https://e.org/old", "старая новость", old),
                ms.make_item("searx", 2, "Fresh SearXNG release", "https://e.org/new", "свежая новость", fresh),
            ]

        ms.ENGINE_FETCH["searx"] = fake
        try:
            rep = ms.search("новости SearXNG", sources="searx", topic="any", timeout=1.0, cooldown=False)
        finally:
            ms.ENGINE_FETCH["searx"] = orig
        self.assertEqual(rep["intent"]["primary"], "news")
        self.assertEqual(rep["results"][0]["url"], "https://e.org/new")
        self.assertAlmostEqual(rep["results"][0]["freshness_multiplier"], 1.25, places=4)
        self.assertNotIn("freshness_multiplier", rep["results"][1])


    # ---------- шаг 3: новые бесплатные источники (Firecrawl, Mwmbl, Bing News RSS) ----------

    def test_fetch_firecrawl_with_key(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        old_env = os.environ.get("FIRECRAWL_API_KEY")
        rec = []
        payload = _json.dumps({"success": True, "data": {"web": [
            {"url": "https://a.example/x", "title": "A", "description": "desc",
             "publishedDate": "2026-12-20"},
            {"url": "https://b.example/y", "title": "B", "description": "d2"}]}}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        os.environ["FIRECRAWL_API_KEY"] = "fc-test"
        try:
            items = ms.fetch_firecrawl("searxng", timeout=2, limit=5)
        finally:
            ms.NO_PROXY_OPENER = orig
            if old_env is None:
                os.environ.pop("FIRECRAWL_API_KEY", None)
            else:
                os.environ["FIRECRAWL_API_KEY"] = old_env
        self.assertEqual([x["engine"] for x in items], ["firecrawl", "firecrawl"])
        self.assertEqual(items[0]["url"], "https://a.example/x")
        self.assertEqual(items[0]["date"], "2026-12-20")
        req = rec[0]
        self.assertEqual(req.full_url, "https://api.firecrawl.dev/v2/search")
        self.assertEqual(req.get_header("Authorization"), "Bearer fc-test")
        body = _json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["query"], "searxng")

    def test_fetch_mwmbl_segments(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps([{
            "url": "https://b.example/", "source": "mwmbl",
            "title": [{"value": "Hello ", "is_bold": False}, {"value": "world", "is_bold": True}],
            "extract": [{"value": "Extract text", "is_bold": False}],
        }]).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_mwmbl("hello", timeout=2, limit=5)
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "mwmbl")
        self.assertEqual(items[0]["title"], "Hello world")
        self.assertEqual(items[0]["snippet"], "Extract text")
        self.assertIn("mwmbl.org/api/v1/search/?s=hello", rec[0].full_url)

    def test_fetch_bingnews_target_url(self):
        xml = ('<?xml version="1.0"?><rss><channel><item>'
               '<title>News &amp; AI</title>'
               '<link>https://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;aid=&amp;'
               'url=https%3A%2F%2Fnews.example%2Fstory&amp;c=1</link>'
               '<description>desc</description>'
               '<pubDate>Thu, 25 Dec 2026 10:00:00 GMT</pubDate>'
               '</item></channel></rss>')
        orig = ms.http_get_text
        seen = {}
        ms.http_get_text = lambda url, timeout=12.0, headers=None, opener=None: (seen.setdefault("url", url), xml)[1]
        try:
            items = ms.fetch_bingnews("ии", timeout=2, limit=5)
        finally:
            ms.http_get_text = orig
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "bingnews")
        self.assertEqual(items[0]["url"], "https://news.example/story")
        self.assertEqual(items[0]["title"], "News & AI")
        self.assertEqual(items[0]["date"], "2026-12-25")
        self.assertIn("bing.com/news/search?q=", seen["url"])

    def test_bingnews_same_cluster_as_bing(self):
        items = [
            ms.make_item("bing", 1, "Page Z", "https://example.com/z", "s"),
            ms.make_item("bingnews", 2, "Page Z", "https://example.com/z", "s"),
        ]
        r = ms.merge_results(items)[0]
        self.assertEqual(r["engines"], ["bing", "bingnews"])
        self.assertEqual(r["cluster_names"], ["bing_cluster"])
        self.assertEqual(r["consensus"], 1)


    # ---------- шаг 4: правки существующих источников + MediaWiki/StackExchange ----------

    def test_tavily_payload_and_usage_log(self):
        import json
        import tempfile
        p = ms._tavily_payload("local llm gguf", 8, 7)
        self.assertTrue(p["include_usage"])
        self.assertEqual(p["time_range"], "week")
        self.assertEqual(p["search_depth"], "basic")
        self.assertNotIn("topic", p)
        self.assertEqual(p["chunks_per_source"], 3)
        self.assertEqual(p["search_depth"], "basic")
        old_ex = os.environ.get("METASEARCH_TAVILY_EXCLUDE")
        old_d = os.environ.get("METASEARCH_TAVILY_DEPTH")
        os.environ["METASEARCH_TAVILY_EXCLUDE"] = "spam.example, junk.example"
        os.environ["METASEARCH_TAVILY_DEPTH"] = "fast"
        try:
            p3 = ms._tavily_payload("q", 5, 0)
        finally:
            if old_ex is None:
                os.environ.pop("METASEARCH_TAVILY_EXCLUDE", None)
            else:
                os.environ["METASEARCH_TAVILY_EXCLUDE"] = old_ex
            if old_d is None:
                os.environ.pop("METASEARCH_TAVILY_DEPTH", None)
            else:
                os.environ["METASEARCH_TAVILY_DEPTH"] = old_d
        self.assertEqual(p3["exclude_domains"], ["spam.example", "junk.example"])
        self.assertEqual(p3["search_depth"], "fast")
        p2 = ms._tavily_payload("новости ИИ за неделю", 8, 0)
        self.assertEqual(p2["topic"], "news")
        self.assertNotIn("time_range", p2)
        self.assertEqual(ms._days_to_tavily_range(1), "day")
        self.assertEqual(ms._days_to_tavily_range(40), "year")
        ex = ms._tavily_extract_payload(["u%d" % i for i in range(8)], "q")
        self.assertEqual(len(ex["urls"]), 5)
        self.assertEqual(ex["query"], "q")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tavily_usage.jsonl")
            old = os.environ.get("METASEARCH_TAVILY_USAGE_LOG")
            os.environ["METASEARCH_TAVILY_USAGE_LOG"] = path
            try:
                ms._log_tavily_usage("q", {"usage": {"credits": 1}})
            finally:
                if old is None:
                    os.environ.pop("METASEARCH_TAVILY_USAGE_LOG", None)
                else:
                    os.environ["METASEARCH_TAVILY_USAGE_LOG"] = old
            lines = open(path, encoding="utf-8").read().strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["credits"], 1)

    def test_ddg_params(self):
        p = ms._ddg_params("поисковый движок", 7)
        self.assertEqual(p["kl"], "ru-ru")
        self.assertEqual(p["kp"], "-2")
        self.assertEqual(p["df"], "w")
        p_long = ms._ddg_params("я " * 400, 7)
        self.assertEqual(len(p_long["q"]), 499)  # длинный запрос обрезается
        p2 = ms._ddg_params("search engine")
        self.assertEqual(p2["kl"], "wt-wt")
        self.assertNotIn("df", p2)
        self.assertEqual(ms._days_to_ddg_df(1), "d")
        self.assertEqual(ms._days_to_ddg_df(40), "y")

    def test_rss_clean_query(self):
        q = ms._rss_clean_query('site:example.com "local llm" guide filetype:pdf')
        self.assertNotIn("site:", q)
        self.assertNotIn("filetype:", q)
        self.assertNotIn('"', q)
        self.assertIn("local llm", q)
        self.assertIn("guide", q)

    def test_github_qualifiers(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps({"items": [{
            "full_name": "a/b", "html_url": "https://github.com/a/b", "description": "d",
            "stargazers_count": 123, "language": "Python",
            "pushed_at": "2026-12-20T10:00:00Z"}]}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_github("searxng", 2, 5, days=7)
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "github")
        from urllib.parse import unquote
        url = unquote(rec[0].full_url)
        self.assertIn("stars:>10", url)
        self.assertIn("archived:false", url)
        self.assertIn("pushed:>", url)
        self.assertIn("in:name,description,readme", url)

    def test_hn_url_params(self):
        import time as _time
        now = 1766700000
        from urllib.parse import unquote
        u = unquote(ms._hn_url("searxng", 8, days=7, now=now))
        self.assertIn("/search_by_date?", u)
        self.assertIn("tags=story", u)
        self.assertIn("created_at_i>%d" % (now - 7 * 86400), u)
        self.assertIn("points>%d" % ms.HN_MIN_POINTS_DEFAULT, u)
        u2 = ms._hn_url("searxng", 8, days=0, now=now)
        self.assertIn("/search?", u2)
        self.assertNotIn("created_at_i", u2)

    def test_wikipedia_parse(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps({"query": {"search": [{
            "title": "SearXNG",
            "snippet": '<span class="searchmatch">SearXNG</span> is a free metasearch engine',
            "timestamp": "2026-12-20T10:00:00Z"}]}}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_wikipedia("SearXNG", 2, 5)
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["engine"], "wikipedia")
        self.assertEqual(it["title"], "SearXNG")
        self.assertIn("SearXNG is a free metasearch engine", it["snippet"])
        self.assertEqual(it["date"], "2026-12-20")
        self.assertEqual(it["url"], "https://en.wikipedia.org/wiki/SearXNG")
        self.assertIn("list=search", rec[0].full_url)
        self.assertIn("srwhat=text", rec[0].full_url)
        self.assertIn("srsort=relevance", rec[0].full_url)

    def test_stackexchange_gzip_parse(self):
        import gzip as _gzip
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload
                self.headers = {"Content-Encoding": "gzip"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        raw = _json.dumps({"items": [{
            "title": "How to self-host SearXNG?",
            "link": "https://stackoverflow.com/questions/1",
            "body": "<p>Use docker compose for <b>SearXNG</b></p>",
            "creation_date": 1766700000}]}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(_gzip.compress(raw), rec)
        try:
            items = ms.fetch_stackexchange("searxng docker", 2, 5)
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["engine"], "stackexchange")
        self.assertEqual(it["title"], "How to self-host SearXNG?")
        self.assertIn("SearXNG", it["snippet"])
        self.assertTrue(it["date"].startswith("2025-") or it["date"].startswith("2026-"))
        self.assertIn("filter=withbody", rec[0].full_url)
        self.assertIn("site=stackoverflow", rec[0].full_url)
        self.assertIn("answers=1", rec[0].full_url)


    # ---------- шаг 5: кэш страниц с TTL, fetch-text, DSL lang: ----------

    def test_page_cache_ttl_and_stats(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "page_cache.json")
            ms.cache_put_page("https://Example.com/page/?utm_source=x", "# Title\n\nText", source="firecrawl",
                              path=p, now=1000)
            self.assertEqual(ms.cache_get_page("https://example.com/page", ttl=100, path=p, now=1050),
                             "# Title\n\nText")
            self.assertIsNone(ms.cache_get_page("https://example.com/page", ttl=100, path=p, now=1101))
            self.assertEqual(ms.cache_get_page("https://example.com/page", ttl=0, path=p, now=999999),
                             "# Title\n\nText")
            st = ms.page_cache_stats(path=p, now=1050)
            self.assertEqual((st["total"], st["fresh"], st["expired"]), (1, 1, 0))

    def test_fetch_page_text_uses_cache_and_firecrawl(self):
        import json as _json
        import tempfile

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "page_cache.json")
            old_env = os.environ.get("METASEARCH_PAGE_CACHE")
            os.environ["METASEARCH_PAGE_CACHE"] = p
            rec = []
            payload = _json.dumps({"success": True, "data": {"markdown": "# Page\n\nBody text"}}).encode("utf-8")
            ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
            try:
                txt, src = ms.fetch_page_text("https://www.example.com/a", timeout=2)
            finally:
                ms.NO_PROXY_OPENER = orig
            self.assertEqual((txt, src), ("# Page\n\nBody text", "firecrawl"))

            class FailOpener:
                def open(self, *a, **k):
                    raise AssertionError("не должно быть запроса при свежем кэше")

            ms.NO_PROXY_OPENER = FailOpener()
            try:
                txt2, src2 = ms.fetch_page_text("https://example.com/a/", timeout=2)
            finally:
                ms.NO_PROXY_OPENER = orig
                if old_env is None:
                    os.environ.pop("METASEARCH_PAGE_CACHE", None)
                else:
                    os.environ["METASEARCH_PAGE_CACHE"] = old_env
            self.assertEqual((txt2, src2), ("# Page\n\nBody text", "cache"))
            self.assertEqual(rec[0].full_url, "https://api.firecrawl.dev/v2/scrape")
            self.assertIn("Bearer fc-", rec[0].get_header("Authorization") or "Bearer fc-")

    def test_lang_dsl_and_params(self):
        clean, f = ms.parse_query_dsl("lang:EN searxng")
        self.assertEqual(clean, "searxng")
        self.assertEqual(f["lang"], "en")
        self.assertTrue(ms.filters_active(f))
        self.assertEqual(ms._ddg_params("поиск", lang="en")["kl"], "us-en")
        self.assertEqual(ms._searx_language("ru"), "ru-RU")
        self.assertEqual(ms._searx_language("de-at"), "de-AT")
        self.assertEqual(ms._searx_language(""), "")

    def test_search_fetch_text_integration(self):
        orig = ms.ENGINE_FETCH["searx"]
        orig_ptext = ms.fetch_page_text
        ms.ENGINE_FETCH["searx"] = lambda q, t, l: [
            ms.make_item("searx", 1, "SearXNG guide", "https://ex.org/a",
                         "метапоиск SearXNG движки — кратко", "2026-12-20")]
        ms.fetch_page_text = lambda url, timeout=10.0, ttl=None: (
            "Intro sentence. Здесь подробно про метапоиск и SearXNG движки для сайтов. End.", "firecrawl")
        try:
            rep = ms.search("метапоиск SearXNG движки", sources="searx", topic="any",
                            timeout=1.0, cooldown=False, fetch_text=1)
        finally:
            ms.ENGINE_FETCH["searx"] = orig
            ms.fetch_page_text = orig_ptext
        self.assertEqual(rep["page_text"]["fetched"], 1)
        self.assertEqual(rep["page_text"]["failed"], 0)
        r = rep["results"][0]
        self.assertEqual(r.get("snippet_from_page"), "firecrawl")
        self.assertEqual(r.get("snippet_extracted"), "firecrawl")
        self.assertIn("метапоиск", r["snippet"])

    def test_search_tavily_extract_uses_cache(self):
        import tempfile
        orig = ms.ENGINE_FETCH["tavily"]
        orig_tx = ms.tavily_extract_urls
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "page_cache.json")
            old_env = os.environ.get("METASEARCH_PAGE_CACHE")
            os.environ["METASEARCH_PAGE_CACHE"] = p
            ms.cache_put_page("https://ex.org/a", "Intro. Подробно про метапоиск SearXNG движки для сайтов.",
                              source="firecrawl")
            ms.ENGINE_FETCH["tavily"] = lambda q, t, l: [
                ms.make_item("tavily", 1, "SearXNG guide", "https://ex.org/a",
                             "метапоиск SearXNG движки — кратко", "2026-12-20")]
            ms.tavily_extract_urls = lambda urls, query, timeout=10.0: (_ for _ in ()).throw(
                AssertionError("extract не должен вызываться для кэшированного URL"))
            try:
                rep = ms.search("метапоиск SearXNG движки", sources="tavily", topic="any",
                                timeout=1.0, cooldown=False, tavily_extract=1)
            finally:
                ms.ENGINE_FETCH["tavily"] = orig
                ms.tavily_extract_urls = orig_tx
                if old_env is None:
                    os.environ.pop("METASEARCH_PAGE_CACHE", None)
                else:
                    os.environ["METASEARCH_PAGE_CACHE"] = old_env
        self.assertTrue(rep["tavily_extract"]["ok"])
        self.assertEqual(rep["tavily_extract"]["from_cache"], 1)
        self.assertEqual(rep["tavily_extract"]["extracted"], 0)
        self.assertEqual(rep["results"][0]["snippet_extracted"], "cache")
        self.assertIn("метапоиск", rep["results"][0]["snippet"])


    # ---------- шаг 6: Qwen-понимание запроса, кэш, Qwen-ответ ----------

    def test_parse_qwen_json(self):
        txt = "```json\n{\"intent\": \"QUESTION\", \"corrected\": \"что такое SearXNG?\", " \
              "\"entities\": \"SearXNG, метапоиск\", \"synonyms\": [\"метапоиск\", \"metasearch\", \"searx\"], " \
              "\"en_query\": \"searxng metasearch\"}\n```"
        r = ms._parse_qwen_json(txt)
        self.assertEqual(r["intent"], "question")
        self.assertEqual(r["corrected"], "что такое SearXNG?")
        self.assertEqual(r["entities"], ["SearXNG", "метапоиск"])
        self.assertEqual(len(r["synonyms"]), 3)
        self.assertEqual(r["en_query"], "searxng metasearch")
        r2 = ms._parse_qwen_json('{"intent":"weird","corrected":""}')
        self.assertEqual(r2["intent"], "general")
        self.assertEqual(r2["entities"], [])
        self.assertIsNone(ms._parse_qwen_json("не json вообще"))
        self.assertIsNone(ms._parse_qwen_json(""))

    def test_qwen_understand_cache_and_parse(self):
        import json as _json
        import tempfile
        payload = _json.dumps({"intent": "news", "corrected": "новости SearXNG",
                               "entities": ["SearXNG"], "synonyms": ["searxng release"],
                               "en_query": "SearXNG news"}, ensure_ascii=False)
        calls = {"n": 0}
        orig_chat = ms.qwen_chat

        def fake_chat(system, user, timeout=8.0, max_tokens=200):
            calls["n"] += 1
            return payload

        ms.qwen_chat = fake_chat
        with tempfile.TemporaryDirectory() as d:
            old_env = os.environ.get("METASEARCH_QWEN_CACHE")
            os.environ["METASEARCH_QWEN_CACHE"] = os.path.join(d, "qwen_understand.json")
            try:
                r1 = ms.qwen_understand("новости SearXNG", timeout=2)
                r2 = ms.qwen_understand("новости SearXNG", timeout=2)
            finally:
                ms.qwen_chat = orig_chat
                if old_env is None:
                    os.environ.pop("METASEARCH_QWEN_CACHE", None)
                else:
                    os.environ["METASEARCH_QWEN_CACHE"] = old_env
        self.assertEqual(r1["intent"], "news")
        self.assertEqual(r2["corrected"], "новости SearXNG")
        self.assertEqual(calls["n"], 1)  # второй раз из кэша

    def test_qwen_understand_returns_none_on_error(self):
        orig_chat = ms.qwen_chat
        ms.qwen_chat = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            r = ms.qwen_understand("уникальный запрос без кэша", timeout=1, use_cache=False)
        finally:
            ms.qwen_chat = orig_chat
        self.assertIsNone(r)

    def test_search_qwen_integration(self):
        orig_fetch = ms.ENGINE_FETCH["searx"]
        orig_und = ms.qwen_understand
        orig_ans = ms.qwen_answer
        seen = {}

        def fake_fetch(q, t, l):
            seen["q"] = q
            return [ms.make_item("searx", 1, "SearXNG guide", "https://ex.org/g",
                                 "SearXNG guide page info", "2026-12-20")]

        ms.ENGINE_FETCH["searx"] = fake_fetch
        ms.qwen_understand = lambda q, timeout=None, use_cache=True: {
            "intent": "question", "corrected": "SearXNG guide", "entities": ["SearXNG"],
            "synonyms": ["metasearch"], "en_query": "SearXNG guide"}
        ans_seen = {}
        ms.qwen_answer = lambda q, results, timeout=None, max_results=4: (
            ans_seen.setdefault("q", q), "SearXNG — открытый метапоиск.")[1]
        try:
            rep = ms.search("SearXNG guied?", sources="searx", topic="any", timeout=1.0,
                            cooldown=False, qwen=True)
        finally:
            ms.ENGINE_FETCH["searx"] = orig_fetch
            ms.qwen_understand = orig_und
            ms.qwen_answer = orig_ans
        self.assertEqual(rep["raw_query"], "SearXNG guied?")
        self.assertEqual(rep["query"], "SearXNG guide")
        self.assertEqual(seen["q"], "SearXNG guide")
        self.assertEqual(rep["intent"]["primary"], "question")
        self.assertEqual(rep["intent"]["source"], "qwen")
        self.assertEqual(rep["qwen"]["entities"], ["SearXNG"])
        self.assertEqual(ans_seen["q"], "SearXNG guide")
        self.assertEqual(rep["qwen_answer"], "SearXNG — открытый метапоиск.")


    # ---------- шаг 7: RustXNG в default и news-категория SearXNG ----------

    def test_default_sources_include_rustxng_when_configured(self):
        old = {k: os.environ.get(k) for k in ("METASEARCH_SEARX_URL", "SEARXNG_URL",
                                              "METASEARCH_RUSTXNG_URL", "RUSTXNG_URL")}
        os.environ["METASEARCH_SEARX_URL"] = "http://127.0.0.1:9"
        os.environ["METASEARCH_RUSTXNG_URL"] = "http://127.0.0.1:9"
        try:
            src = ms.default_sources()
            self.assertIn("searx", src.split(","))
            self.assertIn("rustxng", src.split(","))
            self.assertIn("rustxng", ms.parse_sources(None))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_fetch_searx_news_categories(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        old_env = {k: os.environ.get(k) for k in ("METASEARCH_SEARX_URL", "SEARXNG_URL")}
        os.environ["METASEARCH_SEARX_URL"] = "http://127.0.0.1:9"
        payload = _json.dumps({"results": [{
            "url": "https://news.example/1", "title": "Новость ИИ",
            "content": "текст", "engine": "bing news"}]}).encode("utf-8")
        rec = []
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_searx("новости ИИ", 2, 5, intent="news")
            ms.fetch_searx("новости ИИ", 2, 5)
        finally:
            ms.NO_PROXY_OPENER = orig
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(len(items), 1)
        self.assertIn("engines=", rec[0].full_url)
        self.assertIn("bing+news", rec[0].full_url)
        self.assertIn("google+news", rec[0].full_url)
        self.assertNotIn("categories=", rec[0].full_url)
        self.assertNotIn("categories=", rec[1].full_url)
        self.assertIn("engines=", rec[1].full_url)
        self.assertIn("yandex", rec[1].full_url)

    def test_fetch_firecrawl_news_papers(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps({"success": True, "data": {
            "web": [{"url": "https://w.example/1", "title": "Web", "description": "d"}],
            "news": [{"url": "https://n.example/1", "title": "News", "snippet": "s", "date": "2026-12-24"}],
            "papers": [{"title": "Paper X", "abstract": "abs", "primaryId": "arxiv:2610.34408"}],
        }}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_firecrawl("test", timeout=2, limit=10, intent="news", topic="ai")
            ms.fetch_firecrawl("test", timeout=2, limit=10, intent="general", topic="sites")
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual([x["url"] for x in items],
                         ["https://w.example/1", "https://n.example/1", "https://arxiv.org/abs/2610.34408"])
        b1 = _json.loads(rec[0].data.decode("utf-8"))
        b2 = _json.loads(rec[1].data.decode("utf-8"))
        self.assertEqual(b1["sources"], ["web", "news", "papers"])
        self.assertEqual(b2["sources"], ["web"])


    # ---------- шаг 8: глубокие правки по сайтам движков (v0.8.3) ----------

    def test_fetch_ddg_post_and_headers(self):
        seen = {}
        html_text = ('<a class="result__a" href="https://example.com/a">Result title one</a>'
                     '<a class="result__snippet">Snippet text here</a>')

        def fake_get(url, timeout=12.0, headers=None, opener=None, data=None):
            seen.update({"url": url, "headers": headers or {}, "data": data or {}, "timeout": timeout})
            return html_text

        orig = ms.http_get_text
        ms.http_get_text = fake_get
        try:
            items = ms.fetch_ddg("поисковый движок", 2, 5, days=7)
        finally:
            ms.http_get_text = orig
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "ddg")
        self.assertEqual(items[0]["url"], "https://example.com/a")
        self.assertEqual(seen["url"], "https://html.duckduckgo.com/html/")
        self.assertEqual(seen["data"]["q"], "поисковый движок")
        self.assertEqual(seen["data"]["kp"], "-2")
        self.assertEqual(seen["data"]["kl"], "ru-ru")
        self.assertEqual(seen["data"]["df"], "w")
        self.assertEqual(seen["data"]["b"], "")
        self.assertEqual(seen["headers"].get("Sec-Fetch-Dest"), "document")
        self.assertIn("kl=ru-ru", seen["headers"].get("Cookie", ""))
        self.assertIn("df=w", seen["headers"].get("Cookie", ""))

    def test_fetch_mwmbl_limit_and_empty_title(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps([{"url": "https://no-title.example/x", "title": [],
                                "extract": "text", "source": "mwmbl"}]).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            items = ms.fetch_mwmbl("очень длинный запрос " * 10, 2, 5)
        finally:
            ms.NO_PROXY_OPENER = orig
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["title"])
        from urllib.parse import urlsplit, parse_qs, unquote
        q = parse_qs(urlsplit(rec[0].full_url).query).get("s", [""])[0]
        self.assertLessEqual(len(q), 101)
        self.assertTrue(q.endswith(" "))
        self.assertEqual(len(q.rstrip()), 100)

    def test_rustxng_params(self):
        p = ms._rustxng_params("поиск метапоиск", 50)
        self.assertEqual(p["language"], "ru")
        self.assertEqual(p["max_results"], 30)
        self.assertEqual(p["strategy"], "staged")
        self.assertEqual(p["timeout_limit"], 3.0)
        p2 = ms._rustxng_params("search engine", 8)
        self.assertEqual(p2["language"], "en")
        self.assertEqual(p2["max_results"], 8)
        p3 = ms._rustxng_params("search", 8, lang="de-DE")
        self.assertEqual(p3["language"], "de")

    def test_firecrawl_date_and_sources(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps({"success": True, "data": {"web": [
            {"url": "https://w.example/1", "title": "Web", "description": "d"}]}}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            ms.fetch_firecrawl("test", timeout=2, limit=5, intent="news", topic="ai", days=7)
        finally:
            ms.NO_PROXY_OPENER = orig
        body = _json.loads(rec[0].data.decode("utf-8"))
        self.assertEqual(body["sources"], ["web", "news", "papers"])
        self.assertIn("from", body.get("date", {}))
        self.assertRegex(body["date"]["from"], r"^\d{4}-\d{2}-\d{2}$")


    # ---------- шаг 9 (v0.8.4): HF filter/trending, GitHub in:, SE answers, Tavily env ----------

    def test_hf_filter_and_url(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        self.assertEqual(ms._hf_filter("локальная озвучка речи tts"), "text-to-speech")
        self.assertEqual(ms._hf_filter("распознавание речи whisper"), "automatic-speech-recognition")
        self.assertEqual(ms._hf_filter("ocr документов"), "image-text-to-text")
        self.assertEqual(ms._hf_filter("просто запрос"), "")
        orig_op = ms.NO_PROXY_OPENER
        orig_kw = ms.english_query_keywords
        rec = []
        payload = _json.dumps([{"id": "org/tts-model", "tags": ["tts"], "downloads": 5, "likes": 1}]).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        ms.english_query_keywords = lambda query, maxn=3: ["tts"]
        try:
            items = ms.fetch_hf("озвучка текста tts", timeout=2, limit=5)
            ms.fetch_hf("озвучка текста tts", timeout=2, limit=5, intent="news")
        finally:
            ms.NO_PROXY_OPENER = orig_op
            ms.english_query_keywords = orig_kw
        self.assertEqual(len(items), 1)
        from urllib.parse import unquote
        u1 = unquote(rec[0].full_url)
        u2 = unquote(rec[1].full_url)
        self.assertIn("filter=text-to-speech", u1)
        self.assertIn("sort=downloads", u1)
        self.assertIn("sort=trendingScore", u2)

    # ---------- шаг 10 (v0.8.5): Firecrawl env, RustXNG env, Wikipedia env, news engines ----------

    def test_firecrawl_env_categories_and_exclude(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        old_env = os.environ.copy()
        orig = ms.NO_PROXY_OPENER
        rec = []
        payload = _json.dumps({"success": True, "data": {"web": [
            {"url": "https://w.example/1", "title": "Web", "description": "d"}]}}).encode("utf-8")
        ms.NO_PROXY_OPENER = FakeOpener(payload, rec)
        try:
            os.environ["METASEARCH_FIRECRAWL_CATEGORIES"] = "research, pdf, badcat, gov"
            os.environ["METASEARCH_FIRECRAWL_EXCLUDE"] = "spam.example, junk.example"
            ms.fetch_firecrawl("test", timeout=2, limit=5)
            body = _json.loads(rec[0].data.decode("utf-8"))
            self.assertEqual(body["categories"], ["research", "pdf", "gov"])
            self.assertEqual(body["excludeDomains"], ["spam.example", "junk.example"])
            # без env — полей нет
            os.environ.pop("METASEARCH_FIRECRAWL_CATEGORIES", None)
            os.environ.pop("METASEARCH_FIRECRAWL_EXCLUDE", None)
            ms.fetch_firecrawl("test", timeout=2, limit=5)
            body2 = _json.loads(rec[1].data.decode("utf-8"))
            self.assertNotIn("categories", body2)
            self.assertNotIn("excludeDomains", body2)
        finally:
            ms.NO_PROXY_OPENER = orig
            for k in list(os.environ):
                if k not in old_env:
                    os.environ.pop(k, None)
            os.environ.update(old_env)

    def test_rustxng_env_engines_strict_explain(self):
        old_env = os.environ.copy()
        try:
            for k in ("METASEARCH_RUSTXNG_ENGINES", "METASEARCH_RUSTXNG_STRICT", "METASEARCH_RUSTXNG_EXPLAIN"):
                os.environ.pop(k, None)
            p = ms._rustxng_params("search engine", 8)
            self.assertNotIn("engines", p)
            self.assertNotIn("strict_engines", p)
            self.assertNotIn("explain", p)
            os.environ["METASEARCH_RUSTXNG_ENGINES"] = "mwmbl, wikipedia"
            p2 = ms._rustxng_params("search engine", 8)
            self.assertEqual(p2["engines"], "mwmbl,wikipedia")
            self.assertEqual(p2["strict_engines"], 1)
            os.environ["METASEARCH_RUSTXNG_STRICT"] = "0"
            p3 = ms._rustxng_params("search engine", 8)
            self.assertNotIn("strict_engines", p3)
            os.environ["METASEARCH_RUSTXNG_EXPLAIN"] = "1"
            p4 = ms._rustxng_params("search engine", 8)
            self.assertEqual(p4["explain"], 1)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_wikipedia_env_srwhat_srsort_and_scrape_tags(self):
        import json as _json

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *a):
                return self.payload

        class FakeOpener:
            def __init__(self, payload, rec):
                self.payload = payload
                self.rec = rec

            def open(self, req, timeout=None):
                self.rec.append(req)
                return FakeResp(self.payload)

        old_env = os.environ.copy()
        orig = ms.NO_PROXY_OPENER
        rec = []
        ms.NO_PROXY_OPENER = FakeOpener(_json.dumps({"query": {"search": []}}).encode("utf-8"), rec)
        try:
            os.environ["METASEARCH_WIKI_WHAT"] = "title"
            os.environ["METASEARCH_WIKI_SORT"] = "last_edit"
            ms.fetch_wikipedia("SearXNG", 2, 5)
            self.assertIn("srwhat=title", rec[0].full_url)
            self.assertIn("srsort=last_edit", rec[0].full_url)
            os.environ["METASEARCH_WIKI_WHAT"] = "bogus"
            os.environ["METASEARCH_WIKI_SORT"] = "bogus"
            ms.fetch_wikipedia("SearXNG", 2, 5)
            self.assertIn("srwhat=text", rec[1].full_url)
            self.assertIn("srsort=relevance", rec[1].full_url)
            # scrape: includeTags/excludeTags из env
            os.environ["METASEARCH_SCRAPE_INCLUDE_TAGS"] = "article, main"
            os.environ["METASEARCH_SCRAPE_EXCLUDE_TAGS"] = "nav,footer"
            ms.NO_PROXY_OPENER = FakeOpener(
                _json.dumps({"data": {"markdown": "text body"}}).encode("utf-8"), rec)
            import tempfile
            tmp_cache = os.path.join(tempfile.gettempdir(), "metasearch_test_page_cache.json")
            os.environ["METASEARCH_PAGE_CACHE"] = tmp_cache
            try:
                ms.fetch_page_text("https://example.org/tags-test", timeout=2)
            finally:
                try:
                    os.remove(tmp_cache)
                except OSError:
                    pass
            body = _json.loads(rec[2].data.decode("utf-8"))
            self.assertEqual(body["includeTags"], ["article", "main"])
            self.assertEqual(body["excludeTags"], ["nav", "footer"])
        finally:
            ms.NO_PROXY_OPENER = orig
            for k in list(os.environ):
                if k not in old_env:
                    os.environ.pop(k, None)
            os.environ.update(old_env)


class TestOwnAndYouTube(unittest.TestCase):
    def test_own_fts_query(self):
        q = ms._own_fts_query('"search syntax" site operator')
        self.assertIn('"search syntax"', q)
        self.assertIn("(site OR site*)", q)
        self.assertIn(" AND ", q)
        q2 = ms._own_fts_query("поисковая машина")
        self.assertIn("поиск*", q2)
        self.assertIn("машин*", q2)
        self.assertEqual(ms._own_fts_query(""), "")

    def test_new_groups_and_bangs(self):
        self.assertEqual(ms.parse_sources("academic"),
                         ["openalex", "crossref", "arxiv", "europepmc", "doaj", "pubmed", "semanticscholar"])
        self.assertEqual(ms.parse_bang("!pm searxng query"), ("pubmed", "searxng query"))
        self.assertEqual(ms.parse_bang("!s2 searxng query"), ("semanticscholar", "searxng query"))
        self.assertEqual(ms.parse_sources("code"), ["githubcode", "grepapp"])
        self.assertEqual(ms.parse_sources("packages"), ["npm", "crates", "packagist", "dockerhub"])
        self.assertEqual(ms.parse_bang("!acad rag"), ("academic", "rag"))
        self.assertEqual(ms.parse_bang("!rt searxng"), ("rutube", "searxng"))
        for e in ("openalex", "crossref", "arxiv", "europepmc", "doaj", "internetarchive", "openlibrary",
                  "githubcode", "grepapp", "npm", "crates", "packagist", "dockerhub", "rutube"):
            self.assertIn(e, ms.ENGINE_FETCH)

    def test_is_junk_url(self):
        self.assertTrue(ms.is_junk_url("http://yandex.ru/genanswer_fake_BSA"))
        self.assertTrue(ms.is_junk_url("http://yandex.ru/ecom_group_encyclopedia?from=upper"))
        self.assertFalse(ms.is_junk_url("https://yandex.ru/support/marketplace/ru/tutorials/search"))
        self.assertFalse(ms.is_junk_url("https://ru.wikipedia.org/wiki/Поисковая_система"))

    def test_cluster_of_sx_engines(self):
        self.assertEqual(ms._cluster_of("ddg"), "bing_cluster")
        self.assertEqual(ms._cluster_of("sx:duckduckgo"), "bing_cluster")
        self.assertEqual(ms._cluster_of("sx:bing"), "bing_cluster")
        self.assertEqual(ms._cluster_of("sx:openalex"), "openalex")
        self.assertEqual(ms._cluster_of("sx:yandex"), "yandex")

    def test_translate_own_skips_non_cyrillic(self):
        self.assertEqual(ms.translate_query_keywords_own("search syntax"), [])

    def test_own_youtube_parse_and_bangs(self):
        self.assertEqual(ms.parse_sources("own"), ["own"])
        self.assertEqual(ms.parse_sources("youtube"), ["youtube"])
        self.assertIn("own", ms.ENGINE_FETCH)
        self.assertIn("youtube", ms.ENGINE_FETCH)
        self.assertEqual(ms.parse_bang("!yt searxng tutorial"), ("youtube", "searxng tutorial"))
        self.assertEqual(ms.parse_bang("!own search syntax"), ("own", "search syntax"))

    def test_fetch_youtube_proxy_closed(self):
        old_proxy = os.environ.get("METASEARCH_YT_PROXY")
        old_yt = os.environ.get("METASEARCH_YT_DLP")
        os.environ["METASEARCH_YT_PROXY"] = "http://127.0.0.1:9"
        os.environ["METASEARCH_YT_DLP"] = os.path.abspath(__file__)
        try:
            with self.assertRaises(RuntimeError) as cm:
                ms.fetch_youtube("test", 5.0, 3)
            self.assertIn("прокси", str(cm.exception))
        finally:
            for k, old in (("METASEARCH_YT_PROXY", old_proxy), ("METASEARCH_YT_DLP", old_yt)):
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_own_rerank_two_phase_and_fallback(self):
        import json
        import sqlite3
        import tempfile
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"ok": True, "scores": [0.1, 0.9], "model": "m"}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        d = tempfile.mkdtemp()
        db = os.path.join(d, "own.sqlite3")
        con = sqlite3.connect(db)
        con.executescript(
            "CREATE TABLE pages (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, requested_url TEXT, "
            "host TEXT NOT NULL, title TEXT, text TEXT NOT NULL, lang TEXT, http_status INTEGER, "
            "fetched_at INTEGER NOT NULL, depth INTEGER DEFAULT 0, source TEXT DEFAULT 'web', content_hash TEXT);"
            "CREATE VIRTUAL TABLE pages_fts USING fts5(title, text, content='pages', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2');")
        rows = [
            (1, "https://a.example/alpha", "Alpha", "searxng searxng searxng searxng searxng engine"),
            (2, "https://a.example/beta", "Beta", "searxng guide for beginners"),
        ]
        now = int(time.time())
        for i, url, title, text in rows:
            con.execute("INSERT INTO pages(id,url,host,title,text,fetched_at) VALUES (?,?,?,?,?,?)",
                        (i, url, "a.example", title, text, now))
            con.execute("INSERT INTO pages_fts(rowid,title,text) VALUES (?,?,?)", (i, title, text))
        con.commit()
        con.close()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        keys = ("METASEARCH_OWN_DB", "METASEARCH_OWN_RERANK", "METASEARCH_RERANK_URL")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["METASEARCH_OWN_DB"] = db
            os.environ.pop("METASEARCH_OWN_RERANK", None)
            base = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(base[0]["url"], "https://a.example/alpha")
            self.assertNotIn("rerank_score", base[0])
            fake_url = "http://127.0.0.1:%d" % srv.server_address[1]
            os.environ["METASEARCH_RERANK_URL"] = fake_url
            rr = ms.fetch_own("searxng", 2.0, 5, own_rerank=True)
            self.assertEqual([x["url"] for x in rr], ["https://a.example/beta", "https://a.example/alpha"])
            self.assertIn("rerank_score", rr[0])
            self.assertNotIn("rerank_text", rr[0])
            os.environ["METASEARCH_RERANK_URL"] = "http://127.0.0.1:9"
            fb = ms.fetch_own("searxng", 2.0, 5, own_rerank=True)
            self.assertEqual([x["url"] for x in fb], ["https://a.example/alpha", "https://a.example/beta"])
            self.assertNotIn("rerank_score", fb[0])
            os.environ["METASEARCH_OWN_RERANK"] = "1"
            os.environ["METASEARCH_RERANK_URL"] = fake_url
            rr2 = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(rr2[0]["url"], "https://a.example/beta")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            srv.shutdown()
            srv.server_close()
            try:
                os.remove(db)
            except OSError:
                pass

    def test_own_spell_fix_typo(self):
        import sqlite3
        import tempfile
        import time
        d = tempfile.mkdtemp()
        db = os.path.join(d, "own2.sqlite3")
        con = sqlite3.connect(db)
        con.executescript(
            "CREATE TABLE pages (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, requested_url TEXT, "
            "host TEXT NOT NULL, title TEXT, text TEXT NOT NULL, lang TEXT, http_status INTEGER, "
            "fetched_at INTEGER NOT NULL, depth INTEGER DEFAULT 0, source TEXT DEFAULT 'web', content_hash TEXT);"
            "CREATE VIRTUAL TABLE pages_fts USING fts5(title, text, content='pages', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2');"
            "CREATE TABLE spell_vocab (term TEXT PRIMARY KEY, df INTEGER, len INTEGER);")
        now = int(time.time())
        con.execute("INSERT INTO pages(id,url,host,title,text,fetched_at) VALUES (?,?,?,?,?,?)",
                    (1, "https://docs.example.com/syntax", "docs.example.com", "Search syntax",
                     "searxng supports special search syntax operators", now))
        con.execute("INSERT INTO pages_fts(rowid,title,text) VALUES (?,?,?)",
                    (1, "Search syntax", "searxng supports special search syntax operators"))
        con.execute("INSERT INTO spell_vocab(term,df,len) VALUES ('searxng',5,7),('syntax',5,6)")
        con.commit()
        con.close()
        old = os.environ.get("METASEARCH_OWN_DB")
        try:
            os.environ["METASEARCH_OWN_DB"] = db
            res = ms.fetch_own("serxng syntax", 2.0, 5)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["spell_fix"], {"serxng": "searxng"})
            self.assertIn("searxng", res[0]["snippet"].lower())
        finally:
            if old is None:
                os.environ.pop("METASEARCH_OWN_DB", None)
            else:
                os.environ["METASEARCH_OWN_DB"] = old
            try:
                os.remove(db)
            except OSError:
                pass

    def test_own_hybrid_adaptive_and_fallback(self):
        import json
        import sqlite3
        import struct
        import tempfile
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"ok": True, "vectors": [[1.0, 0.0]], "dim": 2}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        d = tempfile.mkdtemp()
        db = os.path.join(d, "own3.sqlite3")
        con = sqlite3.connect(db)
        con.executescript(
            "CREATE TABLE pages (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, requested_url TEXT, "
            "host TEXT NOT NULL, title TEXT, text TEXT NOT NULL, lang TEXT, http_status INTEGER, "
            "fetched_at INTEGER NOT NULL, depth INTEGER DEFAULT 0, source TEXT DEFAULT 'web', content_hash TEXT);"
            "CREATE VIRTUAL TABLE pages_fts USING fts5(title, text, content='pages', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2');"
            "CREATE TABLE pages_vec (page_id INTEGER PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB, updated_at INTEGER);")
        now = int(time.time())
        docs = [
            (1, "https://a.example/alpha", "Alpha", "searxng searxng searxng engine", [0.0, 1.0]),
            (2, "https://a.example/beta", "Beta", "searxng guide for beginners", [1.0, 0.0]),
            (3, "https://a.example/gamma", "Gamma", "unrelated topic here", [0.0, 1.0]),
        ]
        for i, url, title, text, vec in docs:
            con.execute("INSERT INTO pages(id,url,host,title,text,fetched_at) VALUES (?,?,?,?,?,?)",
                        (i, url, "a.example", title, text, now))
            con.execute("INSERT INTO pages_fts(rowid,title,text) VALUES (?,?,?)", (i, title, text))
            con.execute("INSERT INTO pages_vec(page_id,model,dim,vec,updated_at) VALUES (?,?,?,?,?)",
                        (i, "test", 2, struct.pack("2f", *vec), now))
        con.commit()
        con.close()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        keys = ("METASEARCH_OWN_DB", "METASEARCH_EMBED_URL", "METASEARCH_OWN_HYBRID")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["METASEARCH_OWN_DB"] = db
            os.environ["METASEARCH_EMBED_URL"] = "http://127.0.0.1:%d" % srv.server_address[1]
            # явно выключен → чистый BM25
            os.environ["METASEARCH_OWN_HYBRID"] = "0"
            base = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(base[0]["url"], "https://a.example/alpha")
            # по умолчанию (env не задан, векторы в БД есть) гибрид включён:
            # and_n=2 < 8 → семантика ведёт (alpha 0.30), косинус-лучший beta вперёд
            os.environ.pop("METASEARCH_OWN_HYBRID", None)
            hyb = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(hyb[0]["url"], "https://a.example/beta")
            self.assertTrue(all(not r["url"].endswith("/gamma") or r["snippet"] for r in hyb))
            self.assertEqual(ms.fetch_own("searxng", 2.0, 5, own_hybrid=False)[0]["url"],
                             "https://a.example/alpha")
            # сервис эмбеддингов недоступен → откат на BM25-порядок, без исключения
            os.environ["METASEARCH_EMBED_URL"] = "http://127.0.0.1:9"
            fb = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(fb[0]["url"], "https://a.example/alpha")
            # env METASEARCH_OWN_HYBRID=1 при рабочем сервисе
            os.environ["METASEARCH_OWN_HYBRID"] = "1"
            os.environ["METASEARCH_EMBED_URL"] = "http://127.0.0.1:%d" % srv.server_address[1]
            hyb2 = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(hyb2[0]["url"], "https://a.example/beta")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            srv.shutdown()
            srv.server_close()
            try:
                os.remove(db)
            except OSError:
                pass

    def test_own_hybrid_uses_chunks(self):
        import json
        import sqlite3
        import struct
        import tempfile
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({"ok": True, "vectors": [[1.0, 0.0]]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        d = tempfile.mkdtemp()
        db = os.path.join(d, "own4.sqlite3")
        con = sqlite3.connect(db)
        con.executescript(
            "CREATE TABLE pages (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, requested_url TEXT, "
            "host TEXT NOT NULL, title TEXT, text TEXT NOT NULL, lang TEXT, http_status INTEGER, "
            "fetched_at INTEGER NOT NULL, depth INTEGER DEFAULT 0, source TEXT DEFAULT 'web', content_hash TEXT);"
            "CREATE VIRTUAL TABLE pages_fts USING fts5(title, text, content='pages', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2');"
            "CREATE TABLE pages_vec (page_id INTEGER PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB, updated_at INTEGER);"
            "CREATE TABLE chunk_vec (chunk_id INTEGER PRIMARY KEY, page_id INTEGER NOT NULL, seq INTEGER, vec BLOB, "
            "model TEXT, dim INTEGER, updated_at INTEGER);")
        now = int(time.time())
        docs = [
            (1, "https://a.example/alpha", "Alpha", "searxng searxng searxng engine", [1.0, 0.0]),
            (2, "https://a.example/beta", "Beta", "searxng guide for beginners", [0.0, 1.0]),
        ]
        for i, url, title, text, docvec in docs:
            con.execute("INSERT INTO pages(id,url,host,title,text,fetched_at) VALUES (?,?,?,?,?,?)",
                        (i, url, "a.example", title, text, now))
            con.execute("INSERT INTO pages_fts(rowid,title,text) VALUES (?,?,?)", (i, title, text))
            con.execute("INSERT INTO pages_vec(page_id,model,dim,vec,updated_at) VALUES (?,?,?,?,?)",
                        (i, "test", 2, struct.pack("2f", *docvec), now))
        # чанки намеренно противоположны doc-векторам: alpha-чанк [0,1], beta-чанк [1,0]
        con.execute("INSERT INTO chunk_vec(page_id,seq,vec,model,dim,updated_at) VALUES (?,?,?,?,?,?)",
                    (1, 0, struct.pack("2f", 0.0, 1.0), "test", 2, now))
        con.execute("INSERT INTO chunk_vec(page_id,seq,vec,model,dim,updated_at) VALUES (?,?,?,?,?,?)",
                    (2, 0, struct.pack("2f", 1.0, 0.0), "test", 2, now))
        con.commit()
        con.close()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        keys = ("METASEARCH_OWN_DB", "METASEARCH_EMBED_URL", "METASEARCH_OWN_HYBRID")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["METASEARCH_OWN_DB"] = db
            os.environ.pop("METASEARCH_OWN_HYBRID", None)
            os.environ["METASEARCH_EMBED_URL"] = "http://127.0.0.1:%d" % srv.server_address[1]
            res = ms.fetch_own("searxng", 2.0, 5)
            self.assertEqual(res[0]["url"], "https://a.example/beta")  # чанки, не doc-векторы
            self.assertIn("searxng", res[0]["snippet"].lower())
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            srv.shutdown()
            srv.server_close()
            try:
                os.remove(db)
            except OSError:
                pass

    def test_pubmed_and_s2_parse(self):
        orig = ms._json_get

        def fake(url, timeout, headers=None, opener=None):
            if "esearch" in url:
                return {"esearchresult": {"idlist": ["123"]}}
            if "esummary" in url:
                return {"result": {"123": {"title": "Test paper", "pubdate": "2025 Mar",
                                           "source": "J Test", "authors": [{"name": "Ivanov A"}]}}}
            if "semanticscholar" in url:
                return {"data": [{"title": "S2 paper", "url": "https://www.semanticscholar.org/paper/abc",
                                  "year": 2024, "citationCount": 7, "venue": "NeurIPS",
                                  "authors": [{"name": "Petrov B"}]}]}
            raise AssertionError(url)

        ms._json_get = fake
        try:
            pm = ms.fetch_pubmed("test", 2.0, 5)
            self.assertEqual(len(pm), 1)
            self.assertEqual(pm[0]["url"], "https://pubmed.ncbi.nlm.nih.gov/123/")
            self.assertIn("J Test", pm[0]["snippet"])
            s2 = ms.fetch_semanticscholar("test", 2.0, 5)
            self.assertEqual(len(s2), 1)
            self.assertEqual(s2[0]["native_score"], 7.0)
            self.assertIn("цитирований 7", s2[0]["snippet"])
        finally:
            ms._json_get = orig

    def test_own_db_path_env_and_missing(self):
        import tempfile
        old = os.environ.get("METASEARCH_OWN_DB")
        tmp = os.path.join(tempfile.gettempdir(), "metasearch_test_own_missing.sqlite3")
        try:
            os.environ["METASEARCH_OWN_DB"] = tmp
            self.assertEqual(ms.own_db_path(), tmp)
            with self.assertRaises(RuntimeError):
                ms.fetch_own("search", 2.0, 5)
        finally:
            if old is None:
                os.environ.pop("METASEARCH_OWN_DB", None)
            else:
                os.environ["METASEARCH_OWN_DB"] = old


if __name__ == "__main__":
    unittest.main()
