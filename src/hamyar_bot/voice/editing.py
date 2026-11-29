"""Bound voice-edit inputs and reject loss of protected transcription facts."""
import re

TOKENS = re.compile(r"\[(?:AUDIO-GAP-\d+|[^\]\n]+-\d+)\]")
GAPS = re.compile(r"\[AUDIO-GAP-\d+\]")


def split_voice_edit_source(text, max_chars=4500):
    if len(text) <= max_chars:
        return [text]
    pieces, current = [], ""
    for sentence in re.split(r"(?<=[.!؟])\s+|\n{2,}", text):
        if len(sentence) > max_chars:
            units, part = [], ""
            for word in sentence.split():
                if len(word) > max_chars:
                    raise ValueError("An unbroken transcript token exceeds the edit limit")
                if part and len(part) + len(word) + 1 > max_chars:
                    units.append(part)
                    part = ""
                part = (part + " " + word).strip()
            if part:
                units.append(part)
        else:
            units = [sentence]
        for unit in units:
            if current and len(current) + len(unit) + 2 > max_chars:
                pieces.append(current)
                current = ""
            current = (current + "\n\n" + unit).strip()
    if current:
        pieces.append(current)
    return pieces


def normalize_voice_edit(source, edited):
    """Canonicalize only known source IDs, never guess a missing name."""
    known = {}
    for token in TOKENS.findall(source):
        match = re.fullmatch(r"\[([^\]\n]+)-(\d+)\]", token)
        if match and not token.startswith("[AUDIO-GAP-"):
            known[(match[1], int(match[2]))] = token
    if not known:
        return edited
    labels = "|".join(re.escape(k) for k in sorted({k[0] for k in known}, key=len, reverse=True))
    pattern = re.compile(
        rf"(?<!\w)[\[【]?(?P<label>{labels})[\s\u200c\u200e\u200f]*"
        rf"(?:[-–—_:][\s\u200c\u200e\u200f]*|\s+)(?P<number>\d+)[\]】]?(?!\w)"
    )
    return pattern.sub(lambda m: known.get(
        (m["label"], int(m["number"])), m.group(0)
    ), edited or "")


def voice_edit_issues(source, edited):
    issues = []
    if not edited or not edited.strip():
        return ["empty_output"]
    # Rephrasing repeated mentions is allowed; losing or inventing an ID is not.
    if set(TOKENS.findall(source)) != set(TOKENS.findall(edited)):
        issues.append("changed_identifiers")
    if GAPS.findall(source) != GAPS.findall(edited):
        issues.append("changed_gap_markers")
    normalize = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    # IDs have their own guard. Keep numeric facts even if digit script changes.
    def numbers(text):
        return {int(n) for n in re.findall(r"\d+", TOKENS.sub("", text).translate(normalize))}
    if numbers(source) != numbers(edited):
        issues.append("changed_numbers")
    return issues


def voice_edit_is_safe(source, edited):
    return not voice_edit_issues(source, edited)
