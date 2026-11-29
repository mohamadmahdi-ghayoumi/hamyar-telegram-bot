"""Local text layout helpers for readable Telegram messages."""

from __future__ import annotations

import re


_SENTENCE_END_RE = re.compile(r"(?<=[.!؟؛])\s+")


def _split_long_block(block: str, max_chars: int, sentences_per_paragraph: int) -> list[str]:
    block = re.sub(r"[ \t]+", " ", block).strip()
    if not block:
        return []

    sentences = [item.strip() for item in _SENTENCE_END_RE.split(block) if item.strip()]
    if len(sentences) > 1:
        paragraphs = []
        current = []
        current_length = 0
        for sentence in sentences:
            projected = current_length + (1 if current else 0) + len(sentence)
            if current and (
                len(current) >= sentences_per_paragraph or projected > max_chars
            ):
                paragraphs.append(" ".join(current))
                current = []
                current_length = 0
            current.append(sentence)
            current_length += (1 if current_length else 0) + len(sentence)
        if current:
            paragraphs.append(" ".join(current))
        return paragraphs

    # Google Speech can return a long punctuation-free line. In that case,
    # only add visual paragraph boundaries at word boundaries; do not rewrite.
    paragraphs = []
    remaining = block
    while len(remaining) > max_chars:
        cut = remaining.rfind(" ", max_chars // 2, max_chars + 1)
        if cut < 1:
            cut = max_chars
        paragraphs.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        paragraphs.append(remaining)
    return paragraphs


def ensure_readable_paragraphs(
    text: str,
    *,
    max_paragraph_chars: int = 650,
    sentences_per_paragraph: int = 4,
) -> str:
    """Preserve existing layout and split only overly dense prose blocks."""
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    source_blocks = re.split(r"\n\s*\n", normalized)
    output = []
    for block in source_blocks:
        # Preserve deliberate line-oriented layouts such as headings and lists.
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in block.split("\n")]
        lines = [line for line in lines if line]
        if not lines:
            continue
        if len(lines) > 1 or any(
            line.startswith(("•", "- ", "* ", "۱.", "۲.", "۳.", "۴.", "۵."))
            for line in lines
        ):
            output.append("\n".join(lines))
            continue
        output.extend(
            _split_long_block(
                lines[0],
                max_chars=max_paragraph_chars,
                sentences_per_paragraph=sentences_per_paragraph,
            )
        )
    return "\n\n".join(output)


def format_raw_transcript(text: str) -> str:
    """Make raw STT readable without adding, removing, or rephrasing content."""
    return ensure_readable_paragraphs(
        text,
        max_paragraph_chars=480,
        sentences_per_paragraph=3,
    )


def split_telegram_text(text: str, max_chars: int = 3900) -> list[str]:
    """Split long text without destroying its line breaks and paragraphs."""
    remaining = (text or "").strip()
    if not remaining:
        return []
    chunks = []
    while len(remaining) > max_chars:
        candidates = (
            remaining.rfind("\n\n", 0, max_chars + 1),
            remaining.rfind("\n", 0, max_chars + 1),
            remaining.rfind(". ", 0, max_chars + 1),
            remaining.rfind("؟ ", 0, max_chars + 1),
            remaining.rfind(" ", 0, max_chars + 1),
        )
        cut = max(candidates)
        if cut < max_chars // 2:
            cut = max_chars
        elif remaining[cut:cut + 2] in (". ", "؟ "):
            cut += 1
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks
