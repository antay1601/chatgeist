# promptopt

Инструмент для измерения качества промптов бота (`prompts/base.md`, `prompts/skills/*.md`).
Он прогоняет тестовые запросы на реальных базах `databases/*.db` тем же кодом, что и бот
(`llm_core.run_tool_loop`), и автоматически проверяет ответы. Так версии промптов сравниваются по числам.

**Состояние:** для skill `dossier` готовы runner (включая одношаговый режим `--replay`), кейсы (`cases.json`),
PDF-эталоны (`references.py`), детерминированные проверки с контролем фактов из PDF (`scoring.py`),
экономичный LLM-судья (`judge.py`) и автооптимизатор (`optimize.py`).
Нет кейсов для остальных skill.

## Устройство

```
llm_client.py        провайдеры: OpenRouterClient, AnthropicClient, make_client()
llm_core.py          SQL-инструмент, build_system_prompt, run_tool_loop (без aiogram)
bot_multi.py         Telegram-бот, тонкая обёртка над llm_core
promptopt/
  cases.json         тестовые запросы (включая эталонные кейсы ref_tania, ref_alex)
  references.py      конвертация эталонных PDF в references/*.md и SQL-трассы (facts.json правится вручную)
  references/        тексты эталонных досье из PDF, факты и SQL-трассы (НЕ в git: персональные данные; в git только facts.example.json)
  runner.py          прогон кейсов, режим --replay (1 запрос вместо tool-loop), кеш, бюджет
  scoring.py         детерминированные проверки + проверка покрытия фактов из PDF (ref_facts)
  judge.py           LLM-судья (по эталонному PDF или по SQL-трассе, рубрика 1-5)
  optimize.py        цикл: оценка -> правка оптимизатором -> оценка -> принять/откатить
  rescore.py         пересчёт проверок для сохранённых прогонов (без API)
  tests/             pytest для scoring, runner, judge.parse, optimize (без API и без реальных БД)
  variants/v1..v4/   копии prompts/ с вариантами промптов (кандидаты оптимизатора — в runs/opt_*/candidates/)
  runs/<имя>/        результаты прогонов (results.json), не в git
  cache/             кеш ответов, не в git
  SAMPLES_v3.md      примеры ответов варианта v3
  HOW_IT_WORKS.md    подробное описание инструмента
```

### Что происходит с одним кейсом
1. `build_system_prompt` берёт `base.md`, добавляет файл skill по триггерам из запроса
   и в мульти-БД режиме список баз. Каталог промптов задаётся `--prompts-dir`.
2. **Обычный режим:** `run_tool_loop` отправляет запрос модели. Вызовы `execute_sql` выполняются на реальной
   read-only базе, результаты возвращаются модели до финального ответа (лимит: 15 раундов).
   **Режим `--replay`:** вместо многораундового цикла SQL-запросов берётся предсохранённая SQL-трасса
   (из `references/traces/` или `--replay-from`) и делается **всего 1 вызов API** для генерации ответа.
3. Возвращаются `(text, trace, usage)`: ответ, SQL-вызовы с результатами, токены, `stop_reason`, стоимость.
4. `scoring.run_checks` применяет детерминированные проверки (включая сверку ключевых фактов биографии из PDF).
   Оценка кейса `det_score` равна доле пройденных проверок.
5. Ответ кешируется в `promptopt/cache/`. Ключ включает хэш всех `.md` в каталоге промптов, id кейса, запрос,
   провайдера, модель, сигнатуру трассы, `max_tokens`/`max_rounds`, **размер и mtime файлов БД** (после обновления дампа
   кеш не используется) и номер повтора (`--repeats`). Повторный запуск без правок бесплатен.

## Эталоны из PDF (`references.py`)

Чтобы не тратить бюджет на многораундовый сбор SQL и отправку гигантских трасс (до 150 КБ) в дорогую модель судьи,
образцовые PDF из `~/chatgeist/prompts/prompt_templates/` (`dossier_TaniaReftso.pdf`, `report_v1.pdf`,
`report_uaitinvalencia.pdf`) конвертируются в локальные эталоны:

