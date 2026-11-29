"""Restore known chat-local aliases even when a model changes their formatting."""

import re


DISPLAY_ALIAS_LABELS = (
    "شخص", "سازمان", "مکان", "شناسه", "پیوند", "تلفن", "ایمیل",
    "نشانی", "تاریخ", "زمان",
)


def _display_alias_pattern(labels):
    labels = "|".join(re.escape(label) for label in sorted(set(labels), key=len, reverse=True))
    core = rf"(?:{labels})[\s\u200c\u200e\u200f]*(?:[-–—_:][\s\u200c\u200e\u200f]*|\s+)(?:شماره\s*)?[0-9۰-۹٠-٩]{{3,}}"
    return re.compile(rf"(?<!\w)[\[【]?{core}[\]】]?(?!\w)")


def restore_display_aliases(text, rows):
    mappings = {}
    for pseudonym, original in rows:
        match = re.fullmatch(r"\[([^\[\]]+)-(\d+)\]", pseudonym)
        if match:
            mappings[(match[1], int(match[2]))] = original
    if not mappings:
        return text
    label_values = {label for label, _ in mappings}
    labels = "|".join(re.escape(label) for label in sorted(label_values, key=len, reverse=True))
    # Require a separator and a complete numeric token; never replace substrings.
    pattern = _display_alias_pattern(label_values)

    def key_for(match):
        value = match.group(0).strip("[]【】")
        parts = re.search(rf"^({labels}).*?(\d+)$", value)
        if not parts:
            return None
        return (parts[1], int(parts[2]))

    resolved = {}

    def resolve(key, visiting):
        if key in resolved:
            return resolved[key]
        if key in visiting:
            return "نام اصلی قابل بازیابی نیست"
        value = mappings[key]
        def replace_nested(match):
            nested = key_for(match)
            if nested not in mappings:
                return match.group(0)
            return resolve(nested, visiting | {key})
        result = pattern.sub(replace_nested, value)
        resolved[key] = result
        return result

    def replace(match):
        key = key_for(match)
        return resolve(key, set()) if key in mappings else match.group(0)

    return pattern.sub(replace, text)


def replace_unresolved_display_aliases(text):
    """Never expose an internal alias when its local mapping cannot be resolved."""
    return _display_alias_pattern(DISPLAY_ALIAS_LABELS).sub(
        "نام اصلی قابل بازیابی نیست", text
    )
