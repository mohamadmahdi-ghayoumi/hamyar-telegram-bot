"""Resolve configuration and runtime paths independently of the working directory."""

import os
from pathlib import Path


def _default_home():
    checkout = Path(__file__).resolve().parents[3]
    if (checkout / "pyproject.toml").is_file():
        return checkout
    return Path.home() / ".hamyar"


PROJECT_ROOT = Path(os.getenv("HAMYAR_HOME", _default_home())).expanduser().resolve()
CONFIG_DIR = PROJECT_ROOT / "config"
RESOURCE_DIR = Path(__file__).resolve().parents[1] / "resources"


def load_environment():
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env", override=False)
    load_dotenv(CONFIG_DIR / "voice.env", override=False)


def data_path(filename):
    directory = Path(os.getenv("HAMYAR_DATA_DIR", PROJECT_ROOT / "data")).expanduser()
    if not directory.is_absolute():
        directory = PROJECT_ROOT / directory
    return directory / filename


def configured_path(variable, default):
    path = Path(os.getenv(variable) or default).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def resource_path(filename):
    """Allow local configuration overrides, with bundled defaults for installations."""
    override = CONFIG_DIR / filename
    return override if override.is_file() else RESOURCE_DIR / filename


def session_path():
    configured = os.getenv("TELETHON_SESSION", "telethon_history").strip()
    path = Path(configured).expanduser()
    if path.is_absolute():
        return str(path)
    if path.parent != Path("."):
        return str(PROJECT_ROOT / path)
    return str(data_path("sessions") / path)


def prepare_runtime():
    for directory in (data_path(""), data_path("sessions"), PROJECT_ROOT / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
