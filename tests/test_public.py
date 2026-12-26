#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автотесты публичного шлюза Claude-Gateway.

Работают офлайн (0 токенов провайдера): обращения к Связке ключей замоканы или
направлены во временную папку. Временные папки после тестов переносятся в Корзину
(используются только стандартные переносы shutil.move, без удаления rm).
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gateway  # noqa: E402
import install as cg_install  # noqa: E402


class BaseTmpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="claude-gateway-test-")

    def tearDown(self):
        trash = os.path.expanduser("~/.Trash")
        dest = os.path.join(trash, "claude-gateway-test-%d-%d" % (int(time.time()), os.getpid()))
        try:
            shutil.move(self.tmp, dest)
        except OSError:
            pass


class TranslationTests(unittest.TestCase):
    def test_alias_mapping(self):
        aliases = {"claude-haiku-5-5": "deepseek/deepseek-v4.1-flash-1214"}
        self.assertEqual(gateway.map_model("claude-haiku-5-5", aliases), "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(gateway.map_model("unknown/model", aliases), "unknown/model")

    def test_route_selection_openai_for_non_anthropic(self):
        self.assertEqual(gateway.route_for_model("deepseek/deepseek-v4.1-flash-1214"), gateway.ROUTE_OPENAI)
        self.assertEqual(gateway.route_for_model("anthropic/claude-haiku-5.5"), gateway.ROUTE_ANTHROPIC)

    def test_anthropic_request_to_openai(self):
        payload = {
            "model": "claude-haiku-5-5",
            "max_tokens": 64,
            "system": "Ты помощник.",
            "messages": [{"role": "user", "content": "Скажи ок"}],
        }
        out = gateway.anthropic_to_openai_request(payload, {}, stream=False)
        body = out["body"]
        self.assertFalse(body.get("stream", False))
        roles = [m["role"] for m in body["messages"]]
        self.assertIn("system", roles)
        self.assertIn("user", roles)

    def test_openai_response_to_anthropic(self):
        resp = {
            "id": "chatcmpl-test1", "object": "chat.completion", "created": 1700000000,
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Ок"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }
        ant = gateway.openai_response_to_anthropic(resp, "claude-haiku-5-5")
        self.assertEqual(ant["type"], "message")
        self.assertEqual(ant["role"], "assistant")
        self.assertEqual(ant["content"][0]["type"], "text")
        self.assertEqual(ant["content"][0]["text"], "Ок")


class SecretHandlingTests(unittest.TestCase):
    def test_local_token_from_env(self):
        with mock.patch.dict(os.environ, {"GATEWAY_LOCAL_TOKEN": " env-token "}, clear=False):
            self.assertEqual(gateway.resolve_local_token(), "env-token")

    def test_local_token_from_keychain_db_env(self):
        fake_res = subprocess_completed(0, "kc-token\n")
        with mock.patch.dict(os.environ, {"CGW_KEYCHAIN_DB": "/tmp/test.keychain-db", "GATEWAY_LOCAL_TOKEN": ""}, clear=False):
            with mock.patch("gateway.subprocess.run", return_value=fake_res) as run_mock:
                val = gateway.read_keychain_key("some/tag")
                self.assertEqual(val, "kc-token")
                cmd = run_mock.call_args[0][0]
                self.assertEqual(cmd[-1], "/tmp/test.keychain-db")

    def test_read_upstream_config_env_priority(self):
        with mock.patch.dict(os.environ, {"UPSTREAM_API_KEY": "env-key-1", "UPSTREAM_BASE_URL": "https://routerai.ru/api/v1"}, clear=False):
            base, key, source = gateway.read_upstream_config()
            self.assertEqual(key, "env-key-1")
            self.assertEqual(source, "env")
            self.assertTrue(base.endswith("/api/v1"))


def subprocess_completed(rc, out):
    class R:
        pass
    r = R()
    r.returncode = rc
    r.stdout = out
    r.stderr = ""
    return r


class InstallConfigTests(BaseTmpTest):
    def _args(self):
        profile = os.path.join(self.tmp, "profile")
        state = os.path.join(self.tmp, "install_state.json")
        argv = [
            "--create-if-missing",
            "--config", os.path.join(profile, "claude_desktop_config.json"),
            "--library-dir", os.path.join(profile, "configLibrary"),
            "--state", state,
            "--token", "test-local-token-123456789",
        ]
        return argv, profile, state

    def test_models_json_passes_client_filter(self):
        models = cg_install.load_models()
        self.assertTrue(len(models) >= 1)
        for m in models:
            self.assertTrue(cg_install.passes_client_filter(m["name"]), m["name"])
        self.assertFalse(cg_install.passes_client_filter("deepseek/deepseek-v4-pro"))

    def test_install_creates_valid_profile_and_dry_run_hides_token(self):
        argv, profile, state = self._args()
        with mock.patch.dict(os.environ, {"CGW_TOKEN_KEYCHAIN_TAG": "test-nonexistent-token-tag"}):
            with mock.patch("install.write_keychain_secret", return_value=True):
                rc = cg_install.main(argv)
                self.assertEqual(rc, 0)

        cfg_path = os.path.join(profile, "claude_desktop_config.json")
        self.assertTrue(os.path.exists(cfg_path))
        mode = os.stat(cfg_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        self.assertEqual(cfg["deploymentMode"], "3p")
        self.assertEqual(cfg["inferenceProvider"], "gateway")
        self.assertTrue(cfg["inferenceGatewayBaseUrl"].startswith("https://127.0.0.1:"))
        self.assertIsInstance(cfg["inferenceModels"], list)
        self.assertTrue(cg_install.is_valid_inference_models(cfg["inferenceModels"]))

        meta = json.load(open(os.path.join(profile, "configLibrary", "_meta.json"), encoding="utf-8"))
        rec_path = os.path.join(profile, "configLibrary", meta["appliedId"] + ".json")
        rec = json.load(open(rec_path, encoding="utf-8"))
        self.assertEqual(rec["inferenceGatewayBaseUrl"], cfg["inferenceGatewayBaseUrl"])
        self.assertNotIn("deploymentMode", rec)

        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"CGW_TOKEN_KEYCHAIN_TAG": "test-nonexistent-token-tag"}):
            with mock.patch("install.read_keychain_secret", return_value=""):
                with redirect_stdout(buf):
                    cg_install.main(argv + ["--dry-run"])
        out = buf.getvalue()
        self.assertNotIn("test-local-token-123456789", out)
        self.assertIn("<скрыто>", out)

    def test_uninstall_restores_previous_values(self):
        profile = os.path.join(self.tmp, "profile")
        os.makedirs(profile)
        cfg_path = os.path.join(profile, "claude_desktop_config.json")
        state = os.path.join(self.tmp, "install_state.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"preferences": {"a": 1}, "inferenceProvider": "first_party_old"}, fh)
        base_args = ["--config", cfg_path, "--library-dir", os.path.join(profile, "configLibrary"), "--state", state]
        with mock.patch("install.write_keychain_secret", return_value=True):
            cg_install.main(base_args + ["--token", "tok-1"])
            after_install = json.load(open(cfg_path, encoding="utf-8"))
            self.assertEqual(after_install["inferenceProvider"], "gateway")
            cg_install.main(base_args + ["--uninstall"])
        restored = json.load(open(cfg_path, encoding="utf-8"))
        self.assertEqual(restored.get("preferences"), {"a": 1})
        self.assertEqual(restored.get("inferenceProvider"), "first_party_old")
        self.assertNotIn("inferenceGatewayBaseUrl", restored)


if __name__ == "__main__":
    unittest.main()
