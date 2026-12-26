# metasearch — метапоиск по интернету под узкую тему

Один запрос → параллельно несколько источников → дедупликация по URL → единый ранжированный список за 1–4 секунды (с реранком +0,5–2 с). Только стандартная библиотека Python 3.10+, без зависимостей.

- **Источники:** `web` (Tavily + DuckDuckGo HTML + Bing RSS), `searx` (свой SearXNG JSON API, если задан URL), `rustxng` (свой RustXNG, опционально по `--source rustxng`), `github` (GitHub Search API), `hf` (Hugging Face API моделей), `hn` (Hacker News Algolia).
- **Темы:** `ai` (по умолчанию: ИИ-инструменты, модели, сервисы), `hw` (локальные модели под слабое железо: 6 ГБ GPU/CPU), `sites` (сайты, SEO/GEO/AEO, 152-ФЗ), `agents` (агенты, OpenCode, скиллы, MCP), `search` (всё про поиск: поисковые системы и движки, выдача, ранжирование, реранк, эмбеддинги, RAG, краулеры), `any` (без фильтра).
- **Для русских запросов** GitHub/HF/HN ищутся по вытащенным английским ключевым словам.
- **Staged-источники:** медленные (crossref, youtube, packagist, grepapp, internetarchive) запускаются второй волной, только если быстрые дали меньше `--limit` результатов (`--no-staged` — всегда параллельно).
- **Authority-приор** (по умолчанию ВЫКЛ: A/B на fusion_eval дал nDCG@10 0.825→0.781): множитель доверия домену — `docs.*`/`developer.*`/`learn.*`/`help.*`/`support.*` ×1.10, github/gitlab/arxiv/wikipedia/stackoverflow/HF/npm/crates/pypi/packagist/dockerhub/readthedocs/gitbook ×1.06, форумы (`forum.*`, otvet.mail.ru, znanija…) ×0.90; включается `--authority`.
- **Слияние:** canonical URL (без www, utm, якоря), RRF score `Σ 1/(60+rank)`, у дубля источники склеиваются (`tavily+github`).
  Для источников с собственной числовой оценкой (`native_score`: звёзды GitHub, downloads HF, points HN, цитаты OpenAlex, score StackExchange, downloads crates/packagist, pulls Docker Hub, score npm) добавляется DBSF-бонус (нормировка μ±3σ в логарифме, `--native-alpha`, по умолчанию 0.01, 0 — чистый RRF).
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
| `--source/-s` | `web[,searx],github,hf,hn[,rustxng],wikipedia,stackexchange` | группы `web`, `searx`, `rustxng`, `github`, `hf`, `hn`, `wikipedia`, `stackexchange` или движки `tavily`, `ddg`, `bing`, `searx`, `firecrawl`, `mwmbl`, `bingnews`, `rustxng`, `github`, `hf`, `hn`, `wikipedia`, `stackexchange`; `web` = tavily, ddg, bing, firecrawl, mwmbl, bingnews; `searx` и `rustxng` включаются по умолчанию, если заданы их URL; news-интент → SearXNG `categories=general,news` |
| `--topic/-t` | `ai` | `ai`, `hw`, `sites`, `agents`, `search`, `any` |
| `--limit/-l` | 15 | максимум результатов |
| `--days` | 0 | отбросить датированные результаты старше N дней (результаты без даты остаются) |
| `--timeout` | 12 | таймаут на источники, секунд (источники опрашиваются параллельно) |
| `--rerank` / `--no-rerank` | выкл | переранжировать top-N cross-encoder'ом; по умолчанию ВЫКЛЮЧЕН (25.12: на живой выдаче портил порядок), `--rerank` включает при заданном URL сервиса |
| `--rerank-depth` | 20 | сколько верхних результатов переранжировать |
| `--rerank-timeout` | 10 | таймаут сервиса реранка, секунд (с загрузкой текста страниц) |
| `--rerank-text-depth` | 0 | для скольких верхних результатов сервер берёт текст страниц через `trafilatura`; 0 — только сниппеты (A/B 25.12: текст не улучшил выдачу и медленнее) |
| `--max-per-host` | 3 | не больше N результатов на сайт (github/hf/hn не ограничиваются), лишние переносятся вниз; 0 — выключить |
| `--no-cooldown` | вкл | не пропускать источники, ушедшие на кулдаун после ошибок (состояние в `~/.config/metasearch/source_state.json`, env `METASEARCH_STATE_PATH`) |
| `--explain` | — | в таблице и JSON (`results[].breakdown`) показать разбивку score: `rrf`, `consensus`, `consensus_mult`, `topic_mult`, `freshness_mult`, `final` |
| `--tavily-extract` | 0 | после поиска достать текст топ-N URL через Tavily `/extract` (basic, 1 кредит/5 URL; нужен ключ и VPN-прокси); текст заменяет сниппет (`snippet_extracted=tavily`), сначала берётся из кэша страниц (`cache`/`from_cache`) |
| `--fetch-text` | 0 | прочитать текст топ-N страниц (кэш с TTL или Firecrawl `/v2/scrape` markdown) и заменить сниппет пассажем (`snippet_from_page`, `snippet_extracted`) |
| `--qwen` | выкл | понимание запроса локальной Qwen3-8B (`qwen_understand`: интент, исправление опечаток, сущности, синонимы, EN; кэш `~/.config/metasearch/qwen_understand.json`) и для вопросов короткий `qwen_answer` по сниппетам; в отчёте `qwen`, `qwen_answer`, `intent.source` |
| `--json` | — | полный отчёт JSON: `query`, `elapsed_sec`, `engines`, `unresponsive[]`, `filtered_out`, `max_per_host`, `rerank`, `results[]` |

