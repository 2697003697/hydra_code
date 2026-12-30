"""Web 设置失败时的状态隔离，以及规划期间修改执行权限的回归测试。"""

import copy
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from hydra_code import cli
from hydra_code.config import (
    ModelProfile, RoleConfig, get_config_path, load_config, load_config_with_error, save_config,
)
from hydra_code.orchestration.roles import ModelRole
from hydra_code.reasoning import parse_cli_think_spec, parse_reasoning_value
from hydra_code.web.server import create_app
from tests.test_workflow_regressions import TemporaryWorkspace


class WebConfigTransactions(TemporaryWorkspace, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg.models["sample"] = ModelProfile(
            name="sample",
            provider="openai",
            base_url="https://example.test",
            model_name="initial",
            api_key_ref="dpapi:sample",
        )
        save_config(self.cfg)
        app = create_app(config=self.cfg, working_dir=self.root, bootstrap_token="test")
        self.state = app.state.workbench
        self.client = TestClient(app, base_url="http://127.0.0.1:8765")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        auth = self.client.post("/api/auth/bootstrap", json={"token": "test"})
        auth.raise_for_status()
        self.client.headers["Authorization"] = f"Bearer {auth.json()['session_token']}"

    def bind_model(self):
        env = patch.object(os, "environ", os.environ | {"HYDRA_TRANSACTION_TEST": "dummy"})
        env.start()
        self.addCleanup(env.stop)
        candidate = copy.deepcopy(self.state.config)
        candidate.models["sample"].api_key_ref = "env:HYDRA_TRANSACTION_TEST"
        candidate.models["sample"].context_window = 32_768
        candidate.role_configs["fast"] = RoleConfig(
            "fast", use_model="sample", max_tokens=2048, context_window=8192,
            request_timeout=15, api_version="v0",
        )
        self.state.commit_config(candidate)
        return self.state.session.coordinator.agents[ModelRole.FAST]

    def test_save_unchanged_role_binding_keeps_overrides_and_agent_window(self):
        self.assertEqual(self.bind_model().context_window, 8192)
        self.client.put("/api/roles", json={
            "roles": {"fast": "sample", "pro": "sample", "sonnet": "", "opus": ""},
            "role_reasoning_efforts": {"fast": "low"},
        }).raise_for_status()
        for cfg in (self.state.config, load_config()):
            role = cfg.role_configs["fast"]
            self.assertEqual(role.max_tokens, 2048)
            self.assertEqual(role.context_window, 8192)
            self.assertEqual(role.request_timeout, 15)
            self.assertEqual(role.api_version, "v0")
            self.assertEqual(role.reasoning_effort, "low")
        agents = self.state.session.coordinator.agents
        self.assertEqual(agents[ModelRole.FAST].context_window, 8192)
        self.assertEqual(agents[ModelRole.PRO].context_window, 32_768)
        self.client.put("/api/models/sample", json={
            "model_name": "gpt-4o", "context_window": None,
        }).raise_for_status()
        self.assertEqual(agents[ModelRole.FAST].context_window, 8192)
        self.assertEqual(agents[ModelRole.PRO].context_window, 256_000)

    def test_empty_environment_reference_clears_unconfigured_model_on_disk(self):
        candidate = copy.deepcopy(self.state.config)
        candidate.models["sample"].api_key_ref = "env:HYDRA_TEST_UNSET_VARIABLE"
        self.state.commit_config(candidate)
        before = self.client.get("/api/config").json()["models"][0]["secret"]
        self.assertEqual(before["source"], "env")
        self.assertFalse(before["configured"])
        response = self.client.put("/api/models/sample", json={"api_key_ref": ""})
        response.raise_for_status()
        self.assertEqual(response.json()["model"]["secret"]["source"], "none")
        self.assertIsNone(load_config().models["sample"].api_key_ref)

    def test_client_build_failure_and_bad_url_never_commit(self):
        old = self.bind_model()
        original = get_config_path().read_bytes()
        response = self.client.put("/api/models/sample", json={
            "model_name": "new", "base_url": "https://example.test:wrong/v1"
        })
        self.assertEqual(response.status_code, 400)
        with (
            patch("hydra_code.orchestration.coordinator.create_client", side_effect=RuntimeError("boom")),
            patch("hydra_code.web.server.save_config") as save,
        ):
            result = self.client.put("/api/models/sample", json={"model_name": "other"})
        self.assertEqual(result.status_code, 400)
        save.assert_not_called()
        self.assertEqual(get_config_path().read_bytes(), original)
        for obj in (self.state, self.state.session, self.state.session.coordinator):
            self.assertEqual(obj.config.models["sample"].model_name, "initial")
        self.assertIs(self.state.session.coordinator.agents[ModelRole.FAST], old)

    def test_failed_cli_save_closes_only_candidate_clients(self):
        old = self.bind_model()
        staged = SimpleNamespace(aclose=AsyncMock())
        with (
            patch("hydra_code.orchestration.coordinator.create_client", return_value=staged),
            patch("hydra_code.cli.save_config", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            cli._handle_model_think_command(
                self.state.config, self.state.session, ["sample", "default", "low"]
            )
        staged.aclose.assert_awaited_once()
        self.assertIsNone(self.state.config.models["sample"].reasoning_effort)
        self.assertIsNone(load_config().models["sample"].reasoning_effort)
        self.assertIs(self.state.session.coordinator.agents[ModelRole.FAST], old)

    def test_nonfinite_reasoning_rejected_before_save_and_on_legacy_load(self):
        self.assertEqual(parse_reasoning_value('{"items":[1e3, -2.5]}'), {"items": [1000, -2.5]})
        for raw in ("1e309", '{"items":[-1e500]}', '{"items":[NaN]}'):
            with self.assertRaises(ValueError):
                parse_reasoning_value(raw)
            for spec in (raw, "fast=" + raw):
                with self.assertRaises(ValueError):
                    parse_cli_think_spec(spec, ("fast",))
            res = self.client.put("/api/models/sample", json={"reasoning_values": {"high": raw}})
            self.assertEqual(res.status_code, 400)
            res = self.client.put("/api/models/sample", json={"reasoning_effort": raw})
            self.assertEqual(res.status_code, 400)
        cli._handle_model_think_command(
            self.state.config, self.state.session, ["sample", "default", "1e309"]
        )
        self.assertIsNone(load_config().models["sample"].reasoning_effort)
        cli._handle_model_think_command(
            self.state.config, self.state.session, ["sample", "set", "high", "1e309"]
        )
        self.assertEqual(load_config().models["sample"].reasoning_values, {})
        path = get_config_path()
        content = b"models:\n  m:\n    reasoning_values:\n      high: .inf\n"
        path.write_bytes(content)
        _, err = load_config_with_error()
        self.assertIn("Infinity", err)
        self.assertEqual(path.read_bytes(), content)

    def test_plan_keeps_read_only_mode_and_only_restores_committed_settings(self):
        self.state.apply_mode(permission_mode="auto")
        self.state.apply_mode(permission_mode="plan")
        with patch("hydra_code.web.server.save_config", side_effect=OSError("save failed")):
            result = self.client.put("/api/settings", json={"auto_approve": True})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.state.session.permission_mode, "plan")
        self.assertEqual(self.state.last_non_plan_permission_mode, "auto")

        for enabled, expected in ((True, "turbo"), (False, "review")):
            result = self.client.put("/api/settings", json={"auto_approve": enabled})
            result.raise_for_status()
            self.assertEqual(result.json()["state"]["permission_mode"], "plan")
            self.assertEqual(self.state.last_non_plan_permission_mode, expected)
        self.state.apply_mode(plan_mode=False)
        self.assertEqual(self.state.session.permission_mode, "review")

    def test_invalid_model_rejected_before_writing_credentials(self):
        with patch("hydra_code.web.server.credential_store.set_secret") as write:
            result = self.client.post("/api/models", json={
                "name": "other",
                "model_name": "test",
                "base_url": "https://example.test",
                "api_key": "test-only",
                "reasoning_preset": "custom",
                "reasoning_field": "model",
            })
        self.assertEqual(result.status_code, 400)
        write.assert_not_called()

    def test_failed_model_update_cleans_up_only_staged_reference(self):
        with (
            patch("hydra_code.web.server.credential_store.set_secret",
                  side_effect=lambda key_id, _: f"dpapi:{key_id}") as write,
            patch("hydra_code.web.server.credential_store.delete_secret") as remove,
            patch("hydra_code.web.server.save_config", side_effect=OSError("save failed")),
        ):
            result = self.client.put(
                "/api/models/sample", json={"model_name": "changed", "api_key": "test-only"}
            )
        self.assertEqual(result.status_code, 400)
        staged_id = write.call_args.args[0]
        self.assertNotEqual(staged_id, "sample")
        remove.assert_called_once_with(f"dpapi:{staged_id}")
        for config in (self.state.config, load_config()):
            self.assertEqual(config.models["sample"].api_key_ref, "dpapi:sample")
            self.assertEqual(config.models["sample"].model_name, "initial")
