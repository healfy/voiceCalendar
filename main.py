import logging
import json
from typing import Literal
from pathlib import Path
from tempfile import TemporaryDirectory
from pydantic import BaseModel, Field
from openai import AsyncOpenAI
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes, ConversationHandler, Application, CommandHandler, MessageHandler, filters


WARSAW = ZoneInfo("Europe/Warsaw")
UTC = ZoneInfo("UTC")



BOT_TOKEN = "7609141775:AAF6WnF-EixFqmSVZEs1sPrs2P2J9LbvNbg"

logger = logging.getLogger(__name__)

LANGUAGE = 1
EVENT = 2

EVENT_SCHEMA = {
    "name": "CalendarEvent",
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string", "description": "Короткое название (<=80)"},
            "start": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string", "enum": ["absolute", "relative", "incomplete"]},
                    "iso": {"type": "string", "description": "ISO 8601 локально к Europe/Warsaw"},
                    "tz": {"type": "string", "description": "Напр. Europe/Warsaw"},
                    "missing": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "time": {"type": "boolean"},
                            "month": {"type": "boolean"}
                        },
                        "required": ["time", "month"]
                    },
                    "candidates": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "months": {
                                "type": "array",
                                "items": {"type": "integer", "minimum": 1, "maximum": 12}
                            }
                        },
                        "required": ["months"]
                    }
                },
                "required": ["kind", "iso", "tz", "missing", "candidates"]
            },
            "duration_min": {"type": "integer", "description": "Длительность, мин"},
            "link_url": {"type": ["string", "null"]},
            "notes": {"type": ["string", "null"]},
            "language": {"type": "string"},
            "confidence": {"type": "number"},
            "warnings": {"type": "array", "items": {"type": "string"}}
        },
        "required": [
            "title", "start", "duration_min", "link_url", "notes",
            "language", "confidence", "warnings"
        ]
    },
    "strict": True
}

client = AsyncOpenAI(api_key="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")

SYSTEM = (
    "Ты парсер расписания. Текущая дата: 2025-08-29, TZ: Europe/Warsaw. "
    "Предпочитай будущие даты. Автоисправляй частые ASR-ошибки "
    "(напр. «интермедия»→«интервью»). Если день недели+день+год без месяца — "
    "start.kind='incomplete' и candidates.months = все подходящие месяцы. "
    "Если нет времени — missing.time=true. Возвращай ТОЛЬКО JSON по схеме."
)


class MissingModel(BaseModel):
    time: bool
    month: bool


class CandidatesModel(BaseModel):
    months: list[int] = Field(default_factory=list)


class StartModel(BaseModel):
    kind: Literal["absolute", "relative", "incomplete"]
    iso: str  # ISO 8601 (локально или UTC — решим дальше)
    tz: str  # "Europe/Warsaw"
    missing: MissingModel
    candidates: CandidatesModel


class CalendarEventModel(BaseModel):
    title: str
    start: StartModel
    duration_min: int = 60
    link_url: str | None = None
    notes: str | None = None
    language: str
    confidence: float
    warnings: list[str] = Field(default_factory=list)


def time_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("09:00", callback_data="time:09:00"),
         InlineKeyboardButton("11:00", callback_data="time:11:00")],
        [InlineKeyboardButton("14:00", callback_data="time:14:00"),
         InlineKeyboardButton("17:00", callback_data="time:17:00")],
        [InlineKeyboardButton("Другое время", callback_data="time:other")]
    ])



