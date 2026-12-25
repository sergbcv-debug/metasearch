#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""metasearch_mcp — локальный stdio MCP-сервер над metasearch.py.

Транспорт: newline-delimited JSON-RPC 2.0 на stdin/stdout (как monid-mcp-server.js
и posthog_mcp_bridge.py). Только stdlib; stdout — исключительно протокол,
диагностика идёт в stderr.

Регистрация в OpenCode (~/.config/opencode/opencode.json, раздел mcp.servers):
  "metasearch": {
    "type": "local",
    "command": ["python", "-X", "utf8", "/path/to/metasearch_mcp.py"],
    "protocol": "legacy"
  }
"""
from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import metasearch  # noqa: E402

SERVER_NAME = "metasearch"
SERVER_VERSION = metasearch.VERSION
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
DEFAULT_PROTOCOL = "2025-11-25"

TOOLS = [
    {
        "name": "metasearch",
        "description": (
            "Наш метапоиск по интернету под узкую тему: параллельно опрашивает веб "
            "(Tavily через прокси 7890, DuckDuckGo, Bing), SearXNG (если задан URL), GitHub, "
            "Hugging Face и Hacker News, "
            "убирает дубли по URL и ранжирует (RRF), затем top-N результатов переранжирует "
            "cross-encoder'ом на сервере (mMiniLMv2; если сервис задан). Возвращает список: ранг, "
            "источники, дата, "
            "заголовок, ссылка, сниппет. Темы: ai (по умолчанию) — ИИ-инструменты, модели, "
            "сервисы; hw — локальные модели под 6 ГБ GPU/CPU; sites — сайты, SEO/GEO/AEO, "
            "152-ФЗ, маркировка рекламы; agents — агенты, OpenCode, скиллы, MCP; "
            "search — поиск: поисковые системы и движки, выдача, ранжирование, реранк, RAG; "
            "any — без тематического фильтра. Запрос лучше формулировать конкретно; русский запрос "
            "для GitHub/HF/HN автоматически ищется по английским ключевым словам."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Поисковый запрос",
                },
                "topic": {
                    "type": "string",
                    "enum": list(metasearch.TOPICS.keys()) + ["any"],
                    "default": "ai",
                    "description": "Тематический профиль: ai (по умолчанию), hw, sites, agents, search, any",
                },
                "sources": {
                    "type": "string",
                    "default": metasearch.default_sources(),
                    "description": "Источники через запятую: web,searx,github,hf,hn или движки tavily,ddg,bing,searx",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 10,
                    "description": "Сколько результатов вернуть",
                },
                "days": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Отбросить датированные результаты старше N дней (0 — без фильтра)",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "md — компактный читаемый текст, json — полный отчёт",
                },
                "rerank": {
                    "type": "boolean",
                    "description": "Переранжировать top-N результатов cross-encoder'ом на сервере (по умолчанию ВЫКЛЮЧЕН; true — включить; 25.12 на живой выдаче портил порядок; у сервера есть извлечение текста страниц trafilatura для переданных url)",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "rate_link",
        "description": (
            "Записать в журнал полезности ссылку из выдачи metasearch: useful / partial / junk "
            "(append-only JSONL, ~/.config/metasearch/usage.jsonl или METASEARCH_USAGE_LOG). "
            "Нужно для будущей настройки весов источников и доменов по реальной пользе."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "minLength": 8, "description": "Ссылка из результата"},
                "verdict": {"type": "string", "enum": ["useful", "partial", "junk"],
                            "description": "Оценка: полезно / частично / мусор"},
                "query": {"type": "string", "description": "По какому запросу найдена"},
                "note": {"type": "string", "description": "Короткая заметка, почему"},
            },
            "required": ["url", "verdict"],
            "additionalProperties": False,
        },
    }
]


def log(msg: str) -> None:
    try:
        sys.stderr.write("metasearch-mcp: %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def write_message(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def format_md(report: dict) -> str:
    lines = [
        f"Запрос: {report['query']}",
        f"Тема: {report.get('topic_title', report.get('topic', ''))}",
    ]
    parts = []
    for e, st in report.get("engines", {}).items():
        if st.get("error"):
            parts.append(f"{e}: {st['error']}")
        else:
            parts.append(f"{e}: {st.get('n', 0)}")
    lines.append(
        f"Источники: {', '.join(parts)} · {report.get('elapsed_sec')} с · найдено "
        f"{report.get('count', 0)} (отсеяно темой: {report.get('filtered_out', 0)})"
    )
    rr = report.get("rerank")
    if rr:
        if rr.get("ok"):
            extra = ""
            if rr.get("text_depth"):
                extra = f", текст страниц: {rr.get('fetched', 0)}/{rr.get('text_depth')}"
            lines.append(f"Реранк: top-{rr.get('depth')} за {rr.get('ms')} мс{extra} (модель {rr.get('model')})")
        elif rr.get("error"):
            lines.append(f"Реранк: {rr['error']} — порядок RRF")
    lines.append("")
    results = report.get("results") or []
    if not results:
        lines.append("Ничего не найдено.")
        return "\n".join(lines)
    for r in results:
        date = f" ({r['date']})" if r.get("date") else ""
        lines.append(f"{r['rank']}. [{r['source']}]{date} {r['title']}")
        lines.append(f"   {r['url']}")
        if r.get("snippet"):
            lines.append(f"   {r['snippet'][:240]}")
    return "\n".join(lines)


def call_metasearch(args: dict) -> dict:
    q = str(args.get("query") or "").strip()
    if not q:
        return text_result("Missing required argument: query (непустая строка)", True)
    topic = str(args.get("topic") or "ai").strip().lower()
    if topic not in metasearch.TOPICS and topic not in ("any", "raw"):
        return text_result(
            "topic must be one of: " + ", ".join(list(metasearch.TOPICS) + ["any"]), True
        )
    sources = str(args.get("sources") or metasearch.default_sources()).strip()
    try:
        limit = int(args.get("limit", 10))
    except Exception:
        return text_result("limit must be an integer 1..30", True)
    limit = max(1, min(30, limit))
    try:
        days = int(args.get("days", 0) or 0)
    except Exception:
        return text_result("days must be an integer >= 0", True)
    days = max(0, days)
    fmt = str(args.get("format") or "md").strip().lower()
    if fmt not in ("md", "json"):
        return text_result("format must be md or json", True)
    rerank = args.get("rerank")
    if rerank is not None and not isinstance(rerank, bool):
        return text_result("rerank must be boolean", True)
    try:
        report = metasearch.search(q, sources=sources, limit=limit, days=days,
                                   timeout=12.0, topic=topic, rerank=rerank)
    except ValueError as exc:
        return text_result(f"Invalid arguments: {exc}", True)
    except Exception as exc:  # noqa: BLE001
        return text_result(f"metasearch error: {exc}", True)
    text = json.dumps(report, ensure_ascii=False, indent=2) if fmt == "json" else format_md(report)
    return text_result(text, False)


def call_rate_link(args: dict) -> dict:
    url = str(args.get("url") or "").strip()
    verdict = str(args.get("verdict") or "").strip().lower()
    if not url:
        return text_result("Missing required argument: url", True)
    try:
        e = metasearch.record_feedback(url, verdict, query=str(args.get("query") or ""),
                                       note=str(args.get("note") or ""), via="mcp")
    except ValueError as exc:
        return text_result(str(exc), True)
    st = metasearch.feedback_stats()
    c = st["by_domain"].get(e["domain"], {})
    txt = (f"Записано в журнал: {e['verdict']} · {e['domain']} · {e['url']}\n"
           f"домен {e['domain']}: полезно {c.get('useful', 0)} / частично {c.get('partial', 0)} "
           f"/ мусор {c.get('junk', 0)} · всего в журнале {st['total']}")
    return text_result(txt, False)


def handle(msg: dict) -> dict | None:
    has_id = "id" in msg
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if not has_id:
        return None  # notifications/initialized и прочие уведомления
    mid = msg.get("id")
    if method == "initialize":
        requested = params.get("protocolVersion") if isinstance(params, dict) else ""
        proto = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Метапоиск по интернету под нашу тему (ИИ-инструменты, модели, наше железо, "
                    "сайты/право, агенты). Инструмент metasearch возвращает единый список со "
                    "ссылками; пользуйся им для поиска свежих инструментов, моделей и ответов, "
                    "затем открывай найденные ссылки через webfetch. Тема по умолчанию ai."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "metasearch":
            try:
                res = call_metasearch(arguments)
            except Exception as exc:  # noqa: BLE001
                res = text_result(f"metasearch error: {exc}", True)
        elif name == "rate_link":
            res = call_rate_link(arguments)
        else:
            res = text_result(f"Unknown tool: {name}", True)
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "Method not found: " + str(method)}}


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    log("started v%s" % SERVER_VERSION)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            log("bad json line: %s" % line[:120])
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("method") == "exit" and "id" not in msg:
            break
        try:
            resp = handle(msg)
        except Exception as exc:  # noqa: BLE001
            log("handler error: %s" % exc)
            resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32603, "message": str(exc)}}
        if resp is not None:
            write_message(resp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
