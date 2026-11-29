#!/usr/bin/env python3
"""Telegram voice processing services and handlers.

Run independently with ``python -m hamyar_bot voice`` or attach the handlers
to the main assistant through ``register_voice_handlers``.
"""

import asyncio
import json
import logging
import os
import re
import io
import math
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List

import jdatetime
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatMemberStatus
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from hamyar_bot.privacy.guard import privacy_guard
from hamyar_bot.storage.sqlite import (
    get_chat_setting,
    save_message,
    set_chat_setting,
    update_voice_transcript,
)
from hamyar_bot.presentation.text import (
    ensure_readable_paragraphs,
    format_raw_transcript,
    split_telegram_text,
)
from hamyar_bot.ai.prompts import build_instructions
from hamyar_bot.ai.gateway import (
    AIProvidersUnavailableError,
    AIQuotaExceededError,
    capture_usage,
    generate_text_async,
)
from hamyar_bot.documents.dialogue import normalize_dialogue_markup, render_dialogue_docx

# ═══════════════════════════════════════════════════════════════════════════════
# 1. CONFIG  (read from environment variables)
# ═══════════════════════════════════════════════════════════════════════════════


def _load_group_projects(raw: str) -> dict:
    if not raw or raw.strip() in ("", "{}"):
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Fallback: parse "-100123:Modirino,-100456:POS"
        result = {}
        for pair in raw.split(","):
            if ":" in pair:
                k, v = pair.split(":", 1)
                result[k.strip()] = v.strip()
        return result


TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
BOT_PASSWORD = os.getenv("BOT_PASSWORD", "")
AI_PROVIDER = os.getenv("AI_PROVIDER", "none").lower()
VOICE_AI_PROVIDER = os.getenv("VOICE_AI_PROVIDER", "openrouter").strip().lower()
VOICE_AI_MODEL = os.getenv("VOICE_AI_MODEL", "z-ai/glm-5.3-flash").strip()
VOICE_AI_REASONING_EFFORT = os.getenv("VOICE_AI_REASONING_EFFORT", "low").strip().lower()
VOICE_DIALOGUE_DOCUMENT_ENABLED = os.getenv("VOICE_DIALOGUE_DOCUMENT_ENABLED", "1").strip().lower() not in {
    "0", "false", "no", "off"
}
VOICE_DIALOGUE_MAX_OUTPUT_TOKENS = max(
    4096, int(os.getenv("VOICE_DIALOGUE_MAX_OUTPUT_TOKENS", "16384"))
)


def _format_voice_usage(records) -> str:
    input_tokens = sum(item.input_tokens for item in records)
    output_tokens = sum(item.output_tokens for item in records)
    cost_usd = sum(item.cost_usd for item in records)
    return (
        "💰 مصرف GLM: "
        f"ورودی {input_tokens:,} توکن | خروجی {output_tokens:,} توکن | "
        f"هزینه ${cost_usd:.6f}"
    )
GOOGLE_CREDS_PATH = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "/app/creds/service-account.json")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
DEFAULT_PROJECT = os.getenv("DEFAULT_PROJECT", "General")
GROUP_PROJECTS = _load_group_projects(os.getenv("GROUP_PROJECTS", "{}"))
AGGREGATION_SECONDS = int(os.getenv("AGGREGATION_SECONDS", "3"))
GOOGLE_SPEECH_CHUNK_SECONDS = min(
    50, max(10, int(os.getenv("GOOGLE_SPEECH_CHUNK_SECONDS", "30")))
)
GOOGLE_SPEECH_OVERLAP_SECONDS = min(
    5,
    max(
        0,
        int(os.getenv("GOOGLE_SPEECH_OVERLAP_SECONDS", "2")),
    ),
)
GOOGLE_SPEECH_PARALLEL_REQUESTS = min(
    8, max(1, int(os.getenv("GOOGLE_SPEECH_PARALLEL_REQUESTS", "8")))
)
GOOGLE_SPEECH_REQUEST_TIMEOUT = min(
    30, max(5, int(os.getenv("GOOGLE_SPEECH_REQUEST_TIMEOUT", "15")))
)

SHEET_HEADERS = [
    "Timestamp", "Group", "User", "Project", "Person", "Task", "Hours",
    "Status", "Mentions", "Transcript", "Cleaned"
]

# ═══════════════════════════════════════════════════════════════════════════════
# 2. LOGGING
# ═══════════════════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)-14s | %(levelname)-8s | %(message)s",
)
logger = logging.getLogger("ReportBot")
logging.getLogger("httpx").setLevel(logging.WARNING)

# ═══════════════════════════════════════════════════════════════════════════════
# 3. SERVICES
# ═══════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class AudioSegment:
    # Byte offsets in decoded mono PCM, not word-level timestamps.
    start: int
    end: int
    text: str = ""
    error: str = ""


@dataclass(frozen=True)
class TranscriptionResult:
    segments: tuple[AudioSegment, ...]

    @property
    def has_failures(self) -> bool:
        return any(not segment.text for segment in self.segments)

    def render(self, voice_number: int | None = None) -> str:
        blocks = []
        text = ""
        previous_end = 0
        bytes_per_second = Transcriber.SAMPLE_RATE * Transcriber.SAMPLE_WIDTH

        def timestamp(offset: int, *, end: bool = False) -> str:
            seconds = math.ceil(offset / bytes_per_second) if end else offset // bytes_per_second
            return f"{seconds // 60}:{seconds % 60:02}"

        for segment in self.segments:
            if segment.text:
                if text and segment.start < previous_end:
                    text = Transcriber._merge_transcripts([text, segment.text])
                else:
                    text = " ".join(filter(None, (text, segment.text)))
            else:
                if text:
                    blocks.append(text)
                    text = ""
                label = f" ویس {voice_number}" if voice_number is not None else ""
                reason = "دریافت متن ناموفق بود" if segment.error == "request" else "قابل‌تشخیص نبود"
                blocks.append(
                    f"[بخش{label} {timestamp(segment.start)} تا "
                    f"{timestamp(segment.end, end=True)}: {reason}]"
                )
            previous_end = segment.end
        if text:
            blocks.append(text)
        return "\n\n".join(blocks)


