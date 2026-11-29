"""Verify the package entry point and relocated resources without external services."""

import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hamyar_bot import cli
from hamyar_bot.core import paths


class PackageRuntimeTests(unittest.TestCase):
    def test_resources_and_defaults_do_not_depend_on_working_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            previous = Path.cwd()
            try:
                os.chdir(directory)
                self.assertTrue(paths.resource_path("prompts.toml").is_file())
                self.assertEqual(paths.data_path("messages.db"), paths.PROJECT_ROOT / "data/messages.db")
                self.assertEqual(paths.session_path(), str(paths.PROJECT_ROOT / "data/sessions/telethon_history"))
            finally:
                os.chdir(previous)

    def test_local_config_overrides_bundled_resource(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            override = config / "prompts.toml"
            override.write_text("# local override", encoding="utf-8")
            with patch.object(paths, "CONFIG_DIR", config):
                self.assertEqual(paths.resource_path("prompts.toml"), override)

    def test_data_directory_and_session_overrides(self):
        with patch.dict(os.environ, {"HAMYAR_DATA_DIR": "custom-data", "TELETHON_SESSION": "account"}):
            self.assertEqual(paths.data_path("history.db"), paths.PROJECT_ROOT / "custom-data/history.db")
            self.assertEqual(paths.session_path(), str(paths.PROJECT_ROOT / "custom-data/sessions/account"))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"TELETHON_SESSION": directory + "/account"}):
            self.assertEqual(paths.session_path(), str(Path(directory) / "account"))

    def test_cli_forwards_subcommand_options_and_restores_argv(self):
        observed = []
        entry = Mock(side_effect=lambda: observed.append(list(sys.argv)))
        original = sys.argv
        with patch.object(cli, "prepare_runtime"), patch.object(cli, "import_module", return_value=SimpleNamespace(main=entry)) as importer:
            cli.main(["view-history", "--db", "history.db", "--help"])
        importer.assert_called_once_with("hamyar_bot.history.viewer")
        self.assertEqual(observed, [["hamyar view-history", "--db", "history.db", "--help"]])
        self.assertIs(sys.argv, original)

    def test_cli_runs_async_history_entry(self):
        observed = []

        async def entry():
            observed.append(list(sys.argv))

        with patch.object(cli, "prepare_runtime"), patch.object(cli, "import_module", return_value=SimpleNamespace(main=entry)):
            cli.main(["import-history", "--list-chats"])
        self.assertEqual(observed, [["hamyar import-history", "--list-chats"]])

    def test_bot_and_voice_help_do_not_start_services(self):
        for command in ("bot", "voice"):
            with self.subTest(command=command), patch.object(cli, "prepare_runtime") as prepare, patch.object(cli, "import_module") as importer, redirect_stdout(StringIO()):
                with self.assertRaises(SystemExit) as result:
                    cli.main([command, "--help"])
                self.assertEqual(result.exception.code, 0)
                importer.assert_not_called()
                prepare.assert_not_called()

    def test_profile_errors_keep_the_original_concise_cli_behavior(self):
        entry = Mock(side_effect=RuntimeError("Profile update failed"))
        original = sys.argv
        with patch.object(cli, "prepare_runtime"), patch.object(cli, "import_module", return_value=SimpleNamespace(main=entry)):
            with self.assertRaisesRegex(SystemExit, "Profile update failed"):
                cli.main(["set-profile"])
        self.assertIs(sys.argv, original)
