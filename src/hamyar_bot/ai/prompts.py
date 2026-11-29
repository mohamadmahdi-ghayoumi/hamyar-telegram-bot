"""Load named, trusted AI instructions from one editable TOML file."""

from functools import lru_cache
import tomllib

from hamyar_bot.core.paths import resource_path


_PROMPT_FILE = resource_path("prompts.toml")
_PROMPT_NAMES = frozenset({
    "global",
    "common",
    "summarize",
    "analyze",
    "suggest",
    "suggest_ershad",
    "ask",
    "mind_map",
    "voice_edit",
    "voice_report_json",
    "voice_dialogue_document",
})


@lru_cache(maxsize=None)
def _load_all_prompts() -> dict:
    return tomllib.loads(_PROMPT_FILE.read_text(encoding="utf-8"))


def load_prompt(name: str) -> str:
    """Read a named prompt; never use user input as a file path."""
    if name not in _PROMPT_NAMES:
        raise ValueError(f"Unknown prompt: {name!r}")
    section = _load_all_prompts().get(name)
    if not isinstance(section, dict) or not isinstance(section.get("prompt"), str):
        raise ValueError(f"Missing prompt: {name!r}")
    prompt = section["prompt"]
    if not prompt.strip():
        raise ValueError(f"Empty prompt: {name!r}")
    return prompt


def build_instructions(name: str) -> str:
    """Put the general role before instructions for each AI operation."""
    if name == "global":
        raise ValueError("The global prompt cannot be used as a task prompt")
    return load_prompt("global").rstrip("\n") + "\n\n" + load_prompt(name).rstrip("\n")
