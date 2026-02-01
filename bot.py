import asyncio
import logging
import os
import traceback
from dataclasses import dataclass, field
from typing import Dict, Set, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CallbackQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

import data
from sheets import SheetsLogger


class MenuStates(StatesGroup):
    awaiting_killer_name = State()
    awaiting_quiz_answer = State()


@dataclass
class TeamState:
    team_name: str | None = None
    locked: bool = False

    score: int = 100
    deducted: int = 0

    used_hints: Set[Tuple[int, int]] = field(default_factory=set)  # (env_id, hint_id)

    wrong_attempts: int = 0  # растёт за любые неверные ответы + неверного убийцу
    solved_quiz: Set[Tuple[int, int]] = field(default_factory=set)  # (env_id, question_id)

    unlocked_env: int = 1  # максимальный доступный конверт (1 -> 2 -> 3), теперь открывается кодовыми словами


TEAM_BY_CHAT: Dict[int, TeamState] = {}


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Конверт 1"), KeyboardButton(text="Конверт 2")],
            [KeyboardButton(text="Конверт 3")],
            [KeyboardButton(text="Поддержка")],
        ],
        resize_keyboard=True,
        selective=True,
    )


def setup_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Как назвать команду?")],
            [KeyboardButton(text="Поддержка")],
        ],
        resize_keyboard=True,
        selective=True,
    )


def safe_sheets(fn) -> None:
    try:
        fn()
    except Exception:
        logging.error("Google Sheets error:\n%s", traceback.format_exc())


def normalize_text(s: str) -> str:
    t = (s or "").strip().lower()
    t = t.replace("ё", "е")
    t = t.replace("«", "").replace("»", "").replace('"', "").replace("'", "")
    t = " ".join(t.split())
    return t


def is_correct_killer_name(user_text: str) -> bool:
    t = normalize_text(user_text)
    if t == normalize_text(data.KILLER_NAME_CANON):
        return True
    return t in {normalize_text(x) for x in data.KILLER_NAME_ALIASES}


def get_team(chat_id: int, start_score: int) -> TeamState:
    if chat_id not in TEAM_BY_CHAT:
        TEAM_BY_CHAT[chat_id] = TeamState(score=start_score)
    return TEAM_BY_CHAT[chat_id]


def apply_penalty(team: TeamState, amount: int) -> None:
    if amount <= 0:
        return
    team.score = max(0, team.score - amount)
    team.deducted += amount


async def ensure_team_or_block(message: Message, start_score: int) -> bool:
    team = get_team(message.chat.id, start_score)
    if team.team_name is None:
        await message.answer(
            "🧩 <b>Сначала укажите название команды</b>\n\n"
            "Напишите:\n"
            "<code>/team Название команды</code>\n\n"
            "После этого игра начнётся. Название изменить нельзя.",
            parse_mode=ParseMode.HTML,
            reply_markup=setup_keyboard(),
        )
        return False
    return True


async def ensure_team_or_alert(call: CallbackQuery, start_score: int) -> bool:
    team = get_team(call.message.chat.id, start_score)
    if team.team_name is None:
        try:
            await call.answer("Сначала задайте /team Название команды", show_alert=True)
        except Exception:
            pass
        return False
    return True


def _find_quiz_item(env_id: int, qid: int):
    for item in data.ENVELOPE_QUIZ.get(env_id, []):
        if int(item["id"]) == qid:
            return item
    return None


def _env_all_question_ids(env_id: int) -> list[int]:
    return [int(x["id"]) for x in data.ENVELOPE_QUIZ.get(env_id, [])]


def _env_completed(team: TeamState, env_id: int) -> bool:
    for qid in _env_all_question_ids(env_id):
        if (env_id, qid) not in team.solved_quiz:
            return False
    return True


def _can_open_envelope(team: TeamState, env_id: int) -> bool:
    return env_id <= team.unlocked_env


