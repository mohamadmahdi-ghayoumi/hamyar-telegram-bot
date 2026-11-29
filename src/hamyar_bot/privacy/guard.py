"""Local-only PII extraction and stable pseudonymization before cloud APIs."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from dataclasses import dataclass
from typing import Iterable

from hamyar_bot.storage.sqlite import (
    load_privacy_name_hints,
    record_private_entity,
    restore_privacy_aliases,
)


logger = logging.getLogger("LocalPrivacy")


class PrivacyGuardUnavailable(RuntimeError):
    """Raised when fail-closed privacy processing cannot run locally."""


@dataclass(frozen=True)
class DetectedEntity:
    start: int
    end: int
    entity_type: str
    value: str
    source: str


@dataclass(frozen=True)
class PrivacyResult:
    redacted_text: str
    entity_count: int
    masked_count: int


class LocalPrivacyGuard:
    """Extract private entities locally and pseudonymize outbound text."""

    LABELS = {
        "PER": "شخص",
        "LOC": "مکان",
        "ORG": "سازمان",
        "DAT": "تاریخ",
        "MON": "مبلغ",
        "TIM": "زمان",
        "PCT": "درصد",
        "PHONE": "تلفن",
        "EMAIL": "ایمیل",
        "NATIONAL_ID": "کدملی",
        "CARD": "کارت",
        "USERNAME": "شناسه",
        "URL": "پیوند",
        "IP": "آی‌پی",
        "ADDRESS": "آدرس",
    }

    DIRECT_PATTERNS = (
        (
            "DAT",
            re.compile(r"(?<![\d۰-۹])[\d۰-۹]{4}/[\d۰-۹]{1,2}/[\d۰-۹]{1,2}(?![\d۰-۹])"),
        ),
        (
            "EMAIL",
            re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?!\w)"),
        ),
        (
            "URL",
            re.compile(r"(?i)\b(?:https?://|www\.|t\.me/|telegram\.me/)[^\s<>]+"),
        ),
        (
            "IP",
            re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)"),
        ),
        (
            "CARD",
            re.compile(
                r"(?<![\d۰-۹])(?:[\d۰-۹][ -]?){15}[\d۰-۹](?![\d۰-۹])"
            ),
        ),
        (
            "PHONE",
            re.compile(
                r"(?<![\d۰-۹])(?:(?:\+?98|0098|\+?۹۸|۰۰۹۸|0|۰)?(?:9|۹)(?:[\d۰-۹][ -]?){9})(?![\d۰-۹])"
            ),
        ),
        (
            "NATIONAL_ID",
            re.compile(r"(?<![\d۰-۹])(?:[\d۰-۹][ -]?){9}[\d۰-۹](?![\d۰-۹])"),
        ),
        (
            "USERNAME",
            re.compile(r"(?<!\w)@[A-Za-z][A-Za-z0-9_-]{4,31}(?![\w-])"),
        ),
        (
            "USERNAME",
            # Bare handles such as sa-mo-66 or ali_77. Require a numeric
            # suffix and either two separators or one underscore so ordinary
            # terms such as COVID-19 are not treated as user IDs.
            re.compile(
                r"(?<![\w@./-])(?!AUDIO-GAP-[0-9]+\])"
                r"(?=[A-Za-z0-9۰-۹_-]{6,32}(?![\w/-]))"
                r"[A-Za-z](?:[A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+[_-][0-9۰-۹]{2,}"
                r"|[A-Za-z0-9]{2,}_[0-9۰-۹]{2,})(?![\w/-])"
            ),
        ),
        (
            "ADDRESS",
            re.compile(r"(?:آدرس|نشانی)\s*[:：]?\s*[^\n.!؟]{4,160}"),
        ),
    )

    # Long bare IDs without separators cannot safely be recognized everywhere:
    # detect them where the surrounding text explicitly identifies a username
    # or where a dated group transcript places one in the sender field.
    CONTEXT_USERNAME_PATTERNS = (
        re.compile(
            r"(?i)(?:آیدی|ایدی|شناسه|یوزرنیم|username|user\s*id)"
            r"\s*[:：]?\s*(?P<identifier>@?[A-Za-z][A-Za-z0-9_-]{4,31})(?![\w-])"
        ),
        re.compile(
            r"(?m)^[^\n]{1,64}:\s*(?P<identifier>@?[A-Za-z][A-Za-z0-9_-]{4,31})"
            r"(?=\s+-\s)"
        ),
    )
    TRANSCRIPT_SENDER_PATTERN = re.compile(
        r"(?m)^[\d۰-۹]{4}/[\d۰-۹]{1,2}/[\d۰-۹]{1,2}:\s*"
        r"(?P<sender>[^\n]{1,80}?)\s+-\s"
    )
    PERSIAN_NAME_PART = re.compile(r"^[آ-یءئؤأإة‌]+$")

    def __init__(self):
        self.enabled = os.getenv("PRIVACY_ENABLED", "true").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        self.fail_closed = os.getenv("PRIVACY_FAIL_CLOSED", "true").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        self.model_name = os.getenv(
            "LOCAL_NER_MODEL",
            "HooshvareLab/bert-fa-base-uncased-ner-peyma",
        ).strip()
        self.local_files_only = os.getenv(
            "LOCAL_NER_LOCAL_FILES_ONLY", "true"
        ).strip().lower() not in {"0", "false", "no", "off"}
        self.min_score = min(
            0.99, max(0.0, float(os.getenv("LOCAL_NER_MIN_SCORE", "0.65")))
        )
        self.mask_dates = os.getenv("PRIVACY_MASK_DATES", "false").strip().lower() in {
            "1", "true", "yes", "on",
        }
        configured_types = os.getenv(
            "PRIVACY_MASK_NER_TYPES", "PER,LOC,ORG,DAT,MON,TIM,PCT"
        )
        self.mask_ner_types = {
            item.strip().upper() for item in configured_types.split(",") if item.strip()
        }
        self.chunk_chars = min(
            1600, max(300, int(os.getenv("LOCAL_NER_CHUNK_CHARS", "900")))
        )
        self.chunk_overlap = min(
            200,
            max(20, int(os.getenv("LOCAL_NER_CHUNK_OVERLAP", "80"))),
        )
        self._pipeline = None
        self._load_error = None
        self._model_lock = threading.Lock()

    @staticmethod
    def _base_label(label: str) -> tuple[str, str]:
        label = (label or "").upper()
        if label == "O":
            return "O", "O"
        match = re.match(r"^([BI])[-_](.+)$", label)
        if match:
            return match.group(1), match.group(2)
        return "B", label

    def _load_pipeline(self):
        if self._pipeline is not None:
            return self._pipeline
        if self._load_error is not None:
            raise PrivacyGuardUnavailable(str(self._load_error))

        with self._model_lock:
            if self._pipeline is not None:
                return self._pipeline
            try:
                if self.local_files_only:
                    # Enforce offline model loading at runtime. Model weights are
                    # downloaded once during setup, never while processing text.
                    os.environ.setdefault("HF_HUB_OFFLINE", "1")
                import torch
                from transformers import (
                    AutoModelForTokenClassification,
                    AutoTokenizer,
                    pipeline,
                )

                torch.set_num_threads(max(1, min(4, os.cpu_count() or 1)))
                tokenizer = AutoTokenizer.from_pretrained(
                    self.model_name,
                    local_files_only=self.local_files_only,
                )
                model = AutoModelForTokenClassification.from_pretrained(
                    self.model_name,
                    local_files_only=self.local_files_only,
                )
                model.eval()
                self._pipeline = pipeline(
                    "token-classification",
                    model=model,
                    tokenizer=tokenizer,
                    device=-1,
                )
                logger.info("Local privacy model is ready")
            except Exception as exc:
                self._load_error = exc
                raise PrivacyGuardUnavailable(
                    "مدل محلی حریم خصوصی آماده نیست؛ هیچ متنی به API ارسال نشد."
                ) from exc
        return self._pipeline

    def warmup(self):
        """Load the local model before the bot starts accepting messages."""
        if self.enabled:
            self._load_pipeline()

    def runtime_status(self):
        """Return a non-sensitive health label for administrative status output."""
        if not self.enabled:
            return "disabled"
        if self._pipeline is not None:
            return "ready"
        if self._load_error is not None:
            return "error"
        return "loading"

    def _segments(self, text: str) -> Iterable[tuple[int, str]]:
        start = 0
        length = len(text)
        while start < length:
            end = min(length, start + self.chunk_chars)
            if end < length:
                boundary = text.rfind(" ", max(start + 1, end - 120), end)
                if boundary > start:
                    end = boundary
            yield start, text[start:end]
            if end >= length:
                break
            start = max(start + 1, end - self.chunk_overlap)

    def _ner_entities(self, text: str) -> list[DetectedEntity]:
        ner = self._load_pipeline()
        collected: dict[tuple[int, int, str], DetectedEntity] = {}

        for offset, segment in self._segments(text):
            with self._model_lock:
                tokens = ner(segment)

            current = None
            for token in tokens:
                prefix, entity_type = self._base_label(token.get("entity", ""))
                score = float(token.get("score", 0.0))
                start = token.get("start")
                end = token.get("end")
                if (
                    entity_type == "O"
                    or score < self.min_score
                    or start is None
                    or end is None
                ):
                    if current:
                        self._add_current_entity(text, offset, current, collected)
                        current = None
                    continue

                if (
                    current
                    and prefix == "I"
                    and current["type"] == entity_type
                    and start - current["end"] <= 2
                ):
                    current["end"] = end
                    current["scores"].append(score)
                    continue

                if current:
                    self._add_current_entity(text, offset, current, collected)
                current = {
                    "start": start,
                    "end": end,
                    "type": entity_type,
                    "scores": [score],
                }

            if current:
                self._add_current_entity(text, offset, current, collected)

        return list(collected.values())

    @staticmethod
    def _add_current_entity(text, offset, current, collected):
        start = offset + current["start"]
        end = offset + current["end"]
        value = text[start:end].strip()
        if not value:
            return
        entity = DetectedEntity(start, end, current["type"], value, "local-ner")
        collected[(start, end, current["type"])] = entity

    def _direct_entities(self, text: str, chat_id: int | None = None, db_file=None) -> list[DetectedEntity]:
        entities = []
        for entity_type, pattern in self.DIRECT_PATTERNS:
            for match in pattern.finditer(text):
                value = match.group(0).strip()
                if value:
                    entities.append(
                        DetectedEntity(
                            match.start(),
                            match.end(),
                            entity_type,
                            value,
                            "deterministic",
                        )
                    )
        for pattern in self.CONTEXT_USERNAME_PATTERNS:
            for match in pattern.finditer(text):
                identifier = match.group("identifier")
                entities.append(
                    DetectedEntity(
                        match.start("identifier"),
                        match.end("identifier"),
                        "USERNAME",
                        identifier,
                        "deterministic",
                    )
                )
        for match in self.TRANSCRIPT_SENDER_PATTERN.finditer(text):
            sender = match.group("sender").strip()
            if sender and not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_-]*", sender):
                entities.append(
                    DetectedEntity(match.start("sender"), match.start("sender") + len(sender),
                                   "PER", sender, "deterministic")
                )
        if chat_id is not None:
            senders, topic_titles = load_privacy_name_hints(chat_id, db_file=db_file) if db_file else load_privacy_name_hints(chat_id)
            name_parts = set()
            for candidate in (*senders, *topic_titles):
                for part in candidate.split():
                    if len(part) >= 3 and self.PERSIAN_NAME_PART.fullmatch(part):
                        name_parts.add(part)
            for part in sorted(name_parts, key=len, reverse=True):
                pattern = re.compile(rf"(?<!\w){re.escape(part)}(?!\w)")
                for match in pattern.finditer(text):
                    entities.append(DetectedEntity(
                        match.start(), match.end(), "PER", match.group(), "deterministic"
                    ))
        return entities

    @staticmethod
    def _non_overlapping(entities: list[DetectedEntity]) -> list[DetectedEntity]:
        ordered = sorted(
            entities,
            key=lambda item: (
                0 if item.source == "deterministic" else 1,
                -(item.end - item.start),
                item.start,
            ),
        )
        selected = []
        for candidate in ordered:
            if any(
                candidate.start < item.end and candidate.end > item.start
                for item in selected
            ):
                continue
            selected.append(candidate)
        return sorted(selected, key=lambda item: item.start)

    def _sanitize_sync(self, text: str, chat_id: int, db_file=None) -> PrivacyResult:
        if not self.enabled:
            return PrivacyResult(text, 0, 0)
        if not text.strip():
            return PrivacyResult(text, 0, 0)

        direct = self._direct_entities(text, chat_id, db_file=db_file)
        try:
            ner = self._ner_entities(text)
        except Exception:
            if self.fail_closed:
                raise
            logger.exception("Local NER failed; using deterministic redaction only")
            ner = []

        # Intermediate model outputs already contain stable aliases. Never mask
        # their labels again or persist an alias as another alias's original.
        alias_labels = "|".join(re.escape(label) for label in self.LABELS.values())
        protected_spans = [
            (match.start(), match.end())
            for match in re.finditer(
                rf"\[(?:{alias_labels})-[0-9۰-۹٠-٩]+\]", text
            )
        ]
        all_entities = [
            entity for entity in direct + ner
            if entity.entity_type not in {"DAT", "TIM"} or self.mask_dates
            if not any(entity.start < end and entity.end > start
                       for start, end in protected_spans)
        ]
        unique_entities = {}
        for entity in all_entities:
            key = (entity.entity_type, " ".join(entity.value.casefold().split()))
            unique_entities.setdefault(key, entity)

        aliases = {}
        for key, entity in unique_entities.items():
            options = {"db_file": db_file} if db_file else {}
            aliases[key] = record_private_entity(
                chat_id=chat_id,
                entity_type=entity.entity_type,
                original_value=entity.value,
                alias_label=self.LABELS.get(entity.entity_type, entity.entity_type),
                **options,
            )

        maskable = [
            entity
            for entity in all_entities
            if entity.source == "deterministic"
            or entity.entity_type in self.mask_ner_types
        ]
        selected = self._non_overlapping(maskable)
        redacted = text
        for entity in reversed(selected):
            key = (entity.entity_type, " ".join(entity.value.casefold().split()))
            alias = aliases[key]
            redacted = redacted[: entity.start] + alias + redacted[entity.end :]

        logger.info(
            "Privacy pass complete: %s local entities, %s masked",
            len(unique_entities),
            len(selected),
        )
        return PrivacyResult(redacted, len(unique_entities), len(selected))

    async def sanitize(self, text: str, chat_id: int, db_file=None) -> PrivacyResult:
        if db_file is None:
            return await asyncio.to_thread(self._sanitize_sync, text, int(chat_id))
        return await asyncio.to_thread(self._sanitize_sync, text, int(chat_id), db_file)

    def sanitize_sync(self, text: str, chat_id: int) -> PrivacyResult:
        """Synchronous entry point for analysis workers."""
        return self._sanitize_sync(text, int(chat_id))

    def restore_for_local_display(self, text: str, chat_id: int, db_file=None) -> str:
        """Replace aliases after the API call, only for local Telegram display."""
        if db_file is None:
            return restore_privacy_aliases(text, int(chat_id))
        return restore_privacy_aliases(text, int(chat_id), db_file=db_file)


privacy_guard = LocalPrivacyGuard()
