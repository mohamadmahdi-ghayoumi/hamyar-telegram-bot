"""Import accessible Telegram history into SQLite using a user account."""

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import jdatetime
from hamyar_bot.core.paths import configured_path, data_path, session_path
from docx import Document
from telethon import TelegramClient, utils

from hamyar_bot.storage.sqlite import (
    get_historical_voice_raw,
    get_message_source,
    init_db,
    save_historical_voice_edited,
    save_historical_voice_transcript,
    save_message,
)


async def edit_historical_voice(chat_id, message_id, raw_text, db_file):
    """Use the live bot's privacy-first editor; leave raw intact on failure."""
    from hamyar_bot.voice.handlers import (
        AI_PROVIDER, AIProcessor, _protect_gap_markers, _restore_gap_markers,
    )
    from hamyar_bot.privacy.guard import privacy_guard
    from hamyar_bot.presentation.text import ensure_readable_paragraphs

    if AI_PROVIDER == "none":
        return False
    protected, markers = _protect_gap_markers(raw_text)
    privacy = await privacy_guard.sanitize(protected, chat_id, db_file=db_file)
    report = await AIProcessor().process(protected, chat_id, privacy_result=privacy)
    edited = privacy_guard.restore_for_local_display(
        report["cleaned_text"], chat_id, db_file=db_file
    )
    edited = _restore_gap_markers(edited, markers)
    edited = ensure_readable_paragraphs(
        edited, max_paragraph_chars=600, sentences_per_paragraph=4
    )
    return save_historical_voice_edited(chat_id, message_id, raw_text, edited, db_file)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Import message history from chats accessible to your account."
    )
    parser.add_argument(
        "--chat",
        action="append",
        help="Chat username/link/id. Repeat this option for multiple chats.",
    )
    parser.add_argument(
        "--list-chats",
        action="store_true",
        help="List groups visible to the signed-in account without importing messages.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum messages per chat; default imports the full available history.",
    )
    parser.add_argument(
        "--include-voice",
        action="store_true",
        help="Download historical voice messages and transcribe with Google Speech.",
    )
    parser.add_argument(
        "--ai-edit",
        action="store_true",
        help="After confirming consent, edit historical voice text with the configured AI provider.",
    )
    parser.add_argument("--db", default=str(configured_path("MESSAGES_DB_FILE", data_path("messages.db"))), help="SQLite database path.")
    args = parser.parse_args()
    if not args.list_chats and not args.chat:
        parser.error("provide --chat or use --list-chats")
    if args.ai_edit and not args.include_voice:
        parser.error("--ai-edit requires --include-voice")
    return args