def _can_finish(team: TeamState) -> bool:
    return _env_completed(team, 1) and _env_completed(team, 2) and _env_completed(team, 3)


def _code_accepts_for_env(env_id: int) -> Set[str]:
    raw = data.ENVELOPE_CODE_WORDS.get(env_id, set())
    return {normalize_text(x) for x in raw}


def envelope_menu_keyboard(envelope_id: int, team: TeamState) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for hid in data.ENVELOPES.get(envelope_id, []):
        builder.row(
            InlineKeyboardButton(
                text=f"📌 Подсказка №{hid}",
                callback_data=f"hint:{envelope_id}:{hid}",
            )
        )

    quiz = data.ENVELOPE_QUIZ.get(envelope_id, [])
    for q in quiz:
        qid = int(q["id"])
        solved = (envelope_id, qid) in team.solved_quiz

        title = f"❓ Вопрос {qid}"
        if solved:
            title = f"✅ Вопрос {qid}"
        builder.row(InlineKeyboardButton(text=title, callback_data=f"q:{envelope_id}:{qid}"))

    if envelope_id == 3:
        if _can_finish(team):
            builder.row(InlineKeyboardButton(text="⚖️ Завершить расследование", callback_data="finish"))
        else:
            builder.row(InlineKeyboardButton(text="🔒 Завершить расследование", callback_data="locked:finish"))

    builder.row(InlineKeyboardButton(text="Назад", callback_data="env:back"))
    return builder.as_markup()


