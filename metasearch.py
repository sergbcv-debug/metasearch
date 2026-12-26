#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""metasearch — MVP единого метапоиска по интернету.

Один запрос -> параллельно несколько источников (web: Tavily/DDG/Bing, SearXNG
(self-hosted, если задан URL), GitHub, Hugging Face, Hacker News) -> нормализация
URL, дедупликация, RRF-ранжирование -> единый список: заголовок, ссылка,
источник, дата, сниппет.

Запуск:
  python metasearch.py "запрос"
  python metasearch.py "запрос" --source web,github,hn --limit 10 --days 30
  python metasearch.py "запрос" --json
"""
from __future__ import annotations

import argparse
import array
import concurrent.futures
import gzip
import html
import inspect
import io
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

try:
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

VERSION = "0.15.0"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
CONFIG_DIR = os.path.join(os.path.expanduser("~"), r".config\opencode")
CONFIG_DIRS = [d for d in [
    os.environ.get("METASEARCH_CONFIG_DIR"),
    os.path.join(os.path.expanduser("~"), ".config", "metasearch"),
    CONFIG_DIR,
] if d]
PROXY_HOST, PROXY_PORT = "127.0.0.1", 7890
CLASH_API = os.environ.get("METASEARCH_CLASH_API", "http://127.0.0.1:9090")
TAVILY_NODE_HINTS = ("Великобритания", "Нидерланды", "Польша", "США", "Резерв")
MAX_BYTES = 500000

# Прямое подключение без системного прокси (GitHub API, локальные бесплатные шлюзы).
NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ENGINES = ("tavily", "ddg", "bing", "searx", "firecrawl", "mwmbl", "bingnews", "rustxng",
           "github", "hf", "hn", "wikipedia", "stackexchange", "own", "youtube",
           "openalex", "crossref", "arxiv", "europepmc", "doaj", "internetarchive", "openlibrary",
           "githubcode", "grepapp", "npm", "crates", "packagist", "dockerhub", "rutube",
           "pubmed", "semanticscholar")
SOURCE_GROUPS = {
    "web": ("tavily", "ddg", "bing", "firecrawl", "mwmbl", "bingnews"),
    "searx": ("searx",),
    "rustxng": ("rustxng",),
    "github": ("github",),
    "hf": ("hf",),
    "hn": ("hn",),
    "wikipedia": ("wikipedia",),
    "stackexchange": ("stackexchange",),
    "own": ("own",),
    "youtube": ("youtube",),
    "academic": ("openalex", "crossref", "arxiv", "europepmc", "doaj", "pubmed", "semanticscholar"),
    "archive": ("internetarchive", "openlibrary"),
    "code": ("githubcode", "grepapp"),
    "packages": ("npm", "crates", "packagist", "dockerhub"),
    "rutube": ("rutube",),
}
TAVILY_SCORE_MIN = 0.5
GH_MIN_STARS_DEFAULT = int(os.environ.get("METASEARCH_GH_MIN_STARS", "10") or 0)
HN_MIN_POINTS_DEFAULT = int(os.environ.get("METASEARCH_HN_MIN_POINTS", "5") or 0)
PAGE_CACHE_TTL_DEFAULT = int(os.environ.get("METASEARCH_PAGE_TTL", "86400") or 86400)
PAGE_CACHE_MAX_ENTRIES = 500
ENGINE_ORDER = {e: i for i, e in enumerate(ENGINES)}
DEFAULT_SOURCES = "web,github,hf,hn"  # без searx; при настроенном URL default_sources() добавит searx

# ---------------- механика ранжирования (25.12.2026) ----------------
# DDG отдаёт ссылки в основном из Bing — считаем их одним кластером (один голос,
# лучший ранг), чтобы не задваивать. Веса источников — в взвешенном RRF.
SOURCE_CLUSTERS = {"ddg": "bing_cluster", "bing": "bing_cluster", "bingnews": "bing_cluster",
                   "duckduckgo": "bing_cluster"}
# мусорные служебные ссылки в выдаче (Яндекс через SearXNG и т.п.)
JUNK_URL_RX = re.compile(r"yandex\.ru/(?:genanswer|ecom_group)|_fake_|/fake_|yabs\.yandex|an\.yandex", re.I)


def is_junk_url(url: str) -> bool:
    return bool(JUNK_URL_RX.search(url or ""))
SOURCE_WEIGHTS = {
    "tavily": 1.20,
    "bing_cluster": 1.00,
    "searx": 1.15,
    "firecrawl": 1.05,
    "mwmbl": 0.85,
    "rustxng": 1.00,
    "github": 1.00,
    "hf": 1.00,
    "hn": 0.90,
    "wikipedia": 0.95,
    "stackexchange": 0.90,
    "own": 1.05,
    "youtube": 0.95,
    "openalex": 1.00,
    "crossref": 0.95,
    "arxiv": 1.00,
    "europepmc": 0.90,
    "doaj": 0.85,
    "internetarchive": 0.90,
    "openlibrary": 0.85,
    "githubcode": 1.00,
    "grepapp": 0.90,
    "npm": 0.90,
    "crates": 0.90,
    "packagist": 0.90,
    "dockerhub": 0.90,
    "rutube": 0.95,
    "pubmed": 0.95,
    "semanticscholar": 0.95,
}
CONSENSUS_ALPHA = 0.50
# DBSF-бонус по native_score (OpenAlex цитаты, npm score, GitHub звёзды, загрузки crates/HF/…):
# score = RRF * consensus + alpha * DBSF-нормировка; 0 — чистый RRF.
NATIVE_ALPHA_DEFAULT = 0.01
# Медленные источники (замеры 25–26.12): crossref ~11 с, youtube ~9 с, packagist ~7 с,
# grepapp до 5 с, internetarchive ~3 с. Staged-стратегия (как у RustXNG): запускаются
# второй волной, только если быстрые источники дали меньше limit результатов.
SLOW_ENGINES = ("crossref", "youtube", "packagist", "grepapp", "internetarchive")
# Authority-приор: множитель доверия домену (официальная документация/первоисточники выше форумов).
AUTHORITY_BOOST_RX = re.compile(
    r"^(?:docs|developer|developers|learn|help|support)\.[a-z0-9.-]+$", re.I)
AUTHORITY_TRUSTED_RX = re.compile(
    r"(?:^|\.)(?:github\.com|gitlab\.com|arxiv\.org|wikipedia\.org|stackoverflow\.com|"
    r"huggingface\.co|npmjs\.com|crates\.io|pypi\.org|packagist\.org|hub\.docker\.com|"
    r"readthedocs\.io|gitbook\.io)$", re.I)
AUTHORITY_FORUM_RX = re.compile(
    r"^(?:forum|forums|forum\d+|.+\.(?:forum|forums))\.|(?:^|\.)(?:otvet\.mail\.ru|otvet\.yandex\.ru|"
    r"znanija\.com|bolshoyvopros\.ru|sprashivai\.ru)$", re.I)
AUTHORITY_BOOST = 0.10
AUTHORITY_TRUSTED = 0.06
AUTHORITY_FORUM = -0.10
MAX_PER_HOST_DEFAULT = 3
SPECIALIZED_ENGINES = ("github", "hf", "hn")
NEAR_DUP_DICE = 0.90
NEAR_DUP_DICE_CROSS = 0.97
NEAR_DUP_MIN_TITLE = 8

# Узкие профили под наши задачи (по умолчанию — ai: ИИ-инструменты, модели, сервисы).
TOPICS = {
    "ai": {
        "title": "ИИ-инструменты, модели и сервисы для работы",
        "keywords": (
            r"\b(ai|a\.i\.|llm|slm|ml|agent|agents|mcp|rag|ocr|tts|stt|asr|whisper|gpt|"
            r"qwen|llama|mistral|deepseek|gemini|claude|huggingface|gguf|quant(?:iz)?|"
            r"lora|fine[- ]?tun|embedding|prompt|skills?|plugin|diffusion|transcri\w*|"
            r"text[- ]to[- ]speech|voice|speech|reasoning|open[- ]?source)\b"
            r"|модел|нейросет|\bии\b|искусственн|агент|скилл|инструмент|"
            r"промпт|эмбеддинг|озвучк|расшифровк|генераци|открыт\w+ исходн"
        ),
        "domains": (
            "github.com", "huggingface.co", "news.ycombinator.com", "habr.com",
            "vc.ru", "producthunt.com", "reddit.com", "arxiv.org", "ollama.com",
            "openrouter.ai", "docs.ollama.com", "lmstudio.ai", "opencode.ai",
        ),
    },
    "hw": {
        "title": "Локальные модели под наше железо (6 ГБ GPU / CPU, Windows, Ubuntu)",
        "keywords": (
            r"\b(vram|gpu|cuda|gguf|ggml|quant(?:iz)?|q[2-8]_[k0-9m]+|iq[1-4]|"
            r"6 ?gb|6gb|4 ?gb|8 ?gb|cpu|llama\.?cpp|ollama|lm ?studio|vllm|"
            r"local|offline|inference|context|kv[- ]?cache|rocm|metal)\b"
            r"|локальн|видеокарт|желез|оперативн|без видеокарт|на cpu|памят"
        ),
        "domains": (
            "github.com", "huggingface.co", "news.ycombinator.com", "habr.com",
            "reddit.com", "ollama.com", "llama.cpp",
        ),
    },
    "sites": {
        "title": "Сайты: вёрстка, SEO/GEO/AEO, право (152-ФЗ, реклама)",
        "keywords": (
            r"\b(seo|geo|aeo|core web vitals|cwv|lcp|cls|inp|pagespeed|pagespeed insights|"
            r"web vitals|sitemap|schema\.org|json-?ld|search console|webmaster|lighthouse|axe|"
            r"wcag|html|css|javascript|wordpress|tilda|cms|robots\.txt|canonical|"
            r"privacy|gdpr|152-?fz|advertis\w*|marking)\b"
            r"|сайт|вёрстк|верстк|разметк|продвижен|индексац|вебмастер|"
            r"поисков\w+ выдач|персональн\w+ данн|роскомнадзор|реклам|маркировк|"
            r"core web|веб-?витал|показател\w+ загрузк|шрифт"
        ),
        "domains": (
            "github.com", "habr.com", "vc.ru", "searchengineland.com", "sparktoro.com",
            "developers.google.com", "web.dev", "rkn.gov.ru", "consultant.ru",
            "pagespeed.web.dev", "ahrefs.com", "semrush.com",
        ),
    },
    "agents": {
        "title": "Агенты, OpenCode, скиллы, MCP",
        "keywords": (
            r"\b(agent|agents|opencode|claude code|codex|skill|skills|mcp|"
            r"model context protocol|tool[- ]?call\w*|subagent|workflow|prompt|"
            r"rag|plugin|hooks?|sandbox|autonomous|coding assistant)\b"
            r"|агент|скилл|нейросет\w+ помощник|ассистент|промпт|плагин"
        ),
        "domains": (
            "github.com", "opencode.ai", "news.ycombinator.com", "habr.com",
            "reddit.com", "docs.anthropic.com", "modelcontextprotocol.io",
        ),
    },
    "search": {
        "title": "Поиск: поисковые системы и движки, выдача, ранжирование, реранк, RAG",
        "keywords": (
            r"\b(searxng|searx|metasearch|meta[- ]search|search engine\w*|web search|search api|serp|"
            r"google search|yandex search|brave search|duckduckgo|bing search|kagi|startpage|"
            r"elasticsearch|opensearch|meilisearch|typesense|tantivy|lucene|solr|algolia|manticore|sphinx|"
            r"full[- ]?text search|vector search|semantic search|hybrid search|neural search|"
            r"retriev\w*|rerank\w*|cross[- ]?encoder|bi[- ]?encoder|bm25|tf[- ]?idf|"
            r"ranking|ranker|embedding\w*|rag|knowledge base|crawler\w*|scrap\w*|scraper\w*|"
            r"inverted index|indexing|query expansion|reciprocal rank fusion|rrf|ndcg|mrr|trec|miracl|beir)\b"
            r"|поисков\w+ (?:систем|движк|машин|выдач|запрос|движ)|метапоиск|"
            r"ранжирован\w+|реранк\w*|переранжир\w*|"
            r"полнотекстов\w+ поиск|векторн\w+ поиск|семантическ\w+ поиск|"
            r"поиск\w* по (?:сайт|страниц|документ|коду|базе|знани)|нейропоиск|эмбеддинг\w*|"
            r"индексац\w+ (?:сайт|документ|страниц)|краулер\w*|парсер\w* выдачи"
        ),
        "domains": (
            "github.com", "huggingface.co", "habr.com", "news.ycombinator.com", "arxiv.org",
            "searchengineland.com", "searchenginejournal.com", "serpapi.com", "searxng.github.io",
            "elastic.co", "meilisearch.com", "typesense.org", "vespa.ai", "qdrant.tech",
        ),
    },
}
TOPIC_ANY = {"title": "без тематического фильтра", "keywords": None, "domains": ()}

STOPWORDS = {
    "the", "a", "an", "of", "for", "and", "or", "to", "in", "on", "with", "without",
    "from", "by", "at", "as", "is", "are", "be", "open", "source", "new", "best",
    "top", "how", "what", "why", "guide", "review", "vs", "using", "use", "tools",
    "tool", "apps", "app", "free", "online", "local", "models", "model",
}
# Слова, по которым осмысленно искать в GitHub/HF/HN, если запрос по-русски.
PREFERRED_KW = {
    "ocr", "tts", "stt", "asr", "whisper", "rag", "mcp", "llm", "slm", "gguf",
    "lora", "agent", "agents", "vlm", "embedding", "embeddings", "qwen", "llama",
    "mistral", "deepseek", "skills", "skill", "opencode", "plugin", "plugins",
    "core", "vitals", "cwv", "lcp", "inp", "cls", "seo", "geo", "aeo", "vram",
    "ggml", "llamacpp", "ollama", "prompt", "prompts", "json", "api", "cli",
    "searxng", "searx", "rerank", "reranker", "bm25", "retrieval", "search",
    "elasticsearch", "meilisearch", "typesense", "crawler", "scraper",
}


def query_keywords(query: str, maxn: int = 3) -> list[str]:
    """Вытащить из запроса англоязычные ключевые слова для GitHub/HF/HN."""
    toks = re.findall(r"[A-Za-z][A-Za-z0-9._+-]*[A-Za-z0-9]", query or "")
    toks = [t for t in toks if len(t) >= 2 and t.lower() not in STOPWORDS]
    pref = sorted([t for t in toks if t.lower() in PREFERRED_KW], key=len, reverse=True)
    rest = sorted([t for t in toks if t.lower() not in PREFERRED_KW], key=len, reverse=True)
    out: list[str] = []
    seen = set()
    for t in pref + rest:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:maxn]


# ---------------- helpers ----------------

def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def read_key(filename: str, env_names: tuple[str, ...] = ()) -> str:
    """Ключ: сначала переменные окружения, потом файлы в CONFIG_DIRS (metasearch, затем opencode)."""
    for ev in env_names:
        val = os.environ.get(ev, "").strip()
        if val:
            return val
    for d in CONFIG_DIRS:
        try:
            with io.open(os.path.join(d, filename), encoding="utf-8") as f:
                val = f.read().strip()
                if val:
                    return val
        except Exception:
            continue
    return ""


def port_open(port: int = PROXY_PORT, host: str = "127.0.0.1") -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def strip_tags(text: str) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def http_get_text(url: str, timeout: float = 12.0, headers: dict | None = None,
                  opener=None, data=None) -> str:
    hdrs = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        if isinstance(data, (dict, list, tuple)):
            body = urllib.parse.urlencode(data).encode("utf-8")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        else:
            body = data
    req = urllib.request.Request(url, data=body, headers=hdrs)
    op = opener or urllib.request.build_opener()
    with op.open(req, timeout=timeout) as r:
        raw = r.read(MAX_BYTES)
        enc = r.headers.get_content_charset() or "utf-8"
    return raw.decode(enc, "replace")


def iso_date(value: str) -> str:
    """Привести дату к YYYY-MM-DD (или пустая строка)."""
    if not value:
        return ""
    value = str(value).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", value)
    if m:
        return m.group(1)
    try:
        dt = parsedate_to_datetime(value)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def make_item(engine: str, rank: int, title: str, url: str, snippet: str = "",
              date: str = "", native_score=None) -> dict:
    item = {
        "engine": engine,
        "rank": rank,
        "title": re.sub(r"\s+", " ", strip_tags(title or ""))[:200],
        "url": (url or "").strip(),
        "snippet": re.sub(r"\s+", " ", strip_tags(snippet or ""))[:320],
        "date": iso_date(date),
    }
    if native_score is not None:
        try:
            item["native_score"] = float(native_score)
        except (TypeError, ValueError):
            pass
    return item


# ---------------- engines ----------------

def _clash_switch_node(tried: set[str]) -> str | None:
    """Переключить узел Clash PROXY на подходящий для Tavily (узел Германия даёт 403 CloudFront)."""
    try:
        req = urllib.request.Request(CLASH_API + "/proxies/PROXY")
        with NO_PROXY_OPENER.open(req, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        nodes = list(data.get("all") or [])
        current = data.get("now")
        skip = ("DIRECT", "REJECT", "AUTO", "Автовыбор", "finalmask")
        countries = [n for n in nodes if not any(s in n for s in skip)]
        preferred: list[str] = []
        for hint in TAVILY_NODE_HINTS:
            for n in countries:
                if hint in n and n not in preferred:
                    preferred.append(n)
        rest = [n for n in countries if n not in preferred and "Герман" not in n]
        for n in preferred + rest:
            if n == current or n in tried:
                continue
            try:
                put = urllib.request.Request(
                    CLASH_API + "/proxies/PROXY", method="PUT",
                    data=json.dumps({"name": n}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with NO_PROXY_OPENER.open(put, timeout=4) as r:
                    r.read()
            except Exception:
                continue
            tried.add(n)
            time.sleep(1.3)
            return n
    except Exception:
        return None
    return None


def _days_to_tavily_range(days: int) -> str:
    if not days or days <= 0:
        return ""
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    if days <= 31:
        return "month"
    return "year"


def _tavily_payload(query: str, limit: int, days: int = 0) -> dict:
    """Тело POST /search: include_usage, time_range из --days, topic=news для новостного интента."""
    depth = (os.environ.get("METASEARCH_TAVILY_DEPTH") or "basic").strip() or "basic"
    payload = {"query": query, "max_results": max(5, min(int(limit), 10)),
               "search_depth": depth, "include_usage": True, "chunks_per_source": 3}
    excludes = [d.strip() for d in (os.environ.get("METASEARCH_TAVILY_EXCLUDE") or "").split(",") if d.strip()]
    if excludes:
        payload["exclude_domains"] = excludes[:150]
    tr = _days_to_tavily_range(days)
    if tr:
        payload["time_range"] = tr
    if NEWS_RX.search(query or ""):
        payload["topic"] = "news"
    return payload


def _tavily_extract_payload(urls: list[str], query: str) -> dict:
    return {"urls": list(urls)[:5], "query": query, "extract_depth": "basic",
            "format": "markdown", "chunks_per_source": 1}


def _log_tavily_usage(query: str, data: dict) -> None:
    try:
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict) or usage.get("credits") is None:
            return
        path = os.environ.get("METASEARCH_TAVILY_USAGE_LOG") or os.path.join(
            os.path.expanduser("~"), ".config", "metasearch", "tavily_usage.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "query": (query or "")[:200],
                 "credits": usage.get("credits")}
        with io.open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _tavily_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": f"http://{PROXY_HOST}:{PROXY_PORT}",
                                     "https": f"http://{PROXY_HOST}:{PROXY_PORT}"})
    )


def fetch_tavily(query: str, timeout: float, limit: int, days: int = 0) -> list[dict]:
    key = read_key("tavily-key.txt", ("TAVILY_API_KEY", "TAVILY_KEY"))
    if not key:
        raise RuntimeError("нет ключа Tavily (TAVILY_API_KEY или ~/.config/metasearch/tavily-key.txt)")
    if not port_open(PROXY_PORT):
        raise RuntimeError("прокси 7890 закрыт (Tavily из РФ только через VPN-прокси)")
    deadline = time.time() + timeout
    tried: set[str] = set()
    opener = _tavily_opener()
    last_err = None
    for _attempt in range(4):
        remaining = deadline - time.time()
        if remaining < 1.5:
            break
        body = json.dumps(_tavily_payload(query, limit, days)).encode("utf-8")
        req = urllib.request.Request(
            "https://api.tavily.com/search",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
                "User-Agent": UA,
            },
        )
        try:
            with opener.open(req, timeout=min(remaining, 6.0)) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            _log_tavily_usage(query, data)
            raw_items = [it for it in (data.get("results") or []) if it.get("url")]
            scored = [it for it in raw_items if isinstance(it.get("score"), (int, float))]
            if scored:
                kept = [it for it in scored if float(it["score"]) >= TAVILY_SCORE_MIN]
                if kept:
                    raw_items = kept
            out = []
            for i, it in enumerate(raw_items):
                out.append(make_item("tavily", i + 1, it.get("title") or "",
                                     it["url"], it.get("content") or "",
                                     it.get("published_date") or ""))
            return out[:limit]
        except urllib.error.HTTPError as exc:
            body_txt = ""
            try:
                body_txt = exc.read(400).decode("utf-8", "replace")
            except Exception:
                pass
            blocked = exc.code == 403 and ("Request blocked" in body_txt or "could not be satisfied" in body_txt)
            if blocked:
                last_err = "Tavily 403: узел VPN-прокси заблокирован CloudFront"
                node = _clash_switch_node(tried)
                if node:
                    last_err += f" (переключил на {node})"
                    continue
                raise RuntimeError(last_err + "; не удалось подобрать узел") from None
            if exc.code in (401, 403):
                raise RuntimeError(f"Tavily {exc.code}: проверь ключ ({body_txt[:80].strip()})") from None
            if exc.code == 429:
                last_err = "Tavily 429: лимит запросов"
                try:
                    wait = float(exc.headers.get("Retry-After") or 2) if exc.headers else 2.0
                except Exception:
                    wait = 2.0
                if deadline - time.time() - wait >= 1.5:
                    time.sleep(min(max(0.0, wait), max(0.0, deadline - time.time() - 1.0)))
                    continue
                raise RuntimeError(last_err) from None
            if exc.code == 432:
                raise RuntimeError("Tavily 432: лимит плана исчерпан") from None
            if exc.code == 433:
                raise RuntimeError("Tavily 433: PAYGO-лимит") from None
            if exc.code == 434:
                raise RuntimeError("Tavily 434: live-запрос недоступен на тарифе") from None
            raise RuntimeError(f"Tavily HTTP {exc.code}") from None
    raise RuntimeError(last_err or "Tavily: таймаут/нет ответа")


def tavily_extract_urls(urls: list[str], query: str, timeout: float = 10.0) -> dict[str, str]:
    """POST /extract (basic, 1 кредит/5 URL): вернуть {url: markdown-текст} для топ-URL."""
    key = read_key("tavily-key.txt", ("TAVILY_API_KEY", "TAVILY_KEY"))
    if not key or not urls:
        return {}
    if not port_open(PROXY_PORT):
        raise RuntimeError("прокси 7890 закрыт (Tavily из РФ только через VPN-прокси)")
    body = json.dumps(_tavily_extract_payload(urls, query)).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/extract", data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key, "User-Agent": UA})
    with _tavily_opener().open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    out = {}
    for it in data.get("results") or []:
        if it.get("url") and (it.get("raw_content") or it.get("content")):
            out[it["url"]] = it.get("raw_content") or it.get("content") or ""
    return out


def _days_to_ddg_df(days: int) -> str:
    if not days or days <= 0:
        return ""
    if days <= 1:
        return "d"
    if days <= 7:
        return "w"
    if days <= 31:
        return "m"
    return "y"


_SEARX_LANGS = {"ru": "ru-RU", "en": "en-US", "de": "de-DE", "fr": "fr-FR", "es": "es-ES",
                "it": "it-IT", "uk": "uk-UA", "tr": "tr-TR", "ja": "ja-JP", "zh": "zh-CN"}
_DDG_KL = {"ru": "ru-ru", "en": "us-en", "de": "de-de", "fr": "fr-fr", "es": "es-es",
           "it": "it-it", "uk": "ua-uk", "tr": "tr-tr", "ja": "jp-jp", "zh": "cn-zh"}


def _searx_language(lang: str) -> str:
    l = (lang or "").strip().lower()
    if not l:
        return ""
    if "-" in l:
        a, b = l.split("-", 1)
        return f"{a}-{b.upper()}"
    return _SEARX_LANGS.get(l, l)


def _ddg_kl(lang: str) -> str:
    return _DDG_KL.get((lang or "").strip().lower())


def _ddg_params(query: str, days: int = 0, lang: str = "") -> dict:
    """Параметры HTML-входа DDG: q ≤499, kl (lang: или ru-ru для кириллицы), kp=-2 (Off), df из --days."""
    q = (query or "").strip()[:499]
    kl = _ddg_kl(lang) or ("ru-ru" if re.search(r"[А-Яа-яЁё]", q) else "wt-wt")
    p = {"q": q, "kl": kl, "kp": "-2"}
    df = _days_to_ddg_df(days)
    if df:
        p["df"] = df
    return p


# ---------------- кэш страниц с TTL (текст под запрос) ----------------

def page_cache_path() -> str:
    return os.environ.get("METASEARCH_PAGE_CACHE") or os.path.join(
        os.path.expanduser("~"), ".config", "metasearch", "page_cache.json")


def _load_page_cache(path: str | None = None) -> dict:
    path = path or page_cache_path()
    try:
        with io.open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_page_cache(cache: dict, path: str | None = None) -> None:
    path = path or page_cache_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if len(cache) > PAGE_CACHE_MAX_ENTRIES:
            newest = sorted(cache.items(), key=lambda kv: kv[1].get("fetched_at", 0), reverse=True)
            cache = dict(newest[:PAGE_CACHE_MAX_ENTRIES])
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def cache_put_page(url: str, text: str, source: str = "", path: str | None = None,
                   now: float | None = None) -> None:
    if not url or not text:
        return
    path = path or page_cache_path()
    cache = _load_page_cache(path)
    cache[canonical_url(url)] = {
        "url": url, "text": str(text)[:500000], "source": source,
        "fetched_at": int(time.time() if now is None else now),
    }
    _save_page_cache(cache, path)


def cache_get_page(url: str, ttl: int | None = None, path: str | None = None,
                   now: float | None = None) -> str | None:
    ttl = PAGE_CACHE_TTL_DEFAULT if ttl is None else ttl
    cache = _load_page_cache(path)
    ent = cache.get(canonical_url(url))
    if not isinstance(ent, dict) or not ent.get("text"):
        return None
    try:
        age = (time.time() if now is None else now) - float(ent.get("fetched_at") or 0)
    except Exception:
        return None
    if ttl and ttl > 0 and age > ttl:
        return None
    return ent["text"]


def page_cache_stats(path: str | None = None, now: float | None = None) -> dict:
    cache = _load_page_cache(path)
    now = time.time() if now is None else now
    fresh = expired = 0
    for ent in cache.values():
        try:
            age = now - float(ent.get("fetched_at") or 0)
        except Exception:
            expired += 1
            continue
        if PAGE_CACHE_TTL_DEFAULT > 0 and age > PAGE_CACHE_TTL_DEFAULT:
            expired += 1
        else:
            fresh += 1
    return {"total": len(cache), "fresh": fresh, "expired": expired, "ttl": PAGE_CACHE_TTL_DEFAULT, "path": path or page_cache_path()}


def fetch_page_text(url: str, timeout: float = 10.0, ttl: int | None = None) -> tuple[str, str]:
    """Текст страницы: из кэша (TTL) или Firecrawl /v2/scrape (markdown). Возвращает (text, source)."""
    cached = cache_get_page(url, ttl=ttl)
    if cached:
        return cached, "cache"
    key = read_key("firecrawl-key.txt", ("FIRECRAWL_API_KEY", "FIRECRAWL_KEY"))
    sc_obj = {"url": url, "formats": ["markdown"], "onlyMainContent": True}
    inc = [t.strip() for t in (os.environ.get("METASEARCH_SCRAPE_INCLUDE_TAGS") or "").split(",") if t.strip()]
    exc = [t.strip() for t in (os.environ.get("METASEARCH_SCRAPE_EXCLUDE_TAGS") or "").split(",") if t.strip()]
    if inc:
        sc_obj["includeTags"] = inc
    if exc:
        sc_obj["excludeTags"] = exc
    payload = json.dumps(sc_obj).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request("https://api.firecrawl.dev/v2/scrape", data=payload, headers=headers)
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Firecrawl scrape HTTP {exc.code}") from None
    d = data.get("data") if isinstance(data, dict) else None
    text = (d.get("markdown") or "") if isinstance(d, dict) else ""
    if not text:
        raise RuntimeError("Firecrawl scrape: пустой текст")
    cache_put_page(url, text, source="firecrawl")
    return text, "firecrawl"


def fetch_ddg(query: str, timeout: float, limit: int, days: int = 0, lang: str = "") -> list[dict]:
    """DDG HTML: POST с формой/куками как у SearXNG (vqd нужен только для страницы 2+)."""
    p = _ddg_params(query, days, lang)
    cookie = [f"kl={p['kl']}"]
    if p.get("df"):
        cookie.append("df=" + p["df"])
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": "https://html.duckduckgo.com/",
        "Origin": "https://html.duckduckgo.com",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
        "Cookie": "; ".join(cookie),
    }
    form = {"q": p["q"], "b": "", "kl": p["kl"], "kp": p["kp"]}
    if p.get("df"):
        form["df"] = p["df"]
    text = http_get_text("https://html.duckduckgo.com/html/", timeout=timeout,
                         headers=headers, data=form)
    out = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', text, re.S):
        href = html.unescape(m.group(1))
        if "uddg=" in href:
            try:
                href = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query).get("uddg", [href])[0]
            except Exception:
                pass
        if href.startswith("//"):
            href = "https:" + href
        if not href.startswith("http"):
            continue
        title = strip_tags(m.group(2))
        if not title or len(title) < 4:
            continue
        snippet = ""
        tail = text[m.end():m.end() + 1600]
        ms = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', tail, re.S)
        if ms:
            snippet = strip_tags(ms.group(1))
        out.append(make_item("ddg", len(out) + 1, title, href, snippet))
        if len(out) >= limit:
            break
    if not out:
        raise RuntimeError("DDG не отдал выдачу (антибот/202)")
    return out


def _rss_clean_query(query: str) -> str:
    """Bing RSS игнорирует site:/filetype:/кавычки — чистим их, чтобы не ломать запрос."""
    q = re.sub(r"(?i)(?:^|\s)-?(?:site|filetype|intitle|inurl|after|before|date):\S+", " ", query or "")
    q = q.replace('"', " ")
    return re.sub(r"\s+", " ", q).strip() or (query or "").strip()


def fetch_bing(query: str, timeout: float, limit: int) -> list[dict]:
    text = http_get_text(
        "https://www.bing.com/search?format=rss&q=" + urllib.parse.quote(_rss_clean_query(query)),
        timeout=timeout,
    )
    out = []
    root = ET.fromstring(text)
    for it in root.iter("item"):
        title = strip_tags(it.findtext("title") or "")
        link = (it.findtext("link") or "").strip()
        if not title or not link.startswith("http"):
            continue
        out.append(make_item("bing", len(out) + 1, title, link,
                             it.findtext("description") or "",
                             it.findtext("pubDate") or ""))
        if len(out) >= limit:
            break
    return out


def _seg_text(value) -> str:
    """Текст из строки или списка сегментов Mwmbl [{value, is_bold}]."""
    if isinstance(value, list):
        return "".join(str(x.get("value", "")) for x in value if isinstance(x, dict))
    return str(value or "")


def _firecrawl_paper_url(it: dict) -> str:
    """URL статьи Firecrawl papers → arXiv abs (primaryId/ids) или url."""
    pid = str(it.get("primaryId") or "")
    m = re.match(r"arxiv:([0-9.]+)", pid)
    if m:
        return "https://arxiv.org/abs/" + m.group(1)
    ids = it.get("ids")
    if isinstance(ids, dict):
        arx = ids.get("arxiv")
        if isinstance(arx, list) and arx:
            return "https://arxiv.org/abs/" + str(arx[0])
        if isinstance(arx, str) and arx:
            return "https://arxiv.org/abs/" + arx
    u = str(it.get("url") or "")
    return u if u.startswith("http") else ""


FIRECRAWL_CATEGORIES_ALLOWED = ("research", "pdf", "developer", "gov")


def _firecrawl_env_options() -> dict:
    """Опциональные параметры Firecrawl /v2/search из env: categories (research|pdf|developer|gov), excludeDomains."""
    opts: dict = {}
    cats = [c.strip().lower() for c in (os.environ.get("METASEARCH_FIRECRAWL_CATEGORIES") or "").split(",") if c.strip()]
    cats = [c for c in cats if c in FIRECRAWL_CATEGORIES_ALLOWED]
    if cats:
        opts["categories"] = cats
    ex = [d.strip() for d in (os.environ.get("METASEARCH_FIRECRAWL_EXCLUDE") or "").split(",") if d.strip()]
    if ex:
        opts["excludeDomains"] = ex[:100]
    return opts


def fetch_firecrawl(query: str, timeout: float, limit: int, intent: str = "", topic: str = "",
                    days: int = 0) -> list[dict]:
    """Firecrawl Search (POST /v2/search): web + papers (+ news для news-интента), date из --days."""
    key = read_key("firecrawl-key.txt", ("FIRECRAWL_API_KEY", "FIRECRAWL_KEY"))
    sources = ["web"]
    if intent == "news":
        sources.append("news")
    if topic in ("ai", "search", "hw", "agents", "science"):
        sources.append("papers")
    payload_obj = {"query": query, "limit": max(5, min(int(limit), 10)), "sources": sources}
    payload_obj.update(_firecrawl_env_options())
    if days and days > 0:
        payload_obj["date"] = {"from": time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))}
    payload = json.dumps(payload_obj).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request("https://api.firecrawl.dev/v2/search", data=payload, headers=headers)
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body_txt = ""
        try:
            body_txt = exc.read(300).decode("utf-8", "replace")
        except Exception:
            pass
        if exc.code == 429:
            raise RuntimeError("Firecrawl 429: лимит запросов/кредитов") from None
        raise RuntimeError(f"Firecrawl HTTP {exc.code}: {body_txt[:100]}") from None
    out = []
    d = data.get("data") if isinstance(data, dict) else None
    if isinstance(d, dict):
        web = d.get("web") or []
        news = d.get("news") or []
        papers = d.get("papers") or []
    else:
        web, news, papers = (d if isinstance(d, list) else []), [], []
    for it in web:
        if not isinstance(it, dict):
            continue
        url = it.get("url") or ""
        title = it.get("title") or ""
        if not url.startswith("http") or not title:
            continue
        sn = it.get("description") or it.get("snippet") or ""
        date = it.get("publishedDate") or it.get("published_date") or it.get("date") or ""
        out.append(make_item("firecrawl", len(out) + 1, title, url, sn, date))
        if len(out) >= limit:
            return out
    for it in news:
        if not isinstance(it, dict):
            continue
        url = it.get("url") or ""
        title = it.get("title") or ""
        if not url.startswith("http") or not title:
            continue
        sn = it.get("snippet") or it.get("description") or ""
        date = it.get("date") or it.get("publishedDate") or ""
        out.append(make_item("firecrawl", len(out) + 1, title, url, sn, date))
        if len(out) >= limit:
            return out
    for it in papers:
        if not isinstance(it, dict):
            continue
        url = _firecrawl_paper_url(it)
        title = it.get("title") or ""
        if not url or not title:
            continue
        sn = it.get("abstract") or ""
        out.append(make_item("firecrawl", len(out) + 1, title, url, sn, ""))
        if len(out) >= limit:
            break
    return out


def fetch_mwmbl(query: str, timeout: float, limit: int) -> list[dict]:
    """Mwmbl JSON API (бесплатно, без ключа): GET /api/v1/search/?s=... (s≤100, хвостовой пробел)."""
    s = (query or "").strip()[:100]
    if s and not s.endswith(" "):
        s += " "  # Mwmbl иначе добавляет автодополнения последнего слова
    url = "https://mwmbl.org/api/v1/search/?s=" + urllib.parse.quote(s)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Mwmbl HTTP {exc.code}") from None
    out = []
    for it in data if isinstance(data, list) else []:
        if not isinstance(it, dict):
            continue
        link = it.get("url") or ""
        if not link.startswith("http"):
            continue
        title = _seg_text(it.get("title")) or link  # пустой title не отбрасываем
        sn = _seg_text(it.get("extract"))
        out.append(make_item("mwmbl", len(out) + 1, title, link, sn))
        if len(out) >= limit:
            break
    return out


def _bingnews_target(link: str) -> str:
    """Bing News RSS отдаёт редирект apiclick.aspx?...&url=<целевой URL> — достать целевой."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        if q.get("url") and q["url"][0].startswith("http"):
            return q["url"][0]
    except Exception:
        pass
    return link


