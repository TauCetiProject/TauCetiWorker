#!/usr/bin/env python3
"""Offline controls for the macOS configured-file route's metadata check."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import agents, quota
from tauceti_worker.config import NoProgress


class FileKeychain(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(
            os.environ,
            {"CLAUDE_CONFIG_DIR": "/tmp/worker agent", "TAUCETI_CLAUDE_USAGE_CREDENTIALS": "/tmp/usage.json"},
            clear=True,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.platform = patch.object(sys, "platform", "darwin")
        self.platform.start()
        self.addCleanup(self.platform.stop)

    def test_absent_checks_metadata_only_with_bound(self):
        with patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=44)) as run:
            self.assertIsNone(quota.claude_file_keychain_problem(os.environ.get("CLAUDE_CONFIG_DIR")))
        service = "Claude Code-credentials-" + hashlib.sha256(b"/tmp/worker agent").hexdigest()[:8]
        self.assertEqual(
            run.call_args_list,
            [
                call(
                    ["/usr/bin/security", "find-generic-password", "-s", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                for name in (service, service.replace("-credentials", ""))
            ],
        )

    def test_existing_item_refuses_without_reading_secret(self):
        with patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)):
            problem = quota.claude_file_keychain_problem(os.environ.get("CLAUDE_CONFIG_DIR"))
        self.assertIn("shadows", problem)
        self.assertIn("dedicated", problem)

    def test_unknown_or_unavailable_is_not_absence(self):
        for code in (1, 36, 50):
            with self.subTest(code=code):
                with patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=code)):
                    self.assertIn(
                        "cannot verify", quota.claude_file_keychain_problem(os.environ.get("CLAUDE_CONFIG_DIR"))
                    )
        for error in (OSError("missing"), subprocess.TimeoutExpired("security", 5)):
            with self.subTest(error=type(error).__name__):
                with patch.object(quota.subprocess, "run", side_effect=error):
                    self.assertIn(
                        "cannot verify", quota.claude_file_keychain_problem(os.environ.get("CLAUDE_CONFIG_DIR"))
                    )

    def test_legacy_api_item_also_refuses_the_claimed_subscription_file_route(self):
        with patch.object(
            quota.subprocess,
            "run",
            side_effect=[types.SimpleNamespace(returncode=44), types.SimpleNamespace(returncode=0)],
        ) as run:
            self.assertIn("shadows", quota.claude_file_keychain_problem(os.environ["CLAUDE_CONFIG_DIR"]))
        self.assertEqual(run.call_count, 2)
        self.assertTrue(run.call_args.args[0][-1].startswith("Claude Code-"))
        self.assertNotIn("credentials", run.call_args.args[0][-1])
        self.assertNotIn("-w", run.call_args.args[0])

    def test_second_service_unknown_and_timeout_are_not_absence(self):
        for outcome in (types.SimpleNamespace(returncode=36), subprocess.TimeoutExpired("security", 5)):
            with (
                self.subTest(outcome=outcome),
                patch.object(quota.subprocess, "run", side_effect=[types.SimpleNamespace(returncode=44), outcome]),
            ):
                self.assertIn("cannot verify", quota.claude_file_keychain_problem(os.environ["CLAUDE_CONFIG_DIR"]))

    def test_service_hash_normalizes_unicode_without_resolving_the_exported_path(self):
        directory = "/tmp/../tmp/cafe\u0301"
        with patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=44)) as run:
            self.assertIsNone(quota.claude_file_keychain_problem(directory))
        suffix = hashlib.sha256("/tmp/../tmp/caf\u00e9".encode()).hexdigest()[:8]
        self.assertEqual(
            [entry.args[0][-1] for entry in run.call_args_list],
            ["Claude Code-credentials-" + suffix, "Claude Code-" + suffix],
        )

    def test_secure_storage_override_refuses_before_metadata_or_native_launch(self):
        for override in ("", "/tmp/operator"):
            with (
                self.subTest(override=override),
                patch.dict(os.environ, CLAUDE_SECURESTORAGE_CONFIG_DIR=override),
                patch.object(quota.subprocess, "run", side_effect=AssertionError("override must refuse before query")),
                patch.object(quota, "claude_file_credential_problem", return_value=None),
            ):
                self.assertIn("CLAUDE_SECURESTORAGE_CONFIG_DIR", quota.claude_file_keychain_problem("/tmp/agent"))
                with self.assertRaisesRegex(NoProgress, "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
                    agents.host_agent_launch("do not launch", "claude")

    def test_host_store_override_refuses_before_other_io(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        with (
            patch.dict(os.environ, CLAUDE_SECURESTORAGE_CONFIG_DIR="/tmp/operator"),
            patch.object(quota, "claude_file_credential_problem", side_effect=AssertionError("file read")),
            patch.object(quota.subprocess, "run", side_effect=AssertionError("Keychain or model read")),
            patch.object(quota, "_http_get_json", side_effect=AssertionError("usage read")),
        ):
            with self.assertRaisesRegex(NoProgress, "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
                agents.host_agent_launch("do not launch", "claude")
            reader = quota.Quota(cfg)
            for cache_only in (False, True):
                reader._cache_only = cache_only
                self.assertIn("CLAUDE_SECURESTORAGE_CONFIG_DIR", reader._claude_launch_credential_unusable())

    def test_linux_keeps_the_unchanged_launch_and_file_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            cfg = types.SimpleNamespace(home=directory, quota_cache=directory / "cache")
            (directory / ".config.json").write_text(json.dumps({"primaryApiKey": "synthetic-console-key"}))
            (directory / ".claude.json").write_text(json.dumps({"primaryApiKey": "synthetic-console-key"}))
            for route in ("environment", "file"):
                with (
                    self.subTest(route=route),
                    patch.object(sys, "platform", "linux"),
                    patch.dict(
                        os.environ,
                        CLAUDE_CONFIG_DIR=str(directory),
                        CLAUDE_SECURESTORAGE_CONFIG_DIR="/tmp/operator",
                        TAUCETI_CLAUDE_AGENT_CREDENTIAL=route,
                    ),
                    patch.object(quota, "claude_file_credential_problem", return_value="file verdict") as check,
                    patch.object(quota.subprocess, "run", side_effect=AssertionError("Keychain read")),
                ):
                    argv, env = agents.host_agent_argv("launch", "claude", prompt_on_stdin=False)
                    self.assertEqual(agents.host_agent_launch("launch", "claude"), (argv, env, None))
                    self.assertEqual(quota.Quota(cfg)._claude_launch_credential_unusable(), "file verdict")
                    check.assert_called_once_with(directory / ".credentials.json", renewable=route == "environment")

    def test_saved_console_keys_in_either_selected_config_refuse_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            cfg = types.SimpleNamespace(home=directory, quota_cache=directory / "cache")
            for name in (".config.json", ".claude.json"):
                saved = directory / name
                saved.write_text(json.dumps({"primaryApiKey": "synthetic-console-key"}))
                try:
                    with (
                        self.subTest(name=name),
                        patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(directory)),
                        patch.object(quota, "claude_file_credential_problem", side_effect=AssertionError("file read")),
                        patch.object(quota.subprocess, "run", side_effect=AssertionError("Keychain or model read")),
                        patch.object(quota, "_http_get_json", side_effect=AssertionError("usage read")),
                    ):
                        with self.assertRaisesRegex(NoProgress, "saved Console API key"):
                            agents.host_agent_launch("do not launch", "claude")
                        reader = quota.Quota(cfg)
                        for cache_only in (False, True):
                            reader._cache_only = cache_only
                            self.assertIn("saved Console API key", reader._claude_launch_credential_unusable())
                        agents.validate_host_agent_credentials(
                            "claude", {"CLAUDE_CONFIG_DIR": str(directory), "TAUCETI_CLAUDE_BILLING": "api"}
                        )
                        agents.validate_host_agent_credentials(
                            "claude", {"CLAUDE_CONFIG_DIR": str(directory), "CLAUDE_CODE_OAUTH_TOKEN": "selected"}
                        )
                finally:
                    saved.unlink()

    def test_saved_console_default_paths_and_unrelated_config_are_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            (home / ".claude").mkdir()
            for name in (".claude/.config.json", ".claude.json"):
                saved = home / name
                saved.write_text(json.dumps({"primaryApiKey": "synthetic-console-key"}))
                with patch.object(Path, "home", return_value=home):
                    self.assertIn("saved Console API key", quota.claude_saved_api_key_problem(None))
                saved.write_text(json.dumps({"theme": "dark", "primaryApiKey": ""}))
                with patch.object(Path, "home", return_value=home):
                    self.assertIsNone(quota.claude_saved_api_key_problem(None))

    def test_host_metadata_uses_child_environment_and_keeps_environment_token_exception(self):
        with (
            patch.object(quota, "claude_file_credential_problem", return_value=None),
            patch.object(quota.subprocess, "run", side_effect=AssertionError("override must refuse before query")),
        ):
            with self.assertRaisesRegex(NoProgress, "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
                agents.validate_host_agent_credentials("claude", {"CLAUDE_SECURESTORAGE_CONFIG_DIR": ""})
            agents.validate_host_agent_credentials(
                "claude", {"CLAUDE_SECURESTORAGE_CONFIG_DIR": "", "CLAUDE_CODE_OAUTH_TOKEN": "selected-token"}
            )
            agents.validate_host_agent_credentials(
                "claude", {"CLAUDE_SECURESTORAGE_CONFIG_DIR": "", "TAUCETI_CLAUDE_BILLING": "api"}
            )

    def test_unset_feature_and_linux_do_not_query_keychain(self):
        for platform, usage in (("linux", "/tmp/usage.json"), ("darwin", "")):
            with (
                patch.object(sys, "platform", platform),
                patch.dict(os.environ, TAUCETI_CLAUDE_USAGE_CREDENTIALS=usage),
                patch.object(quota.subprocess, "run") as run,
            ):
                self.assertIsNone(quota.claude_file_keychain_problem(os.environ.get("CLAUDE_CONFIG_DIR")))
                run.assert_not_called()

    def test_private_file_launch_does_not_query_host_keychain(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        blob = {"claudeAiOauth": {"accessToken": "synthetic-agent", "expiresAt": (time.time() + 3600) * 1000}}
        with (
            patch.dict(
                os.environ,
                TAUCETI_CLAUDE_AGENT_CREDENTIAL="file",
                CLAUDE_CODE_OAUTH_TOKEN="host-only",
                CLAUDE_SECURESTORAGE_CONFIG_DIR="/tmp/operator",
            ),
            patch.object(quota, "_read_json_file", return_value=blob),
            patch.object(quota.subprocess, "run", side_effect=AssertionError("private route queried host Keychain")),
        ):
            self.assertIsNone(quota.Quota(cfg)._claude_launch_credential_unusable())

    def test_cache_only_file_observation_does_not_poll_keychain(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        reader = quota.Quota(cfg)
        reader._cache_only = True
        blob = {"claudeAiOauth": {"accessToken": "synthetic-agent", "expiresAt": (time.time() + 3600) * 1000}}
        with (
            patch.object(quota, "_read_json_file", return_value=blob),
            patch.object(quota.subprocess, "run", side_effect=AssertionError("cache-only Keychain read")),
        ):
            self.assertIsNone(reader._claude_launch_credential_unusable())

    def test_native_host_launch_refuses_found_and_unknown_shadow(self):
        blob = {"claudeAiOauth": {"accessToken": "synthetic-agent", "expiresAt": (time.time() + 3600) * 1000}}
        for code in (0, 36):
            with (
                self.subTest(code=code),
                patch.object(quota, "_read_json_file", return_value=blob),
                patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=code)) as run,
            ):
                with self.assertRaises(NoProgress):
                    agents.host_agent_launch("do not launch", "claude")
            self.assertNotIn("-w", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_binary_inspection_does_not_validate_credentials(self):
        from tauceti_worker import work_units

        with (
            patch.object(quota.subprocess, "run", side_effect=AssertionError("binary inspection read credentials")),
            patch.object(quota, "_read_json_file", side_effect=AssertionError("binary inspection read file")),
        ):
            self.assertEqual(work_units._host_agent_binary("fix", "claude"), "claude")

    def test_normal_quota_read_refuses_shadow_before_usage_request(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        blob = {"claudeAiOauth": {"accessToken": "synthetic-agent", "expiresAt": (time.time() + 3600) * 1000}}
        with (
            patch.object(quota, "claude_usage_configuration_problem", return_value=None),
            patch.object(quota, "_read_json_file", return_value=blob),
            patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)),
            patch.object(quota, "_http_get_json", side_effect=AssertionError("usage read before route refusal")),
        ):
            provider = quota.Quota(cfg).claude()
        self.assertFalse(provider.available)
        self.assertIn("shadows", provider.error)

    def test_default_service_is_explicit_and_unhashed(self):
        with patch.object(quota.subprocess, "run", return_value=types.SimpleNamespace(returncode=44)) as run:
            self.assertIsNone(quota.claude_file_keychain_problem(None))
        self.assertEqual(
            [entry.args[0][-1] for entry in run.call_args_list], ["Claude Code-credentials", "Claude Code"]
        )

    def test_mac_file_cannot_rely_on_renewal(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        blob = {"claudeAiOauth": {"accessToken": "synthetic-agent", "expiresAt": 1, "refreshToken": "not-owned-here"}}
        with patch.object(quota, "_read_json_file", return_value=blob):
            self.assertIn("expired", quota.Quota(cfg)._claude_launch_credential_unusable())

    def test_mac_file_identity_mismatch_is_not_silently_an_operator_assertion(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))

        def read(path):
            name = "usage-account" if Path(path).resolve() == Path("/tmp/usage.json").resolve() else "agent-account"
            return {"claudeAiOauth": {"accessToken": name, "account": {"uuid": name}}}

        with patch.object(quota, "_read_json_file", side_effect=read):
            self.assertIn("different accounts", quota.claude_usage_configuration_problem(cfg))

    def test_host_environment_token_does_not_use_file_or_keychain(self):
        cfg = types.SimpleNamespace(home=Path("/tmp/home"), quota_cache=Path("/tmp/cache"))
        with (
            patch.dict(os.environ, TAUCETI_CLAUDE_AGENT_CREDENTIAL="environment", CLAUDE_CODE_OAUTH_TOKEN="host-only"),
            patch.object(quota, "_read_json_file", side_effect=AssertionError("unused file read")),
            patch.object(quota.subprocess, "run", side_effect=AssertionError("unused Keychain read")),
        ):
            self.assertIsNone(quota.Quota(cfg)._claude_launch_credential_unusable())


if __name__ == "__main__":
    unittest.main()