GAP_MARKER_RE = re.compile(r"\[بخش(?: ویس \d+)? \d+:\d{2} تا \d+:\d{2}: [^\]\n]+\]")
GAP_TOKEN_RE = re.compile(r"\[AUDIO-GAP-\d+\]")


def _protect_gap_markers(text: str) -> tuple[str, dict[str, str]]:
    markers = {}

    def replace(match):
        token = f"[AUDIO-GAP-{len(markers) + 1:03}]"
        markers[token] = match.group(0)
        return token

    return GAP_MARKER_RE.sub(replace, text), markers


def _restore_gap_markers(text: str, markers: dict[str, str]) -> str:
    for token, marker in markers.items():
        text = text.replace(token, f"\n\n{marker}\n\n")
    return text


class Transcriber:
    """Persian STT with Google Speech, split into <= 50-second chunks."""

    SAMPLE_RATE = 16_000
    SAMPLE_WIDTH = 2

    def __init__(self):
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._request_executor = ThreadPoolExecutor(
            max_workers=GOOGLE_SPEECH_PARALLEL_REQUESTS
        )

    @classmethod
    def _decode_to_pcm(cls, audio_bytes: bytes) -> bytes:
        """Decode Telegram OGG/MP3/etc. to mono 16-kHz signed 16-bit PCM."""
        import av

        pcm_parts = []
        with av.open(io.BytesIO(audio_bytes), mode="r") as container:
            resampler = av.AudioResampler(
                format="s16",
                layout="mono",
                rate=cls.SAMPLE_RATE,
            )
            for frame in container.decode(audio=0):
                for converted in resampler.resample(frame):
                    pcm_parts.append(converted.to_ndarray().tobytes())
            for converted in resampler.resample(None):
                pcm_parts.append(converted.to_ndarray().tobytes())
        return b"".join(pcm_parts)

    @classmethod
    def _split_pcm_ranges(cls, pcm: bytes) -> list[tuple[int, int]]:
        bytes_per_second = cls.SAMPLE_RATE * cls.SAMPLE_WIDTH
        bytes_per_chunk = (
            cls.SAMPLE_RATE * cls.SAMPLE_WIDTH * GOOGLE_SPEECH_CHUNK_SECONDS
        )
        overlap_bytes = bytes_per_second * min(
            GOOGLE_SPEECH_OVERLAP_SECONDS,
            GOOGLE_SPEECH_CHUNK_SECONDS - 1,
        )
        chunks = []
        start = 0
        total = len(pcm)
        max_chunk_bytes = bytes_per_second * 50
        while start < total:
            end = min(start + bytes_per_chunk, total)
            # Avoid a tiny final request: the previous chunk may grow up to the
            # Google limit of 50 seconds and absorb the remaining audio.
            remaining = total - end
            if 0 < remaining <= max_chunk_bytes - bytes_per_chunk:
                end = total
            chunks.append((start, end))
            if end >= total:
                break
            start = end - overlap_bytes
        return chunks

    @classmethod
    def _split_pcm(cls, pcm: bytes) -> List[bytes]:
        return [pcm[start:end] for start, end in cls._split_pcm_ranges(pcm)]

    @staticmethod
    def _merge_transcripts(texts: List[str]) -> str:
        """Join ordered overlapping transcripts without exact repeated words."""
        merged_words: List[str] = []

        def normalized(word: str) -> str:
            return re.sub(r"[^\w\u0600-\u06ff]", "", word).replace("ي", "ی").replace("ك", "ک")

        for text in texts:
            words = text.split()
            if not words:
                continue
            max_overlap = min(15, len(merged_words), len(words))
            duplicate_count = 0
            for size in range(max_overlap, 0, -1):
                left = [normalized(word) for word in merged_words[-size:]]
                right = [normalized(word) for word in words[:size]]
                if all(left) and all(right) and left == right:
                    duplicate_count = size
                    break
            merged_words.extend(words[duplicate_count:])
        return " ".join(merged_words)

    def _recognize_chunk(
        self, chunk: bytes, index: int, total: int, start: int = 0
    ) -> list[AudioSegment]:
        import speech_recognition as sr

        def recognize(pcm: bytes) -> str:
            recognizer = sr.Recognizer()
            recognizer.operation_timeout = GOOGLE_SPEECH_REQUEST_TIMEOUT
            audio = sr.AudioData(pcm, self.SAMPLE_RATE, self.SAMPLE_WIDTH)
            return recognizer.recognize_google(
                audio,
                language="fa-IR",
                endpoint="https://www.google.com/speech-api/v2/recognize",
            ).strip()

        def safe_recognize(part: tuple[bytes, int]) -> AudioSegment:
            pcm, offset = part
            try:
                text = recognize(pcm)
                return AudioSegment(offset, offset + len(pcm), text, "" if text else "unknown")
            except (sr.UnknownValueError, sr.RequestError, TimeoutError) as exc:
                logger.warning(
                    "Google Speech retry failed for chunk %s: %s",
                    index,
                    type(exc).__name__,
                )
                return AudioSegment(
                    offset, offset + len(pcm), error="unknown" if isinstance(exc, sr.UnknownValueError) else "request"
                )

        try:
            text = recognize(chunk)
            if text:
                return [AudioSegment(start, start + len(chunk), text)]
            raise sr.UnknownValueError()
        except (sr.UnknownValueError, sr.RequestError, TimeoutError) as exc:
            duration = len(chunk) / (self.SAMPLE_RATE * self.SAMPLE_WIDTH)
            if duration >= 12:
                logger.info(
                    "Retrying Google Speech chunk %s as two shorter parallel parts after %s",
                    index,
                    type(exc).__name__,
                )
                midpoint = (len(chunk) // 4) * 2
                with ThreadPoolExecutor(max_workers=2) as retry_executor:
                    retry_segments = list(
                        retry_executor.map(
                            safe_recognize,
                            ((chunk[:midpoint], start), (chunk[midpoint:], start + midpoint)),
                        )
                    )
                return retry_segments
            logger.warning("Google Speech could not understand chunk %s", index)
            return [AudioSegment(
                start, start + len(chunk), error="unknown" if isinstance(exc, sr.UnknownValueError) else "request"
            )]

    def _sync_transcribe_detailed(self, audio_bytes: bytes) -> TranscriptionResult:
        pcm = self._decode_to_pcm(audio_bytes)
        if not pcm:
            return TranscriptionResult(())

        chunks = self._split_pcm_ranges(pcm)
        logger.info(
            "Google Speech transcription: %s chunk(s), max %ss each, %s parallel request(s)",
            len(chunks),
            GOOGLE_SPEECH_CHUNK_SECONDS,
            min(len(chunks), GOOGLE_SPEECH_PARALLEL_REQUESTS),
        )
        futures = [
            self._request_executor.submit(
                self._recognize_chunk, pcm[start:end], index, len(chunks), start
            )
            for index, (start, end) in enumerate(chunks, start=1)
        ]
        # Reading futures in submission order preserves the original audio order.
        return TranscriptionResult(tuple(segment for future in futures for segment in future.result()))

    def _sync_retry(self, audio_bytes: bytes, result: TranscriptionResult) -> TranscriptionResult:
        pcm = self._decode_to_pcm(audio_bytes)
        failed = [segment for segment in result.segments if not segment.text]
        if any(segment.end > len(pcm) or segment.start >= segment.end for segment in failed):
            raise ValueError("Decoded audio does not match the saved time ranges")
        futures = {
            index: self._request_executor.submit(
                self._recognize_chunk, pcm[segment.start:segment.end], index + 1,
                len(result.segments), segment.start,
            )
            for index, segment in enumerate(result.segments) if not segment.text
        }
        segments = []
        for index, segment in enumerate(result.segments):
            replacement = futures[index].result() if index in futures else [segment]
            # A wholly unsuccessful retry must not fragment the old marker or
            # trigger another paid edit merely because subranges/errors changed.
            if not any(part.text for part in replacement):
                replacement = [segment]
            segments.extend(replacement)
        return TranscriptionResult(tuple(segments))

    async def transcribe_detailed(self, audio_bytes: bytes) -> TranscriptionResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._sync_transcribe_detailed, audio_bytes)

    async def retry_failed(self, audio_bytes: bytes, result: TranscriptionResult) -> TranscriptionResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._sync_retry, audio_bytes, result)

    async def transcribe(self, audio_bytes: bytes) -> str:
        return (await self.transcribe_detailed(audio_bytes)).render()


