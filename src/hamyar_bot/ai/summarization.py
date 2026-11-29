"""Message-aware chunking and bounded reduction to one final summary."""

import re
from hamyar_bot.core.commands import set_expected_calls


def summary_source_chunks(messages, word_limit, formatter):
    """Keep reports whole when possible; retain metadata on oversized reports."""
    limit = max(1, word_limit)
    records = []
    for date, sender, body in messages:
        record = formatter([(date, sender, body)])
        if len(record.split()) <= limit:
            records.append(record)
            continue
        header_words = len(formatter([(date, sender, "")]).split()) + 8
        budget = max(1, limit - header_words)
        pieces, current = [], []
        for sentence in re.split(r"(?<=[.!؟])\s+|\n+", body or ""):
            words = sentence.split()
            if len(words) > budget:
                if current:
                    pieces.append(" ".join(current))
                    current = []
                pieces.extend(" ".join(words[i:i + budget]) for i in range(0, len(words), budget))
            elif words:
                if len(current) + len(words) > budget:
                    pieces.append(" ".join(current))
                    current = []
                current.extend(words)
        if current:
            pieces.append(" ".join(current))
        for index, piece in enumerate(pieces or [""], 1):
            records.append(formatter([(date, sender, piece)]) +
                           f"\n[ادامهٔ همان گزارش: بخش {index} از {len(pieces) or 1}]")
    chunks, current = [], []
    for record in records:
        if current and len(("\n\n".join(current + [record])).split()) > limit:
            chunks.append("\n\n".join(current))
            current = []
        current.append(record)
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def unified_summary(messages, word_limit, formatter, prompt, generate, task="خلاصه"):
    """Never return concatenated partial summaries; reduce them to one answer."""
    source = formatter(messages)
    if len(source.split()) <= word_limit:
        set_expected_calls(1)
        return generate(prompt + source, restore_output=True)
    chunks = summary_source_chunks(messages, word_limit, formatter)
    set_expected_calls(2 * len(chunks) - 1)
    extraction = (
        "\nاین ورودی بخشی از پرونده است. فقط یادداشت میانیِ مستند برای ادغام تهیه کن؛ "
        "قالب پاسخ نهایی را در هر بخش تکرار نکن. نام‌ها و شناسه‌ها، تاریخ‌ها، "
        "انتساب گفته‌ها، تغییرات و موارد باز را حفظ کن. "
        "شواهد موافق و مخالف، محدودیت‌ها، اقدام‌های قبلی و نتیجه آن‌ها را نگه دار. "
        "برای تحلیل، یافته‌ها را موقت و مستند بنویس؛ برای راهکار، گزینه‌ها و پیش‌نیازها "
        "را نگه دار؛ برای پرسش، شواهد مرتبط با همان سؤال را استخراج کن. "
        "از ناتمام‌بودن یک بخش، پایان گزارش یا وضعیت نهایی پرونده نتیجه نگیر.\n"
    )
    notes = [generate(prompt + extraction + chunk, restore_output=False) for chunk in chunks]
    merge = (
        "\nیادداشت‌های زیر بخش‌های یک پرونده‌اند، نه پرونده‌های جداگانه. "
        f"آن‌ها را ادغام کن و فقط یک پاسخ یکپارچه برای «{task}» مطابق قالب خواسته‌شده بنویس. "
        "هر عنوان را فقط یک بار بیاور. مطالب تکراری را حذف کن، "
        "اما رویدادهای متفاوت، جزئیات مؤثر و اختلاف گزارش‌ها را حفظ کن. "
        "ادامه‌های یک گزارش را به هم وصل کن؛ وضعیت فعلی را از آخرین شواهد مربوط تعیین کن. "
        "یافته یا راهکار یکسان را یک بار بیاور و شواهدش را تجمیع کن. "
        "اختلاف برداشت‌ها را پنهان نکن و پیشنهاد نامناسب با اطلاعات جدید را اصلاح کن. "
        "نام یا شناسهٔ تازه نساز و حدس نزن.\n"
    )
    # Each merge sees at most two model outputs, bounding input size and calls.
    while len(notes) > 2:
        reduced = []
        for index in range(0, len(notes), 2):
            pair = notes[index:index + 2]
            if len(pair) == 1:
                reduced.append(pair[0])
            else:
                reduced.append(generate(
                    prompt + merge + "\n\n--- یادداشت بعدی ---\n\n".join(pair),
                    restore_output=False,
                ))
        notes = reduced
    return generate(prompt + merge + "\n\n--- یادداشت بعدی ---\n\n".join(notes),
                    restore_output=True)