def month_keyboard(months: list[int]) -> InlineKeyboardMarkup:
    rows = []
    for i in range(0, len(months), 3):
        row = []
        for m in months[i:i+3]:
            label = datetime(2000, m, 1).strftime("%b")  # Feb, Mar, ...
            row.append(InlineKeyboardButton(label, callback_data=f"month:{m}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("Другая дата", callback_data="month:other")])
    return InlineKeyboardMarkup(rows)

async def llm_extract_event(text: str) -> CalendarEventModel:
    resp = await client.chat.completions.create(
        model="gpt-4o-mini",
        temperature=0,
        response_format={
            "type": "json_schema",
            "json_schema": EVENT_SCHEMA,
        },
        messages=[
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": text}
        ],
    )
    return CalendarEventModel.model_validate_json(resp.choices[0].message.content)

def finalize_datetimes(ev: CalendarEventModel, chosen_month: int | None, chosen_time: str | None):
    # parse base ISO как local Warsaw (LLM ориентирован на Warsaw)
    base = datetime.fromisoformat(ev.start.iso)
    if base.tzinfo is None:
        base = base.replace(tzinfo=WARSAW)

    # Если месяц надо заменить (кейс incomplete)
    if ev.start.missing.month and chosen_month:
        base = base.replace(month=chosen_month)

    # Если нужно время
    if ev.start.missing.time and chosen_time:
        hh, mm = map(int, chosen_time.split(":"))
        base = base.replace(hour=hh, minute=mm, second=0, microsecond=0)

    # Если время вообще не задано и не выбрано — верни None (надо спросить)
    if ev.start.missing.time and not chosen_time:
        return None, None

    start_utc = base.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=ev.duration_min or 60)
    return start_utc, end_utc


async def speech_to_text_ogg(ogg_path: Path, language_code: str = "ru-RU") -> str:
    with open(ogg_path, "rb") as f:
        transcription = await client.audio.transcriptions.create(
            model="gpt-4o-mini-transcribe",
            file=f,
            response_format="json",
        )
        return transcription.text


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Starts the conversation and asks the user about their gender."""
    reply_keyboard = [["en", "rus"]]

    await update.message.reply_text(
        "Hi! My name is Calendar Bot. I will hold a conversation with you. "
        "Send /cancel to stop talking to me.\n\n"
        "Are you prefer EN or RU",
        reply_markup=ReplyKeyboardMarkup(
            reply_keyboard, one_time_keyboard=True, input_field_placeholder="Pick language"
        ),
    )

    return LANGUAGE


async def language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Stores the selected gender and asks for a photo."""
    user = update.message.from_user
    logger.info("Gender of %s: %s", user.first_name, update.message.text)
    await update.message.reply_text(
        "I see! Please Send me the details",
        reply_markup=ReplyKeyboardRemove(),
    )

    return EVENT


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancels and ends the conversation."""
    user = update.message.from_user
    print("User %s canceled the conversation.", user.first_name)
    await update.message.reply_text(
        "Bye! I hope we can talk again some day.", reply_markup=ReplyKeyboardRemove()
    )

    return ConversationHandler.END


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    tg_file = await context.bot.get_file(update.effective_message.voice)
    voice_or_audio = msg.voice or msg.audio
    if not voice_or_audio:
        await msg.reply_text("Пришли голос или аудио.")
        return

    with TemporaryDirectory() as td:
        ogg_path = Path(td) / f"{voice_or_audio.file_unique_id}.ogg"
        await tg_file.download_to_drive(custom_path=str(ogg_path))

        text = await speech_to_text_ogg(ogg_path, language_code="ru-RU")

    ev = await llm_extract_event(text)
    # 1) Если нужен месяц
    if ev.start.missing.month and ev.start.candidates.months:
        context.user_data["pending_event"] = ev.model_dump()
        await msg.reply_text("Уточни месяц:", reply_markup=month_keyboard(ev.start.candidates.months))
        return  # → ждём callback month:NN

    # 2) Если нужно время
    if ev.start.missing.time:
        context.user_data["pending_event"] = ev.model_dump()
        await msg.reply_text(f"Во сколько начать «{ev.title}» в {ev.start.iso[:10]}?", reply_markup=time_keyboard())
        return  # → ждём callback time:HH:MM или текст HH:MM

    # 3) Всё есть → финализируем
    start_utc, end_utc = finalize_datetimes(ev, None, None)
    await msg.reply_text(f"Готово! {ev.title} — {start_utc:%a, %d %b %Y • %H:%M}–{end_utc:%H:%M} (UTC).")


def main() -> None:
    """Run the bot."""
    application = Application.builder().token(BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            # Use case-insensitive regex to accept gender input regardless of letter casing,
            # e.g., "boy", "BOY", "Girl", etc., will all be matched
            LANGUAGE: [MessageHandler(filters.Regex("(?i)^(en|rus)$"), language)],
            EVENT: [MessageHandler(filters.VOICE, handle_voice)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    application.add_handler(conv_handler)
    print("Started polling")
    # Run the bot until the user presses Ctrl-C
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