class AIProcessor:
    """Optional AI cleanup for speech transcripts."""

    OPENAI_EDITOR_PROMPT = build_instructions("voice_edit")
    DIALOGUE_DOCUMENT_PROMPT = build_instructions("voice_dialogue_document")
    # Kept for compatibility; the current voice-edit path uses OPENAI_EDITOR_PROMPT.
    SYSTEM_PROMPT = build_instructions("voice_report_json")

    def __init__(self):
        if AI_PROVIDER == "none":
            raise RuntimeError("AI cleanup is disabled (AI_PROVIDER=none).")

    @staticmethod
    def _normalize_numbers(text: str) -> str:
        persian = "۰۱۲۳۴۵۶۷۸۹"
        english = "0123456789"
        return text.translate(str.maketrans(persian, english))

    def _parse_json(self, text: str) -> dict:
        text = text.strip()
        if text.startswith("```"):
            text = re.sub(r"```(?:json)?\s*", "", text).replace("```", "").strip()
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            logger.error(f"AI JSON parse failed. Raw: {text[:400]}")
            return self._fallback(text)

        hours = result.get("hours")
        if isinstance(hours, str):
            hours = self._normalize_numbers(hours)
            try:
                hours = float(hours)
            except ValueError:
                hours = None
        result["hours"] = hours

        for key in ("cleaned_text", "person_name", "project", "task", "status"):
            result.setdefault(key, "")

        mp = result.get("mentioned_people")
        if mp is None:
            result["mentioned_people"] = []
        elif isinstance(mp, str):
            result["mentioned_people"] = [mp.strip()] if mp.strip() else []
        elif isinstance(mp, list):
            result["mentioned_people"] = [str(n).strip() for n in mp if str(n).strip()]
        else:
            result["mentioned_people"] = []

        return result

    @staticmethod
    def _fallback(transcript: str) -> dict:
        cleaned = re.sub(r"\s+", " ", transcript).strip()
        cleaned = re.sub(r"\s+([،؛:,.!?؟])", r"\1", cleaned)
        return {
            "cleaned_text": cleaned,
            "person_name": "",
            "project": "",
            "task": transcript,
            "hours": None,
            "status": "",
            "mentioned_people": [],
        }

    async def process(self, transcript: str, chat_id: int, privacy_result=None) -> dict:
        # Keep this guard inside the API client as a second line of defense,
        # even though the normal voice flow sanitizes once before reaching it.
        direct_markers = {}
        if privacy_result is None:
            protected_text, direct_markers = _protect_gap_markers(transcript)
            privacy_result = await privacy_guard.sanitize(protected_text, chat_id)
            if GAP_TOKEN_RE.findall(privacy_result.redacted_text) != list(direct_markers):
                raise ValueError("Local privacy pass changed audio-gap tokens")
        outbound_text = privacy_result.redacted_text

        from hamyar_bot.voice.editing import split_voice_edit_source, normalize_voice_edit, voice_edit_issues

        edited_parts = []
        valid_edit_parts = 0
        for part in split_voice_edit_source(outbound_text):
            response = await generate_text_async(
                part,
                instructions=self.OPENAI_EDITOR_PROMPT,
                tier="deep",
                operation="voice_edit",
                chat_id=chat_id,
                max_output_tokens=8192,
                providers=(VOICE_AI_PROVIDER,),
                model_override=VOICE_AI_MODEL,
                reasoning_effort=VOICE_AI_REASONING_EFFORT,
            )
            candidate = normalize_voice_edit(part, response.text)
            issues = voice_edit_issues(part, candidate)
            if issues:
                logger.warning("Voice edit validation failed: %s; repairing once", ",".join(issues))
                repaired = await generate_text_async(
                    "متن اصلی برای ویرایش:\n" + part
                    + "\n\nپیش‌نویس دارای خطا؛ این متن مرجع واقعیت نیست:\n" + candidate,
                    instructions=self.OPENAI_EDITOR_PROMPT + "\n"
                    "پیش‌نویس را با متن اصلی تطبیق بده و فقط نسخهٔ ویرایش‌شدهٔ اصلاح‌شده را برگردان. "
                    "همهٔ شناسه‌های متن اصلی، مقادیر عددی و نشانگرهای بخش نامفهوم را حفظ کن؛ "
                    "از پیش‌نویسِ اشتباه اطلاعات تازه نگیر. خطاهای تشخیص‌داده‌شده: "
                    + ", ".join(issues),
                    tier="deep", operation="voice_edit_repair", chat_id=chat_id,
                    max_output_tokens=8192,
                    providers=(VOICE_AI_PROVIDER,),
                    model_override=VOICE_AI_MODEL,
                    reasoning_effort=VOICE_AI_REASONING_EFFORT,
                )
                candidate = normalize_voice_edit(part, repaired.text)
                issues = voice_edit_issues(part, candidate)
            if not issues:
                edited_parts.append(candidate.strip())
                valid_edit_parts += 1
            else:
                logger.warning("Voice edit still invalid after repair: %s", ",".join(issues))
                edited_parts.append(part)
        report = self._fallback(outbound_text)
        report["cleaned_text"] = "\n\n".join(edited_parts)
        report["edit_valid_parts"] = valid_edit_parts
        report["edit_part_count"] = len(edited_parts)
        report["edit_fallback_parts"] = len(edited_parts) - valid_edit_parts
        report["cleaned_text"] = _restore_gap_markers(report["cleaned_text"], direct_markers)
        report["privacy_entity_count"] = privacy_result.entity_count
        report["privacy_masked_count"] = privacy_result.masked_count
        return report

    async def dialogue_document(self, cleaned_text: str, chat_id: int) -> str:
        response = await generate_text_async(
            cleaned_text,
            instructions=self.DIALOGUE_DOCUMENT_PROMPT,
            tier="deep",
            operation="voice_dialogue_document",
            chat_id=chat_id,
            max_output_tokens=VOICE_DIALOGUE_MAX_OUTPUT_TOKENS,
            providers=(VOICE_AI_PROVIDER,),
            model_override=VOICE_AI_MODEL,
            reasoning_effort=VOICE_AI_REASONING_EFFORT,
        )
        return normalize_dialogue_markup(response.text)


