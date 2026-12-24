#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""feedback_from_history — экспорт слабых меток полезности из накопленных данных.

Источники (все опциональны, пути задаются аргументами):
  --candidates   worker\\candidates.jsonl (иначе ищется рядом со скриптом)
                 каждый HTTP-URL кандидат → verdict=partial (слабый позитив:
                 прошёл отбор и попал в INBOX), query, note=what|why, source=kind
  --feed-digest  docs\\references\\feed-digest.md (IG/YT-разбор):
                 "мимо" → junk, "на заметку/проверить/отложить" → partial,
                 иначе если есть "нужно/взять" → useful; query="", source=feedwatch
  --manual       журнал ручных оценок (~/.config/metasearch/usage.jsonl):
                 URL, уже отмеченные вручную (по canonical URL), не дублируются

Пишет отдельный append-производный файл (`usage-history.jsonl`, по умолчанию
~/.config/metasearch/usage-history.jsonl или $METASEARCH_USAGE_HISTORY) с полями:
  ts, verdict, url, canonical, domain, query, note, source, via="history",
  origin, strength="weak".
Ручной журнал (`usage.jsonl`) не изменяется. Файл пересобирается целиком.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import metasearch as ms  # noqa: E402

VERDICT_ORDER = {"useful": 0, "partial": 1, "junk": 2}


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def default_paths() -> tuple[str, str, str]:
    cand = os.path.join(HERE, "worker", "candidates.jsonl")
    if not os.path.exists(cand):
        cand = os.path.join(HERE, "candidates.jsonl")
    manual = os.path.join(os.path.expanduser("~"), ".config", "metasearch", "usage.jsonl")
    out = os.environ.get("METASEARCH_USAGE_HISTORY") or os.path.join(
        os.path.expanduser("~"), ".config", "metasearch", "usage-history.jsonl")
    return cand, manual, out


def load_manual_canonicals(path: str) -> set[str]:
    keys: set[str] = set()
    for e in ms.load_feedback(path):
        u = e.get("url") or ""
        if u:
            keys.add(ms.canonical_url(u))
    return keys


def entry(verdict: str, url: str, query: str, note: str, source: str,
          origin: str, ts: str = "", strength: str = "weak") -> dict:
    return {
        "ts": ts or "",
        "verdict": verdict,
        "url": url,
        "canonical": ms.canonical_url(url),
        "domain": ms.host_of(url),
        "query": (query or "").strip()[:300],
        "note": re.sub(r"\s+", " ", note or "").strip()[:300],
        "source": (source or "").strip()[:40],
        "via": "history",
        "origin": origin,
        "strength": strength,
    }