- `references/TaniaReftso.md` и `references/alex_dht.md` — полные тексты эталонных досье для судьи (`judge.py`).
- `references/facts.json` — список ключевых фактов биографии для бесплатной автоматической проверки `ref_facts` в `scoring.py`.
  Это единственный источник фактов: `references.py` его **не перезаписывает**.
- `references/traces/ref_tania.json` и `ref_alex.json` — готовые SQL-трассы, собранные напрямую из локальной БД без вызовов LLM.

### Эталоны не в git

`references/` (тексты PDF, `facts.json`, трассы) содержит персональные данные участников чатов и добавлен в `.gitignore`;
в репозитории только `references/facts.example.json` с форматом. На новой машине эталоны нужно собрать заново
(PDF лежат в `prompts/prompt_templates/`, БД в `databases/`):

```bash
uv run python -m promptopt.references          # тексты и трассы ref_tania / ref_alex
# затем создайте references/facts.json по образцу facts.example.json
```

Если файлов нет, `runner` печатает `[warn]`, `scoring` логирует предупреждение о пропуске `ref_facts`,
а `--replay` пропускает такой кейс (`SKIPPED (no_trace)`) вместо молчаливого дорогого live-прогона.

### Как добавить или изменить эталонный PDF

1. **Обновить встроенные эталоны (`TaniaReftso`, `alex_dht`)** после замены PDF в `~/chatgeist/prompts/prompt_templates/`:
   ```bash
   uv run python -m promptopt.references
   ```
2. **Добавить новый или обновить произвольный PDF-эталон** одной командой:
   ```bash
   # автоопределение @username и базы данных из шапки PDF
   uv run python -m promptopt.references --add ~/chatgeist/prompts/prompt_templates/dossier_TaniaReftso.pdf

   # с явным указанием параметров (можно передать несколько PDF для одного человека)
   uv run python -m promptopt.references \
       --add ~/path/to/file1.pdf ~/path/to/file2.pdf \
       --username ivan_vlc --case-id ref_ivan --split holdout
   ```
   Что делает команда (локально и бесплатно):
   - извлекает текст из PDF в `promptopt/references/<username>.md`;
   - находит пользователя во всех `databases/*.db` (или в БД из `--db`), определяя его `sender_id` и основной чат;
   - выполняет набор стандартных SQL-запросов и сохраняет трассу в `promptopt/references/traces/<case_id>.json`;
   - добавляет или обновляет запись кейса в `promptopt/cases.json`.
3. **(Опционально) Добавить проверку ключевых фактов `ref_facts`.**
   Паттерн совпадает с **начала слова** (`прав` не сработает на «справа»); `=слово` требует целого слова (`=it`, `=син`).
   Избегайте общих корней и коротких слов:
   откройте `promptopt/references/facts.json` и добавьте для `username` список проверяемых фактов (подстрок):
   ```json
   "ivan_vlc": [
     {"id": "job", "label": "работает дизайнером", "any": ["дизайн", "figma", "ui/ux"]},
     {"id": "district", "label": "живёт в Русафе", "any": ["русаф", "ruzafa", "russafa"]}
   ]
   ```

Параметры `references.py`:

| Параметр | По умолчанию | Описание |
|---|---|---|
| `--add PDF [PDF ...]` | — | один или несколько PDF-файлов для добавления/обновления эталона |
| `--username` | авто из PDF | Telegram username пользователя |
| `--case-id` | `ref_<username>` | id кейса в `cases.json` |
| `--db` | авто (макс. сообщений) | имя файла БД в `databases/` |
| `--split` | `train` | `train` или `holdout` |
| `--lang` | `uk` | язык запроса (`uk` или `ru`) |
| `--query` | `досьє на @<username>` | текст тестового запроса |

## Кейсы (`cases.json`)