def require_env(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Required setting {name} is missing from .env")
    return value


def print_progress(message):
    """Do not fail an import on Windows terminals with a legacy code page."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(message.encode(encoding, errors="backslashreplace").decode(encoding))


def get_topic_id(message, *, is_forum=False):
    """Keep ordinary replies in the main chat; use topic roots only in forums."""
    if not is_forum:
        return 0
    top_id = getattr(message, "reply_to_top_id", None)
    if top_id:
        return top_id
    reply = getattr(message, "reply_to", None)
    top_id = getattr(reply, "reply_to_top_id", None) if reply else None
    return top_id or getattr(message, "reply_to_msg_id", None) or 0


def is_audio_message(message):
    """Accept Telegram voice notes and ordinary audio-file uploads."""
    if getattr(message, "voice", None) or getattr(message, "audio", None):
        return True
    mime_type = getattr(getattr(message, "file", None), "mime_type", None) or ""
    return mime_type.lower().startswith("audio/")


def audio_file_size(message):
    """Return the advertised compressed media size when Telegram provides it."""
    candidates = (
        getattr(message, "file", None),
        getattr(message, "voice", None),
        getattr(message, "audio", None),
        getattr(message, "document", None),
    )
    for candidate in candidates:
        size = getattr(candidate, "size", None)
        if size is not None:
            return int(size)
    return None


async def sender_details(message, sender=None):
    sender = sender if sender is not None else await message.get_sender()
    sender_id = getattr(sender, "id", None)
    if sender is None:
        return sender_id, "نامشخص"
    name = " ".join(
        part
        for part in (getattr(sender, "first_name", None), getattr(sender, "last_name", None))
        if part
    )
    return sender_id, name or getattr(sender, "title", None) or getattr(sender, "username", None) or str(sender_id)


async def extract_message_text(message):
    """Return message text and also extract text from historical DOCX files."""
    parts = [message.raw_text] if message.raw_text else []
    filename = getattr(getattr(message, "file", None), "name", None) or ""
    if filename.lower().endswith(".docx"):
        try:
            with tempfile.TemporaryDirectory(prefix="telegram_docx_") as temp_dir:
                safe_name = Path(filename).name or f"message-{message.id}.docx"
                target = str(Path(temp_dir) / safe_name)
                downloaded = await message.download_media(file=target)
                if downloaded:
                    document = Document(downloaded)
                    doc_text = "\n".join(
                        paragraph.text for paragraph in document.paragraphs if paragraph.text
                    )
                    if doc_text:
                        parts.append(doc_text)
        except Exception as error:
            print(f"Could not read DOCX message {message.id}: {error}")
    return "\n".join(parts)


async def import_chat(
    client, chat_ref, limit, db_file, voice_transcriber=None,
    before_message_id=None, ai_edit=False, only_message_id=None,
):
    lookup = int(chat_ref) if chat_ref.lstrip("-").isdigit() else chat_ref
    entity = await client.get_entity(lookup)
    # get_peer_id uses the same -100... IDs exposed by the Bot API.
    chat_id = utils.get_peer_id(entity)
    group_name = (
        getattr(entity, "title", None)
        or getattr(entity, "username", None)
        or str(chat_id)
    )
    imported = 0
    voices_imported = 0
    voices_failed = 0
    voices_edited = 0
    voices_edit_failed = 0
    seen = 0

    iterator_options = {"limit": limit, "reverse": True}
    if only_message_id is not None:
        # Telethon's bounds are exclusive, so this selects exactly one message.
        iterator_options["min_id"] = only_message_id - 1
        iterator_options["max_id"] = only_message_id + 1
    elif before_message_id is not None:
        # A command sent inside the group must not become part of its archive.
        iterator_options["max_id"] = before_message_id
    async for message in client.iter_messages(entity, **iterator_options):
        seen += 1
        # Published bot answers (including transcript copies) are not source
        # reports. Transcribe the original user voice instead, keyed by its ID.
        sender_entity = await message.get_sender()
        if getattr(sender_entity, "bot", False):
            continue
        topic_id = get_topic_id(message, is_forum=bool(getattr(entity, "forum", False)))
        if is_audio_message(message) and voice_transcriber is not None:
            source = get_message_source(chat_id, message.id, db_file)
            if source == "telethon-history-voice-ai":
                continue
            if source == "telethon-history-voice-google":
                if not ai_edit:
                    continue
                raw_text = get_historical_voice_raw(chat_id, message.id, db_file)
                try:
                    if await edit_historical_voice(chat_id, message.id, raw_text, db_file):
                        voices_edited += 1
                except Exception as error:
                    voices_edit_failed += 1
                    print_progress(f"{group_name}: voice {message.id} AI edit failed ({type(error).__name__})")
                continue
            try:
                audio_bytes = await message.download_media(file=bytes)
                if not audio_bytes:
                    raise ValueError("voice download returned no data")
                result = await voice_transcriber.transcribe_detailed(audio_bytes)
                transcript = result.render()
                if not transcript:
                    raise ValueError("voice transcription returned no text")
                sender_id, sender = await sender_details(message, sender_entity)
                sent_at = message.date.isoformat() if message.date else None
                shamsi_date = (
                    jdatetime.date.fromgregorian(date=message.date.date()).strftime("%Y/%m/%d")
                    if message.date else ""
                )
                if save_historical_voice_transcript(
                    chat_id=chat_id,
                    group_name=group_name,
                    topic_id=topic_id,
                    message_id=message.id,
                    reply_to_message_id=getattr(message, "reply_to_msg_id", None),
                    sender_id=sender_id,
                    sender=sender,
                    date=shamsi_date,
                    sent_at=sent_at,
                    caption=message.raw_text or "",
                    transcript=transcript,
                    db_file=db_file,
                ):
                    voices_imported += 1
                    print_progress(f"{group_name}: voice {message.id} saved")
                    if ai_edit:
                        raw_text = get_historical_voice_raw(chat_id, message.id, db_file)
                        try:
                            if await edit_historical_voice(chat_id, message.id, raw_text, db_file):
                                voices_edited += 1
                        except Exception as error:
                            voices_edit_failed += 1
                            print_progress(f"{group_name}: voice {message.id} AI edit failed ({type(error).__name__})")
            except Exception as error:
                voices_failed += 1
                print_progress(f"{group_name}: voice {message.id} failed ({type(error).__name__})")
            continue
        # Re-runs still scan the group's headers so failed voices can be retried,
        # but do not re-download old DOCX files or reprocess existing text.
        if get_message_source(chat_id, message.id, db_file) is not None:
            continue
        text = await extract_message_text(message)
        if not text:
            continue
        sender_id, sender = await sender_details(message, sender_entity)
        sent_at = message.date.isoformat() if message.date else None
        shamsi_date = (
            jdatetime.date.fromgregorian(date=message.date.date()).strftime("%Y/%m/%d")
            if message.date
            else ""
        )
        if save_message(
            chat_id=chat_id,
            group_name=group_name,
            topic_id=topic_id,
            message_id=message.id,
            reply_to_message_id=getattr(message, "reply_to_msg_id", None),
            sender_id=sender_id,
            sender=sender,
            date=shamsi_date,
            sent_at=sent_at,
            message=text,
            source="telethon-history",
            db_file=db_file,
        ):
            imported += 1

        if seen % 500 == 0:
            print_progress(f"{group_name}: checked {seen}, imported {imported}")

    print_progress(
        f"{group_name}: finished; checked {seen}, "
        f"text imported {imported}, voice imported {voices_imported}, voice failed {voices_failed}"
    )
    return {
        "chat_id": chat_id,
        "group_name": group_name,
        "checked": seen,
        "text_imported": imported,
        "voice_imported": voices_imported,
        "voice_failed": voices_failed,
        "voice_edited": voices_edited,
        "voice_edit_failed": voices_edit_failed,
    }


async def main():
    args = parse_args()
    api_id = int(require_env("TELEGRAM_API_ID"))
    api_hash = require_env("TELEGRAM_API_HASH")
    session_file = session_path()
    Path(session_file).parent.mkdir(parents=True, exist_ok=True)

    async with TelegramClient(session_file, api_id, api_hash) as client:
        if args.list_chats:
            async for dialog in client.iter_dialogs():
                if dialog.is_group:
                    print_progress(f"{dialog.id}\t{dialog.name}")
            return
        init_db(args.db)
        voice_transcriber = None
        if args.include_voice:
            # Load the existing bot transcription engine only when requested.
            # This does not start the bot or call the OpenAI editing step.
            from hamyar_bot.voice.handlers import Transcriber
            voice_transcriber = Transcriber()
        for chat_ref in args.chat:
            await import_chat(client, chat_ref, args.limit, args.db, voice_transcriber, ai_edit=args.ai_edit)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
