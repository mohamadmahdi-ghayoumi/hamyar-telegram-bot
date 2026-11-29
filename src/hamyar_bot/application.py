"""Telegram application wiring and analysis command workflows."""

import os
import logging
import asyncio
import weakref
from functools import wraps
from telegram import BotCommand, Update
from telegram.constants import ChatMemberStatus
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
import jdatetime
import subprocess
import json
import docx
import re
import sys
import tempfile
import io
from pathlib import Path

from hamyar_bot.storage.sqlite import (
    get_command_snapshot,
    get_api_usage_summary,
    get_chat_setting,
    get_latest_message_id,
    init_db,
    load_mind_map_profile,
    load_messages,
    save_mind_map_profile,
    save_message,
    save_command_snapshot,
    set_chat_setting,
)
from hamyar_bot.presentation.text import ensure_readable_paragraphs, split_telegram_text
from hamyar_bot.ai.prompts import build_instructions, load_prompt
from hamyar_bot.ai.gateway import (
    AIProvidersUnavailableError,
    AIQuotaExceededError,
    capture_usage,
    generate_text,
    get_ai_runtime_status,
)
from hamyar_bot.history.commands import HADI_HELP
from hamyar_bot.core.commands import CURRENT_COMMAND, CommandRun, CommandTimedOut
from hamyar_bot.documents.result_diagram import render_result_diagram, TITLES as DIAGRAM_TITLES
from hamyar_bot.documents.summary import render_summary_documents
from hamyar_bot.privacy.aliases import replace_unresolved_display_aliases


# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# httpx logs full Bot API URLs at INFO level, which would expose the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Keep credentials outside source control. See .env.example.
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USER_IDS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if value.strip()
}
SUGGESTIONS_ENABLED = os.getenv("SUGGESTIONS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
from hamyar_bot.privacy.guard import privacy_guard

MAX_TOKENS = 2000  # Maximum tokens per message. Adjust it based on maximum GPU availabe

DEFAULT_SUGGEST_ERSHAD_ROUTES = (
    "OpenRouter API|openrouter|z-ai/glm-5.3-flash|light|medium"
)


def suggest_ershad_routes():
    """Return validated, configurable API/model routes for side-by-side output."""
    raw = os.getenv("SUGGEST_ERSHAD_ROUTES", DEFAULT_SUGGEST_ERSHAD_ROUTES)
    routes = []
    for item in raw.split(";"):
        parts = [part.strip() for part in item.split("|")]
        if len(parts) not in {4, 5}:
            continue
        label, provider, model, tier = parts[:4]
        reasoning_effort = parts[4].lower() if len(parts) == 5 else None
        if (
            label and model
            and provider in {"openai", "zai", "openrouter"}
            and tier in {"light", "deep"}
            and reasoning_effort in {None, "none", "minimal", "low", "medium", "high", "xhigh", "max"}
            and re.fullmatch(r"[A-Za-z0-9._:/-]+", model)
        ):
            routes.append((label, provider, model, tier, reasoning_effort))
    if not routes:
        raise ValueError("No valid SUGGEST_ERSHAD_ROUTES are configured")
    return routes

MIND_MAP_ATTRIBUTES = [
    "name", "address", "education", "job", "age", "skills",
    "social_networks", "spouse_specification", "children_specification",
    "his_family", "spouse_family", "positive_traits", "negative_traits",
    "mental_disorders", "positive_bahai", "negative_bahai", "relation_bahai",
    "favorites", "advertiser", "friends_mobtadi", "friends_bahai", "view_islam",
]
MIND_MAP_MISSING_VALUE = "اطلاعات مشخص نیست"
MIND_MAP_MISSING_MARKERS = {
    "",
    "-",
    "null",
    "none",
    "نامشخص",
    "نامعلوم",
    "فاقد اطلاعات",
    "اطلاعات مشخص نیست",
    "اطلاعاتی موجود نیست",
    "ذکر نشده",
}

init_db()


def get_message_scope(message):
    """Return stable chat and topic/reply-anchor identifiers."""
    chat_id = message.chat.id
    group_name = message.chat.title or str(chat_id)
    topic_id = getattr(message, "message_thread_id", None)
    if topic_id is None and message.reply_to_message:
        topic_id = (
            getattr(message.reply_to_message, "message_thread_id", None)
            or message.reply_to_message.message_id
        )
    return chat_id, group_name, topic_id or 0


def messages_for_update(update, after_message_id=None, command_name=None, before_message_id=None):
    chat_id, group_name, topic_id = get_message_scope(update.message)
    replied = update.message.reply_to_message
    replied_content = None
    if replied is not None:
        replied_content = replied.text or replied.caption

    # Telegram does not backfill messages that predate the bot. When an
    # authorized user replies to one of those messages with an analysis
    # command, capture that specific message locally before loading the topic.
    if (replied is not None and replied_content and not replied_content.startswith("/")
            and not getattr(replied.from_user, "is_bot", False)):
        sender_user = replied.from_user
        sender_id = sender_user.id if sender_user else None
        sender = (
            (sender_user.first_name or sender_user.username or str(sender_id))
            if sender_user
            else "نامشخص"
        )
        sent_at = replied.date.isoformat() if replied.date else None
        shamsi_date = (
            jdatetime.date.fromgregorian(date=replied.date.date()).strftime("%Y/%m/%d")
            if replied.date
            else jdatetime.date.today().strftime("%Y/%m/%d")
        )
        save_message(
            chat_id=chat_id,
            group_name=group_name,
            topic_id=getattr(replied, "message_thread_id", None) or topic_id,
            message_id=replied.message_id,
            reply_to_message_id=(
                replied.reply_to_message.message_id if replied.reply_to_message else None
            ),
            sender_id=sender_id,
            sender=sender,
            date=shamsi_date,
            sent_at=sent_at,
            message=replied_content,
            source="bot-reply-capture",
        )
        if saved:
            logger.info("Captured replied message_id=%s for analysis", replied.message_id)

    if command_name and after_message_id is None:
        snapshots = [
            get_command_snapshot(chat_id, topic_id, command_name, command_route_key(route))
            for route in suggest_ershad_routes()
        ]
        if snapshots and all(snapshot is not None for snapshot in snapshots):
            after_message_id = min(snapshot["last_message_id"] for snapshot in snapshots)

    bot_id = TELEGRAM_TOKEN.split(":", 1)[0]
    return load_messages(
        chat_id, topic_id, group_name,
        exclude_sender_id=int(bot_id) if bot_id.isdecimal() else None,
        exclude_unedited_voice=True,
        after_message_id=after_message_id,
        content_only=bool(command_name or after_message_id is not None),
        before_message_id=before_message_id,
    ), topic_id


def latest_analysis_message_id(chat_id, topic_id):
    """Checkpoint exactly the same source rows that analysis commands can read."""
    bot_id = TELEGRAM_TOKEN.split(":", 1)[0]
    return get_latest_message_id(
        chat_id, topic_id,
        exclude_sender_id=int(bot_id) if bot_id.isdecimal() else None,
        exclude_unedited_voice=True,
    )


def authorized(handler):
    @wraps(handler)
    async def wrapper(update, context):
        chat = update.effective_chat
        user = update.effective_user

        # Group access is granted once a group administrator successfully
        # runs /auth with the configured password. From then on every member
        # of that group may use the analysis commands.
        if chat and chat.type in {"group", "supergroup"}:
            if get_chat_setting(chat.id, "voice_authorized", "0") != "1":
                await update.effective_message.reply_text(
                    "این گروه هنوز فعال نشده است. یکی از مدیران باید /auth را همراه رمز اجرا کند."
                )
                return
            return await handler(update, context)

        # Keep private-chat access restricted to explicitly allowed users.
        if not ALLOWED_USER_IDS:
            await update.effective_message.reply_text(
                "دسترسی دستورات هوش مصنوعی در چت خصوصی فعال نیست."
            )
            return
        if not user or user.id not in ALLOWED_USER_IDS:
            await update.effective_message.reply_text(
                "شما اجازه اجرای این دستور را در چت خصوصی ندارید."
            )
            return
        return await handler(update, context)
    return wrapper

def chunk_message(message, MAX_TOKENS):
    """Split a long message into smaller chunks."""
    tokens = message.split()  # Split by whitespace
    chunks = []

    for i in range(0, len(tokens), MAX_TOKENS):
        chunk = " ".join(tokens[i:i + MAX_TOKENS])
        chunks.append(chunk)
    
    return chunks

def restore_group_output(text, chat_id):
    """Restore local names at the final group boundary and hide unresolved aliases."""
    restore = getattr(privacy_guard, "restore_for_local_display", None)
    restored = restore(str(text), chat_id) if restore is not None else str(text)
    return replace_unresolved_display_aliases(restored)


async def send_long_message(context, chat_id, text, reply_to_message_id, topic_id=0):
    """Send long output without flattening headings, lists, or paragraphs."""
    readable_text = ensure_readable_paragraphs(restore_group_output(text, chat_id))
    for index, chunk in enumerate(split_telegram_text(readable_text)):
        await context.bot.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id or None,
            text=chunk,
            reply_to_message_id=reply_to_message_id if index == 0 else None,
        )
        if index:
            await asyncio.sleep(0.25)


