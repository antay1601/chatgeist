"""
Telegram Bot для анализа сообщений из нескольких баз данных SQLite.
Версия с поддержкой переключения между чатами (multi-chat).
Использует Anthropic API для анализа.
"""

import os
import asyncio
import logging
import warnings
import json
import sqlite3
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
from pdf_generator import generate_pdf
from llm_client import LLMError, make_client
from llm_core import (
    DB_ROOT, PROMPTS_DIR, SKILLS, SQL_TOOL, SQL_TOOL_MULTI,
    execute_sql, load_prompt, detect_skill, build_system_prompt, run_tool_loop,
)

# Игнорируем предупреждения о deprecation
warnings.filterwarnings('ignore', category=DeprecationWarning)

# ============================================================================
# СИСТЕМА ЛИМИТОВ
# ============================================================================

# Whitelist пользователей (без лимитов)
WHITELIST_USER_IDS = {
    435878873,  # @tarados
    354910522,  # @dadonius
}

# Лимит запросов для обычных пользователей
DAILY_LIMIT = 5

# Хранилище использования: {user_id: {"date": "2026-01-22", "count": 3}}
usage_storage: dict[int, dict] = {}


def check_rate_limit(user_id: int) -> tuple[bool, int]:
    """
    Проверяет лимит запросов для пользователя.

    Returns:
        (allowed, remaining) - разрешён ли запрос и сколько осталось
    """
    # Whitelist - без лимитов
    if user_id in WHITELIST_USER_IDS:
        return True, -1  # -1 означает безлимит

    from datetime import date
    today = date.today().isoformat()

    # Получаем или создаём запись
    if user_id not in usage_storage:
        usage_storage[user_id] = {"date": today, "count": 0}

    user_usage = usage_storage[user_id]

    # Сброс счётчика если новый день
    if user_usage["date"] != today:
        user_usage["date"] = today
        user_usage["count"] = 0

    # Проверяем лимит
    remaining = DAILY_LIMIT - user_usage["count"]

    if remaining <= 0:
        return False, 0

    return True, remaining


def increment_usage(user_id: int) -> None:
    """Увеличивает счётчик использования."""
    if user_id in WHITELIST_USER_IDS:
        return

    from datetime import date
    today = date.today().isoformat()

    if user_id not in usage_storage:
        usage_storage[user_id] = {"date": today, "count": 0}

    user_usage = usage_storage[user_id]

    if user_usage["date"] != today:
        user_usage["date"] = today
        user_usage["count"] = 0

    user_usage["count"] += 1


# Хранилище активных запросов для возможности отмены
# Ключ: message_id статусного сообщения
# Значение: {"process": subprocess.Popen, "cancelled": bool}
active_requests: dict[int, dict] = {}

# Загружаем переменные окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ============================================================================
# КОНФИГУРАЦИЯ
# ============================================================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("TELEGRAM_BOT_TOKEN не найден в переменных окружения!")

# Провайдер LLM: anthropic (по умолчанию) или openrouter (LLM_PROVIDER=openrouter + OPENROUTER_API_KEY)
LLM_PROVIDER = os.getenv("LLM_PROVIDER") or ("openrouter" if os.getenv("OPENROUTER_API_KEY") else "anthropic")
if LLM_PROVIDER == "anthropic" and not os.getenv("ANTHROPIC_API_KEY"):
    raise ValueError("ANTHROPIC_API_KEY не найден в переменных окружения!")

# Пути к базам данных и промптам (определены в llm_core)

# Модель Claude
CLAUDE_MODEL = os.getenv("LLM_MODEL") or (
    "anthropic/claude-sonnet-4.5" if LLM_PROVIDER == "openrouter" else "claude-sonnet-5"
)

# Anthropic клиент
anthropic_client = make_client(LLM_PROVIDER)

# Инициализация бота с FSM хранилищем
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

logger.info("✅ Multi-chat бот с Anthropic API готов")

# ============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================================