async def send_welcome(message: Message, start_score: int) -> None:
    team = get_team(message.chat.id, start_score)

    await message.answer(
        data.WELCOME_TEXT_HTML,
        parse_mode=ParseMode.HTML,
        reply_markup=setup_keyboard() if team.team_name is None else main_keyboard(),
    )
    await message.answer(
        f"⚠️ Конфиденциально: Дело №{data.CASE_ID}",
        reply_markup=setup_keyboard() if team.team_name is None else main_keyboard(),
    )

    if team.team_name is None:
        await message.answer(
            "🚨 <b>Перед началом игры обязательно задайте название команды.</b>\n\n"
            "Введите:\n"
            "<code>/team Название команды</code>\n\n"
            "Пример:\n"
            "<code>/team Детективы 38</code>\n\n"
            "После этого название <b>зафиксируется</b> и менять его будет нельзя.",
            parse_mode=ParseMode.HTML,
            reply_markup=setup_keyboard(),
        )
    else:
        await message.answer(
            f"Команда: <b>{team.team_name}</b> ✅\n"
            "Посмотреть счёт: <code>/score</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )


async def cmd_team(message: Message, sheets: SheetsLogger, start_score: int) -> None:
    team = get_team(message.chat.id, start_score)

    if team.locked and team.team_name is not None:
        await message.answer(
            f"🔒 Название команды уже зафиксировано: <b>{team.team_name}</b>\n"
            "Изменить название нельзя.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        return

    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await message.answer(
            "Использование:\n<code>/team Название команды</code>\n\n"
            "Пример:\n<code>/team Детективы 38</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=setup_keyboard(),
        )
        return

    name = args[1].strip()
    team.team_name = name
    team.locked = True
    team.unlocked_env = 1

    safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
    safe_sheets(lambda: sheets.log_event(team.team_name, "team_set_locked", 0, f"chat_id={message.chat.id}"))

    await message.answer(
        f"✅ Название команды зафиксировано: <b>{team.team_name}</b>\n"
        "Теперь можно играть!",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


async def cmd_score(message: Message, start_score: int) -> None:
    ok = await ensure_team_or_block(message, start_score)
    if not ok:
        return

    team = get_team(message.chat.id, start_score)
    await message.answer(
        "📊 <b>Счёт команды</b>\n\n"
        f"Команда: <b>{team.team_name}</b>\n"
        f"Баллы: <b>{team.score}</b>\n"
        f"Списано всего: <b>{team.deducted}</b>\n"
        f"Подсказок открыто: <b>{len(team.used_hints)}</b>\n"
        f"Ошибок: <b>{team.wrong_attempts}</b>\n"
        f"Доступный конверт: <b>{team.unlocked_env}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


async def handle_support(message: Message) -> None:
    await message.answer(data.SUPPORT_TEXT_HTML, parse_mode=ParseMode.HTML, reply_markup=main_keyboard())


async def handle_how_to_name_team(message: Message) -> None:
    await message.answer(
        "Введите:\n"
        "<code>/team Название команды</code>\n\n"
        "Пример:\n"
        "<code>/team Детективы 38</code>\n\n"
        "Название задаётся один раз и дальше менять его нельзя.",
        parse_mode=ParseMode.HTML,
        reply_markup=setup_keyboard(),
    )


async def cmd_code(message: Message, sheets: SheetsLogger, start_score: int) -> None:
    ok = await ensure_team_or_block(message, start_score)
    if not ok:
        return

    team = get_team(message.chat.id, start_score)

    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        await message.answer(
            "Использование:\n<code>/code кодовое_слово</code>\n\n"
            "Пример:\n<code>/code северное сияние</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        return

    code = normalize_text(args[1])

    if team.unlocked_env >= 3:
        await message.answer("✅ Все конверты уже доступны.", reply_markup=main_keyboard())
        return

    # Переход 1 -> 2
    if team.unlocked_env == 1:
        if not _env_completed(team, 1):
            await message.answer(
                "🔒 Чтобы открыть <b>Конверт 2</b>, сначала ответьте на все вопросы <b>Конверта 1</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
            return

        if code in _code_accepts_for_env(2):
            team.unlocked_env = 2
            safe_sheets(lambda: sheets.log_event(team.team_name, "envelope_unlocked_by_code", 0, "unlocked=2"))
            safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
            await message.answer(
                "✅ <b>Кодовое слово верное.</b>\nТеперь доступен <b>Конверт 2</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
            return

        await message.answer(
            "❌ <b>Кодовое слово неверное.</b>\nПопробуйте ещё раз.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        return

    # Переход 2 -> 3
    if team.unlocked_env == 2:
        if not _env_completed(team, 2):
            await message.answer(
                "🔒 Чтобы открыть <b>Конверт 3</b>, сначала ответьте на все вопросы <b>Конверта 2</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
            return

        if code in _code_accepts_for_env(3):
            team.unlocked_env = 3
            safe_sheets(lambda: sheets.log_event(team.team_name, "envelope_unlocked_by_code", 0, "unlocked=3"))
            safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
            await message.answer(
                "✅ <b>Кодовое слово верное.</b>\nТеперь доступен <b>Конверт 3</b>.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
            return

        await message.answer(
            "❌ <b>Кодовое слово неверное.</b>\nПопробуйте ещё раз.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        return


async def handle_envelope(
    message: Message,
    start_score: int,
    envelope_id: int,
    hint_penalty: int,
    quiz_wrong_penalty: int,
    wrong_penalty: int,
) -> None:
    ok = await ensure_team_or_block(message, start_score)
    if not ok:
        return

    team = get_team(message.chat.id, start_score)

    if not _can_open_envelope(team, envelope_id):
        # Подсказка про кодовое слово только для 2 и 3
        if envelope_id in (2, 3):
            prev = envelope_id - 1
            await message.answer(
                f"🔒 <b>Конверт {envelope_id} пока закрыт.</b>\n\n"
                f"Условия:\n"
                f"1) Ответьте на все вопросы <b>Конверта {prev}</b>\n"
                f"2) Введите кодовое слово:\n"
                f"<code>/code кодовое_слово</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
            return

        await message.answer(
            f"🔒 <b>Конверт {envelope_id} пока закрыт.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        return

    intro = data.ENVELOPE_INTRO.get(envelope_id, f"✉️ <b>Конверт {envelope_id}</b>")
    extra = (
        f"\n\n<b>Штрафы:</b>\n"
        f"— новая подсказка: -{hint_penalty}\n"
        f"— неправильный ответ в вопросе: -{quiz_wrong_penalty}"
    )
    if envelope_id == 3:
        extra += f"\n— неправильный убийца: -{wrong_penalty}"

    await message.answer(
        intro + extra,
        parse_mode=ParseMode.HTML,
        reply_markup=envelope_menu_keyboard(envelope_id, team),
    )


async def on_env_back(call: CallbackQuery) -> None:
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.answer("Назад")
    await call.message.answer("Вы вернулись в штаб. Выберите действие 👇", reply_markup=main_keyboard())


async def on_hint_click(call: CallbackQuery, sheets: SheetsLogger, start_score: int, hint_penalty: int) -> None:
    ok = await ensure_team_or_alert(call, start_score)
    if not ok:
        return

    _, env_s, hid_s = call.data.split(":")
    env_id = int(env_s)
    hid = int(hid_s)

    team = get_team(call.message.chat.id, start_score)
    if not _can_open_envelope(team, env_id):
        await call.answer(f"Конверт {env_id} закрыт.", show_alert=True)
        return

    text = data.HINTS_BY_ENV.get(env_id, {}).get(hid)
    if not text:
        await call.answer("Подсказка не найдена", show_alert=True)
        return

    charged = False
    key = (env_id, hid)
    if key not in team.used_hints:
        team.used_hints.add(key)
        apply_penalty(team, hint_penalty)
        charged = True

        safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
        safe_sheets(lambda: sheets.log_event(team.team_name, "hint_used", -hint_penalty, f"env={env_id};hint={hid}"))

    suffix = f" (-{hint_penalty})" if charged else " (уже открыта — без штрафа)"
    await call.message.answer(
        f"<b>Подсказка №{hid}</b>{suffix}\n\n{text}",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )
    await call.answer()


async def on_question_open(call: CallbackQuery, state: FSMContext, start_score: int) -> None:
    ok = await ensure_team_or_alert(call, start_score)
    if not ok:
        return

    _, env_s, q_s = call.data.split(":")
    env_id = int(env_s)
    qid = int(q_s)

    team = get_team(call.message.chat.id, start_score)
    if not _can_open_envelope(team, env_id):
        await call.answer(f"Конверт {env_id} закрыт.", show_alert=True)
        return

    item = _find_quiz_item(env_id, qid)
    if not item:
        await call.answer("Вопрос не найден", show_alert=True)
        return

    solved = (env_id, qid) in team.solved_quiz
    solved_note = "\n\n✅ <i>Этот вопрос уже решён.</i>" if solved else ""

    await state.set_state(MenuStates.awaiting_quiz_answer)
    await state.update_data(env_id=env_id, qid=qid)

    await call.message.answer(
        f"❓ <b>Конверт {env_id} — Вопрос {qid}</b>\n\n"
        f"{item['q']}{solved_note}\n\n"
        "✍️ Введите ответ одним сообщением:",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )
    await call.answer()


async def handle_quiz_answer(
    message: Message,
    state: FSMContext,
    sheets: SheetsLogger,
    start_score: int,
    quiz_wrong_penalty: int,
) -> None:
    ok = await ensure_team_or_block(message, start_score)
    if not ok:
        await state.clear()
        return

    team = get_team(message.chat.id, start_score)
    st = await state.get_data()
    env_id = int(st.get("env_id", 0))
    qid = int(st.get("qid", 0))

    if not _can_open_envelope(team, env_id):
        await message.answer("Этот конверт ещё закрыт.", reply_markup=main_keyboard())
        await state.clear()
        return

    item = _find_quiz_item(env_id, qid)
    if not item:
        await message.answer("Вопрос не найден. Вернитесь в конверт.", reply_markup=main_keyboard())
        await state.clear()
        return

    if (env_id, qid) in team.solved_quiz:
        await message.answer("✅ Этот вопрос уже решён.", reply_markup=main_keyboard())
        await state.clear()
        return

    user = normalize_text(message.text or "")
    accepts = {normalize_text(x) for x in item.get("accept", [])}

    if user in accepts:
        team.solved_quiz.add((env_id, qid))

        safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
        safe_sheets(lambda: sheets.log_event(team.team_name, "quiz_correct", 0, f"env={env_id};q={qid}"))

        await message.answer("✅ <b>Верно!</b>", parse_mode=ParseMode.HTML, reply_markup=main_keyboard())
        await state.clear()
        return

    team.wrong_attempts += 1

    apply_penalty(team, quiz_wrong_penalty)
    safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
    safe_sheets(lambda: sheets.log_event(team.team_name, "quiz_wrong", -quiz_wrong_penalty, f"env={env_id};q={qid};ans={user}"))

    await message.answer(
        f"❌ <b>Неверно.</b> (-{quiz_wrong_penalty})\n"
        "Попробуйте ещё раз. Введите ответ одним сообщением:",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )
    # остаёмся в awaiting_quiz_answer


async def on_finish_click(call: CallbackQuery, state: FSMContext, start_score: int) -> None:
    ok = await ensure_team_or_alert(call, start_score)
    if not ok:
        return

    team = get_team(call.message.chat.id, start_score)
    if not _can_finish(team):
        await call.answer("Сначала ответьте на все вопросы во всех конвертах.", show_alert=True)
        return

    await state.set_state(MenuStates.awaiting_killer_name)
    await call.message.answer(
        "⚖️ <b>Завершить расследование</b>\n\n"
        "Введите <b>имя убийцы</b> одним сообщением:",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )
    await call.answer()


async def handle_killer_name_input(
    message: Message,
    state: FSMContext,
    sheets: SheetsLogger,
    start_score: int,
    wrong_penalty: int,
) -> None:
    ok = await ensure_team_or_block(message, start_score)
    if not ok:
        await state.clear()
        return

    team = get_team(message.chat.id, start_score)
    if not _can_finish(team):
        await message.answer(
            "🔒 Нельзя завершить расследование, пока не отвечены все вопросы.\n"
            "Сначала решите вопросы Конвертов 1–3.",
            reply_markup=main_keyboard(),
        )
        await state.clear()
        return

    name = message.text or ""

    if is_correct_killer_name(name):
        safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
        safe_sheets(lambda: sheets.log_event(team.team_name, "case_solved_finish", 0, "correct_killer"))
        await message.answer(
            "✅ <b>Верно!</b>\n\nВы вычислили убийцу. Дело закрыто. 🕵️‍♂️",
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        await state.clear()
        return

    team.wrong_attempts += 1
    apply_penalty(team, wrong_penalty)

    safe_sheets(lambda: sheets.upsert_team(team.team_name, team.score, team.deducted, len(team.used_hints), team.wrong_attempts))
    safe_sheets(lambda: sheets.log_event(team.team_name, "wrong_guess_finish", -wrong_penalty, f"guess={normalize_text(name)}"))

    await message.answer(
        f"❌ <b>Неверно.</b> (-{wrong_penalty})\n"
        "Подумайте ещё и попробуйте снова через Конверт 3.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )
    await state.clear()


# ✅ фикс “старой” заблокированной кнопки finish: если уже всё решено — запускаем finish
async def on_locked_click(call: CallbackQuery, state: FSMContext, start_score: int) -> None:
    if call.data == "locked:finish":
        team = get_team(call.message.chat.id, start_score)
        if _can_finish(team):
            await on_finish_click(call, state, start_score)
            return
        await call.answer("Сначала ответьте на ВСЕ вопросы во всех конвертах.", show_alert=True)
        return

    await call.answer("Пока заблокировано.", show_alert=True)


async def main() -> None:
    load_dotenv()

    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Не найден BOT_TOKEN. Проверьте .env")

    sheet_id = os.getenv("SHEET_ID")
    creds_file = os.getenv("GOOGLE_CREDS_FILE")
    if not sheet_id or not creds_file:
        raise RuntimeError("Не найдены SHEET_ID / GOOGLE_CREDS_FILE в .env")

    start_score = int(os.getenv("START_SCORE", "100"))
    hint_penalty = int(os.getenv("HINT_PENALTY", "2"))
    wrong_penalty = int(os.getenv("WRONG_PENALTY", "5"))
    quiz_wrong_penalty = int(os.getenv("QUIZ_WRONG_PENALTY", "1"))

    logging.basicConfig(level=logging.INFO)

    sheets = SheetsLogger(sheet_id=sheet_id, creds_file=creds_file)

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    async def start_handler(message: Message) -> None:
        await send_welcome(message, start_score)

    async def team_handler(message: Message) -> None:
        await cmd_team(message, sheets, start_score)

    async def score_handler(message: Message) -> None:
        await cmd_score(message, start_score)

    async def code_handler(message: Message) -> None:
        await cmd_code(message, sheets, start_score)

    async def how_team_handler(message: Message) -> None:
        await handle_how_to_name_team(message)

    async def support_handler(message: Message) -> None:
        await handle_support(message)

    async def env1_handler(message: Message) -> None:
        await handle_envelope(message, start_score, 1, hint_penalty, quiz_wrong_penalty, wrong_penalty)

    async def env2_handler(message: Message) -> None:
        await handle_envelope(message, start_score, 2, hint_penalty, quiz_wrong_penalty, wrong_penalty)

    async def env3_handler(message: Message) -> None:
        await handle_envelope(message, start_score, 3, hint_penalty, quiz_wrong_penalty, wrong_penalty)

    async def killer_input_handler(message: Message, state: FSMContext) -> None:
        await handle_killer_name_input(message, state, sheets, start_score, wrong_penalty)

    async def quiz_input_handler(message: Message, state: FSMContext) -> None:
        await handle_quiz_answer(message, state, sheets, start_score, quiz_wrong_penalty)

    dp.message.register(start_handler, CommandStart())
    dp.message.register(team_handler, Command("team"))
    dp.message.register(score_handler, Command("score"))
    dp.message.register(code_handler, Command("code"))

    dp.message.register(how_team_handler, F.text == "Как назвать команду?")
    dp.message.register(support_handler, F.text == "Поддержка")

    dp.message.register(env1_handler, F.text == "Конверт 1")
    dp.message.register(env2_handler, F.text == "Конверт 2")
    dp.message.register(env3_handler, F.text == "Конверт 3")

    dp.message.register(quiz_input_handler, MenuStates.awaiting_quiz_answer)
    dp.message.register(killer_input_handler, MenuStates.awaiting_killer_name)

    async def hint_cb(call: CallbackQuery) -> None:
        await on_hint_click(call, sheets, start_score, hint_penalty)

    async def q_open_cb(call: CallbackQuery, state: FSMContext) -> None:
        await on_question_open(call, state, start_score)

    async def finish_cb(call: CallbackQuery, state: FSMContext) -> None:
        await on_finish_click(call, state, start_score)

    async def locked_cb(call: CallbackQuery, state: FSMContext) -> None:
        await on_locked_click(call, state, start_score)

    dp.callback_query.register(hint_cb, F.data.startswith("hint:"))
    dp.callback_query.register(on_env_back, F.data == "env:back")
    dp.callback_query.register(q_open_cb, F.data.startswith("q:"))
    dp.callback_query.register(finish_cb, F.data == "finish")
    dp.callback_query.register(locked_cb, F.data.startswith("locked:"))

    @dp.message()
    async def unknown(message: Message) -> None:
        ok = await ensure_team_or_block(message, start_score)
        if not ok:
            return
        await message.answer("Не понял команду. Используйте кнопки меню 👇", reply_markup=main_keyboard())

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