def fetch_bingnews(query: str, timeout: float, limit: int) -> list[dict]:
    """Bing News RSS (без ключа): bing.com/news/search?q=...&format=rss."""
    url = "https://www.bing.com/news/search?q=" + urllib.parse.quote(query) + "&format=rss&setlang=ru"
    text = http_get_text(url, timeout=timeout)
    out = []
    root = ET.fromstring(text)
    for it in root.iter("item"):
        title = strip_tags(it.findtext("title") or "")
        link = _bingnews_target((it.findtext("link") or "").strip())
        if not title or not link.startswith("http"):
            continue
        out.append(make_item("bingnews", len(out) + 1, title, link,
                             it.findtext("description") or "", it.findtext("pubDate") or ""))
        if len(out) >= limit:
            break
    return out


def searx_url() -> str:
    return read_key("searx-url.txt", ("METASEARCH_SEARX_URL", "SEARXNG_URL")).strip().rstrip("/")


def own_db_path() -> str:
    """Путь к базе своего индекса (ownindex): env METASEARCH_OWN_DB/OWNINDEX_DB, ownindex-db.txt или рядом."""
    for name in ("METASEARCH_OWN_DB", "OWNINDEX_DB"):
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    for d in CONFIG_DIRS:
        p = os.path.join(d, "ownindex-db.txt")
        try:
            if os.path.isfile(p):
                v = io.open(p, encoding="utf-8").read().strip()
                if v:
                    return v
        except Exception:
            pass
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ownindex", "data", "ownindex.sqlite3")
    return p if os.path.isfile(p) else ""


def default_sources() -> str:
    parts = ["web"]
    if searx_url():
        parts.append("searx")
    parts += ["github", "hf", "hn"]
    if rustxng_url():
        parts.append("rustxng")
    parts += ["wikipedia", "stackexchange"]
    if own_db_path():
        parts.append("own")
    return ",".join(parts)


SEARX_EXTRA_ENGINES = (
    "bing,duckduckgo,brave,mwmbl,wiby,yandex,"
    "habrahabr,hackernews,huggingface,huggingface datasets,huggingface spaces,"
    "stackoverflow,mdn,pypi"
)  # duckduckgo web убран: хрупкий парсер deep_preload_link (parsing error)
# News-интент: явный список (news-движки + general web) вместо categories=general,news —
# categories тянул переводчики (lingva/dictzone/mymemory) и currency, запрос шёл 1,5 с вместо 0,6 с.
SEARX_NEWS_ENGINES = (
    "bing,duckduckgo,brave,yandex,"
    "bing news,duckduckgo news,google news,reuters,wikinews,brave.news"
)


def fetch_searx(query: str, timeout: float, limit: int, lang: str = "", intent: str = "") -> list[dict]:
    """Self-hosted SearXNG (JSON API): general + IT-движки; news-интент — news-движки + web."""
    base = searx_url()
    if not base:
        raise RuntimeError("SearXNG не настроен (SEARXNG_URL или searx-url.txt)")
    language = _searx_language(lang) or ("ru-RU" if re.search(r"[А-Яа-яЁё]", query) else "en-US")
    qparams = {"q": query, "format": "json", "language": language}
    if intent == "news":
        qparams["engines"] = SEARX_NEWS_ENGINES
    else:
        qparams["engines"] = SEARX_EXTRA_ENGINES  # general (bing/brave/ddg/yandex/mwmbl/wiby) + it
    params = urllib.parse.urlencode(qparams)
    req = urllib.request.Request(base + "/search?" + params,
                                 headers={"User-Agent": UA, "Accept": "application/json"})
    with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    cap = max(12, min(int(limit), 30))
    out = []
    for it in data.get("results") or []:
        url = it.get("url") or ""
        title = it.get("title") or ""
        if not url.startswith("http") or not title:
            continue
        sn = it.get("content") or it.get("snippet") or ""
        date = it.get("publishedDate") or it.get("pubdate") or it.get("published_date") or ""
        out.append(make_item("searx", len(out) + 1, title, url, sn, date))
        if len(out) >= cap:
            break
    return out


