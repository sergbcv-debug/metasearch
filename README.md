# metasearch — метапоиск по интернету под узкую тему

Один запрос → параллельно несколько источников → дедупликация по URL → единый ранжированный список за 1–4 секунды (с реранком +0,5–2 с). Только стандартная библиотека Python 3.10+, без зависимостей.

- **Источники:** `web` (Tavily + DuckDuckGo HTML + Bing RSS), `searx` (свой SearXNG JSON API, если задан URL), `rustxng` (свой RustXNG, опционально по `--source rustxng`), `github` (GitHub Search API), `hf` (Hugging Face API моделей), `hn` (Hacker News Algolia).
- **Темы:** `ai` (по умолчанию: ИИ-инструменты, модели, сервисы), `hw` (локальные модели под слабое железо: 6 ГБ GPU/CPU), `sites` (сайты, SEO/GEO/AEO, 152-ФЗ), `agents` (агенты, OpenCode, скиллы, MCP), `search` (всё про поиск: поисковые системы и движки, выдача, ранжирование, реранк, эмбеддинги, RAG, краулеры), `any` (без фильтра).
- **Для русских запросов** GitHub/HF/HN ищутся по вытащенным английским ключевым словам.
- **Слияние:** canonical URL (без www, utm, якоря), RRF score `Σ 1/(60+rank)`, у дубля источники склеиваются (`tavily+github`).
- **Реранк:** опционально top-20 результатов переранжируются cross-encoder'ом через HTTP (`POST /rerank`), при недоступности — порядок RRF.
- **MCP-сервер** `metasearch_mcp.py` для OpenCode, Claude Desktop и других MCP-клиентов.

## Установка

```bash
git clone https://github.com/sergbcv-debug/metasearch.git
cd metasearch
python --version   # 3.10+
```

Зависимостей нет. Ключи (все опциональны):

| Переменная окружения | Файл | Зачем |
|---|---|---|
| `TAVILY_API_KEY` | `~/.config/metasearch/tavily-key.txt` | Tavily (лучшее качество веб-выдачи, 1 кредит/запрос; бесплатный план — 1000/мес; из РФ нужен VPN-прокси `127.0.0.1:7890`) |
| `GITHUB_TOKEN` | `~/.config/metasearch/github-token.txt` | GitHub Search API: 30 запросов/мин и 5000/ч вместо 10/мин и 60/ч |
| `SEARXNG_URL` (или `METASEARCH_SEARX_URL`) | `~/.config/metasearch/searx-url.txt` | свой self-hosted SearXNG с включённым JSON (`search.formats: [html, json]`), например `http://127.0.0.1:8888`; при заданном URL входит в источники по умолчанию |
| `METASEARCH_RUSTXNG_URL` (или `RUSTXNG_URL`) | `~/.config/metasearch/rustxng-url.txt` | свой RustXNG (`/search?format=json`), например `http://127.0.0.1:29483`; дополнительный источник `rustxng`, включается явно в `--source` |
| `METASEARCH_RERANK_URL` (или `RERANK_URL`) | `~/.config/metasearch/rerank-url.txt` | URL HTTP-сервиса реранка (например `http://127.0.0.1:8788`); реранк по умолчанию выключен, `--rerank` включает; сервис может доставать текст страниц через `trafilatura`, если в документе передан `url` |
| `METASEARCH_CONFIG_DIR` | — | альтернативная папка с файлами ключей |

Без ключей работают: Bing RSS, DuckDuckGo HTML (капризен, см. ограничения), GitHub анонимно, Hugging Face, Hacker News.

## Быстрый старт

```bash
python metasearch.py "локальные LLM под 6 ГБ VRAM GGUF" --topic hw
python metasearch.py "152-ФЗ штрафы за персональные данные на сайте 2026" --topic sites --limit 5
python metasearch.py "MCP server search internet" --topic agents --days 30 --json
python metasearch.py "whisper" --source github,hf --limit 10
```

На Windows: `metasearch.cmd "запрос"` — то же самое.

```
Запрос: локальные LLM под 6 ГБ VRAM GGUF
Тема: Локальные модели под наше железо (6 ГБ GPU / CPU, Windows, Ubuntu)
Источники: bing: 10, github: 10, hn: 10, hf: 6, tavily: 10 · 2.3 с · найдено 10 (отсеяно темой: 10)

 1. [0.0331] github+hn  2026-12-21
    woct0rdho/transformers5-qwen3.5-recipe
    https://github.com/woct0rdho/transformers5-qwen3.5-recipe
    Qwen and DeepSeek low-VRAM LoRA training with GGUF base model | ★ 27 · Python
 ...
```

## Опции

