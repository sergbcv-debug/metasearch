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
import concurrent.futures
import html
import io
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

VERSION = "0.2.0"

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

ENGINES = ("tavily", "ddg", "bing", "searx", "rustxng", "github", "hf", "hn")
SOURCE_GROUPS = {
    "web": ("tavily", "ddg", "bing"),
    "searx": ("searx",),
    "rustxng": ("rustxng",),
    "github": ("github",),
    "hf": ("hf",),
    "hn": ("hn",),
}
ENGINE_ORDER = {e: i for i, e in enumerate(ENGINES)}
DEFAULT_SOURCES = "web,github,hf,hn"  # без searx; при настроенном URL default_sources() добавит searx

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
                  opener=None) -> str:
    hdrs = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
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
              date: str = "") -> dict:
    return {
        "engine": engine,
        "rank": rank,
        "title": re.sub(r"\s+", " ", strip_tags(title or ""))[:200],
        "url": (url or "").strip(),
        "snippet": re.sub(r"\s+", " ", strip_tags(snippet or ""))[:320],
        "date": iso_date(date),
    }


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


def fetch_tavily(query: str, timeout: float, limit: int) -> list[dict]:
    key = read_key("tavily-key.txt", ("TAVILY_API_KEY", "TAVILY_KEY"))
    if not key:
        raise RuntimeError("нет ключа Tavily (TAVILY_API_KEY или ~/.config/metasearch/tavily-key.txt)")
    if not port_open(PROXY_PORT):
        raise RuntimeError("прокси 7890 закрыт (Tavily из РФ только через VPN-прокси)")
    deadline = time.time() + timeout
    tried: set[str] = set()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": f"http://{PROXY_HOST}:{PROXY_PORT}",
                                     "https": f"http://{PROXY_HOST}:{PROXY_PORT}"})
    )
    last_err = None
    for _attempt in range(4):
        remaining = deadline - time.time()
        if remaining < 1.5:
            break
        body = json.dumps({
            "query": query,
            "max_results": max(5, min(int(limit), 10)),
            "search_depth": "basic",
        }).encode("utf-8")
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
            out = []
            for i, it in enumerate(data.get("results") or []):
                if it.get("url"):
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
            raise RuntimeError(f"Tavily HTTP {exc.code}") from None
    raise RuntimeError(last_err or "Tavily: таймаут/нет ответа")


def fetch_ddg(query: str, timeout: float, limit: int) -> list[dict]:
    text = http_get_text(
        "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query),
        timeout=timeout,
    )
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


def fetch_bing(query: str, timeout: float, limit: int) -> list[dict]:
    text = http_get_text(
        "https://www.bing.com/search?format=rss&q=" + urllib.parse.quote(query),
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


def searx_url() -> str:
    return read_key("searx-url.txt", ("METASEARCH_SEARX_URL", "SEARXNG_URL")).strip().rstrip("/")


def default_sources() -> str:
    return "web,searx,github,hf,hn" if searx_url() else "web,github,hf,hn"


def fetch_searx(query: str, timeout: float, limit: int) -> list[dict]:
    """Self-hosted SearXNG (JSON API): агрегирует Google/Bing/DDG и др. на нашем сервере."""
    base = searx_url()
    if not base:
        raise RuntimeError("SearXNG не настроен (SEARXNG_URL или searx-url.txt)")
    lang = "ru-RU" if re.search(r"[А-Яа-яЁё]", query) else "en-US"
    params = urllib.parse.urlencode({"q": query, "format": "json", "language": lang})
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
    if not out:
        raise RuntimeError("SearXNG: 0 результатов")
    return out


def rustxng_url() -> str:
    return read_key("rustxng-url.txt", ("METASEARCH_RUSTXNG_URL", "RUSTXNG_URL")).strip().rstrip("/")


def fetch_rustxng(query: str, timeout: float, limit: int) -> list[dict]:
    """Self-hosted RustXNG (профиль standard, 39 движков без ключей): доп. источник."""
    base = rustxng_url()
    if not base:
        raise RuntimeError("RustXNG не настроен (METASEARCH_RUSTXNG_URL или rustxng-url.txt)")
    cap = max(5, min(int(limit), 20))
    params = urllib.parse.urlencode({"q": query, "format": "json", "max_results": cap})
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
    if not out:
        raise RuntimeError("RustXNG: 0 результатов")
    return out


def fetch_github(query: str, timeout: float, limit: int) -> list[dict]:
    per_page = max(5, min(int(limit), 10))
    headers = {"User-Agent": "metasearch", "Accept": "application/vnd.github+json"}
    tok = read_key("github-token.txt", ("GITHUB_TOKEN", "GH_TOKEN"))
    if tok:
        headers["Authorization"] = "Bearer " + tok

    def gh_search(q: str) -> list[dict]:
        url = (
            "https://api.github.com/search/repositories?q="
            + urllib.parse.quote(q)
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
                                   ("https://github.com/" + fn), " | ".join(extra), pushed))
        return items

    kws = english_query_keywords(query)
    used = query
    if re.search(r"[А-Яа-яЁё]", query) and kws:
        used = " ".join(kws[:2])
    out = gh_search(used)
    if not out and kws and used != kws[0]:
        out = gh_search(kws[0])
    return out


