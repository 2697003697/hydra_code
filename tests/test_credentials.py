"""凭据安全存储层（Windows DPAPI / env: / 可选 keyring:）、纯 api_key_ref 配置与 CLI /key 回归测试。"""

import os
import sys
import types
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch

from hydra_code import cli, config as config_module
from hydra_code.credentials import (
    CredentialStore,
    get_secrets_path,
    is_dpapi_available,
    is_valid_secret_ref,
    mask_secret,
    parse_secret_ref,
)


class CredentialStoreTests(TestCase):
    def test_ref_validation_and_masking(self):
        self.assertEqual(parse_secret_ref("dpapi:deepseek-main"), ("dpapi", "deepseek-main"))
        self.assertEqual(parse_secret_ref("keyring:opus.key"), ("keyring", "opus.key"))
        self.assertEqual(parse_secret_ref("env:OPENAI_API_KEY"), ("env", "OPENAI_API_KEY"))
        for bad in ("sk-1234567890", "", "env:bad-name", "dpapi:", "dpapi:bad/id", "unknown:foo", None):
            self.assertFalse(is_valid_secret_ref(bad), f"expected invalid: {bad!r}")

        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("short"), "****")
        self.assertEqual(mask_secret("sk-1234567890abcdef"), "sk-****cdef")

    @skipUnless(sys.platform == "win32" and is_dpapi_available(), "requires Windows DPAPI")
    def test_dpapi_roundtrip_without_plaintext_on_disk(self):
        secret_value = "sk-live-super-secret-value-987654"
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            store = CredentialStore()
            ref = store.set_secret("deepseek-chat", secret_value, backend="dpapi")
            self.assertEqual(ref, "dpapi:deepseek-chat")
            secrets_file = get_secrets_path()
            self.assertTrue(secrets_file.exists())
            raw_disk = secrets_file.read_text(encoding="utf-8")
            self.assertNotIn(secret_value, raw_disk)

            self.assertEqual(store.get_secret(ref), secret_value)
            info = store.describe_ref(ref)
            self.assertTrue(info["configured"])
            self.assertEqual(info["source"], "dpapi")
            self.assertEqual(info["hint"], "sk-****7654")
            self.assertNotIn(secret_value, str(info))

            self.assertTrue(store.delete_secret(ref))
            self.assertIsNone(store.get_secret(ref))
            self.assertFalse(store.delete_secret(ref))

    def test_env_and_optional_keyring_backends(self):
        store = CredentialStore()
        with patch.object(os, "environ", os.environ | {"HYDRA_DEMO_ENV_KEY": "env-secret-123456"}):
            self.assertEqual(store.get_secret("env:HYDRA_DEMO_ENV_KEY"), "env-secret-123456")
            self.assertIsNone(store.get_secret("env:MISSING_HYDRA_ENV_KEY"))
            self.assertIsNone(store.get_secret("sk-raw-plaintext-not-allowed"))

        saved: dict[tuple[str, str], str] = {}

        class _GoodKeyring:
            priority = 5

        fake_keyring = types.SimpleNamespace(
            get_keyring=lambda: _GoodKeyring(),
            set_password=lambda svc, key, val: saved.__setitem__((svc, key), val),
            get_password=lambda svc, key: saved.get((svc, key)),
            delete_password=lambda svc, key: saved.pop((svc, key)),
        )
        with patch.dict(sys.modules, {"keyring": fake_keyring}):
            ref = store.set_secret("m1", "kr-secret-abcdef12", backend="keyring")
            self.assertEqual(ref, "keyring:m1")
            self.assertEqual(store.get_secret(ref), "kr-secret-abcdef12")
            self.assertTrue(store.delete_secret(ref))
            self.assertIsNone(store.get_secret(ref))


class ConfigRefOnlyTests(TestCase):
    def test_plaintext_api_key_is_ignored_and_never_saved(self):
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            cfg = config_module.parse_config({
                "models": {
                    "legacy": {
                        "provider": "openai",
                        "api_key": "sk-should-be-ignored-12345",
                        "base_url": "https://test.invalid",
                        "model_name": "m1",
                    },
                },
                "roles": {"fast": "legacy"},
            })
            self.assertFalse(cfg.has_role_configured("fast"))
            self.assertIsNone(cfg.get_role_config("fast")[0])
            config_module.save_config(cfg)
            saved_text = config_module.get_config_path().read_text(encoding="utf-8")
            self.assertNotIn("api_key:", saved_text)
            self.assertNotIn("sk-should-be-ignored", saved_text)

            config_module.get_config_path().unlink()
            config_module.create_sample_config()
            sample = config_module.get_config_path().read_text(encoding="utf-8")
            self.assertIn("api_key_ref:", sample)
            self.assertNotIn("\n    api_key:", sample)


class CliKeyCommandTests(IsolatedAsyncioTestCase):
    @skipUnless(sys.platform == "win32" and is_dpapi_available(), "requires Windows DPAPI")
    async def test_slash_key_set_status_and_delete(self):
        secret = "sk-cli-roundtrip-secret-9988"
        with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)):
            cfg = config_module.parse_config({
                "working_directory": root,
                "single_model_mode": True,
                "roles": {"fast": "demo"},
                "models": {
                    "demo": {
                        "provider": "openai",
                        "base_url": "https://test.invalid",
                        "model_name": "demo-model",
                    }
                },
            })
            config_module.save_config(cfg)
            buf = StringIO()
            with (
                patch("hydra_code.orchestration.coordinator.create_client"),
                patch("hydra_code.cli.getpass.getpass", return_value=secret),
                patch.object(cli.Prompt, "ask", side_effect=["/key set demo", "/key status", "/key delete demo", "/exit"]),
                redirect_stdout(buf),
            ):
                await cli.run_interactive(cfg, working_dir=Path(root))

            output = buf.getvalue()
            self.assertNotIn(secret, output)
            self.assertIn("dpapi:demo", output)
            self.assertIn("9988", output)
            reloaded = config_module.load_config()
            self.assertIsNone(reloaded.models["demo"].api_key_ref)
            self.assertFalse(reloaded.has_role_configured("fast"))

    def test_temp_filename_no_double_dot_and_hydra_home_override(self):
        from hydra_code import credentials, session_store

        with TemporaryDirectory() as root:
            target = Path(root) / "custom_hydra"
            with patch.object(os, "environ", os.environ | {"HYDRA_HOME": str(target)}):
                self.assertEqual(config_module.get_config_path(), target / config_module.CONFIG_FILE_NAME)
                self.assertEqual(get_secrets_path(), target / credentials.SECRETS_FILE_NAME)
                self.assertEqual(session_store.get_sessions_dir(), target / session_store.SESSIONS_DIR_NAME)

                captured: list[str] = []
                orig_replace = os.replace

                def _spy_replace(src, dst):
                    captured.append(Path(src).name)
                    return orig_replace(src, dst)

                with patch("hydra_code.credentials.os.replace", side_effect=_spy_replace), patch(
                    "hydra_code.config.os.replace", side_effect=_spy_replace
                ):
                    credentials._save_dpapi_store({"k": "v"})
                    config_module.save_config(config_module.Config())

                self.assertEqual(len(captured), 2)
                for name in captured:
                    self.assertFalse(name.startswith(".."), f"unexpected double-dot tmp file: {name}")
                    self.assertTrue(name.startswith("."))