async def run_private_analysis(function, *args):
    """Run the local privacy gate and analysis without publishing intermediate text."""
    return await asyncio.to_thread(function, *args)


def _run_with_usage(function, *args):
    with capture_usage() as usage:
        result = function(*args)
    return result, usage


async def run_private_analysis_with_usage(function, *args):
    """Run a complete command and return only the usage generated by it."""
    return await asyncio.to_thread(_run_with_usage, function, *args)


_COMMAND_GATES = weakref.WeakKeyDictionary()
_COMMAND_WORKERS = set()


def command_timeout_seconds():
    try:
        return max(30, min(600, float(os.getenv("AI_COMMAND_TIMEOUT_SECONDS", "240"))))
    except ValueError:
        return 240


def command_progress_interval():
    return 15


def command_gate():
    loop = asyncio.get_running_loop()
    if loop not in _COMMAND_GATES:
        _COMMAND_GATES[loop] = asyncio.Semaphore(2)
    return _COMMAND_GATES[loop]


async def run_command_with_progress(function, *args, progress, action_name):
    """Bound concurrent model work while keeping acknowledgements responsive."""
    run = CommandRun(command_timeout_seconds())
    gate = command_gate()
    acquisition = asyncio.create_task(gate.acquire())
    acquired = False
    worker = None

    async def wait_for_task(task, *, queued=False):
        while not task.done():
            run.check()
            done, _ = await asyncio.wait(
                {task}, timeout=min(command_progress_interval(), run.remaining)
            )
            if done:
                break
            run.check()
            try:
                await progress.edit_text(run.progress_text(action_name, queued=queued))
            except Exception:
                logger.warning("Could not update running command progress")
        return task.result()

    def finish_worker(task):
        _COMMAND_WORKERS.discard(task)
        gate.release()
        if not task.cancelled():
            task.exception()  # Consume errors if the command already timed out.

    try:
        await wait_for_task(acquisition, queued=True)
        acquired = True
        run.check()
        token = CURRENT_COMMAND.set(run)
        try:
            worker = asyncio.create_task(run_private_analysis_with_usage(function, *args))
        finally:
            CURRENT_COMMAND.reset(token)
        _COMMAND_WORKERS.add(worker)
        worker.add_done_callback(finish_worker)
        acquired = False  # The worker releases capacity only when its thread exits.
        return await wait_for_task(worker)
    finally:
        run.cancelled.set()
        if not acquisition.done():
            acquisition.cancel()
            await asyncio.gather(acquisition, return_exceptions=True)
        elif worker is None and not acquired and not acquisition.cancelled():
            # Acquisition may finish at the same instant the queue deadline expires.
            if acquisition.exception() is None and acquisition.result():
                gate.release()
        if acquired:
            gate.release()


def responsive_ai_command(handler):
    """Prevent duplicate work for a topic while other topics keep responding."""
    @wraps(handler)
    async def wrapped(update, context):
        chat_id, _, topic_id = get_message_scope(update.message)
        active = context.application.bot_data.setdefault("active_ai_commands", set())
        key = (chat_id, topic_id, handler.__name__)
        if key in active:
            await update.message.reply_text(
                "⏳ همین فرمان در این تاپیک هنوز در حال پردازش است؛ "
                "اجرای تکراری و هزینه جدید ایجاد نشد."
            )
            return
        active.add(key)
        logger.info("AI command started command=%s chat=%s topic=%s", handler.__name__, chat_id, topic_id)
        try:
            return await handler(update, context)
        except Exception:
            logger.exception("Background AI command failed command=%s", handler.__name__)
            await update.message.reply_text("اجرای فرمان موفق نشد؛ لطفاً دوباره امتحان کنید.")
        finally:
            active.discard(key)
            logger.info("AI command finished command=%s chat=%s topic=%s", handler.__name__, chat_id, topic_id)
    return wrapped


