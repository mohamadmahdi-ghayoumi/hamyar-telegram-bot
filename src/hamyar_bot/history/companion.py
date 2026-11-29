"""Private Saved Messages commands for reviewing and importing approved chat history."""

import argparse
import asyncio
import logging
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from hamyar_bot.core.paths import CONFIG_DIR, data_path, session_path
from docx import Document
from telegram import Bot
from telethon import TelegramClient, events, utils

from hamyar_bot.history.sync import (
    get_local_voice_text, get_server_voice_text, merge_group_locally,
    sync_group_to_server,
)
from hamyar_bot.history.importer import (
    audio_file_size,
    get_topic_id,
    import_chat,
    is_audio_message,
    require_env,
)
from hamyar_bot.history.viewer import read_messages
from hamyar_bot.storage.sqlite import init_db, set_chat_setting
from hamyar_bot.history.commands import HADI_HELP


LOG = logging.getLogger(__name__)
HELP = HADI_HELP
TRANSCRIBE_ONLY_MARKER = "✅ متن فایل صوتی"


def allowed_chat_ids(value):
    result = set()
    for piece in value.split(","):
        piece = piece.strip()
        if piece:
            if not piece.lstrip("-").isdigit():
                raise ValueError("HISTORY_ALLOWED_CHAT_IDS must contain numeric chat IDs")
            result.add(int(piece))
    return result


def parse_command(value):
    parts = (value or "").strip().split()
    if not parts:
        return None
    command = parts[0].split("@", 1)[0].lower()
    if command.startswith("/hadi-"):
        command = "/hadi_" + command[6:]
    if command.startswith("/h-"):
        command = "/h_" + command[3:]
    aliases = {
        "/hadi": "/h", "/start": "/h", "/hadi_help": "/h_help",
        "/hadi_groups": "/h_groups", "/hadi_allow": "/h_allow",
        "/hadi_voices": "/h_voices", "/hadi_voice": "/h_voice",
        "/hadi_sync_here": "/hadi_sync", "/hadi_voice_here": "/h_voice_here",
    }
    command = aliases.get(command, command)
    if command not in {"/h", "/menu", "/hadi_sync"} and not command.startswith("/h_"):
        return None
    return command, parts[1:]


def split_text(value, limit=3500):
    """Telegram text messages have a size limit; keep each response below it."""
    if not value:
        return []
    return [value[index:index + limit] for index in range(0, len(value), limit)]