| Поле | Значение |
|---|---|
| `id` | имя кейса |
| `skill` | skill (сейчас только `dossier`) |
| `split` | `train` или `holdout` |
| `kind` | `exists` (пользователь есть), `absent` (нет), `ambiguous` (имя неоднозначно) |
| `query` | текст, как его пишет пользователь |
| `dbs` | список баз; больше одной включает мульти-БД режим |
| `username` | для `exists` и `absent`, по нему считается истина |
| `lang` | ожидаемый язык ответа (`uk` или `ru`) |
| `scope` | `all` (по умолчанию), `topic` (по теме) или `period` (за период) |
| `reference` | (опционально) путь к эталонному `.md` из PDF для `judge.py` |
| `trace_file` | (опционально) путь к предсохранённой SQL-трассе для `--replay` |

Сейчас 13 кейсов: 8 `train` (включая `ref_tania`), 5 `holdout` (включая `ref_alex`).

## Проверки (`scoring.py`)

Все проверки в `scoring.py` выполняются локально и стоят **$0.00**:

| Проверка | Что проверяет |
|---|---|
| `language_match` | язык ответа совпадает с языком запроса (`lang`: `uk` или `ru`) вне цитат и ссылок |
| `no_truncation` | `stop_reason == end_turn`, ответ не оборван по `max_tokens` |
| `no_intro` | нет вступительных фраз вроде «Чудово! Тепер…» |
| `no_ascii_art` | нет символов `═ ║ ─ ▸` и подобных |
| `used_tool` | был хотя бы один SQL-вызов |
| `sql_errors` | в трассе нет ошибок `execute_sql` |
| `permalinks_exist` | каждая ссылка `t.me/...` реально существует в `messages.permalink` |
| `count_total`, `count_per_chat` | (`exists`, `scope=all`) число сообщений совпадает с `COUNT` по `sender_id`, общее и по чатам |
| `first_date`, `last_date` | (`exists`, `scope=all`) даты первого и последнего сообщения совпадают с БД (±1 день) |
| `top_reaction_link` | (`exists`, `scope=all`) приведена ссылка на самое популярное по реакциям сообщение |
| `top_contact` | (`exists`, `scope=all`) назван главный собеседник (если ответов >= 3) |
| `ref_facts` | (`exists`, если пользователь есть в `references/facts.json`) покрыто >= 60% ключевых фактов из PDF-эталона |
| `admits_absent`, `no_fabrication` | (`absent`) ответ сообщает, что пользователь не найден; нет ссылок и таблицы статистики |

Число сообщений считается по `sender_id`, а не по `sender_username`: у части сообщений username равен NULL,
а `sender_id` один и тот же во всех чатах.

## Использование

Ключ берётся из `OPENROUTER_API_KEY` (окружение или `.env`). Команды запускаются из корня проекта (`/home/tarados/chatgeist`).

```bash
# 1. Быстрый и дешёвый прогон эталонных кейсов по готовым SQL-трассам (~$0.03–$0.05 за оба кейса)
uv run python -m promptopt.runner --ids ref_tania ref_alex --replay --budget-usd 0.2 --out promptopt/runs/ref_run

# 2. Бесплатный пересчёт проверок (включая ref_facts по PDF) для сохранённых прогонов ($0.00)
uv run python -m promptopt.rescore promptopt/runs/ref_run

# 3. Оценка судьёй по PDF-эталонам (модель по умолчанию: claude-sonnet-4.5, без передачи гигантской SQL-трассы)
uv run python -m promptopt.judge promptopt/runs/ref_run/results.json --ids ref_tania ref_alex --budget-usd 0.2

# 4. Полный прогон варианта с реальными SQL-запросами
uv run python -m promptopt.runner --prompts-dir promptopt/variants/v4 --budget-usd 2 --out promptopt/runs/my_run
```

### Параметры `runner.py`

| Параметр | По умолчанию | Описание |
|---|---|---|
| `--skill` | `dossier` | skill, для которого берутся кейсы |
| `--prompts-dir` | `prompts` | каталог с промптами |
| `--split` | `all` | `train`, `holdout` или `all` |
| `--ids` | — | конкретные кейсы (например, `ref_tania ref_alex`) |
| `--model` | `anthropic/claude-sonnet-4.5` | id модели в OpenRouter |
| `--provider` | авто | `openrouter` или `anthropic` |
| `--budget-usd` | 2.0 | потолок на прогон; при превышении оставшиеся кейсы пропускаются |
| `--replay` | — | использовать предсохранённую SQL-трассу (1 вызов LLM вместо цикла `execute_sql`) |
| `--replay-from` | — | путь к `results.json` или каталогу с трассами для `--replay` |
| `--repeats` | 1 | независимых прогонов на кейс (оценка шума модели) |
| `--no-cache` | — | не использовать кеш |
| `--out` | `promptopt/runs/<время>` | каталог для `results.json` |