def rustxng_url() -> str:
    return read_key("rustxng-url.txt", ("METASEARCH_RUSTXNG_URL", "RUSTXNG_URL")).strip().rstrip("/")


def _rustxng_params(query: str, limit: int, lang: str = "") -> dict:
    """Параметры RustXNG: staged, timeout_limit 3.0, язык запроса, max_results ≤30;
    env: METASEARCH_RUSTXNG_ENGINES (список движков + strict_engines=1), METASEARCH_RUSTXNG_EXPLAIN=1."""
    cap = max(5, min(int(limit), 30))
    l = (lang or "").strip().lower()
    if l:
        l = re.split(r"[-_]", l)[0]
    elif re.search(r"[А-Яа-яЁё]", query or ""):
        l = "ru"
    else:
        l = "en"
    p = {"q": query, "format": "json", "max_results": cap, "language": l,
         "strategy": "staged", "timeout_limit": 3.0}
    engs = [e.strip() for e in (os.environ.get("METASEARCH_RUSTXNG_ENGINES") or "").split(",") if e.strip()]
    if engs:
        p["engines"] = ",".join(engs)
        if (os.environ.get("METASEARCH_RUSTXNG_STRICT") or "1").strip().lower() not in ("0", "false", "no", "off"):
            p["strict_engines"] = 1
    if (os.environ.get("METASEARCH_RUSTXNG_EXPLAIN") or "").strip().lower() in ("1", "true", "yes", "on"):
        p["explain"] = 1
    return p


def fetch_rustxng(query: str, timeout: float, limit: int, lang: str = "") -> list[dict]:
    """Self-hosted RustXNG (профиль standard, 41 движок): доп. источник (staged, язык, timeout 3с)."""
    base = rustxng_url()
    if not base:
        raise RuntimeError("RustXNG не настроен (METASEARCH_RUSTXNG_URL или rustxng-url.txt)")
    cap = max(5, min(int(limit), 30))
    params = urllib.parse.urlencode(_rustxng_params(query, limit, lang))
    req = urllib.request.Request(base + "/search?" + params,
                                 headers={"User-Agent": UA, "Accept": "application/json"})
    with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    out = []
    for it in data.get("results") or []:
        url = it.get("url") or ""
        title = it.get("title") or ""
        if not url.startswith("http") or not title:
            continue
        sn = it.get("content") or it.get("snippet") or ""
        date = it.get("publishedDate") or it.get("pubdate") or ""
        out.append(make_item("rustxng", len(out) + 1, title, url, sn, date))
        if len(out) >= cap:
            break
    return out


def fetch_github(query: str, timeout: float, limit: int, days: int = 0) -> list[dict]:
    per_page = max(5, min(int(limit), 10))
    headers = {"User-Agent": "metasearch", "Accept": "application/vnd.github+json"}
    tok = read_key("github-token.txt", ("GITHUB_TOKEN", "GH_TOKEN"))
    if tok:
        headers["Authorization"] = "Bearer " + tok

    def gh_search(q: str, use_stars: bool = True) -> list[dict]:
        base = q.strip()
        quals = []
        if use_stars and GH_MIN_STARS_DEFAULT > 0 and "stars:" not in base:
            quals.append(f"stars:>{GH_MIN_STARS_DEFAULT}")
        if "archived:" not in base:
            quals.append("archived:false")
        if use_stars and days and days > 0 and "pushed:" not in base:
            cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
            quals.append(f"pushed:>{cutoff}")
        if not re.search(r"(?:^|\s)in:", base):
            quals.append("in:name,description,readme")
        extra = " ".join(quals)
        if extra and len(base) + 1 + len(extra) > 256:
            base = base[:max(0, 256 - 1 - len(extra))].rstrip()  # GitHub: q ≤256 символов
        qq = (base + " " + extra).strip() if extra else base
        url = (
            "https://api.github.com/search/repositories?q="
            + urllib.parse.quote(qq)
            + f"&per_page={per_page}"
        )
        req = urllib.request.Request(url, headers=headers)
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        items = []
        for it in data.get("items") or []:
            fn = it.get("full_name")
            if not fn:
                continue
            extra = []
            if it.get("description"):
                extra.append(it["description"])
            lang = it.get("language")
            stars = it.get("stargazers_count")
            pushed = iso_date(it.get("pushed_at") or it.get("updated_at") or "")
            meta = f"★ {stars}" if stars is not None else ""
            if lang:
                meta += f" · {lang}"
            if pushed:
                meta += f" · pushed {pushed}"
            if meta:
                extra.append(meta)
            items.append(make_item("github", len(items) + 1, fn, it.get("html_url") or
                                   ("https://github.com/" + fn), " | ".join(extra), pushed,
                                   native_score=stars))
        return items

    kws = english_query_keywords(query)
    used = query
    if re.search(r"[А-Яа-яЁё]", query) and kws:
        used = " ".join(kws[:2])
    out = gh_search(used, use_stars=True)
    if not out:
        out = gh_search(used, use_stars=False)
    if not out and kws and used != kws[0]:
        out = gh_search(kws[0], use_stars=True) or gh_search(kws[0], use_stars=False)
    return out


_HF_TAG_HINTS = (
    ("text-to-speech", ("tts", "text-to-speech", "озвучк", "синтез речи", "озвуч")),
    ("automatic-speech-recognition", ("stt", "asr", "whisper", "распознаван", "расшифровк", "speech-to-text")),
    ("image-text-to-text", ("ocr", "vlm", "vision-language", "распознаван документ", "распознаван таблиц")),
    ("text-to-image", ("text-to-image", "diffusion", "генераци изображен")),
)


def _hf_filter(query: str) -> str:
    q = (query or "").lower()
    for tag, keys in _HF_TAG_HINTS:
        if any(k in q for k in keys):
            return tag
    return ""


def fetch_hf(query: str, timeout: float, limit: int, intent: str = "") -> list[dict]:
    """Hugging Face: поиск моделей по имени/тегам; filter=pipeline-tag по задаче; news → trendingScore."""
    kws = english_query_keywords(query, 2)
    if not kws:
        return []
    kws_low = [k.lower() for k in kws]
    need = min(2, len(kws_low))
    out: list[dict] = []
    seen = set()
    hf_headers = {"User-Agent": "metasearch", "Accept": "application/json"}
    hf_tok = read_key("hf-token.txt", ("HF_TOKEN",))
    if hf_tok:
        hf_headers["Authorization"] = "Bearer " + hf_tok
    hf_sort = "trendingScore" if intent == "news" else "downloads"
    hf_filt = _hf_filter(query)
    for kw in kws:
        hfp = {"search": kw, "sort": hf_sort, "direction": "-1",
               "limit": max(3, min(int(limit), 6))}
        if hf_filt:
            hfp["filter"] = hf_filt
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode(hfp)
        req = urllib.request.Request(url, headers=hf_headers)
        try:
            with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            continue
        for m in data if isinstance(data, list) else []:
            mid = m.get("id")
            if not mid or mid in seen:
                continue
            tags_low = " ".join(str(t).lower() for t in (m.get("tags") or []))
            low = mid.lower() + " " + tags_low
            matched = sum(1 for k in kws_low if k in low)
            if matched < need:
                continue
            seen.add(mid)
            tags = ", ".join((m.get("tags") or [])[:5])
            sn = " · ".join(x for x in [
                f"поиск: {kw}",
                m.get("pipeline_tag") or "",
                f"downloads {m.get('downloads')}" if m.get("downloads") is not None else "",
                f"likes {m.get('likes')}" if m.get("likes") is not None else "",
                tags,
            ] if x)
            hf_native = m.get("downloads") if m.get("downloads") is not None else m.get("likes")
            out.append(make_item("hf", len(out) + 1, mid, "https://huggingface.co/" + mid,
                                 sn, m.get("lastModified") or "", native_score=hf_native))
        if out:
            break
    return out[:limit]


def _hn_url(query: str, limit: int, days: int = 0, now: float | None = None) -> str:
    """HN Algolia: tags=story, numericFilters по дате/очкам; при --days — search_by_date."""
    ts = time.time() if now is None else now
    params = {"query": query, "tags": "story", "hitsPerPage": max(5, min(int(limit), 10))}
    nf = []
    if days and days > 0:
        nf.append("created_at_i>%d" % int(ts - days * 86400))
    if HN_MIN_POINTS_DEFAULT > 0:
        nf.append("points>%d" % HN_MIN_POINTS_DEFAULT)
    if nf:
        params["numericFilters"] = ",".join(nf)
    endpoint = "search_by_date" if days and days > 0 else "search"
    return f"https://hn.algolia.com/api/v1/{endpoint}?" + urllib.parse.urlencode(params)


def fetch_hn(query: str, timeout: float, limit: int, days: int = 0) -> list[dict]:
    def hn_search(q: str) -> list[dict]:
        url = _hn_url(q, limit, days)
        req = urllib.request.Request(url, headers={"User-Agent": "metasearch", "Accept": "*/*"})
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        items = []
        for h in data.get("hits") or []:
            title = h.get("title") or ""
            if not title:
                continue
            link = h.get("url") or ("https://news.ycombinator.com/item?id=%s" % h.get("objectID", ""))
            sn = "points %s · comments %s · %s" % (
                h.get("points"), h.get("num_comments"), h.get("author") or "")
            items.append(make_item("hn", len(items) + 1, title, link, sn,
                                   h.get("created_at") or "", native_score=h.get("points")))
        return items

    kws = english_query_keywords(query)
    used = query
    if re.search(r"[А-Яа-яЁё]", query) and kws:
        used = " ".join(kws[:2])
    out = hn_search(used)
    if not out and kws and used != kws[0]:
        out = hn_search(kws[0])
    return out


WIKI_WHAT_ALLOWED = ("text", "title", "nearmatch")
WIKI_SORT_ALLOWED = ("relevance", "last_edit", "create_timestamp", "incoming_links", "title_natural")


def fetch_wikipedia(query: str, timeout: float, limit: int) -> list[dict]:
    """MediaWiki API (Википедия): list=search, namespace 0, snippet+timestamp; srwhat/srsort из env."""
    lang = "ru" if re.search(r"[А-Яа-яЁё]", query or "") else "en"
    srwhat = (os.environ.get("METASEARCH_WIKI_WHAT") or "text").strip().lower()
    if srwhat not in WIKI_WHAT_ALLOWED:
        srwhat = "text"
    srsort = (os.environ.get("METASEARCH_WIKI_SORT") or "relevance").strip().lower()
    if srsort not in WIKI_SORT_ALLOWED:
        srsort = "relevance"
    params = urllib.parse.urlencode({
        "action": "query", "list": "search", "srsearch": query, "srnamespace": "0",
        "srwhat": srwhat, "srsort": srsort,
        "srlimit": max(3, min(int(limit), 10)), "srprop": "snippet|timestamp|wordcount|size",
        "srinfo": "totalhits", "format": "json", "utf8": "1",
    })
    url = f"https://{lang}.wikipedia.org/w/api.php?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "metasearch/0.6 (search tool)",
                                               "Accept": "application/json"})
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Wikipedia HTTP {exc.code}") from None
    out = []
    for it in ((data.get("query") or {}).get("search") or []):
        title = it.get("title") or ""
        if not title:
            continue
        sn = html.unescape(strip_tags(it.get("snippet") or ""))
        page_url = f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
        out.append(make_item("wikipedia", len(out) + 1, title, page_url, sn, it.get("timestamp") or ""))
        if len(out) >= limit:
            break
    return out


def fetch_stackexchange(query: str, timeout: float, limit: int) -> list[dict]:
    """Stack Exchange API: /search/advanced на stackoverflow, filter=withbody (gzip-ответ)."""
    params = urllib.parse.urlencode({
        "order": "desc", "sort": "relevance", "q": query, "site": "stackoverflow",
        "filter": "withbody", "answers": "1", "pagesize": max(3, min(int(limit), 10)), "page": "1",
    })
    url = "https://api.stackexchange.com/2.3/search/advanced?" + params
    req = urllib.request.Request(url, headers={"User-Agent": "metasearch/0.6 (search tool)",
                                               "Accept": "application/json"})
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            raw = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower() if getattr(r, "headers", None) else ""
        if enc == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        data = json.loads(raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"StackExchange HTTP {exc.code}") from None
    out = []
    for it in data.get("items") or []:
        title = html.unescape(it.get("title") or "")
        link = it.get("link") or ""
        if not title or not link.startswith("http"):
            continue
        sn = html.unescape(strip_tags(it.get("body") or ""))
        ts = it.get("creation_date")
        date = time.strftime("%Y-%m-%d", time.gmtime(int(ts))) if isinstance(ts, (int, float)) else ""
        out.append(make_item("stackexchange", len(out) + 1, title, link, sn, date,
                             native_score=it.get("score")))
        if len(out) >= limit:
            break
    return out


# ---------------- дополнительные JSON-источники (26.12.2026): академия, код, пакеты, видео ----------------

def _json_get(url: str, timeout: float, headers: dict | None = None, opener=None):
    h = {"Accept": "application/json"}
    if headers:
        h.update(headers)
    txt = http_get_text(url, timeout=timeout, headers=h, opener=opener or NO_PROXY_OPENER)
    return json.loads(txt)


def fetch_openalex(query: str, timeout: float, limit: int) -> list[dict]:
    """OpenAlex (JSON, без ключа): научные работы; вежливый пул, METASEARCH_CONTACT для mailto."""
    n = max(3, min(int(limit) * 2, 10))
    params = {"search": query, "per-page": n,
              "select": "id,title,doi,publication_date,publication_year,cited_by_count,authorships,primary_location"}
    contact = (os.environ.get("METASEARCH_CONTACT") or "").strip()
    if contact:
        params["mailto"] = contact
    d = _json_get("https://api.openalex.org/works?" + urllib.parse.urlencode(params), timeout)
    out = []
    for w in (d.get("results") or []):
        title = (w.get("title") or "").strip()
        url = w.get("doi") or ""
        if not url:
            loc = (w.get("primary_location") or {}).get("landing_page_url") or ""
            url = loc or (w.get("id") or "")
        if not title or not url:
            continue
        auth = ", ".join(((a.get("author") or {}).get("display_name") or "")
                         for a in (w.get("authorships") or [])[:2]).strip(", ")
        sn = ("%s · %s · цитирований %s" % (auth, w.get("publication_year") or "",
                                            w.get("cited_by_count") or 0)).strip(" ·")
        out.append(make_item("openalex", len(out) + 1, title, url, sn, w.get("publication_date") or "",
                             native_score=w.get("cited_by_count")))
        if len(out) >= limit:
            break
    return out


def fetch_crossref(query: str, timeout: float, limit: int) -> list[dict]:
    """Crossref REST (JSON, без ключа): метаданные статей по DOI; отвечает медленно (до ~12 с)."""
    n = max(3, min(int(limit) * 2, 10))
    params = {"query": query, "rows": n, "select": "DOI,title,issued,container-title,author"}
    d = _json_get("https://api.crossref.org/works?" + urllib.parse.urlencode(params),
                  max(float(timeout), 4.0))
    out = []
    for w in ((d.get("message") or {}).get("items") or []):
        titles = w.get("title") or []
        title = (titles[0] if titles else "").strip()
        doi = w.get("DOI") or ""
        if not title or not doi:
            continue
        date = ""
        try:
            dp = ((w.get("issued") or {}).get("date-parts") or [[None]])[0]
            if dp and dp[0]:
                date = "%04d-%02d-%02d" % (int(dp[0]), int(dp[1]) if len(dp) > 1 else 1,
                                           int(dp[2]) if len(dp) > 2 else 1)
        except Exception:
            date = ""
        cont = (w.get("container-title") or [""])[0]
        out.append(make_item("crossref", len(out) + 1, title, "https://doi.org/" + doi, cont or "", date))
        if len(out) >= limit:
            break
    return out


def fetch_arxiv(query: str, timeout: float, limit: int) -> list[dict]:
    """arXiv API (Atom XML, без ключа): препринты; запрос all:<слова>."""
    n = max(3, min(int(limit) * 2, 10))
    sq = 'all:"%s"' % query.replace('"', " ").strip()
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": sq, "max_results": n, "sortBy": "relevance"})
    txt = http_get_text(url, timeout=timeout, headers={"Accept": "application/atom+xml"},
                        opener=NO_PROXY_OPENER)
    root = ET.fromstring(txt)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in root.findall("a:entry", ns):
        title = " ".join((e.findtext("a:title", "", ns) or "").split())
        link = ""
        for l in e.findall("a:link", ns):
            if l.get("rel") == "alternate" or l.get("type") == "text/html":
                link = l.get("href") or link
        if not link:
            link = (e.findtext("a:id", "", ns) or "").strip()
        if not title or not link:
            continue
        sn = " ".join((e.findtext("a:summary", "", ns) or "").split())[:280]
        out.append(make_item("arxiv", len(out) + 1, title, link, sn,
                             e.findtext("a:published", "", ns) or ""))
        if len(out) >= limit:
            break
    return out


def fetch_europepmc(query: str, timeout: float, limit: int) -> list[dict]:
    """Europe PMC REST (JSON, без ключа): биомедстатьи."""
    n = max(3, min(int(limit) * 2, 10))
    params = {"query": query, "format": "json", "pageSize": n}
    d = _json_get("https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(params), timeout)
    out = []
    for w in ((d.get("resultList") or {}).get("result") or []):
        title = (w.get("title") or "").strip()
        if not title:
            continue
        ident = w.get("id") or ""
        src = w.get("source") or "MED"
        link = ("https://doi.org/" + w["doi"]) if w.get("doi") else ("https://europepmc.org/article/%s/%s" % (src, ident))
        sn = w.get("abstractText") or (w.get("journalTitle") or "")
        date = w.get("firstPublicationDate") or w.get("pubYear") or ""
        out.append(make_item("europepmc", len(out) + 1, title, link, sn, date,
                             native_score=w.get("citedByCount")))
        if len(out) >= limit:
            break
    return out


def fetch_doaj(query: str, timeout: float, limit: int) -> list[dict]:
    """DOAJ API (JSON, без ключа): open-access журналы и статьи."""
    n = max(3, min(int(limit) * 2, 10))
    url = ("https://doaj.org/api/search/articles/" + urllib.parse.quote(query) + "?"
           + urllib.parse.urlencode({"pageSize": n}))
    d = _json_get(url, timeout)
    out = []
    for r in (d.get("results") or []):
        b = r.get("bibjson") or {}
        title = (b.get("title") or "").strip()
        if not title:
            continue
        link = ""
        for lk in (b.get("link") or []):
            if lk.get("url"):
                link = lk["url"]
                break
        if not link:
            for ide in (b.get("identifier") or []):
                if (ide.get("type") or "").lower() == "doi" and ide.get("id"):
                    link = "https://doi.org/" + ide["id"]
                    break
        if not link:
            continue
        jr = ((b.get("journal") or {}).get("title") or "")
        yr = b.get("year") or ""
        sn = (jr + " · " if jr else "") + (b.get("abstract") or "")[:220]
        out.append(make_item("doaj", len(out) + 1, title, link, sn, (yr + "-01-01") if yr else ""))
        if len(out) >= limit:
            break
    return out


def fetch_internetarchive(query: str, timeout: float, limit: int) -> list[dict]:
    """Internet Archive advancedsearch (JSON, без ключа): книги/медиа/архив."""
    n = max(3, min(int(limit) * 2, 10))
    params = [("q", query), ("rows", str(n)), ("output", "json"), ("fl[]", "identifier"),
              ("fl[]", "title"), ("fl[]", "mediatype"), ("fl[]", "year")]
    d = _json_get("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params), timeout)
    out = []
    for w in ((d.get("response") or {}).get("docs") or []):
        ident = w.get("identifier") or ""
        if not ident:
            continue
        title = w.get("title") or ident
        if isinstance(title, list):
            title = title[0] if title else ident
        sn = " · ".join(str(x) for x in (w.get("mediatype"), w.get("year")) if x)
        yr = str(w.get("year") or "")
        out.append(make_item("internetarchive", len(out) + 1, title,
                             "https://archive.org/details/" + ident, sn,
                             (yr + "-01-01") if yr.isdigit() else ""))
        if len(out) >= limit:
            break
    return out


def fetch_openlibrary(query: str, timeout: float, limit: int) -> list[dict]:
    """Open Library Search (JSON, без ключа): книги."""
    n = max(3, min(int(limit) * 2, 10))
    d = _json_get("https://openlibrary.org/search.json?" + urllib.parse.urlencode({"q": query, "limit": n}), timeout)
    out = []
    for w in (d.get("docs") or []):
        title = (w.get("title") or "").strip()
        key = w.get("key") or ""
        if not title or not key:
            continue
        auth = ", ".join((w.get("author_name") or [])[:2])
        yr = w.get("first_publish_year") or ""
        sn = " · ".join(x for x in (auth, str(yr) if yr else "") if x)
        out.append(make_item("openlibrary", len(out) + 1, title, "https://openlibrary.org" + key, sn,
                             ("%s-01-01" % yr) if yr else ""))
        if len(out) >= limit:
            break
    return out


_GH_REPO_STARS: dict[str, float | None] = {}


def _gh_repo_stars(repos: list[str], tok: str, timeout: float) -> dict:
    """Звёзды репозиториев GitHub (кэш в памяти; параллельно до 4; таймаут ≤3 с; ошибки → None)."""
    todo = [r for r in dict.fromkeys(repos) if r and r not in _GH_REPO_STARS]
    if todo:
        hdr = {"Accept": "application/vnd.github+json", "User-Agent": "metasearch"}
        if tok:
            hdr["Authorization"] = "Bearer " + tok

        def one(repo):
            try:
                req = urllib.request.Request("https://api.github.com/repos/" + repo, headers=hdr)
                with NO_PROXY_OPENER.open(req, timeout=min(max(float(timeout), 1.0), 3.0)) as r:
                    return json.loads(r.read().decode("utf-8", "replace")).get("stargazers_count")
            except Exception:  # noqa: BLE001
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(todo))) as ex:
            for repo, stars in zip(todo, ex.map(one, todo)):
                _GH_REPO_STARS[repo] = stars
    return {r: _GH_REPO_STARS.get(r) for r in repos}


