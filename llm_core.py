"""
Ядро работы с Claude: SQL-инструмент, промпты, skills и tool-цикл.

Не зависит от aiogram и не требует токенов в окружении — используется
и Telegram-ботом (bot_multi.py), и оффлайн-инструментами (promptopt).
"""

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

DB_ROOT = Path("databases")
PROMPTS_DIR = Path("prompts")
DEFAULT_MAX_TOKENS = 4096

# SQL Tool для Claude
SQL_TOOL = {
    "name": "execute_sql",
    "description": "Выполняет SQL запрос к базе данных SQLite с сообщениями Telegram чата. "
                   "Используй SELECT для чтения данных. "
                   "Таблица messages содержит поля: id, timestamp, date_iso, message (текст), "
                   "sender_id, sender_username, sender_display_name, "
                   "reply_to_msg_id, reactions_count, reactions_detail, views, forwards, permalink.",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "SQL запрос для выполнения (только SELECT)"
            }
        },
        "required": ["query"]
    }
}

# SQL Tool для мульти-БД режима (с параметром database)
SQL_TOOL_MULTI = {
    "name": "execute_sql",
    "description": "Выполняет SQL запрос к указанной базе данных SQLite с сообщениями Telegram чата. "
                   "Используй SELECT для чтения данных. "
                   "ВАЖНО: указывай параметр database — имя файла БД, к которой направлен запрос. "
                   "Таблица messages содержит поля: id, timestamp, date_iso, message (текст), "
                   "sender_id, sender_username, sender_display_name, "
                   "reply_to_msg_id, reactions_count, reactions_detail, views, forwards, permalink.",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "SQL запрос для выполнения (только SELECT)"
            },
            "database": {
                "type": "string",
                "description": "Имя файла базы данных (например, 'ukrainciuvalencii.db')"
            }
        },
        "required": ["query", "database"]
    }
}

# Конфигурация Skills
SKILLS = {
    "dossier": {
        "triggers": ["досьє", "досье", "профиль", "профіль", "кто такой", "кто такая", "хто такий", "хто така", "інформація про", "информація про", "информация о", "информация про",
                     "розкажи про користувача", "расскажи о пользователе"],
        # Широкие фразы: срабатывают только если в запросе есть @username (иначе «розкажи про погоду» попало бы в dossier)
        "mention_triggers": ["розкажи про", "расскажи о", "расскажи про", "що відомо про", "что известно о", "что известно про",
                             "що пише", "что пишет", "це хто", "хто це", "кто это", "это кто"],
        "file": "skills/dossier.md"
    },
    "search": {
        "triggers": ["найди", "пошук", "де згадується", "хто писав про", "знайти повідомлення"],
        "file": "skills/search.md"
    },
    "top": {
        "triggers": ["топ", "рейтинг", "найкращі", "кращі", "лучшие", "популярні"],
        "file": "skills/top.md"
    }
}


def execute_sql(db_path: str, query: str) -> str:
    """
    Выполняет SQL запрос к базе данных.
    Возвращает результат в виде JSON строки.

    Безопасность:
    - Только SELECT запросы
    - Запрещены ATTACH, PRAGMA и другие опасные команды
    - Ограничение на размер результата
    - Read-only соединение
    """
    query_lower = query.strip().lower()

    # Проверка: только SELECT
    if not query_lower.startswith("select"):
        logger.warning(f"Отклонён не-SELECT запрос: {query[:100]}")
        return json.dumps({"error": "Разрешены только SELECT запросы"}, ensure_ascii=False)

    # Проверка: запрещённые конструкции
    forbidden_patterns = [
        'attach', 'detach',      # Подключение других БД
        'pragma',                 # Системные команды
        'vacuum', 'reindex',      # Обслуживание БД
        'create', 'drop', 'alter',# DDL команды
        'insert', 'update', 'delete', 'replace',  # DML команды
        'load_extension',         # Загрузка расширений
        ';',                      # Множественные запросы
    ]

    for pattern in forbidden_patterns:
        if pattern in query_lower:
            logger.warning(f"Отклонён запрос с запрещённым паттерном '{pattern}': {query[:100]}")
            return json.dumps({"error": f"Запрещённая операция: {pattern}"}, ensure_ascii=False)

    try:
        # Read-only соединение через URI
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Ограничение времени выполнения (5 секунд)
        conn.execute("PRAGMA busy_timeout = 5000")

        cursor.execute(query)
        rows = cursor.fetchall()
        conn.close()

        # Конвертируем в список словарей
        result = [dict(row) for row in rows]

        # Ограничиваем размер результата
        result_json = json.dumps(result, ensure_ascii=False, default=str)
        if len(result_json) > 50000:
            result = result[:100]
            result_json = json.dumps(result, ensure_ascii=False, default=str)
            result_json = result_json[:-1] + ', {"_warning": "Результат обрезан до 100 записей"}]'

        return result_json

    except sqlite3.Error as e:
        logger.error(f"SQL ошибка: {e}, запрос: {query[:100]}")
        return json.dumps({"error": str(e)}, ensure_ascii=False)