def get_available_databases() -> list[dict]:
    """
    Сканирует папку databases/ и возвращает список доступных БД.

    Returns:
        Список словарей: [{"name": "durov", "path": "databases/durov.db", "size_mb": 1.5}, ...]
    """
    if not DB_ROOT.exists():
        return []

    databases = []
    for db_file in sorted(DB_ROOT.glob("*.db")):
        size_mb = db_file.stat().st_size / (1024 * 1024)
        databases.append({
            "name": db_file.stem,  # имя без .db
            "filename": db_file.name,
            "path": str(db_file),
            "size_mb": round(size_mb, 2),
        })

    return databases


async def get_conversation_history(message: Message, bot_id: int) -> list[dict]:
    """
    Собирает цепочку сообщений (историю диалога) через reply.
    """
    history = []
    current = message.reply_to_message

    while current:
        role = "assistant" if current.from_user.id == bot_id else "user"

        if current.text:
            content = current.text
            if role == "assistant":
                # Пропускаем статусные сообщения
                if content.startswith("🔄") or content.startswith("_(продолжение"):
                    current = current.reply_to_message
                    continue
                if content.startswith("(продолжение"):
                    content = '\n'.join(content.split('\n')[2:])

            history.append({"role": role, "content": content})

        current = current.reply_to_message

    history.reverse()
    return history


from typing import Callable

# Етапи аналізу для відображення прогресу
ANALYSIS_STAGES = [
    (5, "🔍 Аналізую запит..."),
    (15, "📊 Виконую SQL-запити..."),
    (30, "🤔 Обробляю дані..."),
    (60, "✏️ Формую відповідь..."),
    (120, "📝 Фінальна обробка..."),
]


def get_stage_status(elapsed_seconds: int) -> str:
    """Повертає статус на основі часу, що минув."""
    for threshold, status in ANALYSIS_STAGES:
        if elapsed_seconds < threshold:
            return status
    return "⏳ Майже готово..."


def get_cancel_keyboard(status_msg_id: int) -> InlineKeyboardMarkup:
    """Создаёт клавиатуру с кнопкой отмены."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Скасувати", callback_data=f"cancel_request:{status_msg_id}")]
    ])


def build_dossier_keyboard(databases: list[dict], selected: list[str]) -> InlineKeyboardMarkup:
    """
    Створює клавіатуру для вибору чатів перед запуском досьє.

    Args:
        databases: Список доступних БД
        selected: Список вибраних filename

    Returns:
        InlineKeyboardMarkup з кнопками чатів + "Усі чати" + "Пошук"
    """
    buttons = []
    for db in databases:
        is_selected = db["filename"] in selected
        label = f"✅ {db['name']}" if is_selected else f"☐ {db['name']}"
        buttons.append([InlineKeyboardButton(
            text=label,
            callback_data=f"dossier_toggle:{db['filename']}"
        )])

    # Кнопка "Усі чати" та "Пошук" в одному рядку
    buttons.append([
        InlineKeyboardButton(text="📋 Усі чати", callback_data="dossier_all"),
        InlineKeyboardButton(text="▶️ Пошук", callback_data="dossier_go"),
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def ask_claude_api(
    question: str,
    history: list[dict],
    db_filename: str,
    status_msg_id: int,
    status_callback: Callable[[str], None] | None = None,
    multi_db_list: list[dict] | None = None
) -> str:
    """
    Telegram-обёртка над llm_core.run_tool_loop: статусы и отмена запроса.

    Args:
        question: Вопрос пользователя
        history: История диалога
        db_filename: Имя файла БД (для single-db режима)
        status_msg_id: ID сообщения со статусом (для отмены)
        status_callback: Async callback для обновления статуса
        multi_db_list: Список БД для мульти-режима (None = single-db)

    Returns:
        Ответ от Claude
    """
    active_requests[status_msg_id] = {"cancelled": False}

    async def before_tool_round(iteration: int, elapsed_sec: float) -> None:
        if active_requests.get(status_msg_id, {}).get("cancelled"):
            raise asyncio.CancelledError("Запрос отменён пользователем")
        if status_callback:
            try:
                elapsed = int(elapsed_sec)
                time_str = f"{elapsed // 60}:{elapsed % 60:02d}" if elapsed >= 60 else f"{elapsed} сек"
                await status_callback(f"{get_stage_status(elapsed)}\n⏱ {time_str}")
            except Exception:
                pass

    try:
        if status_callback:
            try:
                await status_callback("🔍 Аналізую запит...\n⏱ 0 сек")
            except Exception as e:
                logger.warning(f"Не удалось обновить статус: {e}")

        text, _trace, _usage = await run_tool_loop(
            anthropic_client, question, history, db_filename,
            model=CLAUDE_MODEL,
            multi_db_list=multi_db_list,
            db_root=DB_ROOT,
            prompts_dir=PROMPTS_DIR,
            before_tool_round=before_tool_round,
        )
        return text
    finally:
        active_requests.pop(status_msg_id, None)


# ============================================================================
# ОБРАБОТЧИКИ КОМАНД
# ============================================================================

@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    """Команда /start"""
    # Автоматично обираємо базу даних
    databases = get_available_databases()
    if databases:
        await state.update_data(current_db=databases[0]["filename"])
        chat_name = databases[0]["name"]
        welcome_text = f"""