class SheetsLogger:
    """Append-only Google Sheets logger. Completely optional — fails silently."""

    def __init__(self):
        self.sheet_id = GOOGLE_SHEET_ID
        self.creds_path = GOOGLE_CREDS_PATH
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._client = None
        self._sheet = None

    def _init(self):
        if self._client or not self.sheet_id:
            return
        try:
            import gspread
            from google.oauth2.service_account import Credentials

            scopes = [
                "https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive",
            ]
            creds = Credentials.from_service_account_file(self.creds_path, scopes=scopes)
            self._client = gspread.authorize(creds)
            self._sheet = self._client.open_by_key(self.sheet_id).sheet1
            if not self._sheet.row_values(1):
                self._sheet.append_row(SHEET_HEADERS)
        except Exception as e:
            logger.warning(f"Sheets init failed (will retry on next log): {e}")
            self._client = None
            self._sheet = None

    def _append(self, row: list):
        self._init()
        if self._sheet:
            self._sheet.append_row(row, value_input_option="USER_ENTERED")

    async def log(self, data: dict):
        if not self.sheet_id:
            return
        row = [
            datetime.now().isoformat(),
            data.get("group_name", ""),
            data.get("username", ""),
            data.get("project", ""),
            data.get("person_name", ""),
            data.get("task", ""),
            data.get("hours", ""),
            data.get("status", ""),
            ", ".join(data.get("mentioned_people", [])),
            data.get("transcript", ""),
            data.get("cleaned_text", ""),
        ]
        try:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(self._executor, self._append, row)
            logger.info("Logged to Google Sheets")
        except Exception as e:
            logger.error(f"Sheets log failed (non-fatal): {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# 4. STATE  (in-memory only)
# ═══════════════════════════════════════════════════════════════════════════════


class MemoryState:
    """Temporary in-memory state."""

    def __init__(self):
        self.groups: Dict[int, dict] = {}
        # Each sender has a separate aggregation window in each chat/topic.
        self.pending: Dict[tuple[int, int, int], dict] = {}
        # No audio bytes are retained: retry re-downloads the Telegram file and
        # sends only failed PCM ranges to Speech. Tokens expire after 30 minutes.
        self.voice_retries: Dict[str, dict] = {}

    def prune_voice_retries(self):
        now = time.monotonic()
        for token, job in list(self.voice_retries.items()):
            if not job["busy"] and job["expires"] <= now:
                del self.voice_retries[token]

    def add_voice_retry(self, bucket, chat_id, user_id, topic_id) -> str:
        self.prune_voice_retries()
        while len(self.voice_retries) >= 100:
            oldest = next((token for token, job in self.voice_retries.items() if not job["busy"]), None)
            if oldest is None:
                return ""
            del self.voice_retries[oldest]
        token = secrets.token_urlsafe(12)
        self.voice_retries[token] = {
            "bucket": bucket, "chat_id": chat_id, "user_id": user_id,
            "topic_id": topic_id, "busy": True, "expires": time.monotonic() + 1800,
        }
        return token

    def authorize(self, group_id: int, title: str):
        self.groups[group_id] = {
            "authorized": True,
            "title": title,
            "project": get_chat_setting(
                group_id, "voice_project", self._default_project(group_id)
            ),
        }
        set_chat_setting(group_id, "voice_authorized", "1")
        set_chat_setting(group_id, "voice_group_title", title)

    def is_authorized(self, group_id: int) -> bool:
        if self.groups.get(group_id, {}).get("authorized", False):
            return True
        return get_chat_setting(group_id, "voice_authorized", "0") == "1"

    def set_project(self, group_id: int, project: str):
        self.groups.setdefault(group_id, {"authorized": self.is_authorized(group_id)})
        self.groups[group_id]["project"] = project
        set_chat_setting(group_id, "voice_project", project)

    def get_project(self, group_id: int) -> str:
        if group_id in self.groups:
            project = self.groups[group_id].get("project")
            if project:
                return project
        return get_chat_setting(group_id, "voice_project", self._default_project(group_id))

    def _default_project(self, group_id: int) -> str:
        return GROUP_PROJECTS.get(str(group_id), DEFAULT_PROJECT)


# ═══════════════════════════════════════════════════════════════════════════════
# 5. BOT LOGIC
# ═══════════════════════════════════════════════════════════════════════════════

state = MemoryState()
transcriber = Transcriber()
sheets = SheetsLogger()


def _is_group(chat_type: str) -> bool:
    return chat_type in ("group", "supergroup", "channel")


def _status_emoji(status: str) -> str:
    return {
        "done": "✅",
        "in-progress": "🔄",
        "blocked": "🚫",
        "meeting": "📅",
        "research": "🔍",
    }.get(status, "📝")


def _build_reply(report: dict) -> str:
    if AI_PROVIDER == "none":
        return "\n".join([
            "🎙 تبدیل صوت به متن انجام شد",
            "",
            "📝 متن:",
            report["cleaned_text"],
            "",
            f"🏷 پروژه: {report['project']}",
        ])

    hours_str = f"{report['hours']} ساعت" if report.get("hours") is not None else "ساعت نامشخص"
    mentions = report.get("mentioned_people", [])
    tags = " ".join(f"#{name.replace(' ', '_')}" for name in mentions) if mentions else ""

    lines = [
        "🎙 گزارش ثبت شد",
        "",
        "🧹 متن روان‌شده:",
        report["cleaned_text"],
        "",
        "📝 رونویسی خام:",
        report['transcript'],
        "",
        "─ ─ ─ ─ ─ ─ ─ ─ ─ ─",
        f"👤 {report['person_name'] or 'ناشناس'} | 🏷 {report['project']}",
        f"⏱ {hours_str} | {_status_emoji(report['status'])} {report['status'] or 'نامشخص'}",
        f"📋 {report['task'][:120]}{'...' if len(report['task']) > 120 else ''}",
    ]
    if tags:
        lines.append("")
        lines.append(tags)

    return "\n".join(lines)


def _text_parts(title: str, body: str) -> List[str]:
    """Build Telegram-safe text messages while keeping a heading on each part."""
    max_body_length = 3800 - len(title)
    chunks = split_telegram_text(body, max_body_length) or [""]
    return [
        f"{title}{' (ادامه)' if index else ''}\n\n{chunk}"
        for index, chunk in enumerate(chunks)
    ]


async def _process_aggregated(chat_id: int, user_id: int, topic_id: int):
    """Called after aggregation window closes."""
    key = (chat_id, topic_id, user_id)
    if key not in state.pending:
        return

    bucket = state.pending.pop(key)
    token = ""
    if any(item["result"].has_failures for item in bucket.get("voice_results", [])):
        token = state.add_voice_retry(bucket, chat_id, user_id, topic_id)
        bucket["retry_token"] = token
    try:
        await _publish_voice_bucket(bucket, chat_id, user_id, topic_id)
    finally:
        if token in state.voice_retries:
            state.voice_retries[token]["busy"] = False


async def _publish_parts(bucket, field, parts, chat_id, topic_id, reply_to_msg_id, markup=None):
    messages = bucket.setdefault(field, [])
    for index, part in enumerate(parts):
        reply_markup = markup if index == 0 else None
        if index < len(messages):
            try:
                await messages[index].edit_text(part, reply_markup=reply_markup)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        else:
            message = await bucket["bot"].send_message(
                chat_id=chat_id, message_thread_id=topic_id or None, text=part,
                reply_to_message_id=reply_to_msg_id if index == 0 else None,
                reply_markup=reply_markup,
            )
            messages.append(message)
    for message in messages[len(parts):]:
        await message.delete()
    del messages[len(parts):]


async def _publish_voice_bucket(bucket, chat_id, user_id, topic_id, *, retry=False):
    voice_results = bucket.get("voice_results", [])
    if voice_results:
        bucket["transcripts"] = [
            item["result"].render(index if len(voice_results) > 1 else None)
            for index, item in enumerate(voice_results, start=1)
        ]
    transcripts = bucket["transcripts"]
    message_ids = bucket["message_ids"]
    status_messages = bucket.get("status_messages", [])

    if not transcripts:
        return

    full_transcript = "\n\n".join(
        format_raw_transcript(transcript) for transcript in transcripts
    )
    reply_to_msg_id = message_ids[-1] if message_ids else None

    try:
        has_failures = any(item["result"].has_failures for item in voice_results)
        token = bucket.get("retry_token")
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "🔄 تلاش مجدد بخش‌های ناموفق", callback_data=f"voice_retry:{token}"
        )]]) if has_failures and token else None
        if not retry:
            bucket.setdefault("raw_messages", status_messages[:1])
            await _publish_parts(
                bucket, "raw_messages", ["⏳ در حال ویرایش متن صوت…"],
                chat_id, topic_id, reply_to_msg_id, markup,
            )
        for status_message in status_messages[1:] if not retry else []:
            try:
                await status_message.delete()
            except Exception:
                pass

        message_date = bucket.get("message_date")
        shamsi_date = (
            jdatetime.date.fromgregorian(date=message_date.date()).strftime("%Y/%m/%d")
            if message_date
            else jdatetime.date.today().strftime("%Y/%m/%d")
        )
        if retry and bucket.get("stored"):
            update_voice_transcript(
                chat_id=chat_id, topic_id=topic_id, message_id=reply_to_msg_id,
                sender_id=user_id, message=full_transcript,
            )
        else:
            save_message(
                chat_id=chat_id,
                group_name=bucket.get("group_name", "") or str(chat_id),
                topic_id=topic_id,
                message_id=reply_to_msg_id,
                reply_to_message_id=bucket.get("reply_to_message_id"),
                sender_id=user_id,
                sender=bucket.get("username", "") or bucket.get("first_name", ""),
                date=shamsi_date,
                sent_at=message_date.isoformat() if message_date else None,
                message=full_transcript,
                source="bot-live-voice-local-raw",
            )
        bucket["stored"] = True


        protected_text, gap_markers = _protect_gap_markers(full_transcript)
        try:
            privacy_result = await privacy_guard.sanitize(protected_text, chat_id)
            if GAP_TOKEN_RE.findall(privacy_result.redacted_text) != list(gap_markers):
                raise ValueError("Local privacy pass changed audio-gap tokens")
        except Exception:
            logger.exception("Local privacy pass failed; external AI and Sheets were skipped")
            await _publish_parts(
                bucket, "edited_messages" if bucket.get("edited_messages") else "raw_messages",
                ["⚠️ ویرایش صوت به دلیل خطای پردازش محلی انجام نشد؛ متن خام نمایش داده نمی‌شود."],
                chat_id, topic_id, reply_to_msg_id, markup,
            )
            bucket["retry_needs_publish"] = False
            return

        report = AIProcessor._fallback(privacy_result.redacted_text)

        ai_succeeded = False
        ai_unavailable_message = None
        voice_usage = []
        has_speech = not voice_results or any(segment.text for item in voice_results for segment in item["result"].segments)
        if AI_PROVIDER != "none" and has_speech:
            try:
                with capture_usage() as edit_usage:
                    report = await AIProcessor().process(
                        protected_text,
                        chat_id,
                        privacy_result=privacy_result,
                    )
                voice_usage.extend(edit_usage)
                if (report.get("edit_valid_parts", 1) == 0
                        or report.get("edit_fallback_parts", 0)):
                    raise ValueError("Voice editing failed its content-preservation checks")
                ai_succeeded = True
                if report.get("edit_fallback_parts", 0):
                    ai_unavailable_message = (
                        "⚠️ برخی بخش‌ها قابل ویرایشِ مطمئن نبودند؛ متن اصلیِ همان بخش‌ها حفظ شد."
                    )
            except (AIQuotaExceededError, AIProvidersUnavailableError) as exc:
                ai_unavailable_message = str(exc)
                logger.warning("AI cleanup unavailable: %s", exc)
            except Exception:
                logger.exception("AI cleanup failed; the raw transcript remains available")
                ai_unavailable_message = (
                    "⚠️ ویرایش این صوت پس از تلاش مجدد موفق نشد؛ فعلاً متن خام حفظ شده است."
                )

        if ai_succeeded:
            display_cleaned_text = privacy_guard.restore_for_local_display(
                report["cleaned_text"], chat_id
            )
            display_cleaned_text = _restore_gap_markers(display_cleaned_text, gap_markers)
            display_cleaned_text = ensure_readable_paragraphs(
                display_cleaned_text,
                max_paragraph_chars=600,
                sentences_per_paragraph=4,
            )
            if not display_cleaned_text.strip():
                raise ValueError("AI editing returned an empty transcript")
            if not update_voice_transcript(
                chat_id=chat_id, topic_id=topic_id, message_id=reply_to_msg_id,
                sender_id=user_id, message=display_cleaned_text, edited=True,
            ):
                raise RuntimeError("Could not update the original voice transcript")

            document = None
            filename = None
            document_error = False
            if VOICE_DIALOGUE_DOCUMENT_ENABLED and hasattr(bucket["bot"], "send_document"):
                try:
                    with capture_usage() as document_usage:
                        protected_markup = await AIProcessor().dialogue_document(
                            report["cleaned_text"], chat_id
                        )
                    voice_usage.extend(document_usage)
                    display_markup = privacy_guard.restore_for_local_display(
                        protected_markup, chat_id
                    )
                    display_markup = _restore_gap_markers(display_markup, gap_markers)
                    usage_line = _format_voice_usage(voice_usage)
                    document = render_dialogue_docx(
                        display_markup, usage_line=usage_line
                    )
                    message_suffix = str(reply_to_msg_id or int(time.time()))
                    filename = f"گفتگوی_ویرایش_شده_{message_suffix}.docx"
                    document.name = filename
                except Exception:
                    document_error = True
                    logger.exception("Dialogue Word document generation failed")

            usage_line = _format_voice_usage(voice_usage)
            edited_parts = _text_parts(
                f"{usage_line}\n\n✨ متن ویرایش‌شده:", display_cleaned_text
            )
            await _publish_parts(
                bucket, "edited_messages", edited_parts, chat_id, topic_id,
                reply_to_msg_id, markup,
            )
            if document is not None:
                try:
                    send_kwargs = {
                        "chat_id": chat_id,
                        "document": document,
                        "filename": filename,
                        "caption": f"{usage_line}\n📝 متن تفکیک‌شدهٔ مجری و کارشناس همراه با خلاصه",
                    }
                    if topic_id:
                        send_kwargs["message_thread_id"] = topic_id
                    if reply_to_msg_id:
                        send_kwargs["reply_to_message_id"] = reply_to_msg_id
                    await bucket["bot"].send_document(**send_kwargs)
                except Exception:
                    logger.exception("Dialogue Word document delivery failed")
                    document_error = True
            if document_error:
                try:
                    await bucket["bot"].send_message(
                        chat_id=chat_id,
                        message_thread_id=topic_id or None,
                        reply_to_message_id=reply_to_msg_id,
                        text=(
                            "⚠️ متن ویس ویرایش شد، اما ساخت فایل Wordِ گفت‌وگو "
                            "این بار موفق نبود."
                        ),
                    )
                except Exception:
                    logger.exception("Could not publish the Word document failure notice")
            for progress_message in bucket.pop("raw_messages", []):
                try:
                    await progress_message.delete()
                except Exception:
                    pass
        else:
            if not ai_unavailable_message:
                ai_unavailable_message = (
                    "⚠️ دریافت متن ناموفق بود؛ از دکمهٔ تلاش مجدد استفاده کنید."
                    if not has_speech else "⚠️ ویرایش خودکار صوت غیرفعال است."
                )
            await _publish_parts(
                bucket, "edited_messages" if bucket.get("edited_messages") else "raw_messages",
                [ai_unavailable_message], chat_id, topic_id, reply_to_msg_id, markup,
            )

        # Google Sheets is also external, so it receives only the protected copy.
        report["transcript"] = privacy_result.redacted_text
        report["project"] = report.get("project") or state.get_project(chat_id)
        report["group_name"] = bucket.get("group_name", "")
        report["username"] = bucket.get("username", "") or bucket.get("first_name", "")
        if not retry:
            await sheets.log(report)
        bucket["retry_needs_publish"] = False
    except Exception as e:
        logger.error(f"Failed to send reply: {e}")
        bucket["retry_needs_publish"] = True
        if retry:
            raise


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    topic_id = getattr(msg, "message_thread_id", None) or 0

    if user is None:
        return

    if _is_group(chat.type) and not state.is_authorized(chat.id):
        return

    await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
    status_message = await msg.reply_text("⏳ در حال تبدیل صوت به متن…")

    try:
        audio = msg.voice or msg.audio
        if audio is None:
            return
        logger.info(
            "Received audio chat_id=%s duration=%s size=%s",
            chat.id,
            getattr(audio, "duration", None),
            getattr(audio, "file_size", None),
        )
        file = await context.bot.get_file(audio.file_id)
        audio_bytes = bytes(await file.download_as_bytearray())
        result = await transcriber.transcribe_detailed(audio_bytes)
        transcript = result.render()

        if not transcript:
            await status_message.edit_text("❌ صدا قابل تشخیص نبود. لطفاً دوباره بفرستید.")
            return

    except Exception as e:
        logger.exception("Voice download/transcribe failed")
        await status_message.edit_text(
            f"❌ خطا در دریافت/تشخیص صدا:\n{str(e)[:300]}",
        )
        return

    key = (chat.id, topic_id, user.id)

    if key in state.pending:
        old_task = state.pending[key].get("task")
        if old_task:
            old_task.cancel()

    if key not in state.pending:
        state.pending[key] = {
            "transcripts": [],
            "voice_results": [],
            "message_ids": [],
            "username": user.username or "",
            "first_name": user.first_name or "",
            "group_name": chat.title or "",
            "bot": context.bot,
            "status_messages": [],
            "topic_id": topic_id,
            "chat_type": chat.type,
            "reply_to_message_id": (
                msg.reply_to_message.message_id if msg.reply_to_message else None
            ),
            "message_date": msg.date,
        }

    state.pending[key]["transcripts"].append(transcript)
    state.pending[key]["voice_results"].append({"file_id": audio.file_id, "result": result})
    state.pending[key]["message_ids"].append(msg.message_id)
    state.pending[key]["status_messages"].append(status_message)
    state.pending[key]["reply_to_message_id"] = (
        msg.reply_to_message.message_id if msg.reply_to_message else None
    )
    state.pending[key]["message_date"] = msg.date

    async def _delayed():
        try:
            await asyncio.sleep(AGGREGATION_SECONDS)
            await _process_aggregated(chat.id, user.id, topic_id)
        except asyncio.CancelledError:
            pass

    state.pending[key]["task"] = asyncio.create_task(_delayed())