def fetch_githubcode(query: str, timeout: float, limit: int) -> list[dict]:
    """GitHub Code Search API (нужен токен; 10 запросов/мин): поиск по коду + звёзды репозитория."""
    tok = read_key("github-token.txt", ("GITHUB_TOKEN", "GH_TOKEN"))
    if not tok:
        raise RuntimeError("GitHub code: нужен токен")
    n = max(3, min(int(limit) * 2, 10))
    url = "https://api.github.com/search/code?" + urllib.parse.urlencode({"q": query[:256], "per_page": n})
    hdr = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + tok}
    try:
        d = _json_get(url, timeout, headers=hdr)
    except urllib.error.HTTPError as exc:
        raise RuntimeError("GitHub code HTTP %s" % exc.code) from None
    raw = []
    for it in (d.get("items") or []):
        repo = ((it.get("repository") or {}).get("full_name") or "")
        path = it.get("path") or ""
        html_url = it.get("html_url") or ""
        if not html_url:
            continue
        raw.append((repo, path, html_url))
        if len(raw) >= limit:
            break
    stars_map = _gh_repo_stars([x[0] for x in raw], tok, timeout)
    out = []
    for repo, path, html_url in raw:
        stars = stars_map.get(repo)
        meta = "код · %s" % repo
        if isinstance(stars, (int, float)):
            meta += " · ★ %d" % int(stars)
        out.append(make_item("githubcode", len(out) + 1, "%s:%s" % (repo, path), html_url, meta, "",
                             native_score=stars if isinstance(stars, (int, float)) else None))
    return out


def fetch_grepapp(query: str, timeout: float, limit: int) -> list[dict]:
    """grep.app API (JSON, без ключа): поиск по коду GitHub-репозиториев."""
    # grep.app периодически подвисает (10+ с) — ограничиваем попытку 5 с, чтобы не тормозить выдачу
    d = _json_get("https://grep.app/api/search?" + urllib.parse.urlencode({"q": query}),
                  min(max(float(timeout), 3.0), 5.0))
    hits = ((d.get("hits") or {}).get("hits") or [])
    out = []
    for it in hits:
        repo = it.get("repo") or ""
        if isinstance(repo, dict):
            repo = repo.get("raw") or repo.get("name") or ""
        path = it.get("path") or ""
        if isinstance(path, dict):
            path = path.get("raw") or path.get("name") or ""
        content = it.get("content") or ""
        if isinstance(content, dict):
            content = content.get("snippet") or ""
        if not repo or not path:
            continue
        url = "https://github.com/%s/blob/HEAD/%s" % (repo, path)
        out.append(make_item("grepapp", len(out) + 1, "%s:%s" % (repo, path), url, strip_tags(str(content))[:240], ""))
        if len(out) >= limit:
            break
    return out