def load_prompt(filename: str, prompts_dir: Path = PROMPTS_DIR) -> str:
    """
    Загружает промпт из файла.

    Args:
        filename: Имя файла относительно prompts_dir (например, "base.md" или "skills/dossier.md")
        prompts_dir: Каталог с промптами

    Returns:
        Содержимое файла или пустую строку если файл не найден
    """
    prompt_path = Path(prompts_dir) / filename
    if prompt_path.exists():
        return prompt_path.read_text(encoding="utf-8")
    logger.warning(f"Промпт не найден: {prompt_path}")
    return ""


def detect_skill(query: str) -> str | None:
    """
    Определяет, какой skill использовать на основе запроса.

    Args:
        query: Текст запроса пользователя

    Returns:
        Имя skill или None если подходящий не найден
    """
    query_lower = query.lower()

    for skill_name, skill_config in SKILLS.items():
        for trigger in skill_config["triggers"]:
            if trigger in query_lower:
                logger.info(f"Обнаружен skill: {skill_name} (триггер: '{trigger}')")
                return skill_name
        if "@" in query_lower:
            for trigger in skill_config.get("mention_triggers", []):
                if trigger in query_lower:
                    logger.info(f"Обнаружен skill: {skill_name} (триггер с @: '{trigger}')")
                    return skill_name

    return None


def build_system_prompt(
    db_filename: str,
    question: str,
    multi_db: bool = False,
    available_databases: list[dict] | None = None,
    prompts_dir: Path = PROMPTS_DIR,
) -> tuple[str, str | None]:
    """
    Формирует системный промпт для Claude.

    Args:
        db_filename: Имя файла БД (для single-db режима)
        question: Вопрос пользователя
        multi_db: Включён ли мульти-БД режим
        available_databases: Список доступных БД (для мульти-БД)

    Returns:
        Tuple (system_prompt, skill_name)
    """
    # Загружаем базовый промпт
    base_prompt = load_prompt("base.md", prompts_dir)
    if not base_prompt:
        base_prompt = """Ты — аналитик данных Telegram-чатов.
Используй инструмент execute_sql для выполнения SQL запросов к базе данных.
Таблица messages содержит: id, timestamp, date_iso, message, sender_id, sender_username, sender_display_name, reply_to_msg_id, reactions_count, reactions_detail, views, forwards, permalink.
Отвечай на украинском языке. Форматируй ответы простым текстом. Используй эмодзи для структурирования."""

    # Убираем {db_path} если есть - теперь используем tool
    base_prompt = base_prompt.replace("{db_path}", "через execute_sql")

    # Определяем skill
    skill_name = detect_skill(question)
    skill_prompt = ""

    if skill_name and skill_name in SKILLS:
        skill_file = SKILLS[skill_name]["file"]
        skill_prompt = load_prompt(skill_file, prompts_dir)
        if skill_prompt:
            logger.info(f"Загружен skill: {skill_name}")

    # Собираем промпт
    system_prompt = base_prompt
    if skill_prompt:
        system_prompt += f"\n\n---\n\n{skill_prompt}"

    # Мульти-БД инструкции
    if multi_db and available_databases:
        db_list_str = "\n".join(
            f"- `{db['filename']}` — чат **{db['name']}**"
            for db in available_databases
        )
        multi_db_section = f"""

---

## Мульти-БД режим

У тебя есть доступ к нескольким базам данных (чатам). При каждом вызове `execute_sql` указывай параметр `database` — имя файла БД.

### Доступные базы данных:
{db_list_str}

### Инструкции:
1. Сначала проверь, существует ли пользователь в каждой из баз данных (SELECT по username/display_name)
2. Собирай данные из всех БД, где пользователь найден
3. В итоговом досье объединяй информацию из всех чатов
4. Указывай, из какого чата получена информация (например: "В чаті ukrainciuvalencii...")
5. Статистику показывай отдельно по каждому чату и суммарно
"""
        system_prompt += multi_db_section

    return system_prompt, skill_name


# ============================================================================
# TOOL-ЦИКЛ
# ============================================================================