| Опция | По умолчанию | Описание |
|---|---|---|
| `--source/-s` | `web[,searx],github,hf,hn` | группы `web`, `searx`, `rustxng`, `github`, `hf`, `hn` или движки `tavily`, `ddg`, `bing`, `searx`, `rustxng`; `searx` включается по умолчанию, если задан его URL; `rustxng` — только явно (`--source web,searx,rustxng,github,hf,hn`) |
| `--topic/-t` | `ai` | `ai`, `hw`, `sites`, `agents`, `search`, `any` |
| `--limit/-l` | 15 | максимум результатов |
| `--days` | 0 | отбросить датированные результаты старше N дней (результаты без даты остаются) |
| `--timeout` | 12 | таймаут на источники, секунд (источники опрашиваются параллельно) |
| `--rerank` / `--no-rerank` | выкл | переранжировать top-N cross-encoder'ом; по умолчанию ВЫКЛЮЧЕН (25.12: на живой выдаче портил порядок), `--rerank` включает при заданном URL сервиса |
| `--rerank-depth` | 20 | сколько верхних результатов переранжировать |
| `--rerank-timeout` | 10 | таймаут сервиса реранка, секунд (с загрузкой текста страниц) |
| `--rerank-text-depth` | 0 | для скольких верхних результатов сервер берёт текст страниц через `trafilatura`; 0 — только сниппеты (A/B 25.12: текст не улучшил выдачу и медленнее) |
| `--json` | — | полный отчёт JSON: `query`, `elapsed_sec`, `engines`, `filtered_out`, `rerank`, `results[]` |

Код возврата: 0 — есть результаты, 1 — пусто, 2 — ошибка аргументов.

## Как это работает

1. Адаптеры источников запускаются параллельно в `ThreadPoolExecutor`; падение или таймаут одного не ломает остальные (причина видна в строке «Источники»).
2. Результаты нормализуются: `title`, `url`, `snippet`, `date`, `engine`.
3. `canonical_url()` убирает `www`, `utm_*`, якоря, сортирует параметры — дубли из разных источников склеиваются.
4. RRF-ранжирование: `score = Σ 1/(60 + позиция)` по всем источникам; дубль получает плюс за каждый источник.
5. Тематический фильтр (`--topic`): в заголовке/сниппете должен быть ключевой термин темы (или результат пришёл из `github`/`hf`/`hn`, где поиск идёт по словам запроса); предпочтительным доменам — бонус к score. Отсеянные считаются в `filtered_out`. Дополнительно веб-результаты без единого термина запроса в заголовке/сниппете отбрасываются (`query_terms`, грубый стемминг для русского) — это отсекает мусор вроде форумов-заглушек с общим словом темы.
6. Для неанглийских запросов GitHub/HF/HN получают запрос из английских ключевых слов (`query_keywords`: известные термины вроде `gguf`, `whisper`, `ocr`, `mcp`, `rag` в приоритете). Если английских терминов нет, `english_query_keywords` переводит русский вопрос в 3–5 английских ключей через локальную LLM (`METASEARCH_QWEN_URL`, кэш `~/.config/metasearch/query_cache.json`). HF-модель остаётся, только если в её id/тегах есть ключи запроса.
7. Реранк (если задан URL и передан `--rerank`; по умолчанию выключен): top-20 результатов после тематического фильтра уходят одним `POST /rerank` на сервис; порядок top-20 сортируется по оценкам, у результатов появляется `rerank_score`. С `--rerank-text-depth N` (например 10) для первых N результатов передаётся `url`, и сервер (если у него установлена `trafilatura`) оценивает по началу основного текста страницы вместо сниппета; по умолчанию 0 — только `title+snippet`. Любая ошибка или таймаут — остаётся порядок RRF, причина пишется в `rerank.error`. Сервис — любой HTTP-сервер с двумя ручками:

```
GET  /health  -> {"ok": true, ...}
POST /rerank  {"query": "...", "docs": [{"title": "...", "snippet": "...", "url": "https://..."}, ...], "fetch_text": true}
              -> {"ok": true, "scores": [0.12, ...], "model": "...", "ms": 123, "total_ms": 456, "fetched": 8}
```

`fetch_text` необязателен (по умолчанию `true`); без `url` или при `fetch_text:false` оцениваются только `title` и `snippet`. `scores` всегда той же длины, что и `docs`.

Опорная модель для такого сервиса — мультиязычный cross-encoder `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` (118M, Apache-2.0, torch CPU): на MIRACL ru (100 запросов) nDCG@10 0,2092 → 0,2876 при реранке top-20 и 0,3076 при top-30; на CPU i5-3470 реранк top-20 занимает ~2,7 с на длинных пассажах и ~1 с на коротких сниппетах. A/B на своих 28 запросах (25.12.2026, оценка локальной Qwen3-8B): RRF nDCG@10 0,822 → реранк по сниппетам 0,901 (медиана 1,6 с) → реранк с текстом top-10 страниц 0,879 (медиана 4,5 с); поэтому текст страниц по умолчанию не запрашивается (`--rerank-text-depth 0`), а включается явно (`--rerank-text-depth 10`).