Код возврата: 0 — есть результаты, 1 — пусто, 2 — ошибка аргументов.

## Как это работает

1. Адаптеры источников запускаются параллельно в `ThreadPoolExecutor`; падение или таймаут одного не ломает остальные (причина видна в строке «Источники»).
2. Результаты нормализуются: `title`, `url`, `snippet`, `date`, `engine`.
3. `canonical_url()` убирает `www`/`m.`/`mobile.`/`amp.`, `utm_*`, `amp`, якоря, хвосты `/amp` и `/print`, порты по умолчанию, сортирует параметры — дубли из разных источников склеиваются; дополнительно near-дубли заголовков (Dice на 4-граммах символов: ≥0.90 в пределах хоста, ≥0.97 между хостами) сливаются, чужие URL пишутся в `merged_urls`.
4. Взвешенное RRF-ранжирование по кластерам источников: `score_rrf = Σ вес_кластера/(60 + лучший ранг кластера)`; DDG и Bing считаются одним кластером `bing_cluster` (DDG берёт ссылки в основном из Bing); веса `tavily 1.2, searx 1.15, rustxng/github/hf/bing_cluster 1.0, hn 0.9`. Консенсус: `consensus_mult = 1 + 0.5·(n−1)/n` для `n` независимых кластеров, `score = score_rrf · consensus_mult`. В `results[]` пишутся `score_rrf`, `consensus`, `consensus_mult`, `cluster_names`, `merged_urls`; `--explain` добавляет `breakdown`.
4a. Кулдауны источников: после ошибки источник пропускается на время в зависимости от класса (`captcha` 86400 с, `rate_limit`/`blocked` 3600, `timeout` 300, `network` 180, `other` 300; повтор — backoff ×2 до 15 суток); успех сбрасывает серию. Состояние — `~/.config/metasearch/source_state.json` (`METASEARCH_STATE_PATH`), пропущенные видны в `engines[e].skipped` и `unresponsive[]`, отключается `--no-cooldown`.
4b. Мини-DSL операторов в запросе: `site:`, `-site:`, `filetype:`, `intitle:`, `inurl:`, `after:`, `before:`, `date:>YYYY-MM-DD`, `lang:xx` (`lang` передаётся в SearXNG `language` и DDG `kl`) — вырезаются в `filters`, в движки уходит очищенный запрос; `apply_dsl_filters()` отбрасывает не подходящие по домену/расширению/заголовку/URL/дате (даты — только у датированных, без даты остаются; счётчик `dsl_filtered_out`). `!bang` в начале (`!gh`, `!hf`, `!hn`, `!sx`, `!ddg`, `!bing`, `!tx`, `!rx`, `!w`) переключает источники. `detect_intent()` без LLM определяет news/question/comparison/local/general; для news `freshness_boost()` поднимает датированные свежие результаты (до 3 дней ×1.25, до 7 ×1.125). `pick_passage()` выбирает предложение сниппета с максимумом терминов запроса (`snippet_passage`), `build_featured_answer()` для вопросов собирает ответ из согласия топ-3–5 сниппетов (`featured_answer`: text, sources, confidence consensus/single).
4c. Правки источников (25.12.2026): Tavily — `include_usage`, `time_range` из `--days`, `topic=news` для новостных запросов, score-фильтр ≥0.5 с откатом, лог кредитов (`~/.config/metasearch/tavily_usage.jsonl`), 429 с Retry-After, 432/433/434; DDG HTML — `kl=ru-ru` для кириллицы / `wt-wt`, `kp=-1`, `df` из `--days`, `q` ≤499; Bing RSS — запрос чистится от `site:/filetype:/кавычек`; GitHub — `stars:>10 archived:false` (+`pushed:>DATE` при `--days`), откат без звёзд при пустой выдаче; HF — токен `HF_TOKEN`/`hf-token.txt` в Authorization; HN — `tags=story`, `numericFilters=created_at_i>…,points>5`, при `--days` — `search_by_date`; `wikipedia` (MediaWiki API `list=search`, ru/en по языку запроса) и `stackexchange` (`/2.3/search/advanced`, stackoverflow, `filter=withbody`, `answers=1`, gzip) — в default-источниках; bangs `!wiki`, `!so`.
4c2. Уточнения v0.8.4: GitHub добавляет `in:name,description,readme` (q≤256); HF — `filter` по pipeline-тегу (tts/asr/ocr/diffusion) и `sort=trendingScore` для news; Tavily — env `METASEARCH_TAVILY_DEPTH`, `METASEARCH_TAVILY_EXCLUDE`.
4c3. Уточнения v0.8.5: SearXNG news-запрос идёт по явному списку `SEARX_NEWS_ENGINES` (web bing/duckduckgo/brave/yandex + bing news/duckduckgo news/google news/reuters/wikinews/brave.news) вместо `categories=general,news`; Firecrawl — env `METASEARCH_FIRECRAWL_CATEGORIES` (research|pdf|developer|gov), `METASEARCH_FIRECRAWL_EXCLUDE` (excludeDomains), у scrape — `METASEARCH_SCRAPE_INCLUDE_TAGS`/`METASEARCH_SCRAPE_EXCLUDE_TAGS`; RustXNG — env `METASEARCH_RUSTXNG_ENGINES` (+`strict_engines=1`, снять `METASEARCH_RUSTXNG_STRICT=0`), `METASEARCH_RUSTXNG_EXPLAIN=1`; Wikipedia — env `METASEARCH_WIKI_WHAT` (text|title|nearmatch), `METASEARCH_WIKI_SORT` (relevance|last_edit|create_timestamp|incoming_links|title_natural). В `--help` выведены операторы, bangs, env и особенности движков (DDG POST, Bing RSS чистка, Yandex через SearXNG, Tavily через VPN, операторы CirrusSearch в Wikipedia).
4e. Qwen-понимание запроса (25.12.2026): `qwen_chat(system, user, timeout, max_tokens)` — один запрос к локальной Qwen3-8B (`METASEARCH_QWEN_URL`, `METASEARCH_QWEN_MODEL`, `enable_thinking: false`); `qwen_understand(query)` — JSON `{intent, corrected, entities, synonyms, en_query}` с кэшем `~/.config/metasearch/qwen_understand.json` (`METASEARCH_QWEN_CACHE`, `METASEARCH_QWEN_TIMEOUT`=8 с), при любой ошибке `None`; `_parse_qwen_json()` чистит markdown-обёртки и валидирует поля. `--qwen` в `search()`: если Qwen предложил `corrected` — запрос исправляется; интент берётся от Qwen (если Qwen вернул `general`, а эвристика нет — `source="qwen+heuristic"`); для интента `question` — `qwen_answer()` по топ-4 сниппетам (ответ только по фрагментам, иначе «В найденном ответа нет»). В отчёте `qwen`, `qwen_answer`, `intent.source`.
4d. Кэш страниц с TTL (25.12.2026): `~/.config/metasearch/page_cache.json` (env `METASEARCH_PAGE_CACHE`, TTL `METASEARCH_PAGE_TTL` = 86400 с, до 500 записей, ключ — canonical URL; `cache_put_page`/`cache_get_page`/`page_cache_stats`). `fetch_page_text()` берёт текст из свежего кэша или через Firecrawl `/v2/scrape` (markdown, onlyMainContent) и кладёт в кэш; `--fetch-text N` заменяет сниппеты топ-N очищенным markdown-пассажем (`_clean_markdown` + `pick_passage`, поля `snippet_from_page`/`snippet_extracted`, отчёт `page_text`); `--tavily-extract` тоже сначала смотрит кэш и пополняет его (`from_cache`/`extracted`).
5. Тематический фильтр (`--topic`): в заголовке/сниппете должен быть ключевой термин темы (или результат пришёл из `github`/`hf`/`hn`, где поиск идёт по словам запроса); предпочтительным доменам — бонус к score (`topic_multiplier`). Отсеянные считаются в `filtered_out`. Дополнительно веб-результаты без единого термина запроса в заголовке/сниппете отбрасываются (`query_terms`, грубый стемминг для русского) — это отсекает мусор вроде форумов-заглушек с общим словом темы. Затем diversity cap: до 3 результатов на сайт (`--max-per-host`, github/hf/hn не ограничиваются), лишние переносятся вниз (`diversity_moved`).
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

