"""Command-line entry points; optional services are imported only when selected."""

import argparse
import asyncio
from importlib import import_module

from hamyar_bot.core.paths import prepare_runtime

COMMANDS = {
    "bot": ("hamyar_bot.application", False, "Run the Telegram assistant"),
    "import-history": ("hamyar_bot.history.importer", True, "Import Telegram history"),
    "history": ("hamyar_bot.history.companion", True, "Run the history companion"),
    "view-history": ("hamyar_bot.history.viewer", False, "Read a local history database"),
    "voice": ("hamyar_bot.voice.handlers", False, "Run the standalone voice bot"),
    "set-profile": ("hamyar_bot.tools.profile", False, "Update the Telegram bot profile"),
}


def main(argv=None):
    import sys

    parser = argparse.ArgumentParser(prog="hamyar", description="Hamyar Telegram assistant")
    parser.add_argument("command", choices=COMMANDS, help="; ".join(
        f"{name}: {details[2]}" for name, details in COMMANDS.items()
    ))
    parser.add_argument("arguments", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    module, asynchronous, _ = COMMANDS[args.command]
    if args.command in {"bot", "voice"}:
        mode_parser = argparse.ArgumentParser(
            prog=f"hamyar {args.command}", description=COMMANDS[args.command][2],
        )
        mode_parser.parse_args(args.arguments)
    prepare_runtime()
    previous = sys.argv
    sys.argv = [f"hamyar {args.command}", *args.arguments]
    try:
        entry = import_module(module).main
        if asynchronous:
            asyncio.run(entry())
        else:
            entry()
    except KeyboardInterrupt:
        pass
    except RuntimeError as error:
        if args.command == "set-profile":
            raise SystemExit(str(error)) from None
        raise
    finally:
        sys.argv = previous