def format_usage_header(
    usage, *, label=None, provider=None, model=None, reasoning_effort=None
):
    """Render aggregate usage without exposing provider/model details to users."""
    records = list(usage or ())
    input_tokens = sum(item.input_tokens for item in records)
    output_tokens = sum(item.output_tokens for item in records)
    cached_tokens = sum(item.cached_input_tokens for item in records)
    cost = sum(item.cost_usd for item in records)
    token_line = f"توکن: ورودی {input_tokens:,} | خروجی {output_tokens:,}"
    if cached_tokens:
        token_line += f" | کش‌شده {cached_tokens:,}"
    calls_text = f" | فراخوانی‌ها: {len(records)}" if len(records) > 1 else ""
    cost_text = f"${cost:.8f}" if records else "ثبت نشد"
    return (
        f"{token_line}{calls_text}\n"
        f"هزینه این درخواست: {cost_text}\n\n"
    )


def chat_with_api(
    content,
    chat_id,
    operation="analysis",
    restore_output=True,
    tier="deep",
    providers=None,
    model_override=None,
    reasoning_effort=None,
):
    """Run analysis only after the local privacy gate has protected the input."""
    run = CURRENT_COMMAND.get()
    try:
        if run is not None:
            run.check()
        protected = privacy_guard.sanitize_sync(content, chat_id)
        if run is not None:
            run.check()
        response = generate_text(
            protected.redacted_text,
            instructions=build_instructions("common"),
            tier=tier,
            operation=operation,
            chat_id=chat_id,
            max_output_tokens=4096,
            providers=providers,
            model_override=model_override,
            reasoning_effort=reasoning_effort,
        )
        result = response.text
        if run is not None:
            run.check()
            if not result:
                raise ValueError("The model returned an empty response")
            run.call_completed()
        if result and restore_output:
            result = restore_group_output(result, chat_id)
        return result or "متأسفم، هیچ پاسخی تولید نشد."
    except (AIQuotaExceededError, AIProvidersUnavailableError) as exc:
        logger.warning("AI request unavailable: %s", exc)
        if run is not None:
            raise
        return str(exc)
    except CommandTimedOut:
        raise
    except Exception:
        logger.exception("Protected AI analysis failed")
        if run is not None:
            raise
        return "خطا در پردازش درخواست شما."

def format_summary_source(messages):
    """Render exactly the saved messages selected for this summary request."""
    return "\n\n".join(
        f"تاریخ گزارش: {date}\nفرستنده / گزارش‌دهنده: {sender}\nمتن گزارش:\n{msg}"
        for date, sender, msg in messages
    )


def case_subject_context(chat_id, topic_id):
    title = get_chat_setting(chat_id, f"privacy_topic_name:{int(topic_id or 0)}", "") if topic_id else ""
    if title:
        return (
            f"عنوان تاپیک / فرد موضوع پرونده: {title}\n"
            "قاعده ارجاع به فرد: نام کاملِ عنوان، نام کوچک و نام خانوادگیِ آن در متن، "
            "اشاره‌های مختلف به همین یک نفرند؛ از کوتاه‌شدن نام، دو شخص یا رابطه نامعلوم نساز. "
            "حتی اگر اجزای نام در ناشناس‌سازی با شناسه‌های جدا آمده‌اند، اجزای عنوان متعلق به یک فردند. "
            "فقط اگر متن صریحاً شخص دیگری (مثلاً گزارش‌دهنده هم‌نام یا فردی با نام کامل متفاوت) "
            "را معرفی می‌کند، آن اشاره را جدا نگه دار.\n"
            "نام بالا فرد موضوع پرونده است. فرستنده‌های پیام گزارش‌دهنده‌اند؛ "
            "نام، رفتار و باورهای گزارش‌دهنده را با فرد موضوع پرونده جابه‌جا نکن.\n\n"
        )
    return "عنوان تاپیک در دسترس نیست؛ نام فرد موضوع پرونده را از نام فرستنده حدس نزن.\n\n"


def incremental_result_context(previous_result):
    """Tell the model to revise one prior output using only newly supplied evidence."""
    if not previous_result:
        return ""
    return (
        "این اجرای افزایشیِ همان فرمان است. متن زیر خروجی موفق قبلی است. "
        "آن را مبنای کار قرار بده و فقط با گزارش‌های جدیدی که بعد از آن آمده‌اند "
        "اصلاح و تکمیل کن. پاسخ نهایی باید کامل و مستقل باشد، نه صرفاً فهرست تغییرات. "
        "اطلاعات قبلی را بدون شاهد جدید حذف نکن؛ اگر شواهد جدید تعارض یا تغییر وضعیت "
        "را نشان می‌دهند، نتیجه جدیدتر را با ذکر تعارض جایگزین کن. متن خروجی قبلی را "
        "به‌عنوان پیام یا گزارش تازه محسوب نکن.\n\n"
        "--- خروجی قبلی همین فرمان ---\n"
        f"{previous_result}\n"
        "--- پایان خروجی قبلی؛ گزارش‌های تازه در ادامه می‌آیند ---\n\n"
    )


def summarize_messages(
    messages, chat_id, topic_id=0, provider=None, model=None, tier=None,
    reasoning_effort=None, previous_result=None,
):
    from hamyar_bot.ai.summarization import unified_summary

    prompt = (
        load_prompt("summarize").rstrip("\n") + "\n"
        + case_subject_context(chat_id, topic_id)
        + incremental_result_context(previous_result)
    )
    providers = (provider,) if provider else None
    return unified_summary(
        messages, MAX_TOKENS, format_summary_source, prompt,
        lambda content, **kwargs: chat_with_api(
            content, chat_id,
            operation=f"summarize_{provider}" if provider else "summarize",
            tier=tier or "light", providers=providers, model_override=model,
            reasoning_effort=reasoning_effort,
            **kwargs,
        ),
    )