## Свой индекс (`own`) и YouTube (`youtube`) — с v0.9.1

- `own` — поиск по своему индексу SQLite FTS5 (ownindex): путь из `METASEARCH_OWN_DB` или `~/.config/opencode/ownindex-db.txt`,
  по умолчанию `ownindex/data/ownindex.sqlite3` рядом с `metasearch.py`; входит в default-источники, если БД есть; вес 1.05;
  русский запрос к англ. корпусу при 0 результатов переводится через локальную Qwen (`translate_query_keywords`).
  Опечатки: если строгий поиск пуст, слова вне словаря корпуса (`spell_vocab`) заменяются ближайшими по
  Дамерау-Левенштейну, второй проход помечается полем `spell_fix`.
  `--source own`, bang `!own`. `--own-rerank` (env `METASEARCH_OWN_RERANK=1`) — двухфазный поиск:
  BM25-пул кандидатов, затем cross-encoder сервиса реранка переставляет top-10; при ошибке/таймауте остаётся BM25-порядок.
  Гибрид BM25 + векторный косинус (модель e5-small на сервисе эмбеддингов, URL из `embed-url.txt`/`METASEARCH_EMBED_URL`;
  max-косинус по чанкам `chunk_vec`, если они есть, иначе doc-векторы `pages_vec`; numpy ускоряет чанки, без него —
  чистый Python) с адаптивными весами включён по умолчанию; выключить — `--no-own-hybrid` или `METASEARCH_OWN_HYBRID=0`;
  без сервиса/векторов — откат на BM25.
