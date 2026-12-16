from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import email_agently_keepalive as keepalive


def _proc(payload, returncode=0, stderr="tip: ignored"):
    stdout = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _ok_payload(expires="2026-12-17T00:00:00Z"):
    return {
        "ok": True,
        "data": {
            "app_id": "cli_test",
            "expires_at": expires,
            "granted_at": "2026-12-16T00:00:00Z",
            "refresh_at": "2026-12-16T12:00:00Z",
            "status": "refreshed",
            "storage": "encrypted file keychain",
            "token_status": "valid",
        },
    }


def _error_payload(error_type, message):
    return {"ok": False, "error": {"type": error_type, "message": message}}


class FakeRunner:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), dict(kwargs)))
        item = self.responses.pop(0) if self.responses else _ok_payload()
        if isinstance(item, Exception):
            raise item
        return item


class KeepaliveSettingsTests(unittest.TestCase):
    def test_defaults_are_enabled_and_cover_hermes_workspace(self):
        cfg = keepalive.settings({})
        self.assertTrue(cfg["enabled"])
        self.assertEqual(12.0, cfg["interval_hours"])
        self.assertEqual(30.0, cfg["timeout_seconds"])
        self.assertEqual(["hermes"], cfg["workspaces"])
        self.assertTrue(cfg["alert_on_failure"])

    def test_config_defaults_and_template_carry_the_section(self):
        import email_config

        block = email_config.DEFAULT_CONFIG["agently_keepalive"]
        self.assertEqual(["hermes"], block["workspaces"])
        self.assertTrue(block["enabled"])
        template = json.loads((ROOT / "references" / "email_watchdog_config.template.json").read_text(encoding="utf-8"))
        self.assertEqual(block["workspaces"], template["agently_keepalive"]["workspaces"])
        self.assertEqual(block["interval_hours"], template["agently_keepalive"]["interval_hours"])

    def test_overrides_are_normalized(self):
        cfg = keepalive.settings({
            "agently_keepalive": {
                "enabled": "false",
                "interval_hours": "0.5",
                "timeout_seconds": 999,
                "workspaces": "hermes, default, hermes, ",
                "alert_on_failure": "off",
                "cli": " /opt/bin/agently-cli ",
            }
        })
        self.assertFalse(cfg["enabled"])
        self.assertEqual(0.5, cfg["interval_hours"])
        self.assertEqual(120.0, cfg["timeout_seconds"])
        self.assertEqual(["hermes", "default"], cfg["workspaces"])
        self.assertFalse(cfg["alert_on_failure"])
        self.assertEqual("/opt/bin/agently-cli", cfg["cli"])

    def test_garbage_values_fall_back(self):
        cfg = keepalive.settings({"agently_keepalive": {"interval_hours": "nope", "timeout_seconds": 1, "workspaces": []}})
        self.assertEqual(12.0, cfg["interval_hours"])
        self.assertEqual(5.0, cfg["timeout_seconds"])
        self.assertEqual([], cfg["workspaces"])


class RefreshStoreTests(unittest.TestCase):
    def test_success_sets_workspace_env_and_drops_session_id(self):
        runner = FakeRunner([_proc(_ok_payload())])
        base_env = {"HOME": "/opt/data", "HERMES_SESSION_ID": "transient", "PATH": "/usr/bin"}
        result = keepalive.refresh_store("hermes", "/usr/local/bin/agently-cli", timeout=17, runner=runner, base_env=base_env)
        self.assertEqual("ok", result["status"])
        self.assertEqual("2026-12-17T00:00:00Z", result["expires_at"])
        self.assertEqual("2026-12-16T12:00:00Z", result["refresh_at"])
        cmd, kwargs = runner.calls[0]
        self.assertEqual(["/usr/local/bin/agently-cli", "auth", "refresh"], cmd)
        self.assertEqual("hermes", kwargs["env"]["AGENTLY_WORKSPACE"])
        self.assertNotIn("HERMES_SESSION_ID", kwargs["env"])
        self.assertEqual(17, kwargs["timeout"])
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])

    def test_invalid_grant_is_classified(self):
        runner = FakeRunner([_proc(_error_payload("invalid_grant", "refresh token is invalid or expired, please re-authenticate"))])
        result = keepalive.refresh_store("default", "agently-cli", runner=runner)
        self.assertEqual("invalid_grant", result["status"])
        self.assertEqual("invalid_grant", result["error_type"])

    def test_auth_error_is_not_logged_in(self):
        runner = FakeRunner([_proc(_error_payload("auth", "authorization required"))])
        result = keepalive.refresh_store("default", "agently-cli", runner=runner)
        self.assertEqual("not_logged_in", result["status"])

    def test_timeout_is_classified(self):
        runner = FakeRunner([subprocess.TimeoutExpired(["agently-cli", "auth", "refresh"], 30)])
        result = keepalive.refresh_store("default", "agently-cli", timeout=30, runner=runner)
        self.assertEqual("timeout", result["status"])

    def test_json_with_trailing_text_is_parsed(self):
        runner = FakeRunner([_proc(json.dumps(_ok_payload()) + "\ntip: next")])
        result = keepalive.refresh_store("default", "agently-cli", runner=runner)
        self.assertEqual("ok", result["status"])

    def test_non_json_failure_is_error_and_redacts_secrets(self):
        runner = FakeRunner([_proc("not json token: abcdef123", returncode=3, stderr="refresh_token=zzz999")])
        result = keepalive.refresh_store("default", "agently-cli", runner=runner)
        self.assertEqual("error", result["status"])
        self.assertEqual("exit_3", result["error_type"])
        self.assertNotIn("abcdef123", result["error"])
        self.assertNotIn("zzz999", result["error"])

    def test_error_message_redacts_tokens(self):
        runner = FakeRunner([_proc(_error_payload("server_error", "bad token=super-secret-value"))])
        result = keepalive.refresh_store("default", "agently-cli", runner=runner)
        self.assertEqual("error", result["status"])
        self.assertNotIn("super-secret-value", result["error"])
        self.assertIn("<redacted>", result["error"])