async def run_tool_loop(
    client,
    question: str,
    history: list[dict],
    db_filename: str,
    *,
    model: str,
    multi_db_list: list[dict] | None = None,
    db_root: Path = DB_ROOT,
    prompts_dir: Path = PROMPTS_DIR,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_rounds: int | None = None,
    before_tool_round: Callable[[int, float], Awaitable[None]] | None = None,
) -> tuple[str, list[dict], dict]:
    """
    Запрос к Anthropic API с tool use (execute_sql) в цикле.

    Args:
        client: объект с методом complete() (см. llm_client.make_client)
        before_tool_round: async hook(iteration, elapsed_sec), вызывается перед каждым
            раундом tool use; может бросить исключение (например CancelledError) для отмены.
        max_rounds: предел раундов tool use (None = без ограничений, как в боте).

    Returns:
        (text, trace, usage)
        trace — список вызовов: {"round", "tool", "input", "database", "result"}
        usage — {"input_tokens", "output_tokens", "api_calls", "stop_reason", "system_prompt", "skill"}
    """
    is_multi_db = multi_db_list is not None and len(multi_db_list) > 1
    db_root = Path(db_root)
    db_path = str(db_root / db_filename)

    allowed_db_filenames: set[str] = set()
    if is_multi_db:
        allowed_db_filenames = {db["filename"] for db in multi_db_list}

    system_prompt, skill_name = build_system_prompt(
        db_filename, question,
        multi_db=is_multi_db,
        available_databases=multi_db_list,
        prompts_dir=prompts_dir,
    )
    sql_tool = SQL_TOOL_MULTI if is_multi_db else SQL_TOOL

    mode_label = f"мульти-БД ({len(multi_db_list)} чатів)" if is_multi_db else f"БД: {db_filename}"
    logger.info(f"Запрос к Claude API ({mode_label}, история: {len(history)})")

    messages = [{"role": m["role"], "content": m["content"]} for m in history]
    messages.append({"role": "user", "content": question})

    trace: list[dict] = []
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": None,  # реальная стоимость, если провайдер отдаёт (OpenRouter)
        "api_calls": 0,
        "stop_reason": None,
        "system_prompt": system_prompt,
        "skill": skill_name,
    }

    loop = asyncio.get_event_loop()

    async def call_api():
        # В отдельном потоке, чтобы не блокировать event loop
        turn = await loop.run_in_executor(None, lambda: client.complete(
            model=model, system=system_prompt, messages=messages,
            tools=[sql_tool], max_tokens=max_tokens,
        ))
        usage["api_calls"] += 1
        usage["input_tokens"] += turn.input_tokens
        usage["output_tokens"] += turn.output_tokens
        if turn.cost_usd is not None:
            usage["cost_usd"] = (usage["cost_usd"] or 0.0) + turn.cost_usd
        usage["stop_reason"] = turn.stop
        return turn

    start_time = time.time()
    turn = await call_api()

    iteration = 0
    while turn.stop == "tool_use":
        iteration += 1

        if max_rounds is not None and iteration > max_rounds:
            usage["stop_reason"] = "max_rounds"
            break

        if before_tool_round:
            await before_tool_round(iteration, time.time() - start_time)

        messages.append({"role": "assistant", "content": turn.text, "tool_calls": turn.tool_calls})

        results = []
        for call in turn.tool_calls:
            if call["name"] != "execute_sql":
                results.append({"id": call["id"], "content": json.dumps({"error": "Неизвестный инструмент"})})
                continue
            query = call["input"].get("query", "")
            target_db = db_filename
            error = None

            if is_multi_db:
                target_db = call["input"].get("database", "")
                if not target_db:
                    error = "Параметр 'database' обязателен. Укажи имя файла БД."
                elif "/" in target_db or "\\" in target_db or ".." in target_db:
                    logger.warning(f"Path traversal attempt: {target_db}")
                    error = "Недопустимое имя базы данных."
                elif target_db not in allowed_db_filenames:
                    error = (f"БД '{target_db}' недоступна. "
                             f"Доступные: {', '.join(sorted(allowed_db_filenames))}")

            if error:
                result = json.dumps({"error": error}, ensure_ascii=False)
            else:
                resolved = str(db_root / target_db) if is_multi_db else db_path
                logger.info(f"SQL запрос #{iteration} [{target_db}]: {query[:100]}...")
                result = execute_sql(resolved, query)
            results.append({"id": call["id"], "content": result})
            trace.append({"round": iteration, "tool": call["name"], "input": dict(call["input"]),
                          "database": target_db, "result": result})

        messages.append({"role": "tool_results", "results": results})
        turn = await call_api()

    text = turn.text or "Не удалось получить ответ"
    return text, trace, usage
