"""Check the distributable in isolation without starting Telegram services."""

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
wheel = next((ROOT / "dist").glob("hamyar_telegram_bot-*.whl"))
with tempfile.TemporaryDirectory() as directory:
    destination = Path(directory)
    with zipfile.ZipFile(wheel) as package:
        assert not any("/references/" in name or name.endswith(".db") for name in package.namelist())
        package.extractall(destination)
    environment = dict(os.environ, HAMYAR_HOME=str(destination / "state"))
    for key in ("MESSAGES_DB_FILE", "HAMYAR_DATA_DIR", "TELETHON_SESSION"):
        environment.pop(key, None)
    smoke = '''
import importlib
import pkgutil
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import hamyar_bot
assert Path(hamyar_bot.__file__).is_relative_to(Path(sys.argv[1]))
from hamyar_bot.ai.prompts import _PROMPT_NAMES, load_prompt
from hamyar_bot.core.paths import PROJECT_ROOT, data_path
for name in _PROMPT_NAMES:
    assert load_prompt(name).strip()
assert PROJECT_ROOT == Path(sys.argv[1]) / "state"
assert data_path("messages.db") == PROJECT_ROOT / "data/messages.db"
modules = list(pkgutil.walk_packages(hamyar_bot.__path__, hamyar_bot.__name__ + "."))
for module in modules:
    importlib.import_module(module.name)
print(f"Wheel smoke test passed: {len(modules)} modules import; all bundled prompts load.")
'''
    subprocess.run(
        [sys.executable, "-I", "-c", smoke, directory],
        cwd=directory, env=environment, check=True,
    )
