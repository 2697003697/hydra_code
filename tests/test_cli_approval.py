"""Offline checks for session-only tool approval in the CLI."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hydra_code import cli
from hydra_code.config import parse_config


class CliApprovalTests(TestCase):
    def run_cli(self, *args, commands=(), default=False):
        states = []

        async def record(session, prompt):
            self.assertIs(session.config.auto_approve, default)
            states.append((session.mode, session.auto_approve))
            self.session = session

        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            config = parse_config({
                "working_directory": root,
                "auto_approve": default,
                "single_model_mode": True,
                "roles": {"fast": "first"},
                "models": {
                    name: {"api_key": "fake", "base_url": "https://test.invalid", "model_name": name}
                    for name in ("first", "second")
                },
            })
            cli.save_config(config)
            with (
                patch("sys.argv", ["hydra", *args]),
                patch("hydra_code.orchestration.coordinator.create_client"),
                patch.object(cli.ChatSession, "process_message", record),
                patch.object(cli.Prompt, "ask", side_effect=[*commands, "/exit"]),
                redirect_stdout(StringIO()) as output,
            ):
                cli.main()
            self.output = output.getvalue()
            self.saved = cli.load_config()
            self.assertIs(self.saved.auto_approve, default)
        return states

    def test_entry_points_respect_cli_flag_and_config_default(self):
        for flag in ("-y", "--yes"):
            with self.subTest(flag=flag):
                self.assertEqual(self.run_cli(flag, "once"), [("fast", True)])
                states = self.run_cli(flag, commands=("one", "/yes", "two", "/yes", "three"))
                self.assertEqual(states, [("fast", True), ("fast", False), ("fast", True)])
        self.assertEqual(self.run_cli("once"), [("fast", False)])
        self.assertEqual(self.run_cli("once", default=True), [("fast", True)])

    def test_mode_flags_survive_clear_and_switching_modes(self):
        for command in ("/fast -y", "/leader sonnet -y", "/auto -y", "/parallel --yes"):
            with self.subTest(command=command):
                mode = command.split()[0][1:]
                states = self.run_cli(commands=(command, "one", "/clear", "two", "/pro", "three"))
                self.assertEqual(states, [(mode, True), (mode, True), ("pro", True)])
                if mode == "leader":
                    self.assertEqual(self.session.leader_role, cli.ModelRole.SONNET)

    def test_model_change_keeps_override_but_saves_original_default(self):
        for default in (False, True):
            with self.subTest(default=default):
                states = self.run_cli(
                    commands=("before", "/yes", "/model use fast second", "after", "/config"),
                    default=default,
                )
                self.assertEqual(states, [("fast", default), ("fast", not default)])
                self.assertIn(f"Auto-approve: {not default}", self.output)
                self.assertEqual(self.saved.role_configs["fast"].use_model, "second")
                agent = self.session.coordinator.agents[cli.ModelRole.FAST]
                self.assertEqual(agent.model_name, "second")

    def test_model_change_keeps_mode_and_leader_role(self):
        states = self.run_cli(commands=("/leader sonnet", "/model use fast second", "after"))
        self.assertEqual(states, [("leader", False)])
        self.assertEqual(self.session.leader_role, cli.ModelRole.SONNET)
        agent = self.session.coordinator.agents[cli.ModelRole.FAST]
        self.assertEqual(agent.model_name, "second")

    def test_temp_directory_and_language_not_persisted_on_model_change(self):
        self.addCleanup(cli.get_i18n().set_language, cli.Language.ZH)
        with TemporaryDirectory() as other:
            self.run_cli(
                "-d", other, "--lang", "en",
                commands=("/config", "/lang", "/model use fast second", "after"),
            )
            self.assertEqual(self.session.working_dir, other)
            self.assertIn("Current language: en", self.output)
            self.assertIn(other, self.output)
            self.assertNotEqual(self.saved.working_directory, other)
            self.assertEqual(self.saved.language, "zh")
            self.assertEqual(self.saved.role_configs["fast"].use_model, "second")

    def test_config_flag_shows_default_not_temporary_override(self):
        self.run_cli("-y", "--config")
        self.assertIn("Auto-approve: False", self.output)
