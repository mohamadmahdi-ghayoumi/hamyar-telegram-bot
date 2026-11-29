"""Show the exact pseudonymized user input before sending it to an AI provider."""


# Telegram counts supplementary Unicode characters as two UTF-16 units. With
# 1,800 code points per part, even an emoji-only input stays below 4,096 units.
AUDIT_PART_CHARS = 1800


class AuditPublishError(RuntimeError):
    """The protected input could not be shown before an external AI call."""


def build_labeled_parts(content: str, title: str) -> list[str]:
    """Split without changing any character in the message body itself."""
    chunks = [content[i:i + AUDIT_PART_CHARS] for i in range(0, len(content), AUDIT_PART_CHARS)] or [""]
    total = len(chunks)
    return [
        f"{title}"
        f"{' (بخش ' + str(index) + '/' + str(total) + ')' if total > 1 else ''}"
        f"\n\n{chunk}"
        for index, chunk in enumerate(chunks, start=1)
    ]


def build_ai_audit_parts(content: str, label: str) -> list[str]:
    """Show the exact protected input, with a distinct audit heading."""
    return build_labeled_parts(content, f"🔒 متن مستعارشدهٔ ورودی هوش مصنوعی — {label}")


async def send_ai_audit(bot, *, chat_id: int, topic_id: int, reply_to_message_id: int, content: str, label: str):
    """Post every part in the originating chat/topic; raise on any failure."""
    for index, part in enumerate(build_ai_audit_parts(content, label)):
        await bot.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id or None,
            reply_to_message_id=reply_to_message_id if index == 0 else None,
            text=part,
        )