def fetch_hf(query: str, timeout: float, limit: int) -> list[dict]:
    """Hugging Face: поиск моделей по имени/тегам (официальный API, без ключа).
    Кандидат остаётся, только если в id или тегах модели есть >=min(2, len(kws)) ключевых слов запроса."""
    kws = english_query_keywords(query, 2)
    if not kws:
        return []
    kws_low = [k.lower() for k in kws]
    need = min(2, len(kws_low))
    out: list[dict] = []
    seen = set()
    for kw in kws:
        url = (
            "https://huggingface.co/api/models?search="
            + urllib.parse.quote(kw)
            + f"&sort=downloads&direction=-1&limit={max(3, min(int(limit), 6))}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "metasearch", "Accept": "application/json"})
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
            out.append(make_item("hf", len(out) + 1, mid, "https://huggingface.co/" + mid,
                                 sn, m.get("lastModified") or ""))
        if out:
            break
    return out[:limit]


def fetch_hn(query: str, timeout: float, limit: int) -> list[dict]:
    def hn_search(q: str) -> list[dict]:
        url = (
            "https://hn.algolia.com/api/v1/search?tags=story&query="
            + urllib.parse.quote(q)
            + f"&hitsPerPage={max(5, min(int(limit), 10))}"
        )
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
                                   h.get("created_at") or ""))
        return items

    kws = english_query_keywords(query)
    used = query
    if re.search(r"[А-Яа-яЁё]", query) and kws:
        used = " ".join(kws[:2])
    out = hn_search(used)
    if not out and kws and used != kws[0]:
        out = hn_search(kws[0])
    return out


ENGINE_FETCH = {
    "tavily": fetch_tavily,
    "ddg": fetch_ddg,
    "bing": fetch_bing,
    "searx": fetch_searx,
    "rustxng": fetch_rustxng,
    "github": fetch_github,
    "hf": fetch_hf,
    "hn": fetch_hn,
}


# ---------------- merge / rank ----------------

def canonical_url(url: str) -> str:
    """Ключ дедупликации: https, хост без www, без якоря и utm/служебных параметров."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        drop = {"gclid", "fbclid", "yclid", "mc_cid", "mc_eid", "ref", "ref_src"}
        q = []
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
            lk = k.lower()
            if lk.startswith("utm_") or lk in drop:
                continue
            q.append((k, v))
        q.sort()
        path = p.path.rstrip("/") or "/"
        return urllib.parse.urlunsplit(("https", host, path, urllib.parse.urlencode(q), ""))
    except Exception:
        return url.strip()


def merge_results(items: list[dict], k: int = 60) -> list[dict]:
    """Слияние по canonical URL с RRF-ранжированием (score = сумма 1/(k+rank))."""
    merged: dict[str, dict] = {}
    for it in sorted(items, key=lambda x: (ENGINE_ORDER.get(x["engine"], 99), x["rank"])):
        key = canonical_url(it["url"])
        cur = merged.get(key)
        if cur is None:
            cur = {
                "url": it["url"],
                "title": it["title"],
                "snippet": it["snippet"],
                "date": it["date"],
                "engines": [],
                "ranks": {},
                "score": 0.0,
            }
            merged[key] = cur
        if not cur["title"] and it["title"]:
            cur["title"] = it["title"]
        if not cur["snippet"] and it["snippet"]:
            cur["snippet"] = it["snippet"]
        if not cur["date"] and it["date"]:
            cur["date"] = it["date"]
        eng = it["engine"]
        if eng not in cur["engines"]:
            cur["engines"].append(eng)
        cur["ranks"][eng] = it["rank"]
        cur["score"] += 1.0 / (k + it["rank"])
    results = list(merged.values())
    for r in results:
        r["engines"].sort(key=lambda e: ENGINE_ORDER.get(e, 99))
        r["source"] = "+".join(r["engines"])
        r["score"] = round(r["score"], 5)
    results.sort(key=lambda r: (-r["score"], ENGINE_ORDER.get(r["engines"][0], 99),
                                len(r["title"])))
    return results


def host_of(url: str) -> str:
    try:
        host = urllib.parse.urlsplit(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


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
        query_engine = any(e in ("github", "hf", "hn") for e in r["engines"])
        if rx and not hit and not (pref_domain and query_engine):
            dropped += 1
            continue
        if not query_engine and not qhit:
            dropped += 1
            continue
        bonus = 1.0 + (0.35 if pref_domain else 0.0) + (0.15 if hit else 0.0)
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
        names = ["web", "searx", "github", "hf", "hn"] if searx_url() else ["web", "github", "hf", "hn"]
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
        d = {"title": r.get("title") or "", "snippet": r.get("snippet") or ""}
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
           rerank_text_depth: int | None = None) -> dict:
    t0 = time.time()
    engines = parse_sources(sources)
    if topic not in TOPICS and topic not in ("any", "raw"):
        raise ValueError("topic:" + topic)
    engine_limit = max(limit, 8) * 2
    fetched: list[dict] = []
    info: dict[str, dict] = {}

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(engines)))
    try:
        futs = {pool.submit(ENGINE_FETCH[e], query, timeout, engine_limit): e
                for e in engines}
        done, pending = concurrent.futures.wait(futs, timeout=timeout + 1.0)
        for f in done:
            e = futs[f]
            try:
                res = f.result() or []
                fetched.extend(res)
                info[e] = {"n": len(res), "error": None}
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                if "timed out" in msg.lower():
                    msg = "таймаут"
                info[e] = {"n": 0, "error": msg[:160]}
        for f in pending:
            e = futs[f]
            info[e] = {"n": 0, "error": "таймаут"}
            f.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    cutoff = None
    if days and days > 0:
        cutoff = time.time() - days * 86400
    results = merge_results(fetched)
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
    results, dropped = apply_topic(results, topic, query)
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
    return {
        "query": query,
        "topic": topic,
        "topic_title": (TOPIC_ANY if topic in ("any", "raw") else TOPICS[topic])["title"],
        "elapsed_sec": round(time.time() - t0, 2),
        "engines": info,
        "filtered_out": dropped,
        "rerank": rerank_info,
        "count": len(results),
        "results": results,
    }


def print_table(report: dict) -> None:
    print(f"Запрос: {report['query']}")
    print(f"Тема: {report['topic_title']}")
    parts = []
    for e, st in report["engines"].items():
        if st["error"]:
            parts.append(f"{e}: {st['error']}")
        else:
            parts.append(f"{e}: {st['n']}")
    print(f"Источники: {', '.join(parts)} · {report['elapsed_sec']} с · "
          f"найдено {report['count']} (отсеяно темой: {report['filtered_out']})")
    rr = report.get("rerank")
    if rr:
        if rr.get("ok"):
            print(f"Реранк: top-{rr['depth']} за {rr['ms']} мс "
                  f"(модель {os.path.basename(str(rr.get('model') or '?'))}, сервер {rr.get('server_ms')} мс)")
        elif rr.get("error"):
            print(f"Реранк: {rr['error']} — порядок RRF")
    print()
    if not report["results"]:
        print("Ничего не найдено.")
        return
    for r in report["results"]:
        print(f"{r['rank']:2}. [{r['score']:.4f}] {r['source']}"
              + (f"  {r['date']}" if r.get("date") else ""))
        print(f"    {r['title']}")
        print(f"    {r['url']}")
        if r.get("snippet"):
            print(f"    {r['snippet']}")
        print()


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    p = argparse.ArgumentParser(
        prog="metasearch",
        description="Единый метапоиск по интернету: web (Tavily/DDG/Bing), SearXNG, GitHub, HF, HN; журнал полезности ссылок.",
    )
    p.add_argument("query", nargs="*", help="поисковый запрос (или текст запроса при --mark)")
    p.add_argument("-s", "--source", default=None,
                   help="источники: web, searx, rustxng, github, hf, hn (или движки: tavily, ddg, bing, searx, rustxng); "
                        "по умолчанию web[,searx],github,hf,hn")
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
                        rerank_text_depth=max(0, args.rerank_text_depth))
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