class TickTests(unittest.TestCase):
    def _config(self, **overrides):
        block = {"enabled": True, "interval_hours": 12, "timeout_seconds": 10, "workspaces": ["default", "hermes"], "alert_on_failure": True, "cli": "/fake/agently-cli"}
        block.update(overrides)
        return {"agently_keepalive": block}

    def _tick(self, tmp, responses, **kwargs):
        runner = FakeRunner(responses)
        cfg = self._config(**kwargs.pop("cfg", {}))
        with mock.patch.object(keepalive, "_resolve_cli", return_value=cfg["agently_keepalive"]["cli"]):
            result = keepalive.tick(
                cfg,
                state_path=Path(tmp) / "agently_keepalive.json",
                runner=runner,
                **kwargs,
            )
        return result, runner

    def test_first_tick_refreshes_then_waits_for_interval(self):
        with tempfile.TemporaryDirectory() as td:
            t0 = datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8)))
            result, runner = self._tick(td, [_proc(_ok_payload("2026-12-16T15:00:00Z")), _proc(_ok_payload("2026-12-16T15:00:00Z"))], now=t0)
            self.assertTrue(result["ran"])
            self.assertEqual(2, len(runner.calls))
            self.assertEqual([], result["alerts"])
            summary = result["summary"]
            self.assertEqual("ok", summary["stores"]["default"]["status"])
            self.assertEqual("2026-12-16T15:00:00Z", summary["stores"]["default"]["expires_at"])
            self.assertEqual("ok", summary["last_result"])
            state = json.loads((Path(td) / "agently_keepalive.json").read_text(encoding="utf-8"))
            self.assertEqual("2026-12-16T22:00:00+08:00", state["last_tick_at"])

            runner2 = FakeRunner([])
            runner3 = FakeRunner([_proc(_ok_payload()), _proc(_ok_payload())])
            with mock.patch.object(keepalive, "_resolve_cli", return_value="/fake/agently-cli"):
                result2 = keepalive.tick(self._config(), state_path=Path(td) / "agently_keepalive.json", runner=runner2, now=t0 + timedelta(hours=1))
                result3 = keepalive.tick(self._config(), state_path=Path(td) / "agently_keepalive.json", runner=runner3, now=t0 + timedelta(hours=1), force=True)
            self.assertFalse(result2["ran"])
            self.assertEqual("not_due", result2["reason"])
            self.assertEqual([], runner2.calls)
            self.assertTrue(result3["ran"])
            self.assertEqual(2, len(runner3.calls))

    def test_invalid_grant_alerts_once_per_failure_cycle(self):
        with tempfile.TemporaryDirectory() as td:
            base = datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8)))
            responses = [
                _proc(_ok_payload()),  # default ok
                _proc(_error_payload("invalid_grant", "refresh token is invalid or expired, please re-authenticate")),  # hermes fails
            ]
            result, _ = self._tick(td, responses, now=base)
            self.assertEqual(1, len(result["alerts"]))
            alert = result["alerts"][0]
            self.assertEqual("hermes", alert["workspace"])
            self.assertEqual("invalid_grant", alert["error_type"])
            self.assertIn("Agently 授权保活失败", alert["text"])
            self.assertIn("`hermes`", alert["text"])
            self.assertEqual("agently_keepalive_alert", alert["metadata"]["kind"])
            self.assertEqual("attention", result["summary"]["last_result"])
            self.assertTrue(result["summary"]["stores"]["hermes"]["alerted"])

            # Same failure on next forced tick: refresh is retried but no duplicate alert.
            result_again, runner_again = self._tick(
                td,
                [
                    _proc(_ok_payload()),
                    _proc(_error_payload("invalid_grant", "refresh token is invalid or expired, please re-authenticate")),
                ],
                now=base + timedelta(hours=12),
            )
            self.assertTrue(result_again["ran"])
            self.assertEqual(2, len(runner_again.calls))
            self.assertEqual([], result_again["alerts"])

            # Recovery clears alert state.
            result_recovered, _ = self._tick(td, [_proc(_ok_payload()), _proc(_ok_payload())], now=base + timedelta(hours=24))
            self.assertEqual([], result_recovered["alerts"])
            self.assertEqual("ok", result_recovered["summary"]["last_result"])
            self.assertFalse(result_recovered["summary"]["stores"]["hermes"]["alerted"])

            # A new failure after recovery alerts again with a fresh id/text.
            result_new, _ = self._tick(
                td,
                [_proc(_ok_payload()), _proc(_error_payload("invalid_grant", "refresh token is invalid or expired"))],
                now=base + timedelta(hours=36),
            )
            self.assertEqual(1, len(result_new["alerts"]))
            self.assertNotEqual(alert["alert_id"], result_new["alerts"][0]["alert_id"])
            self.assertNotEqual(alert["text"], result_new["alerts"][0]["text"])

    def test_unused_workspace_is_silent_but_lost_credentials_alert(self):
        with tempfile.TemporaryDirectory() as td:
            base = datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8)))
            auth_err = _proc(_error_payload("auth", "authorization required"))
            result, _ = self._tick(td, [_proc(_ok_payload()), auth_err], now=base)
            self.assertEqual([], result["alerts"])
            self.assertEqual("not_logged_in", result["summary"]["stores"]["hermes"]["status"])
            self.assertEqual(0, result["summary"]["stores"]["hermes"]["consecutive_failures"])
            self.assertEqual("ok", result["summary"]["last_result"])

            # healthy history followed by missing credentials should alert
            state_path = Path(td) / "agently_keepalive.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["stores"]["hermes"]["last_ok_at"] = "2026-12-16T21:00:00+08:00"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            result2, _ = self._tick(td, [_proc(_ok_payload()), auth_err], now=base + timedelta(hours=12))
            self.assertEqual(1, len(result2["alerts"]))
            self.assertEqual("not_logged_in", result2["alerts"][0]["status"])

    def test_transient_errors_alert_only_after_consecutive_failures(self):
        with tempfile.TemporaryDirectory() as td:
            base = datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8)))
            timeout = subprocess.TimeoutExpired(["agently-cli", "auth", "refresh"], 10)
            result1, _ = self._tick(td, [_proc(_ok_payload()), timeout], now=base)
            self.assertEqual([], result1["alerts"])
            self.assertEqual("timeout", result1["summary"]["stores"]["hermes"]["status"])
            self.assertEqual(1, result1["summary"]["stores"]["hermes"]["consecutive_failures"])
            self.assertEqual("attention", result1["summary"]["last_result"])

            result2, _ = self._tick(td, [_proc(_ok_payload()), timeout], now=base + timedelta(hours=12))
            self.assertEqual(1, len(result2["alerts"]))
            self.assertEqual("timeout", result2["alerts"][0]["status"])

            result3, _ = self._tick(td, [_proc(_ok_payload()), timeout], now=base + timedelta(hours=24))
            self.assertEqual([], result3["alerts"])

    def test_disabled_tick_does_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            result, runner = self._tick(td, [], cfg={"enabled": False})
            self.assertFalse(result["ran"])
            self.assertEqual("disabled", result["reason"])
            self.assertEqual([], runner.calls)
            self.assertFalse((Path(td) / "agently_keepalive.json").exists())

    def test_missing_cli_is_silent_noop_without_state_writes(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(keepalive, "_resolve_cli", return_value=""):
                runner = FakeRunner([])
                result = keepalive.tick(self._config(workspaces=["hermes"]), state_path=Path(td) / "agently_keepalive.json", runner=runner)
            self.assertFalse(result["ran"])
            self.assertEqual("cli_missing", result["reason"])
            self.assertEqual([], result["alerts"])
            self.assertEqual([], runner.calls)
            self.assertFalse((Path(td) / "agently_keepalive.json").exists())

    def test_empty_workspaces_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            result, runner = self._tick(td, [], cfg={"workspaces": []})
            self.assertFalse(result["ran"])
            self.assertEqual("no_workspaces", result["reason"])
            self.assertEqual([], runner.calls)

    def test_corrupt_state_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "agently_keepalive.json"
            state_path.write_text("{not-json", encoding="utf-8")
            result, _ = self._tick(td, [_proc(_ok_payload()), _proc(_ok_payload())], now=datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8))))
            self.assertTrue(result["ran"])
            self.assertEqual("ok", result["summary"]["stores"]["default"]["status"])
            json.loads(state_path.read_text(encoding="utf-8"))

    def test_alert_text_contains_no_secret_values(self):
        with tempfile.TemporaryDirectory() as td:
            result, _ = self._tick(td, [_proc(_ok_payload()), _proc(_error_payload("invalid_grant", "refresh token=secret-abc invalid"))], now=datetime(2026, 12, 16, 22, 0, tzinfo=timezone(timedelta(hours=8))))
            alert = result["alerts"][0]
            self.assertNotIn("secret-abc", alert["text"])
            self.assertNotIn("secret-abc", json.dumps(alert["metadata"], ensure_ascii=False))