def _extract_json_object(text):
    """Extract one JSON object even if the model wrapped it in prose/fences."""
    candidate = (text or "").strip().lstrip("\ufeff")
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate, flags=re.IGNORECASE)
        candidate = re.sub(r"\s*```$", "", candidate)
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("No JSON object was found in the model response")
    value = json.loads(candidate[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("Mind-map response is not a JSON object")
    return value


def _profile_value_text(value):
    if isinstance(value, dict):
        return "، ".join(str(item) for item in value.values())
    if isinstance(value, list):
        return "، ".join(str(item) for item in value)
    return "" if value is None else str(value).strip()


def _is_missing_profile_value(value):
    if value is None or value == [] or value == {}:
        return True
    normalized = _profile_value_text(value).strip().lower().rstrip(".،؛:")
    return normalized in MIND_MAP_MISSING_MARKERS


def _merge_mind_map_profiles(previous, incoming):
    """Merge without allowing an incomplete response to erase known facts."""
    merged = {}
    previous = previous if isinstance(previous, dict) else {}
    incoming = incoming if isinstance(incoming, dict) else {}
    for attribute in MIND_MAP_ATTRIBUTES:
        old_value = previous.get(attribute)
        new_value = incoming.get(attribute)
        if _is_missing_profile_value(new_value):
            chosen = old_value
        elif _is_missing_profile_value(old_value):
            chosen = new_value
        else:
            old_text = _profile_value_text(old_value)
            new_text = _profile_value_text(new_value)
            if old_text in new_text:
                chosen = new_value
            elif new_text in old_text:
                chosen = old_value
            else:
                chosen = new_value if len(new_text) > len(old_text) else old_value
        merged[attribute] = (
            MIND_MAP_MISSING_VALUE if _is_missing_profile_value(chosen) else chosen
        )
    return merged


def mind_map_messages(
    messages, chat_id, topic_id, provider=None, model=None, tier=None,
    reasoning_effort=None, persist=True, previous_result=None,
):
    """Extract, locally merge, and cache a pseudonymized topic profile."""
    concatenated_messages = "\n".join(
        f"{date}: {sender} - {msg}" for date, sender, msg in messages
    )
    base_prompt = (
        load_prompt("mind_map").rstrip("\n") + "\n"
        + incremental_result_context(previous_result)
    )
    providers = (provider,) if provider else None

    prompt_budget = max(250, MAX_TOKENS - len(base_prompt.split()))
    chunks = (
        chunk_message(concatenated_messages, prompt_budget)
        if len((base_prompt + concatenated_messages).split()) > MAX_TOKENS
        else [concatenated_messages]
    )

    extracted = {}
    run = CURRENT_COMMAND.get()
    if run is not None:
        run.set_expected_calls(len(chunks))
    parsed_response_count = 0
    for chunk in chunks:
        response = chat_with_api(
            base_prompt + chunk,
            chat_id,
            operation=f"mind_map_{provider}_{reasoning_effort}" if provider else "mind_map",
            restore_output=False,
            tier=tier or "deep",
            providers=providers,
            model_override=model,
            reasoning_effort=reasoning_effort,
        )
        try:
            chunk_profile = _extract_json_object(response)
        except (ValueError, json.JSONDecodeError) as error:
            logger.warning("Ignoring invalid mind-map JSON: %s", error)
            continue
        extracted = _merge_mind_map_profiles(extracted, chunk_profile)
        parsed_response_count += 1

    try:
        snapshot_previous = json.loads(previous_result) if previous_result else None
    except (TypeError, json.JSONDecodeError):
        snapshot_previous = None
    previous = (
        snapshot_previous if isinstance(snapshot_previous, dict)
        else load_mind_map_profile(chat_id, topic_id)
    )
    if not parsed_response_count and not previous:
        raise ValueError("No valid mind-map data was produced")

    merged = _merge_mind_map_profiles(previous, extracted)
    if persist:
        save_mind_map_profile(chat_id, topic_id, merged)
    return merged

def unified_case_response(
    messages, chat_id, topic_id, prompt_name, question=None,
    *, provider=None, model=None, tier=None, reasoning_effort=None,
    previous_result=None,
):
    """Return only the final merged answer, retaining topic context on every call."""
    from hamyar_bot.ai.summarization import unified_summary

    tasks = {
        "analyze": "تحلیل شخصیت و الگوهای رفتاری",
        "suggest": "پیشنهاد راهکار عملی",
        "suggest_ershad": "برنامه گفت‌وگوی اعتقادی داوطلبانه",
        "ask": "پاسخ به سؤال کاربر",
    }
    prompt = (
        load_prompt(prompt_name).rstrip("\n") + "\n"
        + case_subject_context(chat_id, topic_id)
        + incremental_result_context(previous_result)
    )
    if question is not None:
        prompt += f"\nسؤال کاربر که باید در پاسخ نهایی جواب بدهی: {question}\n"
    providers = (provider,) if provider else None
    selected_tier = tier or "deep"
    return unified_summary(
        messages, MAX_TOKENS, format_summary_source, prompt,
        lambda content, **kwargs: chat_with_api(
            content, chat_id, providers=providers, tier=selected_tier,
            model_override=model,
            reasoning_effort=reasoning_effort,
            operation=f"{prompt_name}_{provider}" if provider else prompt_name,
            **kwargs,
        ),
        task=tasks[prompt_name],
    )


def analyze_messages(
    messages, chat_id, topic_id=0, provider=None, model=None, tier=None,
    reasoning_effort=None, previous_result=None,
):
    return unified_case_response(
        messages, chat_id, topic_id, "analyze",
        provider=provider, model=model, tier=tier,
        reasoning_effort=reasoning_effort, previous_result=previous_result,
    )


def suggest_solutions(
    messages, chat_id, topic_id=0, provider=None, model=None, tier=None,
    reasoning_effort=None, previous_result=None,
):
    return unified_case_response(
        messages, chat_id, topic_id, "suggest", provider=provider, model=model,
        tier=tier, reasoning_effort=reasoning_effort,
        previous_result=previous_result,
    )


def suggest_solutions_ershad(
    messages, chat_id, topic_id=0, provider="zai", model="glm-4.5-flash",
    tier="light", reasoning_effort=None, previous_result=None,
):
    return unified_case_response(
        messages, chat_id, topic_id, "suggest_ershad",
        provider=provider, model=model, tier=tier,
        reasoning_effort=reasoning_effort, previous_result=previous_result,
    )


def ask_question(
    messages, question, chat_id, topic_id=0, provider=None, model=None, tier=None,
    reasoning_effort=None,
):
    return unified_case_response(
        messages, chat_id, topic_id, "ask", question, provider=provider,
        model=model, tier=tier, reasoning_effort=reasoning_effort,
    )

async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "سلام! اسم من هادی و دستیار هوش مصنوعی ارشاد هستم. می‌توانید از دستورات زیر استفاده کنید:\n\n"
        "/ask سؤال شما — پرسیدن سؤال دربارهٔ پیام‌های همین گفتگو\n"
        "/summarize — خلاصه‌سازی پیام‌ها\n"
        "/analyze — تحلیل پیام‌ها\n"
        "/suggest_ershad — پیشنهاد راهکار ارشادی\n"
        "/mind_map — نقشهٔ ذهنی"
    )
    user = update.effective_user
    history_user_id = os.getenv("HADI_ACCOUNT_USER_ID", "").strip() or get_chat_setting(
        0, "history_account_user_id", ""
    )
    if user and str(user.id) == history_user_id:
        text += "\n\n" + HADI_HELP
    await update.message.reply_text(text)


PUBLIC_COMMANDS = (
    BotCommand("ask", "پرسیدن سؤال دربارهٔ پیام‌ها"),
    BotCommand("summarize", "خلاصه‌سازی پیام‌ها"),
    BotCommand("analyze", "تحلیل پیام‌ها"),
    BotCommand("suggest_ershad", "پیشنهاد راهکار ارشادی"),
    BotCommand("mind_map", "نقشهٔ ذهنی"),
)


async def configure_public_commands(application: Application) -> None:
    """Publish the current public commands without retired commands."""
    try:
        await application.bot.set_my_commands(PUBLIC_COMMANDS)
    except Exception:
        logger.exception("Could not update public Telegram command menu")


def command_route_key(route):
    """Keep incremental outputs separate when comparison routes differ."""
    _, provider, model, tier = route[:4]
    effort = route[4] if len(route) > 4 else None
    return "|".join((provider, model, tier, effort or ""))


def has_command_snapshot(chat_id, topic_id, command_name):
    return any(
        get_command_snapshot(chat_id, topic_id, command_name, command_route_key(route))
        is not None
        for route in suggest_ershad_routes()
    )


async def send_multi_model_command(
    update, context, messages, topic_id, processor, *, action_name,
    command_name=None, result_title=""
):
    """Run one text command across every comparison route and stream results."""
    chat_id = update.message.chat_id
    routes = suggest_ershad_routes()
    source_checkpoint = (
        latest_analysis_message_id(chat_id, topic_id) if command_name else None
    )
    if len(routes) == 1:
        progress_text = f"در حال آماده‌سازی {action_name}…"
    else:
        progress_text = (
            f"در حال آماده‌سازی {len(routes)} خروجی برای {action_name}؛ "
            "هر پاسخ به‌محض آماده‌شدن ارسال می‌شود."
        )
    progress = await update.message.reply_text(progress_text)
    semaphore = asyncio.Semaphore(max(
        1, min(3, int(os.getenv("SUGGEST_ERSHAD_CONCURRENCY", "2")))
    ))

    async def evaluate(route):
        label, provider, model, tier = route[:4]
        reasoning_effort = route[4] if len(route) > 4 else None
        route_key = command_route_key(route)
        snapshot = (
            get_command_snapshot(chat_id, topic_id, command_name, route_key)
            if command_name else None
        )
        previous_result = snapshot["result_text"] if snapshot else None
        route_messages = messages
        if snapshot is not None:
            route_messages, _ = messages_for_update(
                update, after_message_id=snapshot["last_message_id"],
                before_message_id=source_checkpoint,
            )
            if not route_messages:
                return (
                    label, provider, model, reasoning_effort,
                    previous_result, (), None, True,
                )
        try:
            async with semaphore:
                processor_args = (
                    route_messages, chat_id, topic_id, provider, model,
                    tier, reasoning_effort,
                )
                if command_name:
                    processor_args += (previous_result,)
                result, usage = await run_command_with_progress(
                    processor, *processor_args, progress=progress, action_name=action_name
                )
            result = restore_group_output(result, chat_id)
            if command_name:
                save_command_snapshot(
                    chat_id, topic_id, command_name, route_key,
                    source_checkpoint, result,
                )
            return label, provider, model, reasoning_effort, result, usage, None, False
        except Exception as error:
            return label, provider, model, reasoning_effort, None, (), error, False

    completed = 0
    tasks = [asyncio.create_task(evaluate(route)) for route in routes]
    for task in asyncio.as_completed(tasks):
        (
            label, provider, model, reasoning_effort, result, usage, error, cached
        ) = await task
        header = format_usage_header(
            usage, label=label, provider=provider, model=model,
            reasoning_effort=reasoning_effort,
        )
        if cached:
            header = (
                "♻️ خروجی ذخیره‌شده؛ گزارش تازه‌ای وجود ندارد.\n"
                "پردازش تازه‌ای انجام نشد | هزینه این اجرا: $0\n\n"
            )
        if error is not None:
            logger.error("Multi-model %s route failed: %s", action_name, error)
            result = f"خطا در پردازش این مسیر: {error}"
        await send_long_message(
            context, chat_id, header + result_title + result,
            update.message.message_id,
            getattr(update.message, "message_thread_id", None),
        )
        if error is None and command_name in DIAGRAM_TITLES:
            try:
                scope = (chat_id, topic_id, provider, model, reasoning_effort)
                _, pdf = await asyncio.to_thread(
                    render_summary_documents, result, cache_scope=scope, command_name=command_name,
                    include_images=False,
                )
                prefix = "summary" if command_name == "summarize" else command_name
                attachments = [(f"{prefix}.pdf", pdf)]
                for filename, data in attachments:
                    image_file = io.BytesIO(data)
                    image_file.name = filename
                    await update.message.reply_document(
                        document=image_file, filename=filename,
                        caption=DIAGRAM_TITLES[command_name],
                    )
            except Exception:
                logger.exception("Could not deliver %s diagram", command_name)
                await update.message.reply_text(
                    "پاسخ متنی ارسال شد؛ ساخت یا ارسال PDF موفق نشد. "
                    "با اجرای دوباره همین فرمان، PDF پاسخ ذخیره‌شده دوباره آماده می‌شود."
                )
        completed += 1
        try:
            completed_text = (
                (f"پردازش {action_name} ناموفق بود؛ جزئیات خطا ارسال شد."
                 if error is not None else
                 f"{action_name} قبلی ارسال شد؛ پیام تازه‌ای وجود نداشت."
                 if cached else f"{action_name} ارسال شد.")
                if len(routes) == 1
                else f"{action_name} {completed} از {len(routes)} خروجی ارسال شد."
            )
            await progress.edit_text(completed_text)
        except Exception:
            logger.warning("Could not update multi-model command progress")

async def handle_summarize(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    messages, topic_id = messages_for_update(update, command_name="summarize")
    if not messages and not has_command_snapshot(update.message.chat_id, topic_id, "summarize"):
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    chat_id = update.message.chat_id
    await send_multi_model_command(
        update, context, messages, topic_id, summarize_messages,
        command_name="summarize", action_name="خلاصه",
        result_title="🧾 خلاصهٔ نهایی:\n\n",
    )
    
async def handle_analyze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    messages, topic_id = messages_for_update(update, command_name="analyze")
    if not messages and not has_command_snapshot(update.message.chat_id, topic_id, "analyze"):
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    chat_id = update.message.chat_id
    await send_multi_model_command(
        update, context, messages, topic_id, analyze_messages,
        command_name="analyze", action_name="تحلیل",
    )

async def handle_suggest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not SUGGESTIONS_ENABLED:
        await update.message.reply_text("این دستور فعلاً غیرفعال است؛ برای پیشنهاد ارشادی از /suggest_ershad استفاده کنید.")
        return
    messages, topic_id = messages_for_update(update, command_name="suggest")
    if not messages and not has_command_snapshot(update.message.chat_id, topic_id, "suggest"):
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    await send_multi_model_command(
        update, context, messages, topic_id, suggest_solutions,
        command_name="suggest", action_name="پیشنهاد راهکار",
    )
    
async def handle_suggest_ershad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    messages, topic_id = messages_for_update(update, command_name="suggest_ershad")
    if not messages and not has_command_snapshot(update.message.chat_id, topic_id, "suggest_ershad"):
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    await send_multi_model_command(
        update, context, messages, topic_id, suggest_solutions_ershad,
        command_name="suggest_ershad", action_name="پیشنهاد ارشادی",
    )
    
async def handle_mind_map(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    messages, topic_id = messages_for_update(update, command_name="mind_map")
    if not messages and not has_command_snapshot(update.message.chat_id, topic_id, "mind_map"):
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    chat_id = update.message.chat_id
    routes = suggest_ershad_routes()
    source_checkpoint = latest_analysis_message_id(chat_id, topic_id)
    if len(routes) == 1:
        progress_text = "در حال ساخت نقشه ذهنی…"
    else:
        progress_text = (
            f"در حال ساخت {len(routes)} نسخه از نقشه ذهنی؛ "
            "هر خروجی به‌محض آماده‌شدن ارسال می‌شود."
        )
    progress = await update.message.reply_text(progress_text)
    semaphore = asyncio.Semaphore(max(
        1, min(3, int(os.getenv("SUGGEST_ERSHAD_CONCURRENCY", "2")))
    ))

    async def evaluate(route):
        label, provider, model, tier = route[:4]
        reasoning_effort = route[4] if len(route) > 4 else None
        route_key = command_route_key(route)
        snapshot = get_command_snapshot(
            chat_id, topic_id, "mind_map", route_key
        )
        previous_result = snapshot["result_text"] if snapshot else None
        route_messages = messages
        try:
            if snapshot is not None:
                route_messages, _ = messages_for_update(
                    update, after_message_id=snapshot["last_message_id"],
                    before_message_id=source_checkpoint,
                )
            if snapshot is not None and not route_messages:
                data = json.loads(previous_result)
                usage = ()
                cached = True
            else:
                async with semaphore:
                    data, usage = await run_command_with_progress(
                        mind_map_messages, route_messages, chat_id, topic_id,
                        provider, model, tier, reasoning_effort,
                        provider == "openai", previous_result,
                        progress=progress, action_name="نقشه ذهنی",
                    )
                save_command_snapshot(
                    chat_id, topic_id, "mind_map", route_key,
                    source_checkpoint, json.dumps(data, ensure_ascii=False),
                )
                cached = False
            async with semaphore:
                image_bytes = await asyncio.to_thread(
                    render_mind_map_pdf_bytes, data, chat_id, topic_id
                )
            return (
                label, provider, model, reasoning_effort, usage,
                image_bytes, None, cached,
            )
        except Exception as error:
            return label, provider, model, reasoning_effort, (), None, error, False

    completed = 0
    tasks = [asyncio.create_task(evaluate(route)) for route in routes]
    for task in asyncio.as_completed(tasks):
        label, provider, model, effort, usage, image_bytes, error, cached = await task
        header = format_usage_header(
            usage, label=label, provider=provider, model=model,
            reasoning_effort=effort,
        )
        if cached:
            header = (
                "♻️ خروجی ذخیره‌شده؛ گزارش تازه‌ای وجود ندارد.\n"
                "پردازش تازه‌ای انجام نشد | هزینه این اجرا: $0\n\n"
            )
        if error is None:
            image_file = io.BytesIO(image_bytes)
            image_file.name = "mind_map.pdf"
            await update.message.reply_document(
                document=image_file,
                filename="mind_map.pdf",
                caption=header + "نقشه ذهنی پرونده",
            )
        else:
            logger.error("Mind-map comparison route failed: %s", error)
            await send_long_message(
                context, chat_id, header + f"ساخت نقشه ذهنی این مسیر ناموفق بود: {error}",
                update.message.message_id,
                getattr(update.message, "message_thread_id", None),
            )
        completed += 1
        try:
            completed_text = (
                ("نقشه ذهنی قبلی ارسال شد؛ پیام تازه‌ای وجود نداشت."
                 if cached else "نقشه ذهنی ارسال شد.")
                if len(routes) == 1
                else f"نقشه ذهنی {completed} از {len(routes)} نسخه ارسال شد."
            )
            await progress.edit_text(completed_text)
        except Exception:
            logger.warning("Could not update mind-map comparison progress")


def mind_map_display_data(data, chat_id, topic_id=0):
    """Use the authoritative topic title, never the model's inferred person name."""
    display = {
        attr: restore_group_output(str(flatten_attribute(data, attr)), chat_id)
        for attr in MIND_MAP_ATTRIBUTES if attr != "name"
    }
    display["name"] = get_chat_setting(
        chat_id, f"privacy_topic_name:{int(topic_id or 0)}", ""
    ).strip() or "نام تاپیک ثبت نشده"
    return display


def render_mind_map_pdf_bytes(data, chat_id, topic_id=0):
    """Restore locally and print the same profile as a zoomable vector diagram."""
    from hamyar_bot.documents.mindmap import render_mind_map_pdf
    display = mind_map_display_data(data, chat_id, topic_id)
    return render_mind_map_pdf(display, cache_scope=(chat_id, topic_id))


def render_mind_map_bytes(data, chat_id, topic_id=0):
    """Render one restored mind-map profile and return its PNG bytes."""
    summary_mind_map = mind_map_display_data(data, chat_id, topic_id)
    with tempfile.TemporaryDirectory(prefix="telegram_mindmap_") as temp_dir:
        json_path = Path(temp_dir) / "summary_mind_map.json"
        json_path.write_text(
            json.dumps(summary_mind_map, ensure_ascii=False), encoding="utf-8"
        )
        subprocess.run(
            [sys.executable, "-m", "hamyar_bot.documents.mindmap"],
            check=True, cwd=temp_dir,
        )
        image_paths = list(Path(temp_dir).glob("mind_map_*.png"))
        if len(image_paths) != 1:
            raise OSError("Mind-map renderer must create exactly one image")
        return image_paths[0].read_bytes()

# Function to flatten nested values into single string values
def flatten_attribute(data, key):
    if key not in data:
        return "فاقد اطلاعات"
    value = data[key]
    if isinstance(value, dict):
        # Join all nested values in a dictionary
        return '، '.join(str(v) for v in value.values())
    elif isinstance(value, list):
        # Join list elements into a single string
        return '، '.join(str(item) for item in value)
    else:
        # Return the attribute value as is if it is not nested
        return value

async def handle_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("سؤال را بعد از فرمان بنویسید؛ نمونه: /ask موضوع گفتگو چه بود؟")
        return
    messages, topic_id = messages_for_update(update)
    if not messages:
        await update.message.reply_text("برای این گفتگو هنوز پیامی در پایگاه داده نیست.")
        return
    question = " ".join(context.args)
    def compare_question(messages, chat_id, topic_id, provider, model, tier, effort):
        return ask_question(
            messages, question, chat_id, topic_id, provider, model, tier, effort
        )

    await send_multi_model_command(
        update, context, messages, topic_id, compare_question,
        action_name="پاسخ",
    )
    
async def handle_usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    usage = get_api_usage_summary(update.message.chat_id)
    await update.message.reply_text(
        "مصرف ثبت‌شده محلی این گروه از زمان فعال‌شدن شمارنده:\n"
        f"• درخواست‌ها: {usage['requests']}\n"
        f"• توکن ورودی: {usage['input_tokens']}\n"
        f"• توکن خروجی: {usage['output_tokens']}\n"
        f"• هزینه تخمینی: ${usage['estimated_cost_usd']:.6f}\n\n"
        "این عدد مصرف‌های قبل از فعال‌شدن شمارنده را شامل نمی‌شود."
    )


def _duration_fa(total_seconds):
    total_seconds = max(0, int(total_seconds or 0))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, _ = divmod(remainder, 60)
    if hours:
        return f"{hours} ساعت و {minutes} دقیقه"
    return f"{minutes} دقیقه"


async def handle_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show non-secret operational status to group admins only."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message

    if chat and chat.type in {"group", "supergroup"}:
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
        except Exception:
            logger.exception("Could not verify administrator for /status")
            await message.reply_text("بررسی دسترسی مدیر ممکن نشد؛ کمی بعد دوباره امتحان کنید.")
            return
        if member.status not in {
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        }:
            await message.reply_text("این فرمان فقط برای مدیران گروه قابل مشاهده است.")
            return
    elif not user or user.id not in ALLOWED_USER_IDS:
        await message.reply_text("این فرمان فقط برای مدیران مجاز است.")
        return

    status = get_ai_runtime_status()
    command_routes = suggest_ershad_routes()

    privacy_labels = {
        "ready": "✅ آماده",
        "loading": "⏳ در حال بارگذاری",
        "error": "❌ خطا",
        "disabled": "⚠️ غیرفعال",
    }
    privacy_status = privacy_labels.get(privacy_guard.runtime_status(), "نامشخص")
    group_enabled = (
        get_chat_setting(chat.id, "voice_authorized", "0") == "1"
        if chat and chat.type in {"group", "supergroup"}
        else True
    )
    lines = [
        "⚙️ وضعیت بات",
        "",
        "• اجرای بات: ✅ فعال",
        f"• دسترسی گروه: {'✅ فعال' if group_enabled else '⚠️ فعال‌سازی نشده'}",
        f"• حفاظت محلی از اطلاعات: {privacy_status}",
    ]

    active_providers = tuple(dict.fromkeys(route[1] for route in command_routes))
    for index, provider in enumerate(active_providers, 1):
        usage = status["usage"][provider]
        daily_limit = usage.get("daily_limit", 0)
        monthly_limit = usage.get("monthly_limit_usd", 0)
        daily_text = (
            f"{usage['today_requests']} از {daily_limit} درخواست"
            if daily_limit
            else f"{usage['today_requests']} درخواست"
        )
        monthly_text = (
            f"${usage['month_cost_usd']:.4f} از ${monthly_limit:.2f}"
            if monthly_limit
            else (
                f"{usage['month_requests']} درخواست / "
                f"${usage['month_cost_usd']:.4f}"
            )
        )
        lines.extend(
            [
                "",
                ("💳 مصرف پردازش" if len(active_providers) == 1
                 else f"💳 مصرف پردازش {index}"),
                f"• امروز: {daily_text}",
                f"• این ماه: {monthly_text}",
            ]
        )
    lines.extend(["", "این فرمان هیچ درخواست هوش مصنوعی و هزینه‌ای ایجاد نمی‌کند."])
    await message.reply_text("\n".join(lines))


async def handle_privacy_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Register an existing topic title for local pseudonymization."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    topic_id = getattr(message, "message_thread_id", None)
    if not chat or chat.type != "supergroup" or not topic_id:
        await message.reply_text("این فرمان را داخل همان تاپیک گروه اجرا کنید.")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except Exception:
        logger.exception("Could not verify administrator for /privacy_topic")
        await message.reply_text("بررسی دسترسی مدیر ممکن نشد؛ دوباره امتحان کنید.")
        return
    if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}:
        await message.reply_text("ثبت نام تاپیک فقط برای مدیران گروه است.")
        return
    title = " ".join(context.args or []).strip()
    if not title or len(title) > 128:
        await message.reply_text("نام تاپیک را وارد کنید؛ نمونه: /privacy_topic مرتضی رضایی")
        return
    set_chat_setting(chat.id, f"privacy_topic_name:{topic_id}", title)
    await message.reply_text("نام تاپیک ثبت شد؛ بخش‌های نام آن در متن ارسالی به هوش مصنوعی مستعار می‌شوند.")


async def handle_topic_title_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remember titles supplied by Telegram for new or renamed topics."""
    message = update.effective_message
    topic_id = getattr(message, "message_thread_id", None)
    event = getattr(message, "forum_topic_created", None) or getattr(message, "forum_topic_edited", None)
    title = getattr(event, "name", None)
    if topic_id and title:
        set_chat_setting(message.chat_id, f"privacy_topic_name:{topic_id}", title)


async def handle_privacy_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Register a person name that local NER missed in this group."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type not in {"group", "supergroup"}:
        await message.reply_text("این فرمان را در گروه اجرا کنید.")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except Exception:
        logger.exception("Could not verify administrator for /privacy_name")
        await message.reply_text("بررسی دسترسی مدیر ممکن نشد؛ دوباره امتحان کنید.")
        return
    if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}:
        await message.reply_text("ثبت نام شخص فقط برای مدیران گروه است.")
        return
    name = " ".join(context.args or []).strip()
    if not name or len(name) > 80:
        await message.reply_text("نام را وارد کنید؛ نمونه: /privacy_name مجتبی")
        return
    set_chat_setting(chat.id, f"privacy_name:{name}", name)
    await message.reply_text("نام ثبت شد و در درخواست‌های بعدی به هوش مصنوعی مستعار می‌شود.")
    
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if getattr(message.from_user, "is_bot", False):
        return
    logger.info(f"Received message: {message.text}")

    forward_origin = getattr(message, "forward_origin", None)
    forwarded_user = getattr(forward_origin, "sender_user", None)
    if getattr(forwarded_user, "is_bot", False):
        return
    forwarded_name = getattr(forward_origin, "sender_user_name", None)
    if forwarded_user:
        sender = forwarded_user.first_name or forwarded_user.username
        sender_id = forwarded_user.id
    elif forwarded_name:
        sender = forwarded_name
        sender_id = None
    else:
        sender = message.from_user.first_name
        sender_id = message.from_user.id

    chat_id, group_name, topic_id = get_message_scope(message)
    sent_at = message.date.isoformat() if message.date else None
    shamsi_date = (
        jdatetime.date.fromgregorian(date=message.date.date()).strftime("%Y/%m/%d")
        if message.date
        else jdatetime.date.today().strftime("%Y/%m/%d")
    )
    save_message(
        chat_id=chat_id,
        group_name=group_name,
        topic_id=topic_id,
        message_id=message.message_id,
        reply_to_message_id=(
            message.reply_to_message.message_id if message.reply_to_message else None
        ),
        sender_id=sender_id,
        sender=sender,
        date=shamsi_date,
        sent_at=sent_at,
        message=message.text,
        source="bot-live",
    )

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    document = message.document
    if not document:
        return
    filename = document.file_name or "document.docx"
    if not filename.lower().endswith(".docx"):
        await message.reply_text("فعلاً فقط فایل Word با پسوند DOCX پشتیبانی می‌شود.")
        return

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as temp_file:
            temp_path = temp_file.name
        document_file = await context.bot.get_file(document.file_id)
        await document_file.download_to_drive(custom_path=temp_path)
        text = extract_text_from_docx(temp_path)

        chat_id, group_name, topic_id = get_message_scope(message)
        sent_at = message.date.isoformat() if message.date else None
        shamsi_date = (
            jdatetime.date.fromgregorian(date=message.date.date()).strftime("%Y/%m/%d")
            if message.date
            else jdatetime.date.today().strftime("%Y/%m/%d")
        )
        save_message(
            chat_id=chat_id,
            group_name=group_name,
            topic_id=topic_id,
            message_id=message.message_id,
            reply_to_message_id=(
                message.reply_to_message.message_id if message.reply_to_message else None
            ),
            sender_id=message.from_user.id,
            sender=message.from_user.first_name,
            date=shamsi_date,
            sent_at=sent_at,
            message=text,
            source="bot-live-docx",
        )
    except Exception:
        logger.exception("Could not process DOCX document")
        await message.reply_text("خواندن این فایل Word موفق نبود.")
    finally:
        if temp_path:
            Path(temp_path).unlink(missing_ok=True)

# Function to extract text from a Word document
def extract_text_from_docx(doc_path):
    doc = docx.Document(doc_path)
    text = '\n'.join([para.text for para in doc.paragraphs])
    return text


def register_ai_command_handlers(application):
    for command, handler in (
        ("summarize", handle_summarize),
        ("analyze", handle_analyze),
        ("suggest_ershad", handle_suggest_ershad),
        ("mind_map", handle_mind_map),
        ("ask", handle_question),
    ):
        application.add_handler(CommandHandler(
            command, authorized(responsive_ai_command(handler)), block=False,
        ))

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing. Copy .env.example to .env and fill it.")
    if not ALLOWED_USER_IDS:
        logger.warning(
            "ALLOWED_USER_IDS is empty; private AI commands are disabled. "
            "Authorized groups remain available to all members."
        )
    application = Application.builder().token(TELEGRAM_TOKEN).post_init(configure_public_commands).build()
    from hamyar_bot.voice.handlers import register_voice_handlers

    application.add_handler(CommandHandler("start", handle_start))
    register_ai_command_handlers(application)
    application.add_handler(CommandHandler("usage", authorized(handle_usage)))
    application.add_handler(CommandHandler("status", handle_status))
    application.add_handler(CommandHandler("privacy_topic", handle_privacy_topic))
    application.add_handler(CommandHandler("privacy_name", handle_privacy_name))
    application.add_handler(MessageHandler(
        filters.StatusUpdate.FORUM_TOPIC_CREATED | filters.StatusUpdate.FORUM_TOPIC_EDITED,
        handle_topic_title_update,
    ))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    register_voice_handlers(application)


    logger.info("Bot is polling for messages...")
    # Keep retrying during temporary Telegram/VPN outages instead of exiting.
    application.run_polling(bootstrap_retries=-1)

if __name__ == "__main__":
    main()