- `youtube` — `yt-dlp ytsearchN` (метаданные, скоринг свежесть/просмотры/лайки), через прокси `METASEARCH_YT_PROXY`
  (по умолчанию `http://127.0.0.1:7890`); без прокси — ошибка в `engines`, выдача не падает; `--source youtube`, `!yt`.
- Краулер и наполнение индекса — `C:\Projects\tools\search\ownindex` (соседний проект, не в этом репозитории): `crawl`, `youtube`.

## Новые источники v0.10.0 (26.12.2026)

Группы `--source` (не входят в default, подключаются явно; bangs в скобках):
- `academic` — OpenAlex, Crossref, arXiv, Europe PMC, DOAJ, PubMed (`!pm`), Semantic Scholar (`!s2`, нужен ключ) (`!acad`);
- `archive` — Internet Archive, Open Library (`!arch`);
- `code` — GitHub Code Search (нужен `github-token.txt`/`GITHUB_TOKEN`), grep.app (`!code`);
- `packages` — npm, crates.io, Packagist, Docker Hub (`!pkg`);
- `rutube` — Rutube API (русское видео, из РФ) (`!rt`).
Все они помечены `query_engine` (тематический фильтр их не отбрасывает). Crossref отвечает медленно (~11 с), grep.app нестабилен (таймаут попытки ограничен 5 с) — их ошибки не ломают выдачу. Без ключей работают OpenAlex, arXiv, Europe PMC, DOAJ, Crossref, Internet Archive, Open Library, npm, crates, Packagist, Docker Hub, Rutube. Для OpenAlex вежливый пул: `METASEARCH_CONTACT=email`.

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
- Нет AI-сводки со ссылками и веб-интерфейса — это возможные следующие шаги; YouTube-результаты идут отдельным источником `youtube`, Google News — через SearXNG (news-интенты).

## Лицензия

MIT — см. `LICENSE`.