async def handle_voice_retry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message or not update.effective_user:
        return
    state.prune_voice_retries()
    token = query.data.split(":", 1)[1]
    job = state.voice_retries.get(token)
    if job is None or job["expires"] <= time.monotonic():
        await query.answer("مهلت تلاش مجدد تمام شده یا بات ری‌استارت شده؛ ویس را دوباره بفرستید.", show_alert=True)
        return
    chat_id, topic_id = job["chat_id"], job["topic_id"]
    if query.message.chat.id != chat_id or (query.message.message_thread_id or 0) != topic_id:
        await query.answer("این دکمه متعلق به این گفتگو نیست.", show_alert=True)
        return
    if (_is_group(query.message.chat.type) and not state.is_authorized(chat_id)) or (
        not _is_group(query.message.chat.type) and update.effective_user.id != job["user_id"]
    ):
        await query.answer("دسترسی به این عملیات ندارید.", show_alert=True)
        return
    if job["busy"]:
        await query.answer("⏳ پردازش این ویس هنوز ادامه دارد.")
        return
    job["busy"] = True
    try:
        await query.answer("⏳ در حال تلاش مجدد…")
        bucket = job["bucket"]
        results = []
        for item in bucket["voice_results"]:
            if item["result"].has_failures:
                file = await context.bot.get_file(item["file_id"])
                audio_bytes = bytes(await file.download_as_bytearray())
                result = await transcriber.retry_failed(audio_bytes, item["result"])
            else:
                result = item["result"]
            results.append(result)
        changed = any(result != item["result"] for result, item in zip(results, bucket["voice_results"]))
        if changed or bucket.get("retry_needs_publish"):
            bucket["retry_needs_publish"] = True
            for item, result in zip(bucket["voice_results"], results):
                item["result"] = result
            await _publish_voice_bucket(bucket, chat_id, job["user_id"], topic_id, retry=True)
            bucket["retry_needs_publish"] = False
        remaining = any(result.has_failures for result in results)
        if not remaining:
            state.voice_retries.pop(token, None)
        text = (
            "✅ تلاش مجدد انجام شد؛ متن به‌روز شد." if changed or not remaining else
            "⚠️ تلاش مجدد انجام شد، اما متن بخش‌های مشخص‌شده همچنان دریافت نشد."
        )
        if changed and remaining:
            text += " بخش‌های باقی‌مانده همچنان در متن مشخص‌اند."
        await context.bot.send_message(
            chat_id=chat_id, message_thread_id=topic_id or None, text=text,
            reply_to_message_id=bucket["message_ids"][-1],
        )
    except Exception:
        logger.exception("Retrying missing audio sections failed")
        await context.bot.send_message(
            chat_id=chat_id, message_thread_id=topic_id or None,
            text="❌ تلاش مجدد انجام نشد؛ کمی بعد دوباره امتحان کنید.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "🔄 تلاش مجدد", callback_data=f"voice_retry:{token}"
            )]]),
        )
    finally:
        job["busy"] = False


