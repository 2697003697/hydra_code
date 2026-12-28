"""Web 设置失败时的状态隔离，以及规划期间修改执行权限的回归测试。"""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from hydra_code.config import ModelProfile, load_config, save_config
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
        self.client.get("/api/auth/bootstrap?token=test").raise_for_status()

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