👋 Ласкаво просимо до ChatGeist Bot!

Цей бот аналізує історію Telegram-чату за допомогою AI.

📊 Поточний чат: {chat_name}
💬 /chats — змінити чат

💡 Просто ставте запитання!

📝 Приклади:
• Скільки всього повідомлень?
• Хто найактивніший учасник?
• Знайди повідомлення про Python
• Досьє на @username
    """
    else:
        welcome_text = "❌ Немає доступних баз даних."
    await message.answer(welcome_text)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    """Команда /help"""
    help_text = """
📖 Довідка по боту

💡 Як користуватися:
1. Поставте запитання текстом
2. Для уточнення — дайте відповідь на повідомлення бота

📝 Приклади запитань:
• Скільки всього повідомлень?
• Хто найактивніший учасник?
• Про що говорили вчора?
• Знайди повідомлення про Python
• Досьє на @username
• Топ кафе / ресторанів

🔒 Безпека: всі запити обробляються через захищений Anthropic API.
    """
    await message.answer(help_text)


@dp.message(Command("chats"))
async def cmd_chats(message: Message, state: FSMContext):
    """Команда /chats — вибір чату"""
    databases = get_available_databases()
    if not databases:
        await message.answer("❌ Немає доступних баз даних.")
        return

    user_data = await state.get_data()
    current_db = user_data.get("current_db", databases[0]["filename"])

    buttons = []
    for db in databases:
        label = f"✅ {db['name']}" if db["filename"] == current_db else db["name"]
        buttons.append([InlineKeyboardButton(
            text=label,
            callback_data=f"select_chat:{db['filename']}"
        )])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    await message.answer("💬 Оберіть чат для аналізу:", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("cancel_request:"))
async def on_cancel_request(callback: CallbackQuery):
    """Обработчик отмены запроса"""
    try:
        msg_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("❌ Помилка скасування", show_alert=True)
        return

    if msg_id in active_requests:
        active_requests[msg_id]["cancelled"] = True
        await callback.answer("⏹ Скасування запиту...")
        logger.info(f"Пользователь запросил отмену запроса {msg_id}")
    else:
        await callback.answer("Запит вже завершено", show_alert=False)


@dp.callback_query(F.data.startswith("select_chat:"))
async def on_select_chat(callback: CallbackQuery, state: FSMContext):
    """Обработчик выбора чата через inline-кнопки"""
    db_filename = callback.data.split(":", 1)[1]

    # Проверяем что БД существует
    available = {db["filename"]: db["name"] for db in get_available_databases()}
    if db_filename not in available:
        await callback.answer("❌ База даних не знайдена", show_alert=True)
        return

    await state.update_data(current_db=db_filename)
    chat_name = available[db_filename]
    await callback.answer(f"Чат змінено на {chat_name}")

    # Обновляем кнопки с новой галочкой
    databases = get_available_databases()
    buttons = []
    for db in databases:
        label = f"✅ {db['name']}" if db["filename"] == db_filename else db["name"]
        buttons.append([InlineKeyboardButton(
            text=label,
            callback_data=f"select_chat:{db['filename']}"
        )])

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    try:
        await callback.message.edit_reply_markup(reply_markup=keyboard)
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("dossier_toggle:"))
async def on_dossier_toggle(callback: CallbackQuery, state: FSMContext):
    """Перемикає вибір окремого чату для досьє."""
    filename = callback.data.split(":", 1)[1]
    user_data = await state.get_data()
    selected = user_data.get("dossier_selected_dbs", [])

    # Toggle: якщо є — прибрати, якщо нема — додати
    if filename in selected:
        selected.remove(filename)
    else:
        selected.append(filename)

    await state.update_data(dossier_selected_dbs=selected)

    # Оновлюємо кнопки
    all_databases = get_available_databases()
    keyboard = build_dossier_keyboard(all_databases, selected)
    try:
        await callback.message.edit_reply_markup(reply_markup=keyboard)
    except TelegramBadRequest:
        pass
    await callback.answer()


@dp.callback_query(F.data == "dossier_all")
async def on_dossier_all(callback: CallbackQuery, state: FSMContext):
    """Обирає всі чати для досьє."""
    all_databases = get_available_databases()
    selected = [db["filename"] for db in all_databases]
    await state.update_data(dossier_selected_dbs=selected)

    keyboard = build_dossier_keyboard(all_databases, selected)
    try:
        await callback.message.edit_reply_markup(reply_markup=keyboard)
    except TelegramBadRequest:
        pass
    await callback.answer("Обрано всі чати")


@dp.callback_query(F.data == "dossier_go")
async def on_dossier_go(callback: CallbackQuery, state: FSMContext):
    """Запускає пошук досьє по вибраних чатах."""
    user_data = await state.get_data()
    dossier_query = user_data.get("dossier_query")
    dossier_history = user_data.get("dossier_history", [])
    selected_dbs = user_data.get("dossier_selected_dbs", [])
    current_db = user_data.get("current_db")

    if not dossier_query:
        await callback.answer("❌ Запит не знайдено. Спробуйте ще раз.", show_alert=True)
        return

    if not selected_dbs:
        await callback.answer("❌ Оберіть хоча б один чат!", show_alert=True)
        return

    # Видаляємо повідомлення з кнопками
    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.answer()

    # Формуємо multi_db_list з вибраних БД
    all_databases = get_available_databases()
    multi_db_list = [db for db in all_databases if db["filename"] in selected_dbs]

    # Очищаємо FSM від даних досьє
    await state.update_data(dossier_query=None, dossier_history=None, dossier_selected_dbs=None)

    # Перевіряємо лімит
    user_id = callback.from_user.id
    allowed, remaining = check_rate_limit(user_id)
    if not allowed:
        await callback.message.answer(
            "⚠️ Ви вичерпали денний ліміт запитів.\n\n"
            f"Ліміт: {DAILY_LIMIT} запитів на день.\n"
            "Спробуйте завтра!"
        )
        return

    # Статусне повідомлення
    chat_label = f"{len(multi_db_list)} чатів" if len(multi_db_list) > 1 else multi_db_list[0]["name"]
    skill_label = " [dossier]"

    status_msg = await callback.message.answer(
        f"🔄 Аналізую [{chat_label}]{skill_label}, зачекайте...",
        reply_markup=get_cancel_keyboard(0)
    )

    cancel_keyboard = get_cancel_keyboard(status_msg.message_id)

    async def update_status(new_status: str):
        try:
            await status_msg.edit_text(
                f"🔄 [{chat_label}]{skill_label}\n{new_status}",
                reply_markup=cancel_keyboard
            )
        except TelegramBadRequest:
            pass

    try:
        db_filename = current_db or multi_db_list[0]["filename"]
        report = await ask_claude_api(
            dossier_query, dossier_history, db_filename, status_msg.message_id, update_status,
            multi_db_list=multi_db_list if len(multi_db_list) > 1 else None
        )

        increment_usage(user_id)
        if remaining > 0:
            logger.info(f"Пользователь {user_id}: использовано запросов, осталось {remaining - 1}")

        # PDF для dossier
        chat_name = db_filename.replace('.db', '')
        logger.info(f"Генерую PDF (skill=dossier, довжина {len(report)})")
        pdf_buffer = generate_pdf(report, title=f"Звіт: {chat_name}")

        try:
            await status_msg.delete()
        except Exception:
            pass

        pdf_file = BufferedInputFile(
            pdf_buffer.read(),
            filename=f"report_{chat_name}.pdf"
        )
        await callback.message.answer_document(
            document=pdf_file,
            caption="📊 Звіт готовий"
        )

    except asyncio.CancelledError:
        logger.info(f"Запрос отменён пользователем (msg_id={status_msg.message_id})")
        await status_msg.edit_text("⏹ Запит скасовано.", reply_markup=None)

    except LLMError as e:
        logger.error(f"LLM API ошибка: {e}")
        await status_msg.edit_text(f"❌ Помилка API Claude:\n\n{str(e)[:500]}", reply_markup=None)

    except Exception as e:
        logger.error(f"Ошибка: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ Помилка:\n\n{str(e)[:500]}", reply_markup=None)


@dp.message(Command("current"))
async def cmd_current(message: Message, state: FSMContext):
    """Команда /current — показати поточний чат"""
    user_data = await state.get_data()
    current_db = user_data.get("current_db")

    if not current_db:
        databases = get_available_databases()
        if databases:
            current_db = databases[0]["filename"]
            await state.update_data(current_db=current_db)
        else:
            await message.answer("❌ Немає доступних баз даних.")
            return

    chat_name = current_db.replace(".db", "")
    await message.answer(f"📊 Поточний чат: **{chat_name}**", parse_mode="Markdown")


@dp.message(F.text)
async def handle_query(message: Message, state: FSMContext):
    """Обработчик текстовых запросов"""
    user_query = message.text.strip()

    if not user_query:
        await message.answer("❌ Будь ласка, надішліть непорожній запит.")
        return

    # Проверяем лимит запросов
    user_id = message.from_user.id
    allowed, remaining = check_rate_limit(user_id)

    if not allowed:
        await message.answer(
            "⚠️ Ви вичерпали денний ліміт запитів.\n\n"
            f"Ліміт: {DAILY_LIMIT} запитів на день.\n"
            "Спробуйте завтра!"
        )
        logger.info(f"Пользователь {user_id} превысил лимит запросов")
        return

    # Отримуємо поточний чат (автовибір якщо не обрано)
    user_data = await state.get_data()
    current_db = user_data.get("current_db")

    if not current_db:
        # Автоматично обираємо першу доступну базу
        databases = get_available_databases()
        if not databases:
            await message.answer("❌ Немає доступних баз даних.")
            return
        current_db = databases[0]["filename"]
        await state.update_data(current_db=current_db)

    # Перевіряємо існування БД
    db_path = DB_ROOT / current_db
    if not db_path.exists():
        await message.answer("❌ Базу даних не знайдено.")
        await state.update_data(current_db=None)
        return

    # Собираем историю диалога
    is_reply = message.reply_to_message is not None
    history = []

    if is_reply:
        bot_info = await bot.me()
        history = await get_conversation_history(message, bot_info.id)
        logger.info(f"Запрос с контекстом ({len(history)} сообщений): {user_query[:50]}...")
    else:
        logger.info(f"Новый запрос: {user_query[:50]}...")

    # Определяем skill и мульти-БД режим
    skill_name = detect_skill(user_query)
    skill_label = f" [{skill_name}]" if skill_name else ""

    # Мульти-БД для dossier: если есть > 1 БД — показати вибір чатів
    multi_db_list = None
    if skill_name == "dossier":
        all_databases = get_available_databases()
        if len(all_databases) > 1:
            # Зберігаємо запит у FSM та показуємо кнопки вибору чатів
            selected_dbs = [db["filename"] for db in all_databases]
            await state.update_data(
                dossier_query=user_query,
                dossier_history=history,
                dossier_selected_dbs=selected_dbs,
            )
            keyboard = build_dossier_keyboard(all_databases, selected_dbs)
            await message.answer(
                "📂 Оберіть чати для пошуку досьє:",
                reply_markup=keyboard,
            )
            logger.info(f"Показано вибір чатів для dossier: {[db['name'] for db in all_databases]}")
            return

    # Статусное сообщение
    chat_name = current_db.replace('.db', '')
    if multi_db_list:
        chat_label = f"{len(multi_db_list)} чатів"
    else:
        chat_label = chat_name

    if is_reply and history:
        status_msg = await message.answer(
            f"🔄 Аналізую [{chat_label}]{skill_label} з урахуванням контексту...",
            reply_markup=get_cancel_keyboard(0)  # Временный ID, обновим ниже
        )
    else:
        status_msg = await message.answer(
            f"🔄 Аналізую [{chat_label}]{skill_label}, зачекайте...",
            reply_markup=get_cancel_keyboard(0)  # Временный ID, обновим ниже
        )

    # Обновляем клавиатуру с правильным message_id
    cancel_keyboard = get_cancel_keyboard(status_msg.message_id)

    # Callback для обновления статуса
    async def update_status(new_status: str):
        try:
            await status_msg.edit_text(
                f"🔄 [{chat_label}]{skill_label}\n{new_status}",
                reply_markup=cancel_keyboard
            )
        except TelegramBadRequest:
            pass  # Игнорируем ошибки редактирования (например, текст не изменился)

    try:
        # Запрос к Claude API
        report = await ask_claude_api(
            user_query, history, current_db, status_msg.message_id, update_status,
            multi_db_list=multi_db_list
        )

        # Увеличиваем счётчик использования после успешного запроса
        increment_usage(user_id)
        if remaining > 0:
            logger.info(f"Пользователь {user_id}: использовано запросов, осталось {remaining - 1}")

        # Відправляємо відповідь
        # PDF генерируется для: 1) skill "dossier" (всегда), 2) длинных ответов > 2500
        logger.info(f"Довжина відповіді: {len(report)} символів, skill: {skill_name}")
        force_pdf = skill_name == "dossier"

        if not force_pdf and len(report) <= 2500:
            # Короткі відповіді — текстом з форматуванням
            try:
                await status_msg.edit_text(report, reply_markup=None, parse_mode="Markdown")
            except TelegramBadRequest:
                # Якщо Markdown не парситься — відправляємо без форматування
                await status_msg.edit_text(report, reply_markup=None)
        else:
            # PDF для досьє або довгих відповідей
            reason = "skill=dossier" if force_pdf else f"довжина {len(report)} > 2500"
            logger.info(f"Генерую PDF ({reason})")
            pdf_buffer = generate_pdf(report, title=f"Звіт: {chat_name}")

            # Видаляємо статусне повідомлення
            try:
                await status_msg.delete()
            except Exception:
                pass  # Ігноруємо помилки видалення

            # Відправляємо тільки PDF
            pdf_file = BufferedInputFile(
                pdf_buffer.read(),
                filename=f"report_{chat_name}.pdf"
            )
            await message.answer_document(
                document=pdf_file,
                caption="📊 Звіт готовий"
            )

    except asyncio.CancelledError:
        logger.info(f"Запрос отменён пользователем (msg_id={status_msg.message_id})")
        await status_msg.edit_text("⏹ Запит скасовано.", reply_markup=None)

    except LLMError as e:
        logger.error(f"LLM API ошибка: {e}")
        await status_msg.edit_text(f"❌ Помилка API Claude:\n\n{str(e)[:500]}", reply_markup=None)

    except Exception as e:
        logger.error(f"Ошибка: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ Помилка:\n\n{str(e)[:500]}", reply_markup=None)


# ============================================================================
# ГЛАВНАЯ ФУНКЦИЯ
# ============================================================================

async def main():
    """Главная функция запуска бота"""
    logger.info("🚀 Запуск бота с Anthropic API...")

    # Проверяем папку с БД
    if not DB_ROOT.exists():
        logger.warning(f"Папка {DB_ROOT} не существует! Создаю...")
        DB_ROOT.mkdir(parents=True, exist_ok=True)

    databases = get_available_databases()
    logger.info(f"📂 Найдено баз данных: {len(databases)}")
    logger.info(f"🤖 Модель: {CLAUDE_MODEL}")

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