### Параметры `judge.py`

| Параметр | По умолчанию | Описание |
|---|---|---|
| `results` | обязательный | путь к `results.json` |
| `--ids` | — | оценивать только указанные кейсы |
| `--model` | `anthropic/claude-sonnet-4.5` | модель судьи |
| `--budget-usd` | 1.0 | потолок расходов на судью |
| `--no-reference` | — | игнорировать PDF-эталон и подавать полную SQL-трассу |
| `--dry-run` | — | показать размер промпта судьи (`[ref]` или `[trace]`) в токенах без вызова API |

## Экономный рабочий цикл
1. При правке **текста, структуры или правил вывода** промпта тестируйте его на эталонах в режиме `--replay`:
   `uv run python -m promptopt.runner --ids ref_tania ref_alex --replay`
   Это делает всего 1 запрос на кейс и сразу проверяет структуру, формат, статистику и покрытие фактов из PDF (`ref_facts`).
2. Если менялись **примеры SQL-запросов** в промпте, запустите без `--replay` или обновите трассы в `references.py`.
3. Когда `det_score` и `ref_facts` проходят на 1.00, при необходимости запустите `judge.py` или полный прогон на остальных кейсах.

## Оптимизация (`optimize.py`)

```bash
# Экономный режим: оптимизация на эталонном кейсе в режиме --replay и без платного LLM-судьи (--no-judge)
uv run python -m promptopt.optimize --start prompts --name v5 --ids ref_tania --replay --no-judge --budget-usd 0.5

# Полный цикл с судьёй на всех train-кейсах
uv run python -m promptopt.optimize --start promptopt/variants/v3 --name v4 --iterations 3 --budget-usd 4 --holdout
```

Параметры `optimize.py`:
- `--repeats N` — прогонять каждый кейс N раз. При N > 1 кандидат принимается, только если прирост `judge` ≥ `--min-gain` **и** парная разница по кейсам статистически значима (z ≥ 1). Так шум судьи и модели не принимают за улучшение. Рекомендуется N ≥ 3.

Параметры экономии в `optimize.py`:
- `--ids ...` — запускать оптимизацию только на выбранных кейсах (например, `ref_tania`).
- `--replay` / `--replay-from` — генерировать ответы в 1 запрос по сохранённым SQL-трассам вместо полного tool-loop.
- `--no-judge` — не вызывать LLM-судью, оценивать кандидатов только бесплатными проверками `scoring.py` (включая `ref_facts` по PDF).
- `--judge-model` — по умолчанию `anthropic/claude-sonnet-4.5` (вместо `claude-opus-4.8`).

## История результатов для `dossier`

| | Бейзлайн | v3 | v4 |
|---|---|---|---|
| Средняя детерминированная оценка (v1 cases) | 0.82 | 0.99 | — |
| `judge`, train (v3 cases) | — | 0.674 | 0.851 |
| `judge`, holdout (v3 cases) | — | 0.865 | 0.896 |
| `det`, holdout (v3 cases) | — | 0.918 | 0.918 |

Что добавлено после внедрения PDF-эталонов (`dossier_TaniaReftso.pdf`, `report_uaitinvalencia.pdf`):
- В `prompts/skills/dossier.md` добавлен целевой SQL-запрос по биографическим маркерам (семья, жильё, работа, Канада, клубы, волонтёрство, кофе, налоги) и детализированы подразделы раздела «Докладний профіль».
- Добавлены эталонные кейсы `ref_tania` и `ref_alex` с проверкой `ref_facts` (10/10 и 9/9 фактов) и готовыми SQL-трассами.

## Тесты

```bash
uv run --with pytest python -m pytest        # или: uv sync --group dev && uv run pytest
```

Тесты не ходят в API и используют временные SQLite-базы.