## MCP-сервер

`metasearch_mcp.py` — локальный stdio MCP-сервер (newline-delimited JSON-RPC 2.0, только stdlib) с инструментами `metasearch` (поиск) и `rate_link` (оценка ссылки в журнал полезности):

| Аргумент | Тип | Описание |
|---|---|---|
| `query` | string, обязателен | поисковый запрос |
| `topic` | `ai` / `hw` / `sites` / `agents` / `search` / `any` | тема, по умолчанию `ai` |
| `sources` | string | например `web,searx,github,hf,hn` |
| `limit` | 1..30 | по умолчанию 10 |
| `days` | integer ≥ 0 | фильтр по дате |
| `format` | `md` / `json` | по умолчанию `md` |
| `rerank` | boolean | переранжировать top-N (по умолчанию выключено; `true` — включить) |

`rate_link`: `url` (обязателен), `verdict` — `useful` / `partial` / `junk` (обязателен), `query`, `note` — пишет запись в тот же журнал полезности (`via=mcp`).

## Журнал полезности ссылок

Append-only JSONL: `~/.config/metasearch/usage.jsonl` (или `$METASEARCH_USAGE_LOG`) — локальные метки «полезно / частично / мусор» для будущей настройки весов источников и доменов (сейчас только собираются).

```bash
# оценить ссылку из выдачи (текст запроса — необязателен, попадёт в метку)
python metasearch.py "MCP stdio JSON-RPC initialize" \
  --mark https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle \
  --verdict useful --note "офсайт спецификации"
python metasearch.py --mark https://spam.example/x --verdict junk --note "мусор"
python metasearch.py --stats          # сводка по доменам/источникам/вердиктам
```

Экспорт слабых меток из старых данных (`feedback_from_history.py`): читает `candidates.jsonl` (кандидаты после отбора → `partial`, запрос и источник сохраняются), опционально `feed-digest.md` (IG/YT-вердикты → `junk/partial/useful`) и исключает URL, уже отмеченные вручную; пишет отдельный `usage-history.jsonl` (`via=history`, `strength=weak`):

```bash
python feedback_from_history.py --candidates worker/candidates.jsonl \
  --feed-digest docs/references/feed-digest.md --sample 20
# -> ~/.config/metasearch/usage-history.jsonl; --dry-run — только сводка
```

Подключение в OpenCode (`~/.config/opencode/opencode.json`):

```json
{
  "mcp": {
    "servers": {
      "metasearch": {
        "type": "local",
        "command": ["python", "-X", "utf8", "/path/to/metasearch_mcp.py"],
        "protocol": "legacy"
      }
    }
  }
}
```

Для клиентов с форматом `mcpServers` (Claude Desktop и др.):

```json
{
  "mcpServers": {
    "metasearch": { "command": "python", "args": ["-X", "utf8", "/path/to/metasearch_mcp.py"] }
  }
}
```

Проверка без клиента:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' | python -X utf8 metasearch_mcp.py
```

## Тесты

```bash
python tests/test_offline.py
```

Офлайн-тесты хелперов: `canonical_url`, `parse_sources`, `query_keywords`, `merge_results` (RRF и дедуп), `apply_topic` (включая тему `search`), реранк (`rerank_results`: перестановка по оценкам, откат при недоступном сервисе, URL из env).

## Ограничения и честные предупреждения

- **DuckDuckGo HTML** после серии запросов отвечает HTTP 202 (антибот) — тогда в выводе будет `ddg: DDG не отдал выдачу (антибот/202)`, веб закрывают Tavily и Bing. Парсинг DDG/Bing — для личного использования; в публичных продуктах используйте официальные API (Tavily, GitHub, Hugging Face, HN Algolia).
- **Tavily** из РФ доступен только через VPN-прокси `127.0.0.1:7890` (Clash/mihomo) — если прокси закрыт, источник пропускается с сообщением. Некоторые узлы заблокированы CloudFront (24.12: Германия — 403 `Request blocked`, Великобритания — работает). При `403 Request blocked` `metasearch.py` сам переключает узел Clash через API `127.0.0.1:9090` на рабочий (Великобритания и др.) и повторяет запрос — при условии, что прокси Clash открыт и его API доступен. 1 запрос = 1 кредит.
- **Bing RSS** иногда отдаёт мусор по редким запросам; тематический фильтр отсекает явно нерелевантное, но не всё.
- **HF API** ищет по подстрокам имён моделей, поэтому для общих фраз ключевое слово может дать неожиданные модели; для конкретных моделей (`whisper`, `ocr`, `qwen`) работает хорошо.
- **--days** фильтрует только результаты с датой; веб-выдача DDG/Bing дат обычно не даёт.
- Нет AI-сводки со ссылками, кэша, YouTube/Google News и веб-интерфейса — это возможные следующие шаги.

## Лицензия

MIT — см. `LICENSE`.