def _doh_resolve(host: str, timeout: float = 6.0) -> list[str]:
    """A-записи через DoH dns.google (системный DNS роутера не резолвит eutils.ncbi.nlm.nih.gov)."""
    try:
        with NO_PROXY_OPENER.open("https://dns.google/resolve?name=%s&type=A" % urllib.parse.quote(host),
                                  timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        return [a.get("data") for a in (d.get("Answer") or []) if a.get("type") == 1 and a.get("data")]
    except Exception:  # noqa: BLE001
        return []


def _get_json_doh_host(host: str, path: str, timeout: float):
    """GET JSON с host через IP из DoH: SNI и проверка сертификата — по имени host."""
    import http.client
    import ssl
    ips = _doh_resolve(host, timeout=min(max(float(timeout), 2.0), 6.0))
    last = None
    for ip in ips:
        try:
            ctx = ssl.create_default_context()
            raw = socket.create_connection((ip, 443), timeout=timeout)
            sock = ctx.wrap_socket(raw, server_hostname=host)
            conn = http.client.HTTPSConnection(host, timeout=timeout)
            conn.sock = sock
            conn.request("GET", path, headers={"User-Agent": "metasearch", "Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            if resp.status != 200:
                raise RuntimeError("HTTP %d" % resp.status)
            return json.loads(body.decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError("DoH: %s" % (str(last)[:120] if last else "нет A-записей"))


def fetch_pubmed(query: str, timeout: float, limit: int) -> list[dict]:
    """PubMed E-utilities (JSON, без ключа): esearch (idlist) + esummary; сортировка по релевантности.

    При отказе системного DNS (eutils.ncbi.nlm.nih.gov) — резолв через DoH dns.google + IP.
    """
    n = max(3, min(int(limit) * 2, 10))

    def _pm(endpoint, params):
        path = "/entrez/eutils/" + endpoint + "?" + urllib.parse.urlencode(params)
        try:
            return _json_get("https://eutils.ncbi.nlm.nih.gov" + path, timeout)
        except Exception:  # noqa: BLE001
            return _get_json_doh_host("eutils.ncbi.nlm.nih.gov", path, timeout)

    se = _pm("esearch.fcgi", {"db": "pubmed", "term": query, "retmax": n,
                              "retmode": "json", "sort": "relevance"})
    ids = (se.get("esearchresult") or {}).get("idlist") or []
    if not ids:
        return []
    su = _pm("esummary.fcgi", {"db": "pubmed", "id": ",".join(ids), "retmode": "json"})
    res = su.get("result") or {}
    out = []
    for uid in ids:
        it = res.get(uid) or {}
        title = (it.get("title") or "").strip()
        if not title:
            continue
        authors = ", ".join((a.get("name") or "") for a in (it.get("authors") or [])[:2]).strip(", ")
        pubdate = (it.get("pubdate") or "").strip()
        yr = pubdate[:4] if pubdate[:4].isdigit() else ""
        sn = " · ".join(x for x in [it.get("fulljournalname") or it.get("source") or "",
                                     pubdate, authors] if x)
        out.append(make_item("pubmed", len(out) + 1, title,
                             "https://pubmed.ncbi.nlm.nih.gov/%s/" % uid, sn,
                             (yr + "-01-01") if yr else ""))
        if len(out) >= limit:
            break
    return out


def fetch_semanticscholar(query: str, timeout: float, limit: int) -> list[dict]:
    """Semantic Scholar Graph API (JSON; без ключа общий лимит — возможен 429): статьи, цитаты."""
    n = max(3, min(int(limit) * 2, 10))
    fields = "title,year,publicationDate,authors,venue,citationCount,externalIds,abstract,url"
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(
        {"query": query, "limit": n, "fields": fields})
    key = read_key("semanticscholar-key.txt", ("S2_API_KEY", "SEMANTICSCHOLAR_API_KEY"))
    hdr = {"x-api-key": key} if key else None
    try:
        d = _json_get(url, timeout, headers=hdr)
    except urllib.error.HTTPError as exc:
        raise RuntimeError("Semantic Scholar HTTP %s" % exc.code) from None
    out = []
    for it in (d.get("data") or []):
        title = (it.get("title") or "").strip()
        link = it.get("url") or ""
        if not link:
            ext = it.get("externalIds") or {}
            if ext.get("DOI"):
                link = "https://doi.org/" + ext["DOI"]
            elif ext.get("ArXiv"):
                link = "https://arxiv.org/abs/" + ext["ArXiv"]
        if not title or not link:
            continue
        authors = ", ".join((a.get("name") or "") for a in (it.get("authors") or [])[:2]).strip(", ")
        cites = it.get("citationCount")
        sn = " · ".join(x for x in [it.get("venue") or "", str(it.get("year") or ""),
                                    ("цитирований %s" % cites) if cites is not None else "", authors] if x)
        date = it.get("publicationDate") or ((str(it["year"]) + "-01-01") if it.get("year") else "")
        out.append(make_item("semanticscholar", len(out) + 1, title, link, sn, date,
                             native_score=cites))
        if len(out) >= limit:
            break
    return out


def fetch_npm(query: str, timeout: float, limit: int) -> list[dict]:
    """npm registry search (JSON, без ключа)."""
    n = max(3, min(int(limit) * 2, 10))
    d = _json_get("https://registry.npmjs.org/-/v1/search?" + urllib.parse.urlencode({"text": query, "size": n}), timeout)
    out = []
    for it in (d.get("objects") or []):
        p = it.get("package") or {}
        name = p.get("name") or ""
        if not name:
            continue
        link = ((p.get("links") or {}).get("npm") or ("https://www.npmjs.com/package/" + name))
        ver = p.get("version") or ""
        sn = ("v%s · " % ver if ver else "") + (p.get("description") or "")
        sc = it.get("score") or {}
        np_score = sc.get("final") if isinstance(sc, dict) and sc.get("final") is not None else it.get("searchScore")
        out.append(make_item("npm", len(out) + 1, name, link, sn, p.get("date") or "",
                             native_score=np_score))
        if len(out) >= limit:
            break
    return out


def fetch_crates(query: str, timeout: float, limit: int) -> list[dict]:
    """crates.io API (JSON, без ключа)."""
    n = max(3, min(int(limit) * 2, 10))
    d = _json_get("https://crates.io/api/v1/crates?" + urllib.parse.urlencode({"q": query, "per_page": n}), timeout)
    out = []
    for c in (d.get("crates") or []):
        name = c.get("name") or ""
        if not name:
            continue
        sn = ("v%s · %s · загрузок %s" % (c.get("max_version") or "", c.get("description") or "", c.get("downloads") or 0)).strip(" ·")
        out.append(make_item("crates", len(out) + 1, name, "https://crates.io/crates/" + name, sn,
                             c.get("updated_at") or "", native_score=c.get("downloads")))
        if len(out) >= limit:
            break
    return out


def fetch_packagist(query: str, timeout: float, limit: int) -> list[dict]:
    """Packagist search (JSON, без ключа)."""
    d = _json_get("https://packagist.org/search.json?" + urllib.parse.urlencode({"q": query}), timeout)
    out = []
    for it in (d.get("results") or []):
        name = it.get("name") or ""
        if not name:
            continue
        sn = ((it.get("description") or "") + ((" · загрузок %s" % it["downloads"]) if it.get("downloads") else "")).strip(" ·")
        out.append(make_item("packagist", len(out) + 1, name, "https://packagist.org/packages/" + name, sn, "",
                             native_score=it.get("downloads")))
        if len(out) >= limit:
            break
    return out


def fetch_dockerhub(query: str, timeout: float, limit: int) -> list[dict]:
    """Docker Hub search API (JSON, без ключа)."""
    n = max(3, min(int(limit) * 2, 10))
    d = _json_get("https://hub.docker.com/v2/search/repositories/?" + urllib.parse.urlencode({"query": query, "page_size": n}), timeout)
    out = []
    for it in (d.get("results") or []):
        name = it.get("repo_name") or ""
        if not name:
            continue
        sn = "%s · ★ %s · pulls %s" % (it.get("short_description") or "", it.get("star_count") or 0, it.get("pull_count") or 0)
        dh_native = it.get("pull_count") if it.get("pull_count") is not None else it.get("star_count")
        out.append(make_item("dockerhub", len(out) + 1, name, "https://hub.docker.com/r/" + name, sn, "",
                             native_score=dh_native))
        if len(out) >= limit:
            break
    return out


def fetch_rutube(query: str, timeout: float, limit: int) -> list[dict]:
    """Rutube API (JSON, без ключа, из РФ): видео."""
    n = max(3, min(int(limit) * 2, 10))
    d = _json_get("https://rutube.ru/api/search/video/?" + urllib.parse.urlencode({"query": query, "limit": n}), timeout)
    out = []
    for it in (d.get("results") or []):
        link = it.get("video_url") or ""
        title = (it.get("title") or "").strip()
        if not link or not title:
            continue
        try:
            dur = int(it.get("duration") or 0)
        except Exception:
            dur = 0
        auth = ((it.get("author") or {}).get("name") or "")
        sn = ("Rutube · %s" % auth) + ((" · %d:%02d" % (dur // 60, dur % 60)) if dur else "")
        out.append(make_item("rutube", len(out) + 1, title, link, sn, it.get("created_ts") or ""))
        if len(out) >= limit:
            break
    return out


# ---------------- свой индекс (ownindex) и YouTube ----------------

def _own_fts_query(query: str) -> str:
    """Запрос к FTS5 ownindex: фразы в кавычках + слова с префиксами для словоформ."""
    phrases = re.findall(r'"([^"]+)"', query or "")
    rest = re.sub(r'"[^"]+"', " ", query or "")
    words = [w.lower() for w in re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", rest) if len(w) > 2]
    groups = []
    for ph in phrases:
        ph = " ".join(re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", ph.lower()))
        if ph:
            groups.append('"' + ph + '"')
    for w in words:
        vars_ = [w]
        if len(w) >= 6:
            vars_.append(w[:5] + "*")
        elif len(w) >= 4:
            vars_.append(w[:4] + "*")
        groups.append("(" + " OR ".join(dict.fromkeys(vars_)) + ")")
    return " AND ".join(groups)


def _own_lev(a: str, b: str) -> int:
    """Дамерау-Левенштейн (OSA): перестановка соседних букв тоже стоит 1."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    prev2 = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1] and prev2 is not None:
                v = min(v, prev2[j - 2] + 1)
            cur[j] = v
        prev2, prev = prev, cur
    return prev[lb]


def _own_spell_fix(con, query: str) -> dict:
    """Опечатки в запросе к ownindex: слова вне словаря spell_vocab → ближайшее (Левенштейн, df выше)."""
    try:
        if not con.execute("SELECT 1 FROM spell_vocab LIMIT 1").fetchone():
            return {}
    except sqlite3.OperationalError:
        return {}
    fixes = {}
    words = [w.lower() for w in re.findall(r"[0-9A-Za-zА-Яа-яЁё]{4,}", query or "")]
    for w in dict.fromkeys(words):
        try:
            if con.execute("SELECT 1 FROM spell_vocab WHERE term=?", (w,)).fetchone():
                continue
            mx = 1 if len(w) < 8 else 2
            cands = con.execute("SELECT term, df FROM spell_vocab WHERE len BETWEEN ? AND ?",
                                (len(w) - mx, len(w) + mx)).fetchall()
        except sqlite3.OperationalError:
            return {}
        best, best_d, best_df = None, mx + 1, -1
        for c in cands:
            d = _own_lev(w, c["term"])
            if d < best_d or (d == best_d and c["df"] > best_df):
                best, best_d, best_df = c["term"], d, c["df"]
        if best and best_d <= mx:
            fixes[w] = best
    return fixes


def _apply_spell_fix_text(query: str, fixes: dict) -> str:
    out = query or ""
    for w, fix in sorted(fixes.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(r"(?<![\w-])" + re.escape(w) + r"(?![\w-])", fix, out, flags=re.I)
    return out


def _own_embed_query(query: str, url: str, timeout: float = 10.0) -> list[float]:
    body = json.dumps({"texts": ["query: " + " ".join((query or "").split())]},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/embed", data=body,
                                 headers={"Content-Type": "application/json"})
    with NO_PROXY_OPENER.open(req, timeout=max(1.0, float(timeout))) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    vecs = data.get("vectors")
    if not isinstance(vecs, list) or not vecs:
        raise RuntimeError("плохой ответ сервиса эмбеддингов")
    return vecs[0]


def _own_cosine(a, b) -> float:
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


_OWN_BOILER_RX = re.compile(
    r"(?i)(?:skip to content|back to top|toggle navigation|made with furo|created using sphinx|"
    r"copyright\s*(?:©|\(c\))?[^.]{0,80}|©\s*[^.]{0,80}|powered by[^.]{0,60})")


def _own_snippet(text: str, query: str, max_chars: int = 240) -> str:
    orig = " ".join((text or "").split())
    if not orig:
        return ""
    t2 = " ".join(_OWN_BOILER_RX.sub(" ", orig).split()).strip(" ·|—-,.;:")
    text = t2 if len(t2) >= 12 else orig
    terms = [w.lower()[:4] for w in re.findall(r"[0-9A-Za-zА-Яа-яЁё]{3,}", query or "") if len(w) >= 3]
    best, best_hits = "", 0
    for s in re.split(r"(?<=[.!?…])\s+", text[:6000])[:40]:
        low = s.lower()
        hits = sum(1 for t in terms if t in low)
        if hits > best_hits:
            best, best_hits = s, hits
    return (best or text[:max_chars])[:max_chars]


def _own_hybrid_fuse(con, query: str, merged: list, and_n: int, timeout: float = 10.0, depth: int = 50):
    """Слить BM25-список (norm, row) с семантикой e5-small: адаптивная весовка
    (alpha 0.95 при >=8 строгих AND-совпадений, иначе 0.30); при ошибке — None (остаётся BM25).

    Семантика: max-косинус по чанкам chunk_vec (если есть; numpy-косинус, если numpy есть),
    иначе doc-векторы pages_vec (чистый Python).
    """
    url = read_key("embed-url.txt", ("METASEARCH_EMBED_URL", "OWNINDEX_EMBED_URL"))
    if not url:
        return None
    try:
        chunk_rows = []
        try:
            chunk_rows = con.execute(
                "SELECT p.id, p.url, p.title, p.host, p.fetched_at, p.lang, c.vec "
                "FROM chunk_vec c JOIN pages p ON p.id = c.page_id").fetchall()
        except sqlite3.OperationalError:
            chunk_rows = []
        if chunk_rows:
            qvec = _own_embed_query(query, url, timeout)
            best = {}
            if _np is not None:
                mat = _np.frombuffer(b"".join(r["vec"] for r in chunk_rows), dtype=_np.float32)
                mat = mat.reshape(len(chunk_rows), -1)
                qv = _np.asarray(qvec, dtype=_np.float32)
                denom = (_np.linalg.norm(mat, axis=1) + 1e-12) * (float(_np.linalg.norm(qv)) or 1.0)
                coss = (mat @ qv) / denom
                for r, cs in zip(chunk_rows, coss.tolist()):
                    u = r["url"]
                    if u not in best or cs > best[u][0]:
                        best[u] = (cs, r)
            else:
                for r in chunk_rows:
                    arr = array.array("f")
                    arr.frombytes(r["vec"])
                    cs = _own_cosine(qvec, arr)
                    u = r["url"]
                    if u not in best or cs > best[u][0]:
                        best[u] = (cs, r)
            sims = list(best.values())
        else:
            vec_rows = con.execute("SELECT p.url, p.title, p.host, p.fetched_at, p.lang, p.text, v.vec "
                                   "FROM pages_vec v JOIN pages p ON p.id = v.page_id").fetchall()
            if not vec_rows:
                return None
            qvec = _own_embed_query(query, url, timeout)
            sims = []
            for r in vec_rows:
                arr = array.array("f")
                arr.frombytes(r["vec"])
                sims.append((_own_cosine(qvec, arr), r))
    except Exception:  # noqa: BLE001
        return None
    sims.sort(key=lambda x: x[0], reverse=True)
    top = sims[:depth]
    cmax = top[0][0] if top else 0.0
    cmin = min((cs for cs, _ in top), default=0.0)
    rng = (cmax - cmin) or 1.0
    alpha = 0.95 if and_n >= 8 else 0.30
    rows_by_url, scores = {}, {}
    if merged:
        mx = max((s for s, _ in merged), default=1.0) or 1.0
        for s, r in merged:
            u = r["url"]
            if u in rows_by_url:
                continue
            rows_by_url[u] = r
            scores[u] = alpha * (s / mx)
    for cs, r in top:
        u = r["url"]
        scores[u] = scores.get(u, 0.0) + (1.0 - alpha) * ((cs - cmin) / rng)
        if u not in rows_by_url:
            txt = r["text"] if "text" in r.keys() else ""
            if not txt:
                tr = con.execute("SELECT text FROM pages WHERE id=?", (int(r["id"]),)).fetchone()
                txt = (tr["text"] if tr else "") or ""
            snip = _own_snippet(txt, query)
            rows_by_url[u] = {"url": u, "title": r["title"] or u, "host": r["host"],
                              "fetched_at": r["fetched_at"], "lang": r["lang"], "snip": snip,
                              "snip_long": " ".join(((r["title"] or "") + " " + txt[:600]).split())}
    out = [(sc, rows_by_url[u]) for u, sc in scores.items()]
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def fetch_own(query: str, timeout: float, limit: int, own_rerank: bool = False,
              own_hybrid: bool | None = None) -> list[dict]:
    """Свой индекс ownindex (SQLite FTS5): обойдённые страницы и YouTube-транскрипты.

    own_rerank=True (или env METASEARCH_OWN_RERANK=1): двухфазный поиск —
    BM25-пул кандидатов, затем cross-encoder переставляет top-10 (POST /rerank);
    при ошибке/таймауте остаётся BM25-порядок, лишние кандидаты отбрасываются.
    own_hybrid: гибрид BM25 + векторный косинус e5-small (сервис эмбеддингов :8790,
    pages_vec), адаптивные веса. По умолчанию ВКЛЮЧЁН, если в БД есть pages_vec;
    выключается own_hybrid=False или env METASEARCH_OWN_HYBRID=0.
    """
    db = own_db_path()
    if not db:
        raise RuntimeError("ownindex не настроен (ownindex-db.txt или METASEARCH_OWN_DB)")
    if not os.path.isfile(db):
        raise RuntimeError("БД ownindex не найдена: " + db)
    q = _own_fts_query(query)
    if not q:
        return []
    use_rerank = bool(own_rerank) or (os.environ.get("METASEARCH_OWN_RERANK") or "").strip().lower() in (
        "1", "true", "yes", "on")
    env_h = (os.environ.get("METASEARCH_OWN_HYBRID") or "").strip().lower()
    if env_h:
        use_hybrid = env_h in ("1", "true", "yes", "on")
    elif own_hybrid is not None:
        use_hybrid = bool(own_hybrid)
    else:
        use_hybrid = True  # по умолчанию включён (если векторов в БД нет — fuse вернёт None)
    depth = 10
    want = max(limit, depth) if use_rerank else limit
    con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    sql = ("SELECT p.url, p.title, p.host, p.fetched_at, bm25(pages_fts, 10.0, 1.0) AS rank, "
           "snippet(pages_fts, 1, '«', '»', '…', 24) AS snip, "
           "snippet(pages_fts, 1, '', '', '…', 64) AS snip_long "
           "FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid "
           "WHERE pages_fts MATCH :q ORDER BY rank LIMIT :lim")
    def _run_own(qq):
        try:
            return con.execute(sql, dict(q=qq, lim=max(limit * 4, 20))).fetchall()
        except sqlite3.OperationalError:
            return []

    or_q = " OR ".join(g.strip("()") for g in q.split(" AND "))
    try:
        # в режиме реранка фаза 1 широкая: OR-пул (AND-совпадения BM25 всё равно держит сверху)
        native_and = list(_run_own(or_q if use_rerank else q))
        extra = []
        if re.search(r"[А-Яа-яёЁ]", query or ""):
            # русский запрос: строгий русский поиск + англ. ключи Qwen (кэш query_cache.json);
            # англ. часть — OR по ключам: BM25 сам поднимает документы, где совпало больше слов
            kws = translate_query_keywords_own(query)
            if kws:
                q2 = " OR ".join(g.strip("()") for g in _own_fts_query(" ".join(kws)).split(" AND "))
                extra = list(_run_own(q2))
        merged = []
        if native_and or extra:
            # bm25 из разных запросов несравним — нормируем каждую часть на её максимум
            for weight, part in ((1.0, native_and), (0.95, extra)):
                if not part:
                    continue
                mx = max(-float(r["rank"]) for r in part) or 1.0
                for r in part:
                    merged.append((weight * (-float(r["rank"])) / mx, r))
            merged.sort(key=lambda x: x[0], reverse=True)
        spell_fix = {}
        if not merged:
            # сначала второй проход по исправленным опечаткам (строгий запрос), и только потом OR
            spell_fix = _own_spell_fix(con, query)
            if spell_fix:
                qf = _own_fts_query(_apply_spell_fix_text(query, spell_fix))
                if qf:
                    orf = " OR ".join(g.strip("()") for g in qf.split(" AND "))
                    rows2 = list(_run_own(orf if use_rerank else qf))
                    if not rows2 and not use_rerank:
                        rows2 = list(_run_own(orf))
                    mx = max((-float(r["rank"]) for r in rows2), default=1.0) or 1.0
                    merged = [((-float(r["rank"])) / mx, r) for r in rows2]
                    if not rows2:
                        spell_fix = {}
        if not merged:
            fb = list(_run_own(or_q))
            mx = max((-float(r["rank"]) for r in fb), default=1.0) or 1.0
            merged = [((-float(r["rank"])) / mx, r) for r in fb]
            spell_fix = {}
        if use_hybrid and query:
            try:
                and_n = len(_run_own(q))
            except Exception:  # noqa: BLE001
                and_n = 0
            fused = _own_hybrid_fuse(con, query, merged, and_n,
                                     timeout=min(max(float(timeout), 1.0), 10.0))
            if fused is not None:
                merged = fused
                spell_fix = {}
    finally:
        con.close()
    now = time.time()
    scored = []
    for norm, r in merged:
        age = max(0.0, (now - (r["fetched_at"] or now)) / 86400.0)
        fresh = 1.15 if age <= 14 else (1.05 if age <= 90 else 1.0)
        date = time.strftime("%Y-%m-%d", time.localtime(r["fetched_at"] or now))
        scored.append((norm * fresh, date, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    seen_urls = set()
    for score, date, r in scored:
        if r["url"] in seen_urls:
            continue
        seen_urls.add(r["url"])
        sn = " ".join((r["snip"] or "").split())
        it = make_item("own", len(out) + 1, r["title"] or r["url"], r["url"], sn, date)
        if spell_fix:
            it["spell_fix"] = spell_fix
        if use_rerank:
            it["rerank_text"] = " ".join(((r["title"] or "") + " " + (r["snip_long"] or "")).split())
        out.append(it)
        if len(out) >= want:
            break
    if use_rerank and len(out) > 1:
        rerank_results(query, out, depth=min(depth, len(out)),
                       timeout=min(max(float(timeout), 0.5), 4.0), url=rerank_url())
    for it in out:
        it.pop("rerank_text", None)
    return out[:limit]


YT_DLP_DEFAULT = os.path.join(
    os.path.expanduser("~"),
    r"AppData\Local\Microsoft\WinGet\Packages\yt-dlp.yt-dlp_Microsoft.Winget.Source_8wekyb3d8bbwe\yt-dlp.exe")


def yt_proxy() -> str:
    return (os.environ.get("METASEARCH_YT_PROXY") or "http://127.0.0.1:7890").strip()


def _proxy_reachable(proxy_url: str, timeout: float = 0.6) -> bool:
    try:
        p = urllib.parse.urlsplit(proxy_url)
        with socket.create_connection((p.hostname or "127.0.0.1", p.port or 7890), timeout=timeout):
            return True
    except OSError:
        return False


def _yt_views(n) -> str:
    try:
        v = int(n)
    except Exception:
        return ""
    if v >= 1000000:
        return "%.1f млн просмотров" % (v / 1000000.0)
    if v >= 1000:
        return "%.1f тыс. просмотров" % (v / 1000.0)
    return "%d просмотров" % v


def fetch_youtube(query: str, timeout: float, limit: int) -> list[dict]:
    """YouTube через yt-dlp (ytsearch): из РФ нужен прокси TorIP 7890; скоринг свежесть/просмотры/лайки."""
    yt = (os.environ.get("METASEARCH_YT_DLP") or YT_DLP_DEFAULT).strip()
    if not os.path.isfile(yt):
        raise RuntimeError("yt-dlp не найден: " + yt)
    proxy = yt_proxy()
    if not _proxy_reachable(proxy):
        raise RuntimeError("прокси %s закрыт (TorIP не запущен)" % proxy)
    n = max(3, min(int(limit) * 2, 15))
    fmt = "%(id)s\t%(title)s\t%(channel)s\t%(view_count)s\t%(like_count)s\t%(duration)s\t%(upload_date)s"
    args = [yt, "--proxy", proxy, "--flat-playlist", "--playlist-end", str(n), "--ignore-errors",
            "--no-warnings", "--print", fmt, "ytsearch%d:%s" % (n, query)]
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=max(float(timeout), 8.0))
    except subprocess.TimeoutExpired:
        raise RuntimeError("YouTube таймаут")
    now = time.time()
    scored = []
    for line in (r.stdout or "").splitlines():
        p = line.split("\t")
        if len(p) < 7:
            continue
        vid, title, channel, views, likes, dur, date = p[:7]
        if not vid or not title:
            continue
        try:
            views_i = int(views)
        except Exception:
            views_i = 0
        try:
            likes_i = int(likes)
        except Exception:
            likes_i = 0
        d_iso = iso_date(date)
        age = None
        if d_iso:
            try:
                age = max(0.0, (now - time.mktime(time.strptime(d_iso, "%Y-%m-%d"))) / 86400.0)
            except Exception:
                age = None
        fresh = max(0.0, 1.0 - age / 400.0) if age is not None else 0.5
        reach = (math.log10(views_i + 10) / 6.0) if views_i else 0.0
        love = min(1.0, (likes_i / views_i) * 40.0) if views_i and likes_i else 0.0
        score = fresh * 0.45 + reach * 0.35 + love * 0.20
        try:
            dur_s = int(float(dur))
        except Exception:
            dur_s = 0
        dur_txt = "%d:%02d" % (dur_s // 60, dur_s % 60) if dur_s else "?"
        sn = "YouTube · %s · %s · %s" % (channel or "?", dur_txt, _yt_views(views_i))
        scored.append((score, make_item("youtube", 0, title,
                                        "https://www.youtube.com/watch?v=" + vid, sn, d_iso)))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for i, (score, it) in enumerate(scored[:limit], 1):
        it["rank"] = i
        out.append(it)
    return out


ENGINE_FETCH = {
    "tavily": fetch_tavily,
    "ddg": fetch_ddg,
    "bing": fetch_bing,
    "searx": fetch_searx,
    "firecrawl": fetch_firecrawl,
    "mwmbl": fetch_mwmbl,
    "bingnews": fetch_bingnews,
    "rustxng": fetch_rustxng,
    "github": fetch_github,
    "hf": fetch_hf,
    "hn": fetch_hn,
    "wikipedia": fetch_wikipedia,
    "stackexchange": fetch_stackexchange,
    "own": fetch_own,
    "youtube": fetch_youtube,
    "openalex": fetch_openalex,
    "crossref": fetch_crossref,
    "arxiv": fetch_arxiv,
    "europepmc": fetch_europepmc,
    "doaj": fetch_doaj,
    "internetarchive": fetch_internetarchive,
    "openlibrary": fetch_openlibrary,
    "githubcode": fetch_githubcode,
    "grepapp": fetch_grepapp,
    "npm": fetch_npm,
    "crates": fetch_crates,
    "packagist": fetch_packagist,
    "dockerhub": fetch_dockerhub,
    "rutube": fetch_rutube,
    "pubmed": fetch_pubmed,
    "semanticscholar": fetch_semanticscholar,
}


def _call_engine_fetch(fn, query: str, timeout: float, limit: int, days: int = 0,
                       lang: str = "", intent: str = "", topic: str = "", own_rerank: bool = False,
                       own_hybrid: bool | None = None):
    """Вызвать адаптер с days=/lang=/intent=/topic=/own_rerank=/own_hybrid=, если он их принимает (3-арг fakes — без них)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {}
    if "days" in params:
        kwargs["days"] = days
    if "lang" in params and lang:
        kwargs["lang"] = lang
    if "intent" in params and intent:
        kwargs["intent"] = intent
    if "topic" in params and topic:
        kwargs["topic"] = topic
    if "own_rerank" in params and own_rerank:
        kwargs["own_rerank"] = True
    if "own_hybrid" in params and own_hybrid is not None:
        kwargs["own_hybrid"] = bool(own_hybrid)
    if kwargs:
        return fn(query, timeout, limit, **kwargs)
    return fn(query, timeout, limit)


# ---------------- merge / rank ----------------

_AMP_PRINT_RX = re.compile(r"/(amp|print)/?$", re.I)


def canonical_url(url: str) -> str:
    """Ключ дедупликации: https, хост без www/m./mobile./amp., без якоря, utm и AMP/print-хвостов."""
    try:
        p = urllib.parse.urlsplit(url.strip())
        host = p.netloc.lower()
        if "@" in host:
            host = host.rsplit("@", 1)[1]
        if host.endswith(":80") or host.endswith(":443"):
            host = host.rsplit(":", 1)[0]
        for pref in ("www.", "m.", "mobile.", "amp."):
            if host.startswith(pref) and host.count(".") >= 2:
                host = host[len(pref):]
                break
        drop = {"gclid", "fbclid", "yclid", "mc_cid", "mc_eid", "ref", "ref_src",
                "msclkid", "gbraid", "wbraid", "twclid", "igshid", "amp"}
        q = []
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
            lk = k.lower()
            if lk.startswith("utm_") or lk in drop:
                continue
            q.append((k, v))
        q.sort()
        path = p.path.rstrip("/") or "/"
        while _AMP_PRINT_RX.search(path):
            path = _AMP_PRINT_RX.sub("", path) or "/"
        return urllib.parse.urlunsplit(("https", host, path, urllib.parse.urlencode(q), ""))
    except Exception:
        return url.strip()


def _title_shingles(text: str, n: int = 4) -> set:
    s = re.sub(r"[^0-9a-zа-яё]+", "", (text or "").lower())
    if len(s) < n:
        return set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def title_dice(a: str, b: str) -> float:
    """Сходство заголовков по Dice на 4-граммах символов (0..1); короткие — 0."""
    if len(re.sub(r"\W+", "", a or "")) < NEAR_DUP_MIN_TITLE:
        return 0.0
    sa, sb = _title_shingles(a), _title_shingles(b)
    if not sa or not sb:
        return 0.0
    return 2.0 * len(sa & sb) / (len(sa) + len(sb))


def _cluster_of(engine: str) -> str:
    if engine.startswith("sx:"):
        engine = engine[3:]  # sx:duckduckgo -> duckduckgo (тот же движок, не отдельный голос)
    return SOURCE_CLUSTERS.get(engine, engine)


def _cluster_weight(cluster: str) -> float:
    return float(SOURCE_WEIGHTS.get(cluster, 1.0))


def _absorb(dst: dict, it: dict) -> None:
    """Слить сырой результат it в запись dst (движки, ранги, кластеры, дата/сниппет)."""
    if not dst["title"] and it["title"]:
        dst["title"] = it["title"]
    if not dst["snippet"] and it["snippet"]:
        dst["snippet"] = it["snippet"]
    if not dst["date"] and it["date"]:
        dst["date"] = it["date"]
    eng = it["engine"]
    if eng not in dst["engines"]:
        dst["engines"].append(eng)
    dst["ranks"][eng] = it["rank"]
    cl = _cluster_of(eng)
    old = dst["clusters"].get(cl)
    if old is None or it["rank"] < old:
        dst["clusters"][cl] = it["rank"]
    ns = it.get("native_score")
    if ns is not None and cl not in dst["native_scores"]:
        dst["native_scores"][cl] = ns


def _new_bucket(it: dict) -> dict:
    return {
        "url": it["url"], "title": it["title"], "snippet": it["snippet"],
        "date": it["date"], "engines": [], "ranks": {}, "clusters": {},
        "native_scores": {}, "merged_urls": [],
    }


def native_cluster_stats(items: list[dict]) -> dict:
    """По каждому кластеру: (μ, σ) native_score; неотрицательные счётчики — через log1p
    (иначе один выброс — 100k звёзд против 10 — обнуляет DBSF для остальных)."""
    raw: dict[str, list[float]] = {}
    for it in items:
        x = it.get("native_score")
        if x is None:
            continue
        try:
            x = float(x)
        except (TypeError, ValueError):
            continue
        cl = _cluster_of(it["engine"])
        raw.setdefault(cl, []).append(x)
    stats: dict[str, tuple | None] = {}
    for cl, vals in raw.items():
        if len(vals) < 2:
            stats[cl] = None  # не с чем сравнивать — нейтрально (0.5)
            continue
        vv = [math.log1p(v) if v >= 0 else v for v in vals]
        mu = sum(vv) / len(vv)
        var = sum((v - mu) ** 2 for v in vv) / len(vv)
        stats[cl] = (mu, math.sqrt(var))
    return stats


def _dbsf_norm(x: float, stat) -> float:
    """DBSF-нормировка (как Distribution-Based Score Fusion у Qdrant): (x - (μ-3σ)) / 6σ, клип [0,1]."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return 0.0
    if not stat:
        return 0.5
    mu, sd = stat
    if sd <= 0:
        return 0.5
    v = math.log1p(x) if x >= 0 else x
    lo, hi = mu - 3.0 * sd, mu + 3.0 * sd
    return max(0.0, min(1.0, (v - lo) / (hi - lo)))


def merge_results(items: list[dict], k: int = 60, native_alpha: float | None = None) -> list[dict]:
    """Слияние по canonical URL + near-дубли, взвешенный RRF по кластерам источников.

    score_rrf = Σ вес_кластера / (k + лучший_ранг_кластера);
    consensus_mult = 1 + CONSENSUS_ALPHA * (n - 1) / n для n независимых кластеров;
    DBSF-бонус (для источников с native_score): + native_alpha * среднее DBSF-нормировок;
    score = score_rrf * consensus_mult + score_native.
    native_alpha=None → NATIVE_ALPHA_DEFAULT, 0 → чистый RRF.
    """
    alpha = NATIVE_ALPHA_DEFAULT if native_alpha is None else max(0.0, float(native_alpha))
    merged: dict[str, dict] = {}
    for it in sorted(items, key=lambda x: (ENGINE_ORDER.get(x["engine"], 99), x["rank"])):
        if is_junk_url(it.get("url")):
            continue
        key = canonical_url(it["url"])
        cur = merged.get(key)
        if cur is None:
            cur = _new_bucket(it)
            merged[key] = cur
        _absorb(cur, it)

    # near-дубли по заголовку: в пределах хоста — Dice >= 0.90, между хостами — >= 0.97
    base = list(merged.values())
    out: list[dict] = []
    for cur in base:
        target = None
        host = host_of(cur["url"])
        for rep in out:
            d = title_dice(cur["title"], rep["title"])
            if d <= 0:
                continue
            same_host = host == host_of(rep["url"])
            if d >= (NEAR_DUP_DICE if same_host else NEAR_DUP_DICE_CROSS):
                target = rep
                break
        if target is None:
            cur["merged_urls"] = []
            out.append(cur)
            continue
        for eng, rk in cur["ranks"].items():
            if eng not in target["engines"]:
                target["engines"].append(eng)
            target["ranks"].setdefault(eng, rk)
            cl = _cluster_of(eng)
            if cl not in target["clusters"] or rk < target["clusters"][cl]:
                target["clusters"][cl] = rk
        for cl, sc in cur["native_scores"].items():
            target["native_scores"].setdefault(cl, sc)
        if cur["url"] not in target["merged_urls"] and cur["url"] != target["url"]:
            target["merged_urls"].append(cur["url"])
        if len(cur["title"] or "") > len(target["title"] or ""):
            target["title"] = cur["title"]
        if len(cur["snippet"] or "") > len(target["snippet"] or ""):
            target["snippet"] = cur["snippet"]
        if not target["date"] and cur["date"]:
            target["date"] = cur["date"]

    results = out
    stats = native_cluster_stats(items) if alpha else {}
    for r in results:
        r["engines"].sort(key=lambda e: ENGINE_ORDER.get(e, 99))
        r["source"] = "+".join(r["engines"])
        base_score = sum(_cluster_weight(cl) / (k + rk) for cl, rk in r["clusters"].items())
        n = len(r["clusters"])
        mult = 1.0 + CONSENSUS_ALPHA * (n - 1) / n if n > 1 else 1.0
        native_norm = 0.0
        if alpha and r.get("native_scores"):
            vals = [_dbsf_norm(sc, stats.get(cl)) for cl, sc in r["native_scores"].items()]
            if vals:
                native_norm = sum(vals) / len(vals)
        native_add = alpha * native_norm
        r["score_rrf"] = round(base_score, 5)
        r["consensus"] = n
        r["consensus_mult"] = round(mult, 4)
        r["native_norm"] = round(native_norm, 4)
        r["score_native"] = round(native_add, 5)
        r["score"] = round(base_score * mult + native_add, 5)
        r["cluster_names"] = sorted(r["clusters"])
        if not r.get("merged_urls"):
            r["merged_urls"] = []
    results.sort(key=lambda r: (-r["score"], ENGINE_ORDER.get(r["engines"][0], 99),
                                len(r["title"])))
    return results


def host_of(url: str) -> str:
    try:
        host = urllib.parse.urlsplit(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def diversity_cap(results: list[dict], max_per_host: int = MAX_PER_HOST_DEFAULT) -> list[dict]:
    """Не больше max_per_host результатов на хост (кроме github/hf/hn); лишние — вниз."""
    if not max_per_host or max_per_host <= 0:
        return results
    kept, overflow, counts = [], [], {}
    for r in results:
        if any(e in SPECIALIZED_ENGINES for e in r.get("engines", [])):
            kept.append(r)
            continue
        host = host_of(r["url"])
        if counts.get(host, 0) < max_per_host:
            counts[host] = counts.get(host, 0) + 1
            kept.append(r)
        else:
            r["diversity_moved"] = True
            overflow.append(r)
    return kept + overflow


def authority_multiplier(host: str) -> float:
    """Множитель доверия домену: docs./developer./learn. и известные первоисточники выше, форумы ниже."""
    h = (host or "").strip().lower()
    if not h:
        return 1.0
    if AUTHORITY_BOOST_RX.match(h):
        return 1.0 + AUTHORITY_BOOST
    if AUTHORITY_FORUM_RX.search(h):
        return 1.0 + AUTHORITY_FORUM
    if AUTHORITY_TRUSTED_RX.search(h):
        return 1.0 + AUTHORITY_TRUSTED
    return 1.0


def apply_authority(results: list[dict]) -> list[dict]:
    """Authority-приор: score *= множитель домена, затем пересортировка (как merge_results)."""
    for r in results:
        m = authority_multiplier(host_of(r["url"]))
        if m != 1.0:
            r["score_pre_authority"] = r["score"]
            r["authority_multiplier"] = round(m, 4)
            r["score"] = round(r["score"] * m, 5)
    results.sort(key=lambda r: (-r["score"], ENGINE_ORDER.get((r.get("engines") or [""])[0], 99),
                                len(r.get("title") or "")))
    return results


def score_breakdown(r: dict) -> dict:
    """Разбивка score для --explain."""
    return {
        "rrf": r.get("score_rrf"),
        "consensus": r.get("consensus"),
        "consensus_mult": r.get("consensus_mult"),
        "native": r.get("score_native", 0.0),
        "native_norm": r.get("native_norm", 0.0),
        "topic_mult": r.get("topic_multiplier", 1.0),
        "authority_mult": r.get("authority_multiplier", 1.0),
        "freshness_mult": r.get("freshness_multiplier", 1.0),
        "final": r.get("score"),
    }


# ---------------- кулдауны источников (как suspended_times у SearXNG) ----------------

COOLDOWN_BASE = {"captcha": 86400, "rate_limit": 3600, "blocked": 3600,
                 "timeout": 300, "network": 180, "other": 300}
COOLDOWN_MAX = 1296000  # 15 суток (Cloudflare CAPTCHA у SearXNG)
_ERROR_CLASS_RX = (
    ("captcha", re.compile(r"капч|captcha|cloudflare", re.I)),
    ("rate_limit", re.compile(r"\b429\b|too many requests|слишком много запросов|rate.?limit", re.I)),
    ("blocked", re.compile(r"\b403\b|forbidden|blocked|антибот|\b202\b|доступ запрещ", re.I)),
    ("timeout", re.compile(r"таймаут|timed out|timeout", re.I)),
    ("network", re.compile(r"прокси|proxy|refused|недоступ|unreach|connection|dns|ssl|10061|not connected", re.I)),
)


def error_class(msg: str) -> str:
    text = str(msg or "")
    for name, rx in _ERROR_CLASS_RX:
        if rx.search(text):
            return name
    return "other"


def source_state_path() -> str:
    return os.environ.get("METASEARCH_STATE_PATH") or os.path.join(
        os.path.expanduser("~"), ".config", "metasearch", "source_state.json")


def load_source_state(path: str | None = None) -> dict:
    path = path or source_state_path()
    try:
        with io.open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"engines": {}}
        data.setdefault("engines", {})
        return data
    except Exception:
        return {"engines": {}}


def save_source_state(state: dict, path: str | None = None) -> None:
    path = path or source_state_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def cooldown_remaining(state: dict, engine: str, now: float | None = None) -> int:
    ent = ((state or {}).get("engines") or {}).get(engine) or {}
    try:
        until = float(ent.get("cooldown_until") or 0)
    except Exception:
        until = 0.0
    rem = int(until - (time.time() if now is None else now))
    return rem if rem > 0 else 0


def record_engine_error(state: dict, engine: str, msg: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    engines = state.setdefault("engines", {})
    ent = engines.setdefault(engine, {})
    cls = error_class(msg)
    fails = int(ent.get("failures") or 0) + 1
    wait = min(COOLDOWN_MAX, COOLDOWN_BASE.get(cls, 300) * (2 ** min(fails - 1, 3)))
    ent.update({
        "failures": fails,
        "class": cls,
        "error": str(msg or "")[:160],
        "cooldown_until": int(now + wait),
        "last_error_ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
    })
    return ent


def record_engine_ok(state: dict, engine: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    engines = state.setdefault("engines", {})
    engines[engine] = {
        "failures": 0, "class": "", "error": "", "cooldown_until": 0,
        "last_ok": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
    }


def translate_query_keywords(query: str, timeout: float = 4.0) -> list[str]:
    """Перевод русского вопроса в 3–5 английских ключей через локальную Qwen (кэш в query_cache.json)."""
    if not re.search(r"[А-Яа-яЁё]", query or ""):
        return []
    cache_path = os.path.join(CONFIG_DIRS[1] if len(CONFIG_DIRS) > 1 else CONFIG_DIRS[0], "query_cache.json")
    cache = {}
    try:
        if os.path.isfile(cache_path):
            cache = json.loads(io.open(cache_path, encoding="utf-8").read())
    except Exception:
        cache = {}
    key = re.sub(r"\s+", " ", query.strip().lower())[:160]
    if key in cache and isinstance(cache[key], list):
        return cache[key]
    url = os.environ.get("METASEARCH_QWEN_URL", "http://192.168.88.50:8080/v1/chat/completions")
    sys_p = ("Переведи поисковый запрос на английский для поиска репозиториев, моделей и статей. "
             "Верни ТОЛЬКО 3–5 английских ключевых слов через пробел, без пояснений и кавычек.")
    body = json.dumps({"model": os.environ.get("METASEARCH_QWEN_MODEL", "qwen3-8b"),
                       "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": query}],
                       "temperature": 0.0, "max_tokens": 40,
                       "chat_template_kwargs": {"enable_thinking": False}}, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        txt = (data["choices"][0]["message"].get("content") or "").strip()
        out = []
        for t in re.findall(r"[A-Za-z][A-Za-z0-9.+#-]{1,}", txt):
            tl = t.lower()
            if tl in STOPWORDS or len(tl) < 2 or tl in out:
                continue
            out.append(tl)
        out = out[:5]
        if out:
            cache[key] = out
            try:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                tmp = cache_path + ".tmp"
                io.open(tmp, "w", encoding="utf-8").write(json.dumps(cache, ensure_ascii=False))
                os.replace(tmp, cache_path)
            except Exception:
                pass
            return out
    except Exception:
        pass
    return []


def translate_query_keywords_own(query: str, timeout: float = 4.0) -> list[str]:
    """Перевод русского запроса в 2–4 англ. ключа для своего индекса (кэш own_query_cache.json)."""
    if not re.search(r"[А-Яа-яЁё]", query or ""):
        return []
    cache_path = os.path.join(CONFIG_DIRS[1] if len(CONFIG_DIRS) > 1 else CONFIG_DIRS[0], "own_query_cache.json")
    cache = {}
    try:
        if os.path.isfile(cache_path):
            with io.open(cache_path, encoding="utf-8") as fh:
                cache = json.loads(fh.read())
    except Exception:
        cache = {}
    key = re.sub(r"\s+", " ", query.strip().lower())[:160]
    if key in cache and isinstance(cache[key], list):
        return cache[key]
    url = _qwen_url()
    sys_p = ("Переведи поисковый запрос на английский для поиска по технической документации. "
             "Верни ТОЛЬКО 2–4 английских ключевых слова через пробел, без пояснений и кавычек. "
             "Названия продуктов и технические термины оставляй как есть. Не добавляй слов, которых нет в запросе.")
    body = json.dumps({"model": os.environ.get("METASEARCH_QWEN_MODEL", "qwen3-8b"),
                       "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": query}],
                       "temperature": 0.0, "max_tokens": 40,
                       "chat_template_kwargs": {"enable_thinking": False}}, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        txt = (data["choices"][0]["message"].get("content") or "").strip()
        out = []
        for t in re.findall(r"[A-Za-z][A-Za-z0-9.+#-]{1,}", txt):
            tl = t.lower()
            if tl in STOPWORDS or len(tl) < 2 or tl in out:
                continue
            out.append(tl)
        out = out[:5]
        if out:
            cache[key] = out
            try:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                tmp = cache_path + ".tmp"
                with io.open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(cache, ensure_ascii=False))
                os.replace(tmp, cache_path)
            except Exception:
                pass
            return out
    except Exception:
        pass
    return []


# ---------------- Qwen: понимание запроса и короткий ответ (локальная Qwen3-8B) ----------------

QWEN_INTENTS = ("news", "question", "comparison", "local", "general")


def _qwen_url() -> str:
    return os.environ.get("METASEARCH_QWEN_URL", "http://192.168.88.50:8080/v1/chat/completions")


def qwen_chat(system: str, user: str, timeout: float = 8.0, max_tokens: int = 200) -> str:
    """Один запрос к локальной Qwen3-8B (llama.cpp, OpenAI-совместимый /v1/chat/completions)."""
    body = json.dumps({
        "model": os.environ.get("METASEARCH_QWEN_MODEL", "qwen3-8b"),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.0, "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(_qwen_url(), data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    choices = data.get("choices") or []
    if not choices:
        return ""
    return ((choices[0].get("message") or {}).get("content") or "").strip()


def qwen_cache_path() -> str:
    return os.environ.get("METASEARCH_QWEN_CACHE") or os.path.join(
        os.path.expanduser("~"), ".config", "metasearch", "qwen_understand.json")


def _parse_qwen_json(txt: str) -> dict | None:
    """Разобрать JSON-ответ Qwen о понимании запроса; None при мусоре."""
    if not txt:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt.strip(), flags=re.S).strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    intent = str(obj.get("intent") or "general").strip().lower()
    if intent not in QWEN_INTENTS:
        intent = "general"

    def _strlist(v):
        if isinstance(v, str):
            v = re.split(r"[,;\n]+", v)
        if not isinstance(v, list):
            return []
        out = []
        for x in v:
            t = str(x).strip()[:80]
            if t and t not in out:
                out.append(t)
        return out[:5]

    return {
        "intent": intent,
        "corrected": str(obj.get("corrected") or "").strip()[:200],
        "entities": _strlist(obj.get("entities")),
        "synonyms": _strlist(obj.get("synonyms")),
        "en_query": str(obj.get("en_query") or "").strip()[:200],
    }


QWEN_UNDERSTAND_SYSTEM = (
    "Ты — модуль понимания поискового запроса. По запросу верни ТОЛЬКО JSON без пояснений и markdown: "
    '{"intent": "news|question|comparison|local|general", "corrected": "исправленный запрос (опечатки/регистр) '
    'или исходный", "entities": ["сущности: продукт, модель, человек, город"], '
    '"synonyms": ["2-4 синонима или расширения для поиска"], '
    '"en_query": "короткий английский перевод запроса для GitHub/HF/HN"}. '
    "Значения intent: question — запрос спрашивает что/что такое/как/какой/какие/где/кто/почему/зачем/сколько "
    "или заканчивается знаком вопроса; news — новости, релиз, обновление, запуск, сегодня, свежее; "
    "comparison — сравнение, «или», vs, лучше, альтернатива, аналоги, топ; "
    "local — рядом, поблизости, адрес, метро, отзывы, кафе, магазин; "
    "general — только всё остальное."
)


def qwen_understand(query: str, timeout: float | None = None, use_cache: bool = True) -> dict | None:
    """Qwen: интент, исправленный запрос, сущности, синонимы, английский вариант. Кэш JSON; None при ошибке."""
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        return None
    path = qwen_cache_path()
    cache = {}
    if use_cache:
        try:
            with io.open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cache = data
        except Exception:
            cache = {}
        ent = cache.get(q.lower()[:200])
        if isinstance(ent, dict) and ent.get("intent") in QWEN_INTENTS:
            return dict(ent)
    tmo = float(timeout if timeout is not None else (os.environ.get("METASEARCH_QWEN_TIMEOUT", "8") or 8))
    try:
        txt = qwen_chat(QWEN_UNDERSTAND_SYSTEM, q, timeout=tmo, max_tokens=220)
    except Exception:
        return None
    res = _parse_qwen_json(txt)
    if not res:
        return None
    if not res["corrected"]:
        res["corrected"] = q
    res["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    cache[q.lower()[:200]] = res
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass
    return dict(res)


QWEN_ANSWER_SYSTEM = (
    "Ответь на вопрос кратко (1–2 предложениями), опираясь ТОЛЬКО на фрагменты ниже. "
    "Не придумывай факты; если фрагменты не отвечают — напиши «В найденном ответа нет». Верни только текст ответа."
)


def qwen_answer(query: str, results: list[dict], timeout: float | None = None,
                max_results: int = 4) -> str | None:
    """Короткий ответ Qwen по сниппетам топ-результатов (fallback: None)."""
    parts = []
    for i, r in enumerate(results[:max_results], 1):
        sn = re.sub(r"\s+", " ", r.get("snippet") or "").strip()
        if not sn:
            continue
        parts.append(f"[{i}] {r.get('title') or ''}: {sn[:300]}")
    if not parts:
        return None
    tmo = float(timeout if timeout is not None else (os.environ.get("METASEARCH_QWEN_TIMEOUT", "8") or 8))
    try:
        txt = qwen_chat(QWEN_ANSWER_SYSTEM, "Вопрос: " + query + "\n\nФрагменты:\n" + "\n".join(parts),
                        timeout=tmo, max_tokens=160)
    except Exception:
        return None
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:500] or None


def english_query_keywords(query: str, maxn: int = 3) -> list[str]:
    """Ключи для GitHub/HF/HN: PREFERRED_KW из запроса, иначе перевод русского вопроса локальной Qwen."""
    kws = query_keywords(query, maxn)
    if any(t.lower() in PREFERRED_KW for t in kws):
        return kws
    tr = translate_query_keywords(query)
    if tr:
        out = []
        for t in tr:
            if t not in out:
                out.append(t)
        return out[:maxn]
    return kws


def query_terms(query: str) -> list[str]:
    """Термины запроса для проверки релевантности веб-результатов (грубый стемминг)."""
    raw = re.findall(r"[A-Za-z0-9][A-Za-z0-9.+_-]{2,}|[А-Яа-яЁё]{4,}", query or "")
    out = []
    seen = set()
    for t in raw:
        tl = t.lower()
        if tl in STOPWORDS or tl in seen:
            continue
        if re.match(r"^20\d\d$", tl):
            continue  # год не отличительный термин (ловит случайные страницы)
        seen.add(tl)
        if re.match(r"[А-Яа-яЁё]", tl) and len(tl) >= 5:
            tl = tl[:4]
        out.append(tl)
    return out[:8]


# ---------------- шаг 2: мини-DSL операторов, intent, свежесть, пассажи, bangs ----------------

BANGS = {
    "w": "web", "web": "web",
    "gh": "github", "github": "github",
    "hf": "hf", "hn": "hn",
    "sx": "searx", "searx": "searx",
    "ddg": "ddg", "bing": "bing",
    "tx": "tavily", "tavily": "tavily",
    "rx": "rustxng", "rustxng": "rustxng",
    "wiki": "wikipedia", "wikipedia": "wikipedia",
    "so": "stackexchange", "stackexchange": "stackexchange",
    "own": "own", "yt": "youtube", "youtube": "youtube",
    "acad": "academic", "academic": "academic", "arch": "archive", "archive": "archive",
    "code": "code", "pkg": "packages", "packages": "packages", "rt": "rutube", "rutube": "rutube",
    "pm": "pubmed", "pubmed": "pubmed", "s2": "semanticscholar", "semanticscholar": "semanticscholar",
}


def parse_bang(query: str) -> tuple[str | None, str]:
    """!bang в начале запроса: ('github', 'остаток') или (None, исходный запрос)."""
    m = re.match(r"^\s*!([A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?$", query or "", re.S)
    if not m:
        return None, query
    name = m.group(1).lower()
    if name not in BANGS:
        return None, query
    return BANGS[name], (m.group(2) or "").strip()


def _norm_dsl_date(val: str) -> str:
    val = (val or "").strip().strip("\"'")
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", val)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", val)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", val)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return ""


def parse_query_dsl(query: str) -> tuple[str, dict]:
    """Мини-DSL: site:, -site:, filetype:, intitle:, inurl:, after:/before:/date:.

    Возвращает (очищенный запрос без операторов, фильтры). Кавычки и минус-слова
    остаются в запросе для движков.
    """
    filters = {"site": [], "exclude_site": [], "filetype": [], "intitle": [],
               "inurl": [], "after": "", "before": "", "lang": ""}
    tokens = re.findall(r'"[^"]*"|\S+', query or "")
    rest = []
    for tok in tokens:
        if tok.startswith('"'):
            rest.append(tok)
            continue
        m = re.match(r"^(-?)(site|filetype|intitle|inurl|after|before|date|lang):(.+)$", tok, re.I)
        if not m:
            rest.append(tok)
            continue
        neg, op, val = m.group(1), m.group(2).lower(), m.group(3).strip().strip("\"'")
        if op == "site":
            (filters["exclude_site"] if neg else filters["site"]).append(val.lower().lstrip("."))
            continue
        if neg:
            rest.append(tok)
            continue
        if op == "filetype":
            filters["filetype"].append(val.lower().lstrip("."))
            continue
        if op in ("intitle", "inurl"):
            filters[op].append(val.lower())
            continue
        if op == "lang":
            filters["lang"] = re.split(r"[-_]", val.lower())[0]
            continue
        if op == "after":
            d = _norm_dsl_date(val)
            if d:
                filters["after"] = d
                continue
        if op == "before":
            d = _norm_dsl_date(val)
            if d:
                filters["before"] = d
                continue
        if op == "date":
            mm = re.match(r"^(>=|<=|>|<|=)?(.+)$", val)
            cmp_, raw = (mm.group(1) or "="), mm.group(2) if mm else val
            d = _norm_dsl_date(raw)
            if d:
                if cmp_ in (">", ">="):
                    filters["after"] = d
                elif cmp_ in ("<", "<="):
                    filters["before"] = d
                else:
                    filters["after"] = d
                    filters["before"] = d
                continue
        rest.append(tok)
    clean = re.sub(r"\s+", " ", " ".join(rest)).strip()
    return clean or (query or "").strip(), filters


def filters_active(filters: dict | None) -> bool:
    f = filters or {}
    return any(bool(f.get(k)) for k in ("site", "exclude_site", "filetype", "intitle", "inurl",
                                        "after", "before", "lang"))


def apply_dsl_filters(results: list[dict], filters: dict) -> tuple[list[dict], int]:
    """Пост-фильтры по операторам запроса. Даты: строго для датированных, без даты остаются."""
    if not filters_active(filters):
        return results, 0
    sites = [s for s in filters.get("site") or [] if s]
    excl = [s for s in filters.get("exclude_site") or [] if s]
    ftypes = ["." + f for f in (filters.get("filetype") or []) if f]
    intitle = [t for t in (filters.get("intitle") or []) if t]
    inurl = [t for t in (filters.get("inurl") or []) if t]
    after, before = filters.get("after") or "", filters.get("before") or ""
    kept, dropped = [], 0
    for r in results:
        host = host_of(r["url"])
        try:
            path = urllib.parse.urlsplit(r["url"]).path.lower()
        except Exception:
            path = ""
        if sites and not any(host == s or host.endswith("." + s) for s in sites):
            dropped += 1
            continue
        if excl and any(host == s or host.endswith("." + s) for s in excl):
            dropped += 1
            continue
        if ftypes and not any(path.endswith(ft) for ft in ftypes):
            dropped += 1
            continue
        title_low = (r.get("title") or "").lower()
        if intitle and not all(t in title_low for t in intitle):
            dropped += 1
            continue
        url_low = r["url"].lower()
        if inurl and not all(t in url_low for t in inurl):
            dropped += 1
            continue
        d = r.get("date") or ""
        if d and after and d < after:
            dropped += 1
            continue
        if d and before and d > before:
            dropped += 1
            continue
        kept.append(r)
    return kept, dropped


QUESTION_RX = re.compile(
    r"^\s*(что|как|какой|какая|какое|какие|куда|откуда|где|кто|почему|зачем|сколько|чем|можно ли|есть ли|"
    r"what|how|which|where|who|why|when|is|are|does|do|can|could)\b|\?\s*$", re.I)
NEWS_RX = re.compile(
    r"\b(новост\w*|news|релиз\w*|release[sd]?|changelog|обновлен\w*|update[sd]?|launch\w*|"
    r"анонс\w*|запуст\w*|выпуст\w*|сегодня|вчера|свеж\w*|latest|today|yesterday)\b", re.I)
COMPARE_RX = re.compile(
    r"\b(или|vs\.?|против|сравн\w*|лучше|альтернатив\w*|аналоги|compare|alternative[s]?|best|топ)\b", re.I)
LOCAL_RX = re.compile(
    r"\b(рядом|поблизости|near me|nearby|адрес|метро|время работы|отзывы|кафе|ресторан\w*|магазин\w*|аптек\w*)\b", re.I)


def detect_intent(query: str, filters: dict | None = None, days: int = 0) -> dict:
    """Эвристики интента без LLM: news / question / comparison / local / general."""
    q = query or ""
    f = filters or {}
    if NEWS_RX.search(q) or f.get("after") or f.get("before") or (days and days > 0):
        return {"primary": "news", "freshness_boost": 0.25}
    if QUESTION_RX.search(q):
        return {"primary": "question", "freshness_boost": 0.0}
    if COMPARE_RX.search(q):
        return {"primary": "comparison", "freshness_boost": 0.0}
    if LOCAL_RX.search(q):
        return {"primary": "local", "freshness_boost": 0.0}
    return {"primary": "general", "freshness_boost": 0.0}


FRESH_BOOST = 0.25
FRESH_WINDOW_DAYS = 7


def freshness_boost(results: list[dict], today=None, boost: float = FRESH_BOOST,
                    window_days: int = FRESH_WINDOW_DAYS) -> list[dict]:
    """Буст свежести только для датированных результатов (до 3 дней — ×1.25, до 7 — ×1.125)."""
    from datetime import date
    if today is None:
        today = date.today()
    for r in results:
        d = r.get("date") or ""
        if not d:
            continue
        try:
            dt = date.fromisoformat(d[:10])
        except Exception:
            continue
        age = (today - dt).days
        if age < 0:
            age = 0
        if age <= 3:
            mult = 1.0 + boost
        elif age <= window_days:
            mult = 1.0 + boost / 2.0
        else:
            continue
        r["freshness_multiplier"] = round(mult, 4)
        r["score"] = round(r["score"] * mult, 5)
    results.sort(key=lambda r: (-r["score"], ENGINE_ORDER.get(r["engines"][0], 99), len(r["title"])))
    return results


_SENT_SPLIT_RX = re.compile(r"(?<=[.!?…])\s+(?=[A-ZА-ЯЁ0-9«\"(])")


def _clean_markdown(text: str) -> str:
    """Убрать markdown-разметку/ссылки/HTML из текста страницы перед выбором пассажа."""
    t = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text or "")
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[#*`>|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT_RX.split(re.sub(r"\s+", " ", text or "").strip()) if s.strip()]


def pick_passage(text: str, query: str, max_chars: int = 320) -> str:
    """Выбрать предложение/пассаж сниппета с максимальным совпадением терминов запроса."""
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return ""
    terms = query_terms(query)
    sents = split_sentences(text)
    if not terms or len(sents) <= 1:
        return text[:max_chars]
    best_i, best_hits, best_val = 0, 0, -1e9
    for i, s in enumerate(sents):
        low = s.lower()
        hits = sum(1 for t in terms if t in low)
        val = hits * 10.0 - i * 0.5 - len(s) * 0.0005
        if val > best_val:
            best_i, best_hits, best_val = i, hits, val
    if best_hits == 0:
        return text[:max_chars]
    out = sents[best_i]
    if best_i + 1 < len(sents) and len(out) + 1 + len(sents[best_i + 1]) <= max_chars:
        nxt = sents[best_i + 1]
        if any(t in nxt.lower() for t in terms):
            out = out + " " + nxt
    if len(out) > max_chars:
        out = out[:max_chars - 1].rstrip() + "…"
    return out


def build_featured_answer(results: list[dict], query: str) -> dict | None:
    """Фичед-ответ из согласия топ-3–5 сниппетов (без LLM): лучшее предложение + источники."""
    terms = query_terms(query)
    if not terms or not results:
        return None
    need = min(2, len(terms))
    cands = []
    for idx, r in enumerate(results[:5]):
        for s in split_sentences(_clean_markdown(r.get("snippet") or "")):
            low = s.lower()
            hits = sum(1 for t in terms if t in low)
            if hits >= need:
                cands.append((hits, -idx, s.strip(), r["url"]))
    if not cands:
        return None
    cands.sort(key=lambda x: (-x[0], -x[1]))
    best_hits = cands[0][0]
    top = [c for c in cands if c[0] >= best_hits - 0 and c[3]]
    seen_urls, srcs = set(), []
    for c in top:
        if c[3] not in seen_urls:
            seen_urls.add(c[3])
            srcs.append(c[3])
    text = cands[0][2][:400]
    return {
        "text": text,
        "hits": best_hits,
        "terms": terms,
        "sources": srcs[:5],
        "confidence": "consensus" if len(srcs) >= 2 else "single",
    }


def apply_topic(results: list[dict], topic: str, query: str = "") -> tuple[list[dict], int]:
    """Тематический фильтр + проверка релевантности запросу + бонус к рангу.

    Веб-результаты без единого термина запроса в заголовке/сниппете отбрасываются:
    иначе широкие слова темы («сайт», «модель») пропускают мусор (форумы, страницы-заглушки).
    Возвращает (оставленные результаты с пересчитанным score, число отброшенных).
    """
    preset = TOPIC_ANY if topic in ("any", "raw") else TOPICS[topic]
    rx = re.compile(preset["keywords"], re.I) if preset.get("keywords") else None
    domains = tuple(preset.get("domains") or ())
    terms = query_terms(query)
    kept, dropped = [], 0
    for r in results:
        host = host_of(r["url"])
        pref_domain = any(host == d or host.endswith("." + d) for d in domains)
        text = " ".join((r.get("title") or "", r.get("snippet") or ""))
        tail = text.lower()
        hit = bool(rx.search(text)) if rx else True
        if terms:
            t_hits = sum(1 for t in terms if t in tail)
            qhit = t_hits >= (1 if len(terms) == 1 else 2)
        else:
            qhit = True
        # github/hf/hn сами ищут по словам запроса; веб-результатам
        # предпочтительного домена тематическое совпадение всё равно нужно.
        query_engine = any(e in ("github", "hf", "hn", "own", "youtube", "openalex", "crossref", "arxiv",
                                 "europepmc", "doaj", "internetarchive", "openlibrary", "githubcode",
                                 "grepapp", "npm", "crates", "packagist", "dockerhub", "rutube",
                                 "pubmed", "semanticscholar")
                           for e in r["engines"])
        if rx and not hit and not (pref_domain and query_engine):
            dropped += 1
            continue
        if not query_engine and not qhit:
            dropped += 1
            continue
        bonus = 1.0 + (0.35 if pref_domain else 0.0) + (0.15 if hit else 0.0)
        r["score_pre_topic"] = r["score"]
        r["topic_multiplier"] = round(bonus, 4)
        r["score"] = round(r["score"] * bonus, 5)
        r["topic_hit"] = hit
        r["query_hit"] = qhit
        r["preferred_domain"] = pref_domain
        kept.append(r)
    kept.sort(key=lambda r: (-r["score"], ENGINE_ORDER.get(r["engines"][0], 99), len(r["title"])))
    return kept, dropped


def parse_sources(value: str | None) -> list[str]:
    """Разобрать --source в список движков (группы web/searx/rustxng/github/hf/hn)."""
    names = [x.strip().lower() for x in re.split(r"[, ]+", value or "") if x.strip()]
    if not names:
        names = ["web"]
        if searx_url():
            names.append("searx")
        names += ["github", "hf", "hn"]
        if rustxng_url():
            names.append("rustxng")
        names += ["wikipedia", "stackexchange"]
        if own_db_path():
            names.append("own")
    engines: list[str] = []
    for n in names:
        if n in SOURCE_GROUPS:
            for e in SOURCE_GROUPS[n]:
                if e not in engines:
                    engines.append(e)
        elif n in ENGINE_FETCH:
            if n not in engines:
                engines.append(n)
        else:
            raise ValueError(n)
    return engines


# ---------------- rerank (HTTP-сервис на сервере) ----------------

RERANK_DEPTH_DEFAULT = 20
RERANK_TIMEOUT_DEFAULT = 10.0
# A/B 25.12 на 28 своих запросах: реранк по тексту top-10 страниц (trafilatura)
# не лучше реранка по сниппетам (nDCG@10 0,879 против 0,901) и втрое медленнее,
# поэтому по умолчанию текст не берём; включить: --rerank-text-depth 10.
RERANK_TEXT_DEPTH_DEFAULT = 0


def rerank_url() -> str:
    """URL сервиса реранка: env METASEARCH_RERANK_URL/RERANK_URL или файл rerank-url.txt."""
    for name in ("METASEARCH_RERANK_URL", "RERANK_URL"):
        v = (os.environ.get(name) or "").strip()
        if v:
            return v.rstrip("/")
    for d in CONFIG_DIRS:
        p = os.path.join(d, "rerank-url.txt")
        try:
            if os.path.isfile(p):
                v = io.open(p, encoding="utf-8").read().strip()
                if v:
                    return v.rstrip("/")
        except Exception:
            pass
    return ""


def rerank_results(query: str, results: list[dict], depth: int = RERANK_DEPTH_DEFAULT,
                   timeout: float = RERANK_TIMEOUT_DEFAULT, url: str | None = None,
                   text_depth: int | None = None) -> dict:
    """Переставить top-depth результатов по оценке cross-encoder (POST /rerank).

    Для top-text_depth (по умолчанию 0 — только сниппеты; 10 включает текст
    страниц через trafilatura на сервере) передаётся url: сервер достаёт текст
    страницы и оценивает по нему, остальные — по title+snippet.
    При любой ошибке, таймауте или плохом ответе порядок не меняется — откат на RRF.
    Возвращает info-словарь для отчёта (ok/error/depth/ms).
    """
    url = (rerank_url() if url is None else url).strip()
    if not url:
        return {"ok": False, "error": "URL реранка не задан"}
    pool = results[:max(1, min(int(depth), len(results)))]
    if len(pool) < 2:
        return {"ok": False, "error": "меньше двух кандидатов", "depth": len(pool)}
    if text_depth is None:
        try:
            text_depth = int(os.environ.get("METASEARCH_RERANK_TEXT_DEPTH", str(RERANK_TEXT_DEPTH_DEFAULT)))
        except ValueError:
            text_depth = RERANK_TEXT_DEPTH_DEFAULT
    docs = []
    for i, r in enumerate(pool):
        d = {"title": r.get("title") or "",
             "snippet": r.get("rerank_text") or r.get("snippet") or ""}
        if i < max(0, text_depth) and r.get("url"):
            d["url"] = r["url"]
        docs.append(d)
    body = json.dumps({"query": query, "docs": docs}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/rerank", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with NO_PROXY_OPENER.open(req, timeout=max(0.2, float(timeout))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        low = msg.lower()
        if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in low:
            msg = "таймаут"
        elif "refused" in low or "10061" in msg or "не установлено" in low or "not connected" in low:
            msg = "сервер недоступен"
        return {"ok": False, "error": msg[:160], "url": url, "depth": len(pool)}
    scores = data.get("scores") if isinstance(data, dict) else None
    if not isinstance(scores, list) or len(scores) != len(pool):
        return {"ok": False, "error": "плохой ответ сервера", "url": url, "depth": len(pool)}
    try:
        vals = [float(x) for x in scores]
    except Exception:
        return {"ok": False, "error": "нечисловые оценки", "url": url, "depth": len(pool)}
    order = sorted(range(len(pool)), key=lambda i: (-vals[i], i))
    reordered = []
    for idx in order:
        item = pool[idx]
        item["rerank_score"] = round(vals[idx], 4)
        reordered.append(item)
    results[:len(pool)] = reordered
    info = {"ok": True, "model": data.get("model"), "depth": len(pool),
            "ms": int((time.time() - t0) * 1000), "server_ms": data.get("ms"), "url": url}
    if isinstance(data.get("fetched"), int):
        info["fetched"] = data["fetched"]
        info["text_depth"] = min(max(0, text_depth), len(pool))
    if isinstance(data.get("total_ms"), int):
        info["server_total_ms"] = data["total_ms"]
    return info


FEEDBACK_VERDICTS = ("useful", "partial", "junk")


def usage_log_path() -> str:
    return os.environ.get("METASEARCH_USAGE_LOG") or os.path.join(
        os.path.expanduser("~"), ".config", "metasearch", "usage.jsonl")


def record_feedback(url: str, verdict: str, query: str = "", note: str = "",
                    source: str = "", via: str = "cli", path: str | None = None) -> dict:
    """Добавить запись в журнал полезности ссылок (append-only JSONL)."""
    verdict = (verdict or "").strip().lower()
    if verdict not in FEEDBACK_VERDICTS:
        raise ValueError("verdict must be useful|partial|junk")
    url = (url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("url must be http(s)")
    path = path or usage_log_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "verdict": verdict,
        "url": url,
        "canonical": canonical_url(url),
        "domain": host_of(url),
        "query": (query or "").strip()[:300],
        "note": (note or "").strip()[:300],
        "source": (source or "").strip()[:40],
        "via": via,
    }
    with io.open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def load_feedback(path: str | None = None) -> list[dict]:
    path = path or usage_log_path()
    out: list[dict] = []
    try:
        with io.open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except Exception:
                    continue
    except FileNotFoundError:
        return []
    return out


def feedback_stats(entries: list[dict] | None = None, path: str | None = None) -> dict:
    """Сводка журнала: по доменам, источникам и вердиктам."""
    if entries is None:
        entries = load_feedback(path)
    def blank():
        return {v: 0 for v in FEEDBACK_VERDICTS} | {"total": 0}
    by_domain: dict[str, dict] = {}
    by_source: dict[str, dict] = {}
    by_verdict = {v: 0 for v in FEEDBACK_VERDICTS}
    for e in entries:
        v = e.get("verdict")
        if v not in FEEDBACK_VERDICTS:
            continue
        dom = e.get("domain") or host_of(e.get("url") or "") or "?"
        src = e.get("source") or "?"
        by_verdict[v] += 1
        for bucket, key in ((by_domain, dom), (by_source, src)):
            b = bucket.setdefault(key, blank())
            b[v] += 1
            b["total"] += 1
    return {"total": sum(by_verdict.values()), "by_verdict": by_verdict,
            "by_domain": by_domain, "by_source": by_source}


def print_feedback_stats(entries: list[dict] | None = None, path: str | None = None) -> None:
    st = feedback_stats(entries, path)
    print(f"Журнал полезности ссылок: {st['total']} записей "
          f"(полезно {st['by_verdict']['useful']}, частично {st['by_verdict']['partial']}, "
          f"мусор {st['by_verdict']['junk']}) · {path or usage_log_path()}")
    if not st["total"]:
        print("Пусто. Отметить: metasearch.py \"<запрос>\" --mark <URL> --verdict useful|partial|junk [--note ...]")
        return
    print("\nПо доменам (полезных/всего):")
    for dom, c in sorted(st["by_domain"].items(), key=lambda kv: (-kv[1]["total"], kv[0]))[:25]:
        print(f"  {dom:28} всего {c['total']:2} · полезно {c['useful']:2} · "
              f"частично {c['partial']:2} · мусор {c['junk']:2}")
    print("\nПо источникам:")
    for src, c in sorted(st["by_source"].items(), key=lambda kv: (-kv[1]["total"], kv[0]))[:15]:
        print(f"  {src:12} всего {c['total']:2} · полезно {c['useful']:2} · "
              f"частично {c['partial']:2} · мусор {c['junk']:2}")


def search(query: str, sources: str | None = None, limit: int = 15,
           days: int = 0, timeout: float = 12.0, topic: str = "ai",
           rerank: bool | None = None, rerank_depth: int = RERANK_DEPTH_DEFAULT,
           rerank_timeout: float = RERANK_TIMEOUT_DEFAULT,
           rerank_text_depth: int | None = None,
           own_rerank: bool = False, own_hybrid: bool | None = None, native_alpha: float | None = None,
           staged: bool = True, authority: bool = False,
           max_per_host: int = MAX_PER_HOST_DEFAULT,
           cooldown: bool = True, explain: bool = False,
           tavily_extract: int = 0, fetch_text: int = 0, qwen: bool = False) -> dict:
    t0 = time.time()
    raw_query = query
    bang_name, bang_rest = parse_bang(raw_query)
    query_work = (bang_rest if bang_name else raw_query) or raw_query
    query, filters = parse_query_dsl(query_work)
    if not query:
        query = query_work
    if bang_name and sources is None:
        sources = BANGS[bang_name]
    intent = detect_intent(query, filters, days)
    intent["source"] = "heuristic"
    qinfo = None
    if qwen:
        qinfo = qwen_understand(query)
        if qinfo:
            corrected = (qinfo.get("corrected") or "").strip()
            if corrected and corrected != query:
                query = corrected
                intent = detect_intent(query, filters, days)
            qi = qinfo.get("intent") or "general"
            src = "qwen"
            if qi == "general" and intent["primary"] != "general":
                qi = intent["primary"]  # Qwen не распознал интент — оставляем эвристику
                src = "qwen+heuristic"
            intent = {"primary": qi, "freshness_boost": 0.25 if qi == "news" else 0.0, "source": src}
    lang = filters.get("lang") or ""
    engines = parse_sources(sources)
    if topic not in TOPICS and topic not in ("any", "raw"):
        raise ValueError("topic:" + topic)
    engine_limit = max(limit, 8) * 2
    fetched: list[dict] = []
    info: dict[str, dict] = {}

    state = load_source_state() if cooldown else {"engines": {}}
    now = time.time()
    skipped: dict[str, int] = {}
    if cooldown:
        for e in engines:
            rem = cooldown_remaining(state, e, now)
            if rem > 0:
                skipped[e] = rem
    active = [e for e in engines if e not in skipped]
    for e in engines:
        if e in skipped:
            ent = (state.get("engines") or {}).get(e) or {}
            info[e] = {"n": 0, "error": f"пропущен: кулдаун {skipped[e]} с ({ent.get('class') or '?'})",
                       "cooldown": skipped[e], "skipped": True,
                       "error_class": ent.get("class") or ""}

    def run_engines(names: list[str], wait_timeout: float) -> None:
        if not names:
            return
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(names)))
        try:
            futs = {pool.submit(_call_engine_fetch, ENGINE_FETCH[e], query, timeout, engine_limit,
                                days, lang, intent.get("primary", ""), topic, own_rerank,
                                own_hybrid): e for e in names}
            done, pending = concurrent.futures.wait(futs, timeout=wait_timeout)
            for f in done:
                e = futs[f]
                try:
                    res = f.result() or []
                    fetched.extend(res)
                    info[e] = {"n": len(res), "error": None}
                    if cooldown:
                        record_engine_ok(state, e)
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    if "timed out" in msg.lower():
                        msg = "таймаут"
                    cls = error_class(msg)
                    info[e] = {"n": 0, "error": msg[:160], "error_class": cls}
                    if cooldown:
                        record_engine_error(state, e, msg)
            for f in pending:
                e = futs[f]
                info[e] = {"n": 0, "error": "таймаут", "error_class": "timeout"}
                if cooldown:
                    record_engine_error(state, e, "таймаут")
                f.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    if active:
        slow = [e for e in active if e in SLOW_ENGINES]
        fast = [e for e in active if e not in SLOW_ENGINES]
        if staged and fast and slow:
            run_engines(fast, timeout + 1.0)
            if len(fetched) >= limit:
                for e in slow:
                    info[e] = {"n": 0, "staged": True, "skipped": True,
                               "error": "пропущен: staged (быстрые источники дали %d >= limit %d)" % (
                                   len(fetched), limit)}
            else:
                remaining = max(1.0, (t0 + timeout + 1.0) - time.time())
                run_engines(slow, remaining)
        else:
            run_engines(active, timeout + 1.0)
    if cooldown:
        save_source_state(state)

    cutoff = None
    if days and days > 0:
        cutoff = time.time() - days * 86400
    results = merge_results(fetched, native_alpha=native_alpha)
    if cutoff is not None:
        kept = []
        for r in results:
            if r["date"]:
                try:
                    dt = time.mktime(time.strptime(r["date"], "%Y-%m-%d"))
                except Exception:
                    kept.append(r)
                    continue
                if dt < cutoff:
                    continue
            kept.append(r)
        results = kept
    if filters_active(filters):
        results, dropped_dsl = apply_dsl_filters(results, filters)
    else:
        dropped_dsl = 0
    results, dropped = apply_topic(results, topic, query)
    if authority:
        results = apply_authority(results)
    if intent["primary"] == "news":
        results = freshness_boost(results)
    results = diversity_cap(results, max_per_host)
    rurl = rerank_url()
    # Реранк по умолчанию выключен (25.12: на живой выдаче портил порядок); включается явно --rerank / rerank=True.
    use_rerank = bool(rerank) if rerank is not None else False
    if use_rerank:
        rerank_info = rerank_results(query, results, depth=rerank_depth,
                                     timeout=rerank_timeout, url=rurl,
                                     text_depth=rerank_text_depth)
    else:
        rerank_info = {"ok": False, "error": "выключен (по умолчанию; включить --rerank)"} if rurl else None
    results = results[:limit]
    for i, r in enumerate(results, 1):
        r["rank"] = i
        if r.get("snippet"):
            ps = pick_passage(r["snippet"], query)
            if ps != r["snippet"]:
                r["snippet"] = ps
                r["snippet_passage"] = True
        if explain:
            r["breakdown"] = score_breakdown(r)
    ptex = None
    if fetch_text and fetch_text > 0 and results:
        from_cache = fetched_n = failed = 0
        for r in results[:fetch_text]:
            try:
                txt, src = fetch_page_text(r["url"], timeout=max(3.0, min(float(timeout), 12.0)))
                r["snippet"] = pick_passage(_clean_markdown(txt), query, max_chars=400)
                r["snippet_from_page"] = src
                r["snippet_extracted"] = "cache" if src == "cache" else "firecrawl"
                if src == "cache":
                    from_cache += 1
                else:
                    fetched_n += 1
            except Exception:
                failed += 1
        ptex = {"ok": True, "requested": min(fetch_text, len(results)), "from_cache": from_cache,
                "fetched": fetched_n, "failed": failed}
    tex = None
    if tavily_extract and tavily_extract > 0 and results and info.get("tavily") and not info["tavily"].get("error"):
        urls = [r["url"] for r in results[:tavily_extract]]
        extracted, todo, cached_n = {}, [], 0
        for u in urls:
            c = cache_get_page(u)
            if c:
                extracted[u] = c
                cached_n += 1
            else:
                todo.append(u)
        try:
            fresh = tavily_extract_urls(todo, query, timeout=max(3.0, min(float(timeout), 12.0))) if todo else {}
            for u, t in fresh.items():
                extracted[u] = t
                cache_put_page(u, t, source="tavily")
            n_ex = 0
            for r in results:
                txt = extracted.get(r["url"])
                if txt:
                    r["snippet"] = pick_passage(_clean_markdown(txt), query, max_chars=400)
                    r["snippet_extracted"] = "tavily" if r["url"] in fresh else "cache"
                    n_ex += 1
            tex = {"ok": True, "requested": len(urls), "fetched": n_ex,
                   "from_cache": cached_n, "extracted": len(fresh)}
        except Exception as exc:  # noqa: BLE001
            tex = {"ok": False, "error": str(exc)[:160]}
    elif tavily_extract and tavily_extract > 0:
        tex = {"ok": False, "error": "Tavily недоступна (нет результата/ошибка источника)"}
    featured = build_featured_answer(results, query) if intent["primary"] == "question" else None
    qans = qwen_answer(query, results) if (qwen and results and intent["primary"] == "question") else None
    return {
        "query": query,
        "raw_query": raw_query,
        "bang": bang_name,
        "filters": filters,
        "intent": intent,
        "qwen": qinfo,
        "qwen_answer": qans,
        "topic": topic,
        "topic_title": (TOPIC_ANY if topic in ("any", "raw") else TOPICS[topic])["title"],
        "elapsed_sec": round(time.time() - t0, 2),
        "engines": info,
        "unresponsive": [
            {"engine": e, "error": st["error"], "skipped": bool(st.get("skipped")),
             "error_class": st.get("error_class") or error_class(st["error"])}
            for e, st in info.items() if st.get("error")
        ],
        "filtered_out": dropped,
        "dsl_filtered_out": dropped_dsl,
        "max_per_host": max_per_host,
        "cooldown": bool(cooldown),
        "explain": bool(explain),
        "rerank": rerank_info,
        "featured_answer": featured,
        "page_text": ptex,
        "tavily_extract": tex,
        "count": len(results),
        "results": results,
    }


def print_table(report: dict) -> None:
    print(f"Запрос: {report['query']}")
    if report.get("raw_query") and report.get("raw_query") != report.get("query"):
        print(f"Исходный запрос: {report['raw_query']}")
    if report.get("bang"):
        print(f"Bang: !{report['bang']}")
    if filters_active(report.get("filters")):
        f = report.get("filters") or {}
        bits = []
        for k, label in (("site", "site"), ("exclude_site", "-site"), ("filetype", "filetype"),
                         ("intitle", "intitle"), ("inurl", "inurl"), ("after", "after"),
                         ("before", "before"), ("lang", "lang")):
            v = f.get(k)
            if v:
                bits.append(f"{label}={','.join(v) if isinstance(v, list) else v}")
        print("Операторы: " + ", ".join(bits))
    it = report.get("intent") or {}
    if it.get("primary") and (it["primary"] != "general" or it.get("source") == "qwen"):
        extra = " (буст свежести)" if it["primary"] == "news" else ""
        src = ", qwen" if it.get("source") == "qwen" else ""
        print(f"Интент: {it['primary']}{extra}{src}")
    qr = report.get("qwen")
    if qr:
        bits = []
        if qr.get("corrected") and qr.get("corrected") != report.get("raw_query"):
            bits.append(f"запрос «{qr['corrected']}»")
        if qr.get("entities"):
            bits.append("сущности: " + ", ".join(qr["entities"]))
        if qr.get("synonyms"):
            bits.append("синонимы: " + ", ".join(qr["synonyms"]))
        print("Qwen: " + "; ".join(bits or ["интент " + str(qr.get("intent"))]))
    print(f"Тема: {report['topic_title']}")
    parts = []
    for e, st in report["engines"].items():
        if st["error"]:
            parts.append(f"{e}: {st['error']}")
        else:
            parts.append(f"{e}: {st['n']}")
    print(f"Источники: {', '.join(parts)} · {report['elapsed_sec']} с · "
          f"найдено {report['count']} (отсеяно темой: {report['filtered_out']})")
    skipped = [f"{e} {st.get('cooldown')} с" for e, st in report["engines"].items()
               if st.get("skipped") and st.get("cooldown")]
    if skipped:
        print("Кулдаун (пропущены): " + ", ".join(skipped))
    rr = report.get("rerank")
    if rr:
        if rr.get("ok"):
            print(f"Реранк: top-{rr['depth']} за {rr['ms']} мс "
                  f"(модель {os.path.basename(str(rr.get('model') or '?'))}, сервер {rr.get('server_ms')} мс)")
        elif rr.get("error"):
            print(f"Реранк: {rr['error']} — порядок RRF")
    pt = report.get("page_text")
    if pt:
        print(f"Текст страниц: скачано {pt.get('fetched', 0)}, из кэша {pt.get('from_cache', 0)}, "
              f"ошибок {pt.get('failed', 0)} (из {pt.get('requested', 0)})")
    te = report.get("tavily_extract")
    if te:
        if te.get("ok"):
            extra = (f", из кэша {te.get('from_cache')}" if te.get("from_cache") else "")
            print(f"Tavily extract: {te.get('fetched')}/{te.get('requested')} URL{extra} (текст заменяет сниппет)")
        elif te.get("error"):
            print(f"Tavily extract: {te['error']}")
    fa = report.get("featured_answer")
    if fa:
        label = "консенсус" if fa.get("confidence") == "consensus" else "один источник"
        print(f"Ответ ({label}, {len(fa.get('sources') or [])} ист.): {fa['text']}")
    qa = report.get("qwen_answer")
    if qa:
        print(f"Qwen-ответ: {qa}")
    print()
    if not report["results"]:
        print("Ничего не найдено.")
        return
    for r in report["results"]:
        print(f"{r['rank']:2}. [{r['score']:.4f}] {r['source']}"
              + (f"  {r['date']}" if r.get("date") else ""))
        if report.get("explain") and r.get("breakdown"):
            b = r["breakdown"]
            fresh = (f" · свежесть ×{b.get('freshness_mult')}"
                     if b.get("freshness_mult", 1.0) != 1.0 else "")
            print(f"    score: rrf={b.get('rrf')} · консенсус ×{b.get('consensus_mult')} "
                  f"({b.get('consensus')} класт.) · тема ×{b.get('topic_mult')}{fresh} → {b.get('final')}")
        print(f"    {r['title']}")
        print(f"    {r['url']}")
        if r.get("snippet"):
            print(f"    {r['snippet']}")
        print()


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    p = argparse.ArgumentParser(
        prog="metasearch",
        description="Единый метапоиск по интернету: web (Tavily/DDG/Bing/Firecrawl/Mwmbl/BingNews), SearXNG, RustXNG, "
                    "GitHub, HF, HN, Wikipedia, StackExchange, свой индекс own (SQLite FTS5), YouTube, "
                    "академия (OpenAlex/Crossref/arXiv/Europe PMC/DOAJ), код/пакеты (GitHub code/grep.app/npm/crates/Packagist/"
                    "Docker Hub), архив (Internet Archive/Open Library), Rutube; журнал полезности ссылок.",
        epilog=(
            "Операторы запроса: site: -site: filetype: intitle: inurl: after: before: date:> lang:; "
            "bangs: !gh !hf !hn !sx !ddg !bing !tx !rx !wiki !so !own !yt !acad !arch !code !pkg !rt !w; "
            "группы --source: academic (академия), archive, code, packages, rutube, own, youtube.\n"
            "Переменные окружения:\n"
            "  METASEARCH_TAVILY_DEPTH=basic|fast|ultra-fast|advanced; METASEARCH_TAVILY_EXCLUDE=домены (через запятую)\n"
            "  METASEARCH_FIRECRAWL_CATEGORIES=research,pdf,developer,gov; METASEARCH_FIRECRAWL_EXCLUDE=домены\n"
            "  METASEARCH_RUSTXNG_ENGINES=mwmbl,wikipedia,github (+ METASEARCH_RUSTXNG_STRICT=0 снять strict_engines); "
            "METASEARCH_RUSTXNG_EXPLAIN=1 — score_breakdown в ответе\n"
            "  METASEARCH_WIKI_WHAT=text|title|nearmatch; METASEARCH_WIKI_SORT="
            "relevance|last_edit|create_timestamp|incoming_links|title_natural\n"
            "  METASEARCH_SCRAPE_INCLUDE_TAGS=article,main; METASEARCH_SCRAPE_EXCLUDE_TAGS=nav,footer "
            "(Firecrawl /v2/scrape для --fetch-text)\n"
            "  METASEARCH_OWN_DB=путь к ownindex.sqlite3 (свой индекс; по умолчанию ownindex-db.txt или рядом ownindex/); "
            "METASEARCH_YT_PROXY=http://127.0.0.1:7890 (TorIP, иначе youtube пропущен); METASEARCH_YT_DLP=путь к yt-dlp.exe\n"
            "Особенности движков: DDG — POST html.duckduckgo.com; Bing RSS не понимает операторов (чистим их); "
            "BingNews RSS — без чистки, setlang=ru; Yandex идёт через SearXNG (language ru-RU/en-US); "
            "Tavily — только через VPN-прокси 127.0.0.1:7890; Wikipedia понимает операторы CirrusSearch "
            "(intitle:, incategory:, insource:, hastemplate:, morelike:)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("query", nargs="*", help="поисковый запрос (или текст запроса при --mark)")
    p.add_argument("-s", "--source", default=None,
                   help="источники: web, searx, rustxng, github, hf, hn, wikipedia, stackexchange (или движки: "
                        "tavily, ddg, bing, searx, firecrawl, mwmbl, bingnews, rustxng, github, hf, hn, "
                        "wikipedia, stackexchange); по умолчанию web[,searx],github,hf,hn,wikipedia,stackexchange")
    p.add_argument("-t", "--topic", default="ai",
                   help="наша тема: ai (по умолчанию), hw, sites, agents, search, any")
    p.add_argument("-l", "--limit", type=int, default=15, help="максимум результатов (по умолчанию 15)")
    p.add_argument("--days", type=int, default=0,
                   help="отбросить датированные результаты старше N дней (без даты остаются)")
    p.add_argument("--timeout", type=float, default=12.0,
                   help="таймаут на источники, секунд (по умолчанию 12)")
    p.add_argument("--rerank", dest="rerank", action="store_true", default=None,
                   help="переранжировать top-N результатов cross-encoder'ом (по умолчанию ВЫКЛЮЧЕН; 25.12 на живой выдаче портил порядок)")
    p.add_argument("--no-rerank", dest="rerank", action="store_false",
                   help="не переранжировать (так теперь по умолчанию)")
    p.add_argument("--rerank-depth", type=int, default=RERANK_DEPTH_DEFAULT,
                   help="глубина реранка, результатов (по умолчанию 20)")
    p.add_argument("--rerank-timeout", type=float, default=RERANK_TIMEOUT_DEFAULT,
                   help="таймаут сервиса реранка, секунд (по умолчанию 10)")
    p.add_argument("--rerank-text-depth", type=int, default=RERANK_TEXT_DEPTH_DEFAULT,
                   help="для скольких верхних результатов сервер скачивает текст страниц (trafilatura); "
                        "по умолчанию 0 — только сниппеты (A/B: текст не улучшил выдачу и медленнее)")
    p.add_argument("--own-rerank", action="store_true",
                   help="двухфазный поиск ownindex: BM25-пул -> cross-encoder переставляет top-10 "
                        "(env METASEARCH_OWN_RERANK=1; по умолчанию выключено)")
    p.add_argument("--own-hybrid", dest="own_hybrid", action="store_true", default=None,
                   help="гибрид ownindex: BM25 + векторный косинус e5-small (сервис :8790, pages_vec); "
                        "по умолчанию включён, если векторы есть")
    p.add_argument("--no-own-hybrid", dest="own_hybrid", action="store_false",
                   help="выключить гибрид ownindex (чистый BM25)")
    p.add_argument("--native-alpha", type=float, default=None, metavar="A",
                   help="DBSF-вес native_score источников (OpenAlex/GitHub/npm/…); по умолчанию "
                        "NATIVE_ALPHA_DEFAULT, 0 — чистый RRF")
    p.add_argument("--no-staged", dest="staged", action="store_false", default=True,
                   help="не откладывать медленные источники (crossref/youtube/packagist/grepapp/internetarchive) "
                        "во вторую волну; по умолчанию staged: они запускаются, только если быстрых < limit")
    p.add_argument("--authority", dest="authority", action="store_true", default=False,
                   help="authority-приор доменов (docs.*/github/arxiv выше, форумы ниже); по умолчанию ВЫКЛ — "
                        "A/B на fusion_eval: nDCG@10 0.825→0.781 в минус")
    p.add_argument("--max-per-host", type=int, default=MAX_PER_HOST_DEFAULT,
                   help="не больше N результатов на сайт, лишние — вниз (по умолчанию 3; 0 — выключить)")
    p.add_argument("--no-cooldown", dest="cooldown", action="store_false", default=True,
                   help="не пропускать источники на кулдауне после ошибок")
    p.add_argument("--explain", action="store_true",
                   help="показать разбивку score (взвешенный RRF, консенсус, тема)")
    p.add_argument("--tavily-extract", type=int, default=0, metavar="N",
                   help="после поиска достать текст топ-N URL через Tavily /extract (basic, 1 кредит/5 URL; "
                        "нужен ключ и VPN-прокси; кэш страниц с TTL; по умолчанию 0 — выключено)")
    p.add_argument("--fetch-text", type=int, default=0, metavar="N",
                   help="прочитать текст топ-N страниц (кэш с TTL или Firecrawl /v2/scrape) и заменить сниппет "
                        "пассажем (по умолчанию 0 — выключено)")
    p.add_argument("--qwen", action="store_true",
                   help="понимание запроса локальной Qwen3-8B (интент, исправление опечаток, сущности, синонимы, EN); "
                        "для вопросов — короткий Qwen-ответ по сниппетам; кэш ~/.config/metasearch/qwen_understand.json")
    p.add_argument("--json", action="store_true", help="вывести JSON")
    p.add_argument("--mark", metavar="URL",
                   help="записать ссылку в журнал полезности (--verdict); поиск не запускается")
    p.add_argument("--verdict", choices=FEEDBACK_VERDICTS, help="оценка ссылки для --mark")
    p.add_argument("--note", default="", help="заметка к оценке ссылки (для --mark)")
    p.add_argument("--stats", action="store_true", help="показать сводку журнала полезности ссылок")
    p.add_argument("--version", action="version", version="metasearch " + VERSION)
    args = p.parse_args(argv)

    query = " ".join(args.query).strip()
    if args.stats and not args.mark:
        print_feedback_stats()
        return 0
    if args.mark:
        if not args.verdict:
            p.error("для --mark нужен --verdict useful|partial|junk")
        try:
            entry = record_feedback(args.mark, args.verdict, query=query, note=args.note, via="cli")
        except ValueError as exc:
            p.error(str(exc))
        st = feedback_stats()
        c = st["by_domain"].get(entry["domain"], {})
        print(f"Записано в журнал: {entry['verdict']} · {entry['domain']} · {entry['url']}")
        if entry["query"]:
            print(f"  запрос: {entry['query']}")
        if entry["note"]:
            print(f"  заметка: {entry['note']}")
        print(f"  домен {entry['domain']}: полезно {c.get('useful', 0)} / частично "
              f"{c.get('partial', 0)} / мусор {c.get('junk', 0)} · всего в журнале {st['total']}")
        return 0
    if not query:
        p.error("пустой запрос (или используйте --mark URL --verdict ... / --stats)")
    try:
        report = search(query, sources=args.source, limit=max(1, args.limit),
                        days=max(0, args.days), timeout=max(1.0, args.timeout),
                        topic=args.topic, rerank=args.rerank,
                        rerank_depth=max(2, args.rerank_depth),
                        rerank_timeout=max(0.2, args.rerank_timeout),
                        rerank_text_depth=max(0, args.rerank_text_depth),
                        own_rerank=args.own_rerank, own_hybrid=args.own_hybrid,
                        native_alpha=(None if args.native_alpha is None else max(0.0, args.native_alpha)),
                        staged=args.staged, authority=args.authority,
                        max_per_host=max(0, args.max_per_host),
                        cooldown=args.cooldown, explain=args.explain,
                        tavily_extract=max(0, args.tavily_extract),
                        fetch_text=max(0, args.fetch_text), qwen=args.qwen)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("topic:"):
            p.error("неизвестная тема %s; допустимо: %s" % (msg[6:], ", ".join(list(TOPICS) + ["any"])))
        p.error(f"неизвестный источник {exc}; допустимо: web, searx, github, hf, hn, tavily, ddg, bing")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_table(report)
        print("Оценить ссылку: --mark <URL> --verdict useful|partial|junk [--note \"...\"] (сводка: --stats)")
    return 0 if report["results"] else 1


if __name__ == "__main__":
    sys.exit(main())