def from_candidates(path: str, manual_keys: set[str]) -> tuple[list[dict], dict]:
    stats = {"lines": 0, "http_urls": 0, "non_http_skipped": 0,
             "manual_dup_skipped": 0, "dedup": 0}
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    try:
        f = io.open(path, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return [], stats
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            stats["lines"] += 1
            try:
                c = json.loads(line)
            except Exception:
                continue
            url = str(c.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                stats["non_http_skipped"] += 1
                continue
            stats["http_urls"] += 1
            canon = ms.canonical_url(url)
            if canon in manual_keys:
                stats["manual_dup_skipped"] += 1
                continue
            query = str(c.get("query") or "").strip()
            key = (canon, query.lower())
            if key in seen:
                stats["dedup"] += 1
                continue
            seen.add(key)
            note = " | ".join(x for x in (str(c.get("what") or ""), str(c.get("why") or "")) if x)
            out.append(entry("partial", url, query, note, str(c.get("kind") or "candidates"),
                             "candidates.jsonl", str(c.get("ts") or ""), "weak"))
    return out, stats


def classify_feed_verdict(text: str) -> str | None:
    low = (text or "").lower()
    if re.search(r"вердикт[^.\n]{0,40}мимо|\bмимо\b", low):
        return "junk"
    if re.search(r"на заметку|проверить|отложить|note\b|частично|вероятно", low):
        return "partial"
    if re.search(r"нужно|взять|take\b|полезн", low):
        return "useful"
    return None


def from_feed_digest(path: str) -> tuple[list[dict], dict]:
    stats = {"items": 0, "with_verdict": 0, "no_verdict": 0}
    out: list[dict] = []
    try:
        text = io.open(path, encoding="utf-8", errors="replace").read()
    except FileNotFoundError:
        return [], stats
    # элементы начинаются с "- **IG" или "- **YT"
    starts = [m.start() for m in re.finditer(r"(?m)^- \*\*(?:IG|YT)\b", text)]
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        chunk = text[st:end]
        stats["items"] += 1
        m = re.match(r"- \*\*(IG|YT)\b[^\n]*?\[([^\]]*)\]\((https?://[^)\s]+)\)", chunk)
        if not m:
            continue
        kind, _label, url = m.group(1), m.group(2), m.group(3)
        verdict = classify_feed_verdict(chunk)
        if verdict is None:
            stats["no_verdict"] += 1
            continue
        stats["with_verdict"] += 1
        note = re.sub(r"\s+", " ", chunk).strip()[:280]
        out.append(entry(verdict, url, "", note, "feedwatch", f"feed-digest.md ({kind})", "", "weak"))
    return out, stats


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    cand_def, manual_def, out_def = default_paths()
    p = argparse.ArgumentParser(description="Экспорт слабых меток полезности из истории в usage-history.jsonl")
    p.add_argument("--candidates", default=cand_def, help="worker/candidates.jsonl")
    p.add_argument("--feed-digest", default="", help="docs/references/feed-digest.md (опционально)")
    p.add_argument("--manual", default=manual_def, help="ручной usage.jsonl (для исключения дублей)")
    p.add_argument("--out", default=out_def, help="файл результата (JSONL)")
    p.add_argument("--dry-run", action="store_true", help="только сводка, не писать")
    p.add_argument("--sample", type=int, default=0, help="показать N случайных записей")
    args = p.parse_args(argv)

    manual_keys = load_manual_canonicals(args.manual)
    cand, cstats = from_candidates(args.candidates, manual_keys)
    feed: list[dict] = []
    fstats = {"items": 0, "with_verdict": 0, "no_verdict": 0}
    if args.feed_digest:
        feed, fstats = from_feed_digest(args.feed_digest)

    # дедуп между источниками по canonical+query (кандидаты приоритетнее)
    seen = set()
    merged: list[dict] = []
    for e in cand + feed:
        k = (e["canonical"], e["query"].lower())
        if k in seen:
            continue
        seen.add(k)
        merged.append(e)

    by_verdict: dict[str, int] = {}
    by_source: dict[str, int] = {}
    by_domain: dict[str, int] = {}
    for e in merged:
        by_verdict[e["verdict"]] = by_verdict.get(e["verdict"], 0) + 1
        by_source[e["source"]] = by_source.get(e["source"], 0) + 1
        by_domain[e["domain"]] = by_domain.get(e["domain"], 0) + 1

    print(f"candidates: строк {cstats['lines']}, http {cstats['http_urls']}, "
          f"не-http {cstats['non_http_skipped']}, дубли ручного журнала {cstats['manual_dup_skipped']}, "
          f"дубли внутри {cstats['dedup']},{' (файл не найден)' if not cstats['lines'] else ''}")
    if args.feed_digest:
        print(f"feed-digest: элементов {fstats['items']}, с вердиктом {fstats['with_verdict']}, "
              f"без вердикта {fstats['no_verdict']}")
    print(f"итого записей: {len(merged)} · по вердиктам: {by_verdict}")
    print("по источникам:", dict(sorted(by_source.items(), key=lambda kv: -kv[1])))
    print("топ доменов:", dict(sorted(by_domain.items(), key=lambda kv: -kv[1])[:10]))
    if args.sample and merged:
        rnd = random.Random(42)
        for e in rnd.sample(merged, min(args.sample, len(merged))):
            print(f"  SAMPLE [{e['verdict']}] {e['source']} {e['domain']} | {e['url'][:90]} | "
                  f"q={e['query'][:50]!r}")
    if not args.dry_run:
        parent = os.path.dirname(args.out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with io.open(args.out, "w", encoding="utf-8") as f:
            for e in merged:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        print(f"записано: {args.out} ({len(merged)} строк)")
    else:
        print("dry-run: файл не записан")
    return 0


if __name__ == "__main__":
    sys.exit(main())