class HandlerKeepaliveIntegrationTests(unittest.TestCase):
    def _load_handler(self, td: Path):
        config = td / "config.json"
        config.write_text(json.dumps({"delivery": {"target": {"platform": "weixin", "chat_id": "chat-1"}}}), encoding="utf-8")
        env = {
            "HERMES_EMAIL_WATCHDOG_STATE_ROOT": str(td),
            "HERMES_EMAIL_WATCHDOG_SKILL_DIR": str(ROOT),
            "EMAIL_WATCHDOG_CONFIG": str(config),
            "HERMES_EMAIL_WATCHDOG_OUTBOX_FILE": str(td / "outbox.json"),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            spec = importlib.util.spec_from_file_location(
                "email_watchdog_keepalive_handler_test",
                ROOT / "hooks" / "hermes-email-watchdog" / "handler.py",
            )
            assert spec and spec.loader
            handler = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(handler)
        return handler

    def test_keepalive_alerts_are_queued_in_outbox(self):
        with tempfile.TemporaryDirectory() as td:
            handler = self._load_handler(Path(td))
            queued = handler._enqueue_agently_keepalive_alerts([
                {
                    "text": "⚠️ **Agently 授权保活失败**\n\n- workspace：`hermes`",
                    "metadata": {"kind": "agently_keepalive_alert", "workspace": "hermes", "alert_id": "2026-12-16T22:00:00+08:00"},
                },
                {"text": ""},
                "not-a-dict",
            ])
            self.assertEqual(1, len(queued))
            data = json.loads((Path(td) / "outbox.json").read_text(encoding="utf-8"))
            entry = next(iter(data["entries"].values()))
            self.assertEqual("pending", entry["status"])
            self.assertIn("Agently 授权保活失败", entry["text"])
            self.assertEqual("agently_keepalive_alert", entry["metadata"]["kind"])

    def test_keepalive_step_enqueues_alerts_and_returns_summary(self):
        with tempfile.TemporaryDirectory() as td:
            handler = self._load_handler(Path(td))
            fake_result = {
                "ran": True,
                "alerts": [{
                    "text": "⚠️ **Agently 授权保活失败**\n\n- workspace：`hermes`",
                    "metadata": {"kind": "agently_keepalive_alert", "workspace": "hermes", "alert_id": "id-1"},
                }],
                "summary": {"last_result": "attention", "stores": {"hermes": {"status": "invalid_grant"}}},
            }
            with mock.patch.object(keepalive, "tick", return_value=fake_result):
                summary = asyncio.run(handler._agently_keepalive_step())
            self.assertEqual("attention", summary["last_result"])
            data = json.loads((Path(td) / "outbox.json").read_text(encoding="utf-8"))
            self.assertEqual(1, len(data["entries"]))

    def test_keepalive_step_contains_exceptions(self):
        with tempfile.TemporaryDirectory() as td:
            handler = self._load_handler(Path(td))
            with mock.patch.object(keepalive, "tick", side_effect=RuntimeError("boom")):
                summary = asyncio.run(handler._agently_keepalive_step())
            self.assertEqual({}, summary)
            self.assertFalse((Path(td) / "outbox.json").exists())

    def test_run_once_records_keepalive_summary_in_status(self):
        with tempfile.TemporaryDirectory() as td:
            handler = self._load_handler(Path(td))
            async def fake_step():
                return {"last_result": "ok", "stores": {"default": {"status": "ok"}}}
            with mock.patch.object(handler, "_agently_keepalive_step", side_effect=fake_step), \
                 mock.patch.object(handler, "_flush_outbox", new=mock.AsyncMock(return_value={"sent": 0, "failed": 0, "pending_total": 0, "pending_due": 0, "pending_deferred": 0, "next_due_at": None})), \
                 mock.patch.object(handler, "_call_watchdog", return_value=""):
                asyncio.run(handler._run_once())
            status = json.loads((Path(td) / "status.json").read_text(encoding="utf-8"))
            self.assertEqual("ok", status["agently_keepalive"]["last_result"])
            self.assertEqual("running", status["state"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