# ═══════════════════════════════════════════════════════════════════════════════
# 6. COMMANDS
# ═══════════════════════════════════════════════════════════════════════════════

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info("Received /start from chat_id=%s", update.effective_chat.id)
    await update.message.reply_text(
        "🤖 <b>ربات تبدیل ویس فارسی به متن</b>\n\n"
        "در چت خصوصی مستقیم ویس یا فایل صوتی بفرستید.\n"
        "مدیر گروه برای فعال‌سازی همه قابلیت‌ها بنویسد:\n<code>/auth رمز</code>\n"
        "پس از فعال‌سازی، تمام اعضای گروه می‌توانند از تبدیل ویس و دستورات تحلیل استفاده کنند.\n\n"
        f"اگر چند پیام صوتی پشت‌سرهم بفرستید (تا {AGGREGATION_SECONDS} ثانیه)، "
        "متن آن‌ها یکجا ارسال می‌شود.",
        parse_mode="HTML",
    )


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    logger.info("Received /auth from chat_id=%s", chat.id)
    if _is_group(chat.type):
        member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
        if member.status not in {
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        }:
            await update.message.reply_text("فقط مدیر گروه می‌تواند قابلیت صوت را فعال کند.")
            return
    args = context.args
    if not BOT_PASSWORD:
        await update.message.reply_text("🔒 ابتدا BOT_PASSWORD را در فایل تنظیمات وارد کنید.")
        return
    if not args or args[0] != BOT_PASSWORD:
        await update.message.reply_text("🔒 رمز عبور اشتباه است.")
        return

    chat_name = chat.title if _is_group(chat.type) else update.effective_user.full_name
    state.authorize(chat.id, chat_name or "Unknown")
    try:
        await update.message.delete()
    except Exception:
        pass
    await context.bot.send_message(
        chat_id=chat.id,
        text=(
            "✅ ربات برای تمام اعضای این گروه فعال شد.\n"
            "اعضا می‌توانند ویس بفرستند یا از دستورهای خلاصه‌سازی و تحلیل استفاده کنند.\n"
            f"⏱ ویس‌های متوالی تا {AGGREGATION_SECONDS} ثانیه با هم ترکیب می‌شوند."
        ),
        parse_mode="HTML",
    )