def load_transcribe_only_names(raw="", config_file=CONFIG_DIR / "transcribe_only_groups.txt"):
    """Load exact group titles without putting private content in the database."""
    values = [piece.strip() for piece in raw.split(",") if piece.strip()]
    path = Path(config_file)
    if path.is_file():
        values.extend(
            line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    return frozenset(values)


def rows_for_voice_list(db_file, chat_id=None):
    rows = read_messages(db_file, chat_id=chat_id, voice_only=True)
    return rows[-30:]


def format_voice_list(rows):
    if not rows:
        return "هنوز متن ویسی در آرشیو محلی پیدا نشد."
    lines = ["ویس‌های تبدیل‌شده (حداکثر ۳۰ مورد آخر):"]
    for chat_id, group_name, topic_id, message_id, date, _source, message in rows:
        preview = " ".join(message.split())[:85]
        lines.append(
            f"{group_name} | گروه {chat_id} | تاپیک {topic_id or 0} | "
            f"پیام {message_id} | {date or 'بی‌تاریخ'}\n{preview}"
        )
    lines.append("برای متن کامل: /hadi_voice شناسه_گروه شناسه_پیام")
    return "\n\n".join(lines)


def saved_approvals(db_file):
    with closing(sqlite3.connect(db_file)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS history_approvals "
            "(chat_id INTEGER PRIMARY KEY, acknowledged_at TEXT NOT NULL)"
        )
        return {row[0] for row in connection.execute("SELECT chat_id FROM history_approvals")}


def save_approval(db_file, chat_id):
    with closing(sqlite3.connect(db_file)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS history_approvals "
            "(chat_id INTEGER PRIMARY KEY, acknowledged_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO history_approvals(chat_id, acknowledged_at) VALUES (?, ?)",
            (chat_id, datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()


def ai_approved_chats(db_file):
    with closing(sqlite3.connect(db_file)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS history_ai_approvals "
            "(chat_id INTEGER PRIMARY KEY, acknowledged_at TEXT NOT NULL)"
        )
        return {row[0] for row in connection.execute("SELECT chat_id FROM history_ai_approvals")}


def save_ai_approval(db_file, chat_id):
    with closing(sqlite3.connect(db_file)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS history_ai_approvals "
            "(chat_id INTEGER PRIMARY KEY, acknowledged_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO history_ai_approvals(chat_id, acknowledged_at) VALUES (?, ?)",
            (chat_id, datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()


class HistoryCompanion:
    def __init__(
        self, client, *, self_id, db_file, allowed_chats, bot_token="",
        server_target="", server_db="", auto_large_audio=True,
        auto_audio_min_bytes=20_000_000, transcribe_only_names=(),
        transcribe_only_word_chars=3500,
    ):
        self.client = client
        self.self_id = self_id
        self.db_file = Path(db_file).resolve()
        self.allowed_chats = frozenset(allowed_chats)
        self.bot_token = bot_token
        self.server_target = server_target
        self.server_db = server_db
        self.auto_large_audio = auto_large_audio
        self.auto_audio_min_bytes = auto_audio_min_bytes
        self.transcribe_only_names = frozenset(transcribe_only_names)
        self.transcribe_only_chat_ids = set()
        self.transcribe_only_word_chars = transcribe_only_word_chars
        self.transcribe_only_completed = set()
        self.sync_lock = asyncio.Lock()
        self.transcribe_only_lock = asyncio.Lock()

    def publish_account_identity(self):
        """Let the bot identify the signed-in history account from shared storage."""
        if self.server_db:
            init_db(self.server_db)
            set_chat_setting(0, "history_account_user_id", self.self_id, db_file=self.server_db)

    async def refresh_topic_titles(self, chat_id=None):
        """Cache current forum titles for topics already archived by this service."""
        if not self.server_db or not Path(self.server_db).is_file():
            return
        with closing(sqlite3.connect(self.server_db)) as connection:
            rows = connection.execute(
                "SELECT DISTINCT chat_id, topic_id FROM messages "
                "WHERE chat_id IS NOT NULL AND topic_id > 0 "
                "AND (? IS NULL OR chat_id = ?)", (chat_id, chat_id),
            ).fetchall()
        grouped = {}
        for known_chat, topic in rows:
            grouped.setdefault(known_chat, []).append(topic)
        try:
            from telethon.tl.functions.channels import GetForumTopicsByIDRequest
            peer_key = "channel"
        except ImportError:
            from telethon.tl.functions.messages import GetForumTopicsByIDRequest
            peer_key = "peer"
        for known_chat, topics in grouped.items():
            try:
                try:
                    entity = await self.client.get_entity(known_chat)
                except ValueError:
                    # Refresh access hashes for groups joined after session creation.
                    await self.client.get_dialogs()
                    entity = await self.client.get_entity(known_chat)
                if not getattr(entity, "forum", False):
                    continue
                count = 0
                for offset in range(0, len(topics), 100):
                    result = await self.client(GetForumTopicsByIDRequest(
                        **{peer_key: entity, "topics": topics[offset:offset + 100]}
                    ))
                    for topic in result.topics:
                        title = getattr(topic, "title", None)
                        if not title:
                            continue
                        key = f"privacy_topic_name:{topic.id}"
                        set_chat_setting(known_chat, key, title, db_file=self.server_db)
                        set_chat_setting(known_chat, key, title, db_file=self.db_file)
                        count += 1
                LOG.info("Refreshed %s archived topic titles for chat_id=%s", count, known_chat)
            except Exception:
                LOG.exception("Could not refresh archived topic titles for chat_id=%s", known_chat)

    async def send(self, value):
        for piece in split_text(value):
            await self.client.send_message("me", piece)

    async def handle(self, event):
        # Only the signed-in history account may trigger these commands.
        if event.sender_id != self.self_id or getattr(event, "fwd_from", None) is not None:
            return
        parsed = parse_command(event.raw_text)
        if parsed is None:
            return
        command, args = parsed
        if event.chat_id != self.self_id:
            if not getattr(event, "is_group", False):
                return
            # The main bot owns /start in groups and already includes Hadi help.
            # Keep /start in Saved Messages, but avoid a second group reply.
            raw_command = event.raw_text.strip().split()[0].split("@", 1)[0].lower()
            if raw_command == "/start":
                return
            if command in {"/h", "/h_help", "/menu", "/hadi_sync", "/h_sync", "/h_sync_here", "/h_voice", "/h_voice_here"}:
                try:
                    await self.handle_group(event, command, args)
                except Exception:
                    LOG.exception("Group history command failed: %s", command)
                    try:
                        await self.group_send(event.chat_id, "فرمان آرشیو انجام نشد؛ گزارش برنامه را بررسی کنید.", event.id)
                    except Exception:
                        LOG.exception("Could not send group history error")
                        await self.send(
                            f"فرمان گروه {event.chat_id} انجام نشد و بات هم نتوانست در گروه پاسخ بدهد. "
                            "عضویت/مجوز ارسال بات در آن گروه و اتصال اینترنت را بررسی کنید."
                        )
                return
            return
        LOG.info("Saved Messages command received: %s", command)
        try:
            if command in {"/h", "/menu", "/h_help"}:
                if args:
                    raise ValueError("روش استفاده: /hadi")
                await self.send(HELP)
            elif command == "/h_groups":
                await self.groups(args)
            elif command == "/h_allow":
                await self.allow(args)
            elif command == "/h_voices":
                await self.voices(args)
            elif command == "/h_voice":
                await self.voice(args)
            elif command == "/h_sync":
                await self.sync(args)
            elif command == "/hadi_sync":
                if args:
                    await self.sync(args)
                else:
                    await self.send("فرمان /hadi_sync را بدون متن اضافه در خود گروه یا یکی از تاپیک‌های آن بفرستید.")
            else:
                await self.send(HELP)
        except (ValueError, FileNotFoundError, sqlite3.Error) as error:
            await self.send(f"فرمان انجام نشد: {error}")
        except Exception:
            LOG.exception("History command failed: %s", command)
            await self.send("خطای غیرمنتظره رخ داد؛ گزارش برنامه را بررسی کنید.")

    def _auto_audio_is_eligible(self, message, chat_id):
        if (
            not self.auto_large_audio or chat_id >= 0
            or chat_id in self.transcribe_only_chat_ids
            or not is_audio_message(message)
        ):
            return False
        size = audio_file_size(message)
        if size is None or size <= self.auto_audio_min_bytes:
            return False
        return chat_id in self.allowed_chats or chat_id in saved_approvals(self.db_file)

    async def handle_auto_large_audio(self, event):
        """Process new large group audio through the signed-in Telethon account."""
        if not getattr(event, "is_group", False):
            return
        message = event.message
        chat_id = event.chat_id
        if not self._auto_audio_is_eligible(message, chat_id):
            return
        await self.process_large_audio(message, chat_id)

    async def refresh_transcribe_only_chats(self):
        """Resolve configured exact group titles to IDs visible to the history account."""
        if not self.transcribe_only_names:
            return
        matches = {name.casefold(): [] for name in self.transcribe_only_names}
        async for dialog in self.client.iter_dialogs():
            if dialog.is_group and (dialog.name or "").strip().casefold() in matches:
                matches[dialog.name.strip().casefold()].append(dialog.id)
        self.transcribe_only_chat_ids.clear()
        for configured_name in sorted(self.transcribe_only_names):
            group_ids = matches[configured_name.casefold()]
            if len(group_ids) == 1:
                self.transcribe_only_chat_ids.add(group_ids[0])
                LOG.info(
                    "Transcribe-only group enabled name=%s chat_id=%s",
                    configured_name, group_ids[0],
                )
            elif not group_ids:
                LOG.warning("Transcribe-only group not found: %s", configured_name)
            else:
                LOG.error(
                    "Transcribe-only group title is ambiguous: %s (%s matches)",
                    configured_name, len(group_ids),
                )

    async def handle_transcribe_only_audio(self, event):
        if not getattr(event, "is_group", False) or not is_audio_message(event.message):
            return
        if event.chat_id not in self.transcribe_only_chat_ids:
            return
        await self.process_transcribe_only_audio(event.message, event.chat_id)

    async def scan_transcribe_only_audio(self, limit=100):
        """Recover missed audio using Telegram replies as state, without a database."""
        for chat_id in sorted(self.transcribe_only_chat_ids):
            try:
                entity = await self.client.get_entity(chat_id)
                messages = [
                    message async for message in self.client.iter_messages(
                        entity, limit=limit
                    )
                ]
                completed = {
                    message.reply_to_msg_id for message in messages
                    if message.sender_id == self.self_id
                    and (message.raw_text or "").startswith(TRANSCRIBE_ONLY_MARKER)
                    and message.reply_to_msg_id
                }
                self.transcribe_only_completed.update(
                    (chat_id, message_id) for message_id in completed
                )
                pending = [
                    message for message in messages
                    if is_audio_message(message) and message.id not in completed
                ]
                for message in reversed(pending):
                    await self.process_transcribe_only_audio(message, chat_id)
            except Exception:
                LOG.exception("Transcribe-only catch-up failed chat_id=%s", chat_id)

    async def process_transcribe_only_audio(self, message, chat_id):
        """Transcribe in memory, publish text/DOCX, and persist no local content."""
        key = (chat_id, message.id)
        if key in self.transcribe_only_completed:
            return
        async with self.transcribe_only_lock:
            if key in self.transcribe_only_completed:
                return
            LOG.info(
                "Transcribe-only processing started chat_id=%s message_id=%s size=%s",
                chat_id, message.id, audio_file_size(message),
            )
            status = await self.client.send_message(
                chat_id,
                "⏳ فایل صوتی در حافظه در حال تبدیل است؛ چیزی در دیتابیس ذخیره نمی‌شود…",
                reply_to=message.id,
            )
            try:
                audio_bytes = await message.download_media(file=bytes)
                if not audio_bytes:
                    raise ValueError("audio download returned no data")
                from hamyar_bot.voice.handlers import Transcriber

                result = await Transcriber().transcribe_detailed(audio_bytes)
                transcript = result.render().strip()
                if not transcript:
                    raise ValueError("audio transcription returned no text")
                # Drop the compressed source as soon as transcription finishes.
                del audio_bytes

                if len(transcript) <= self.transcribe_only_word_chars:
                    await self.client.edit_message(
                        chat_id, status.id,
                        f"{TRANSCRIBE_ONLY_MARKER}:\n\n{transcript}",
                    )
                else:
                    with tempfile.TemporaryDirectory(prefix="hadi_transcript_") as temp_dir:
                        document_path = Path(temp_dir) / f"transcript-{message.id}.docx"
                        document = Document()
                        document.add_heading("متن فایل صوتی", level=1)
                        for paragraph in transcript.split("\n\n"):
                            if paragraph.strip():
                                document.add_paragraph(paragraph.strip())
                        document.save(document_path)
                        await self.client.send_file(
                            chat_id, str(document_path),
                            caption=f"{TRANSCRIBE_ONLY_MARKER} در فایل Word ارسال شد.",
                            reply_to=message.id,
                        )
                    await self.client.edit_message(
                        chat_id, status.id,
                        f"{TRANSCRIBE_ONLY_MARKER} طولانی بود و در فایل Word ارسال شد.",
                    )
                self.transcribe_only_completed.add(key)
                LOG.info(
                    "Transcribe-only processing completed chat_id=%s message_id=%s",
                    chat_id, message.id,
                )
            except Exception:
                LOG.exception(
                    "Transcribe-only processing failed chat_id=%s message_id=%s",
                    chat_id, message.id,
                )
                await self.client.edit_message(
                    chat_id, status.id,
                    "❌ تبدیل صوت ناموفق بود؛ فایل اصلی دست‌نخورده باقی ماند.",
                )

    async def auto_group_send(self, chat_id, text, reply_to_message_id=None, thread_id=0):
        """Prefer the bot identity, but keep automatic processing usable via Telethon."""
        if self.bot_token:
            try:
                sent = await self.group_send(
                    chat_id, text, reply_to_message_id, thread_id
                )
                return "bot", sent
            except Exception:
                LOG.exception("Bot reply failed; using the history account")
        sent = await self.client.send_message(
            chat_id, text, reply_to=reply_to_message_id
        )
        return "account", sent

    async def auto_group_edit(self, chat_id, sent, text):
        identity, message = sent
        if identity == "bot":
            await self.group_edit(chat_id, message.message_id, text)
        else:
            await self.client.edit_message(chat_id, message.id, text)

    async def scan_pending_large_audio(self, limit=100):
        """Catch files uploaded while the companion was stopped or reconnecting."""
        if not self.auto_large_audio:
            return
        approved = self.allowed_chats | saved_approvals(self.db_file)
        for chat_id in sorted(approved):
            try:
                entity = await self.client.get_entity(chat_id)
                pending = []
                async for message in self.client.iter_messages(entity, limit=limit):
                    if self._auto_audio_is_eligible(message, chat_id):
                        pending.append(message)
                for message in reversed(pending):
                    await self.process_large_audio(message, chat_id, entity=entity)
            except Exception:
                LOG.exception("Automatic large-audio catch-up failed for chat_id=%s", chat_id)

    async def process_large_audio(self, message, chat_id, *, entity=None):
        """Import one oversized audio idempotently, sync it, and publish its text."""
        init_db(self.db_file)
        if get_local_voice_text(chat_id, message.id, self.db_file) is not None:
            return
        async with self.sync_lock:
            # A queued live event and the startup catch-up scan may meet here.
            if get_local_voice_text(chat_id, message.id, self.db_file) is not None:
                return
            entity = entity or await self.client.get_entity(chat_id)
            thread_id = get_topic_id(
                message, is_forum=bool(getattr(entity, "forum", False))
            )
            size = audio_file_size(message) or 0
            LOG.info(
                "Automatic large-audio processing started chat_id=%s message_id=%s size=%s",
                chat_id, message.id, size,
            )
            status = await self.auto_group_send(
                chat_id,
                "⏳ فایل صوتی بزرگ از مسیر حساب هادی دریافت شد؛ تبدیل به متن شروع شد…",
                message.id, thread_id,
            )
            try:
                from hamyar_bot.voice.handlers import Transcriber

                result = await import_chat(
                    self.client, str(chat_id), 1, self.db_file, Transcriber(),
                    ai_edit=chat_id in ai_approved_chats(self.db_file),
                    only_message_id=message.id,
                )
                transcript = get_local_voice_text(chat_id, message.id, self.db_file)
                if result["voice_imported"] != 1 or not transcript:
                    await self.auto_group_edit(
                        chat_id, status,
                        "❌ تبدیل فایل صوتی بزرگ ناموفق بود. اتصال را بررسی کنید و /hadi_sync را بزنید.",
                    )
                    return

                server_note = ""
                try:
                    if self.server_db:
                        await asyncio.to_thread(
                            merge_group_locally, self.db_file, self.server_db, chat_id
                        )
                    elif self.server_target:
                        await asyncio.to_thread(
                            sync_group_to_server, self.db_file, chat_id, self.server_target
                        )
                    else:
                        server_note = " متن فقط در آرشیو محلی ذخیره شد."
                except Exception:
                    LOG.exception(
                        "Automatic large-audio server sync failed chat_id=%s message_id=%s",
                        chat_id, message.id,
                    )
                    server_note = " انتقال متن به دیتابیس بات ناموفق بود؛ /hadi_sync را بزنید."

                await self.refresh_topic_titles(chat_id)
                await self.auto_group_edit(
                    chat_id, status,
                    "✅ تبدیل فایل صوتی بزرگ تمام شد." + server_note,
                )
                for index, part in enumerate(split_text("متن فایل صوتی:\n\n" + transcript)):
                    await self.auto_group_send(
                        chat_id, part, message.id if index == 0 else None, thread_id
                    )
                LOG.info(
                    "Automatic large-audio processing completed chat_id=%s message_id=%s",
                    chat_id, message.id,
                )
            except Exception:
                LOG.exception(
                    "Automatic large-audio processing failed chat_id=%s message_id=%s",
                    chat_id, message.id,
                )
                try:
                    await self.auto_group_edit(
                        chat_id, status,
                        "❌ پردازش فایل صوتی بزرگ متوقف شد. اتصال را بررسی کنید و /hadi_sync را بزنید.",
                    )
                except Exception:
                    LOG.exception("Could not publish automatic large-audio failure")

    async def group_send(self, chat_id, text, reply_to_message_id=None, thread_id=0):
        if not self.bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is required for group replies")
        async with Bot(self.bot_token) as bot:
            return await bot.send_message(
                chat_id=chat_id, text=text,
                message_thread_id=thread_id if thread_id not in (0, 1) else None,
                reply_to_message_id=reply_to_message_id,
                allow_sending_without_reply=bool(reply_to_message_id),
            )

    async def group_edit(self, chat_id, message_id, text):
        async with Bot(self.bot_token) as bot:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)

    async def handle_group(self, event, command, args):
        LOG.info("Group history command received: %s chat_id=%s", command, event.chat_id)
        if command in {"/h", "/h_help", "/menu"}:
            chat_entity = await self.client.get_entity(event.chat_id)
            thread_id = get_topic_id(event.message, is_forum=bool(getattr(chat_entity, "forum", False)))
            await self.group_send(
                event.chat_id,
                HELP, event.id, thread_id,
            )
        elif command in {"/hadi_sync", "/h_sync", "/h_sync_here"}:
            await self.group_sync(event, args, direct=command == "/hadi_sync")
        elif command in {"/h_voice", "/h_voice_here"}:
            await self.group_voice(event, args)

    async def group_sync(self, event, args, *, direct=False):
        chat_id = event.chat_id
        chat_entity = await self.client.get_entity(chat_id)
        thread_id = get_topic_id(
            event.message, is_forum=bool(getattr(chat_entity, "forum", False))
        )
        if direct and args:
            await self.group_send(chat_id, "روش استفاده: /hadi_sync (بدون متن اضافه)", event.id, thread_id)
            return
        if not direct and args not in ([], ["رضایت-همه"]):
            await self.group_send(chat_id, "روش استفاده: /hadi_sync (بدون متن اضافه)", event.id, thread_id)
            return
        if not self.bot_token or not (self.server_target or self.server_db):
            await self.group_send(chat_id, "تنظیمات اتصال آرشیو به بات کامل نیست.", event.id, thread_id)
            return
        approved = chat_id in self.allowed_chats or chat_id in saved_approvals(self.db_file)
        ai_approved = chat_id in ai_approved_chats(self.db_file)
        if not direct and not approved and args != ["رضایت-همه"]:
            await self.group_send(
                chat_id,
                "این گروه هنوز برای ورود تاریخچه تأیید نشده است. "
                "پس از بررسی رضایت آگاهانهٔ افراد مرتبط، ارسال صوت به Google Speech "
                "و متن مستعارشده به سرویس AI، "
                "فرمان /hadi_sync را بفرستید.",
                event.id, thread_id,
            )
            return
        if not direct and not ai_approved and args != ["رضایت-همه"]:
            await self.group_send(
                chat_id,
                "برای ویرایش ویس‌های قدیمی، متنِ مستعارشده به سرویس هوش مصنوعی فرستاده می‌شود. "
                "تأیید قبلی فقط Google Speech را پوشش می‌داد. پس از بررسی رضایت آگاهانهٔ افراد، "
                "/hadi_sync را بفرستید.",
                event.id, thread_id,
            )
            return
        if self.sync_lock.locked():
            await self.group_send(chat_id, "ورود تاریخچهٔ قبلی هنوز در حال اجراست؛ کمی بعد دوباره بزنید.", event.id, thread_id)
            return
        async with self.sync_lock:
            entity = chat_entity
            if utils.get_peer_id(entity) != chat_id or not (
                getattr(entity, "megagroup", False) or entity.__class__.__name__ == "Chat"
            ):
                await self.group_send(chat_id, "این فرمان فقط در گروه قابل اجراست.", event.id, thread_id)
                return
            if not approved:
                save_approval(self.db_file, chat_id)
            if not ai_approved:
                save_ai_approval(self.db_file, chat_id)
            status = await self.group_send(chat_id, "دریافت پیام‌های قبلی و تبدیل ویس‌ها شروع شد…", event.id, thread_id)
            init_db(self.db_file)
            from hamyar_bot.voice.handlers import Transcriber

            result = await import_chat(
                self.client, str(chat_id), None, self.db_file, Transcriber(),
                before_message_id=event.id, ai_edit=True,
            )
            try:
                if self.server_db:
                    server = await asyncio.to_thread(
                        merge_group_locally, self.db_file, self.server_db, chat_id
                    )
                else:
                    server = await asyncio.to_thread(
                        sync_group_to_server, self.db_file, chat_id, self.server_target
                    )
            except Exception:
                LOG.exception("Could not merge history into server chat_id=%s", chat_id)
                await self.group_edit(
                    chat_id, status.message_id,
                    "تاریخچه در آرشیو ذخیره شد، اما انتقال به دیتابیس بات ناموفق بود. "
                    "دوباره /hadi_sync را بزنید؛ موارد قبلی تکرار نمی‌شوند.",
                )
                return
            await self.refresh_topic_titles(chat_id)
            await self.group_edit(
                chat_id, status.message_id,
                f"آرشیو گروه به‌روز شد. بررسی‌شده: {result['checked']}؛ "
                f"متن تازه: {result['text_imported']}؛ ویس تازه: {result['voice_imported']}؛ "
                f"ویس ناموفق: {result['voice_failed']}.\n"
                f"ویس ویرایش‌شده با AI: {result.get('voice_edited', 0)}؛ "
                f"ویرایش ناموفق: {result.get('voice_edit_failed', 0)}.\n"
                f"رکورد تازه در دیتابیس بات: {server['inserted']}؛ "
                f"ویس قدیمیِ ارتقایافته در سرور: {server.get('upgraded', 0)}؛ "
                f"کل رکوردهای این گروه در سرور: {server['server_group_total']}.\n"
                "پیام‌های قبلی دوباره درج یا ویس‌های موفق دوباره تبدیل نشدند.",
            )

    async def group_voice(self, event, args):
        chat_entity = await self.client.get_entity(event.chat_id)
        thread_id = get_topic_id(
            event.message, is_forum=bool(getattr(chat_entity, "forum", False))
        )
        if args:
            await self.group_send(event.chat_id, "روی خودِ ویس ریپلای کنید و فقط /hadi_voice بنویسید.", event.id, thread_id)
            return
        replied = await event.get_reply_message()
        if not replied or not getattr(replied, "voice", None):
            await self.group_send(event.chat_id, "روی پیام صوتیِ اصلی ریپلای کنید و /hadi_voice بزنید.", event.id, thread_id)
            return
        transcript = None
        if self.server_db or self.server_target:
            try:
                if self.server_db:
                    transcript = await asyncio.to_thread(
                        get_local_voice_text, event.chat_id, replied.id, self.server_db
                    )
                else:
                    transcript = await asyncio.to_thread(
                        get_server_voice_text, event.chat_id, replied.id, self.server_target
                    )
            except Exception:
                LOG.exception("Could not look up server voice transcript chat_id=%s", event.chat_id)
        if transcript is None:
            rows = read_messages(
                self.db_file, chat_id=event.chat_id, message_id=replied.id, voice_only=False
            )
            rows = [row for row in rows if row[5] in {"telethon-history-voice-google", "telethon-history-voice-ai"}]
            transcript = rows[0][6] if rows else None
        if not transcript:
            await self.group_send(
                event.chat_id,
                "متن این ویس هنوز در آرشیو پیدا نشد. ابتدا /hadi_sync را در همین گروه بزنید.",
                replied.id, thread_id,
            )
            return
        parts = split_text("متن ثبت‌شدهٔ ویس:\n\n" + transcript)
        for index, part in enumerate(parts):
            await self.group_send(event.chat_id, part, replied.id if index == 0 else None, thread_id)

    async def groups(self, args):
        if args:
            raise ValueError("روش استفاده: /hadi_groups")
        lines = ["گروه‌های قابل‌مشاهده برای همین اکانت:"]
        approved = self.allowed_chats | saved_approvals(self.db_file)
        async for dialog in self.client.iter_dialogs():
            if dialog.is_group:
                marker = " (مجاز برای ورود)" if dialog.id in approved else ""
                lines.append(f"{dialog.name} — {dialog.id}{marker}")
        await self.send("\n".join(lines) if len(lines) > 1 else "گروهی پیدا نشد.")

    async def allow(self, args):
        if len(args) != 2 or args[1] != "رضایت-همه":
            raise ValueError(
                "روش استفاده: /hadi_allow شناسه_گروه رضایت-همه\n"
                "این تأیید یعنی رضایت آگاهانهٔ همهٔ افراد مرتبط برای همین گروه و "
                "تبدیل صوت با Google Speech و ویرایش متن مستعارشده با سرویس AI را بررسی کرده‌اید."
            )
        chat_id = int(args[0])
        entity = await self.client.get_entity(chat_id)
        if utils.get_peer_id(entity) != chat_id or not (
            getattr(entity, "megagroup", False)
            or entity.__class__.__name__ == "Chat"
        ):
            raise ValueError("شناسه باید متعلق به یک گروه باشد، نه چت خصوصی یا کانال.")
        save_approval(self.db_file, chat_id)
        save_ai_approval(self.db_file, chat_id)
        await self.send(
            f"گروه {chat_id} برای ورود تاریخچه تأیید شد. "
            f"اکنون /hadi_sync {chat_id} را بفرستید."
        )

    async def voices(self, args):
        if len(args) > 1:
            raise ValueError("روش استفاده: /hadi_voices [شناسه_گروه]")
        chat_id = int(args[0]) if args else None
        await self.send(format_voice_list(rows_for_voice_list(self.db_file, chat_id)))

    async def voice(self, args):
        if len(args) != 2:
            raise ValueError("روش استفاده: /hadi_voice شناسه_گروه شناسه_پیام")
        chat_id, message_id = map(int, args)
        rows = read_messages(
            self.db_file, chat_id=chat_id, message_id=message_id, voice_only=False
        )
        rows = [row for row in rows if row[5] in {"telethon-history-voice-google", "telethon-history-voice-ai"}]
        if not rows:
            await self.send("متن این ویس در آرشیو محلی پیدا نشد.")
            return
        _, group_name, topic_id, _, date, _, message = rows[0]
        await self.send(
            f"{group_name} | تاپیک {topic_id or 0} | پیام {message_id} | "
            f"{date or 'بی‌تاریخ'}\n\n{message}"
        )

    async def sync(self, args):
        if len(args) != 1:
            raise ValueError("روش استفاده: /hadi_sync شناسه_گروه")
        chat_id = int(args[0])
        if chat_id not in self.allowed_chats and chat_id not in saved_approvals(self.db_file):
            raise ValueError(
                "این گروه هنوز تأیید نشده است. پس از بررسی رضایت افراد مرتبط، "
                f"/hadi_allow {chat_id} رضایت-همه را در Saved Messages بفرستید."
            )
        if chat_id not in ai_approved_chats(self.db_file):
            raise ValueError(
                "تأیید قبلی فقط تبدیل Google Speech را پوشش می‌داد. برای ویرایش AI پس از بررسی "
                f"رضایت افراد، /hadi_allow {chat_id} رضایت-همه را دوباره بفرستید."
            )
        if self.sync_lock.locked():
            await self.send("ورود تاریخچهٔ قبلی هنوز در حال اجراست؛ کمی بعد دوباره تلاش کنید.")
            return
        async with self.sync_lock:
            entity = await self.client.get_entity(chat_id)
            if utils.get_peer_id(entity) != chat_id or not (
                getattr(entity, "megagroup", False)
                or entity.__class__.__name__ == "Chat"
            ):
                raise ValueError("شناسه باید متعلق به یک گروه باشد، نه چت خصوصی یا کانال.")
            await self.send("دریافت تاریخچه و تبدیل ویس‌ها شروع شد؛ نتیجه را همین‌جا می‌فرستم.")
            init_db(self.db_file)
            from hamyar_bot.voice.handlers import Transcriber

            result = await import_chat(
                self.client, str(chat_id), None, self.db_file, Transcriber(), ai_edit=True
            )
            await self.send(
                f"ورود «{result['group_name']}» تمام شد. "
                f"بررسی‌شده: {result['checked']}، متن تازه: {result['text_imported']}، "
                f"ویس تازه: {result['voice_imported']}، ویس ناموفق: {result['voice_failed']}.\n"
                f"ویرایش‌شده با AI: {result.get('voice_edited', 0)}، "
                f"ویرایش ناموفق: {result.get('voice_edit_failed', 0)}.\n"
                "برای دیدن متن ویس‌ها /hadi_voices را بزنید. "
                "این آرشیو محلی است و هنوز به دیتابیس باتِ سرور منتقل نشده."
            )


async def main():
    parser = argparse.ArgumentParser(description="Private Telegram Saved Messages archive commands")
    parser.add_argument("--db", default=str(data_path("history.db")), help="Local history database")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx request URLs include the Telegram bot token; never write them to logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    allowed = allowed_chat_ids(os.getenv("HISTORY_ALLOWED_CHAT_IDS", ""))
    session = session_path()
    Path(session).parent.mkdir(parents=True, exist_ok=True)
    api_id = int(require_env("TELEGRAM_API_ID"))
    api_hash = require_env("TELEGRAM_API_HASH")
    while True:
        try:
            async with TelegramClient(
                session, api_id, api_hash, connection_retries=1
            ) as client:
                me = await client.get_me()
                companion = HistoryCompanion(
                    client, self_id=me.id, db_file=args.db, allowed_chats=allowed,
                    bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
                    server_target=os.getenv("HISTORY_SERVER_SSH_TARGET", "").strip(),
                    server_db=os.getenv("HISTORY_SERVER_DB_FILE", "").strip(),
                    auto_large_audio=os.getenv(
                        "HISTORY_AUTO_LARGE_AUDIO", "1"
                    ).strip().lower() not in {"0", "false", "no", "off"},
                    auto_audio_min_bytes=int(os.getenv(
                        "HISTORY_AUTO_AUDIO_MIN_BYTES", "20000000"
                    )),
                    transcribe_only_names=load_transcribe_only_names(
                        os.getenv("HISTORY_TRANSCRIBE_ONLY_CHAT_NAMES", "")
                    ),
                    transcribe_only_word_chars=int(os.getenv(
                        "HISTORY_TRANSCRIBE_ONLY_WORD_CHARS", "3500"
                    )),
                )
                companion.publish_account_identity()
                client.add_event_handler(companion.handle, events.NewMessage())
                client.add_event_handler(
                    companion.handle_auto_large_audio, events.NewMessage()
                )
                client.add_event_handler(
                    companion.handle_transcribe_only_audio, events.NewMessage()
                )
                await companion.refresh_topic_titles()
                await companion.refresh_transcribe_only_chats()
                LOG.info("Saved Messages companion started (local database: %s)", companion.db_file)
                await companion.scan_transcribe_only_audio()
                await companion.scan_pending_large_audio()
                await client.run_until_disconnected()
        except (ConnectionError, OSError, TimeoutError) as error:
            LOG.warning("Telegram connection unavailable (%s); retrying in 20 seconds", error)
            await asyncio.sleep(20)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