async def cmd_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not _is_group(chat.type) or not state.is_authorized(chat.id):
        return

    if not context.args:
        await update.message.reply_text(
            f"🏷 پروژه فعلی: <b>{state.get_project(chat.id)}</b>", parse_mode="HTML"
        )
        return

    project = " ".join(context.args)
    state.set_project(chat.id, project)
    await update.message.reply_text(f"✅ پروژه تنظیم شد: <b>{project}</b>", parse_mode="HTML")


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Let a group admin edit a generated bot report by replying to it."""
    message = update.effective_message
    replied = message.reply_to_message
    if not replied or not replied.from_user or replied.from_user.id != context.bot.id:
        await message.reply_text(
            "برای ویرایش، روی پیام گزارش بات Reply کنید و بنویسید:\n/edit متن جدید"
        )
        return

    if update.effective_chat.type != "private":
        member = await context.bot.get_chat_member(
            update.effective_chat.id, update.effective_user.id
        )
        if member.status not in {
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        }:
            await message.reply_text("فقط مدیران گروه اجازه ویرایش گزارش را دارند.")
            return

    edited_text = " ".join(context.args).strip()
    if not edited_text:
        await message.reply_text("بعد از /edit متن اصلاح‌شده را بنویسید.")
        return
    if len(edited_text) > 4096:
        await message.reply_text("متن ویرایش‌شده نباید بیشتر از ۴۰۹۶ کاراکتر باشد.")
        return

    await context.bot.edit_message_text(
        chat_id=update.effective_chat.id,
        message_id=replied.message_id,
        text=edited_text,
    )
    try:
        await message.delete()
    except Exception:
        pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pass


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    logger.error(
        "Unhandled Telegram update error",
        exc_info=(type(error), error, error.__traceback__),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 7. MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def register_voice_handlers(app):
    """Attach the voice-report feature to an existing Telegram application."""
    if AI_PROVIDER != "none":
        try:
            privacy_guard.warmup()
        except Exception:
            logger.exception(
                "Local privacy model warmup failed; cloud AI will remain fail-closed"
            )
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(CommandHandler("project", cmd_project))
    app.add_handler(CommandHandler("edit", cmd_edit))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(CallbackQueryHandler(handle_voice_retry, pattern=r"^voice_retry:[A-Za-z0-9_-]+$"))
    app.add_error_handler(handle_error)


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_TOKEN is missing")
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    register_voice_handlers(app)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Bot started. Waiting for voice messages...")
    # Keep retrying during temporary Telegram/VPN outages instead of exiting.
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
