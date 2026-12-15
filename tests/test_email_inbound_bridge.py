"""Q1-A: gateway:startup reports message:inbound dependency health."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HANDLER = ROOT / "hooks" / "hermes-email-watchdog" / "handler.py"
sys.path.insert(0, str(ROOT / "scripts"))


def load_handler(env, name):
    old = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(name, HANDLER)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(old)


class InboundBridgeStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "home" / ".hermes"
        self.plugin_dir = self.state / "plugins" / "hermes-wechat-enhance"
        self.state_dir = self.state / "plugin-data" / "hermes-email-watchdog"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.status = self.state_dir / "status.json"
        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.root / "home"),
            "HERMES_HOME": str(self.state),
            "HERMES_EMAIL_WATCHDOG_STATE_ROOT": str(self.state_dir),
            "HERMES_EMAIL_WATCHDOG_STATUS_FILE": str(self.status),
            "HERMES_EMAIL_WATCHDOG_ENABLED_FILE": str(self.state_dir / "enabled"),
            "HERMES_EMAIL_WATCHDOG_SKILL_DIR": str(self.state / "plugins" / "hermes-email-watchdog"),
            "PYTHONPATH": str(ROOT / "scripts"),
        })
        self.env.pop("HERMES_EMAIL_WATCHDOG_ENABLED", None)

    def tearDown(self):
        self.temp.cleanup()

    def handler(self, name):
        return load_handler(self.env, name)

    def test_missing_bridge_is_logged_and_recorded(self):
        h = self.handler("email_watchdog_bridge_missing_test")
        (self.state_dir / "enabled").write_text("false", encoding="utf-8")
        with self.assertLogs(h.logger, level="WARNING") as logs:
            asyncio.run(h.handle("gateway:startup", {"platforms": ["weixin"]}))
        self.assertTrue(any("hermes-wechat-enhance not detected" in line for line in logs.output), logs.output)
        status = json.loads(self.status.read_text(encoding="utf-8"))
        self.assertEqual("disabled", status["state"])
        bridge = status["inbound_bridge"]
        self.assertEqual("missing", bridge["status"])
        self.assertEqual("hermes-wechat-enhance", bridge["plugin"])
        self.assertEqual("3.5.6", bridge["min_version"])
        self.assertEqual("3.6.0", bridge["identity_contract_min_version"])
        self.assertNotIn("version", bridge)

    def test_present_bridge_reports_manifest_version_and_legacy_warning(self):
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin_dir / "plugin.yaml").write_text(
            "name: hermes-wechat-enhance\nversion: 3.5.6\n", encoding="utf-8"
        )
        (self.state_dir / "enabled").write_text("false", encoding="utf-8")
        h = self.handler("email_watchdog_bridge_present_test")
        with self.assertLogs(h.logger, level="WARNING") as logs:
            asyncio.run(h.handle("gateway:startup", {"platforms": ["weixin"]}))
        self.assertTrue(any("lacks the message-inbound-v1 identity fields" in line for line in logs.output), logs.output)
        status = json.loads(self.status.read_text(encoding="utf-8"))
        bridge = status["inbound_bridge"]
        self.assertEqual("present", bridge["status"])
        self.assertEqual("3.5.6", bridge["version"])

    def test_present_bridge_360_records_starting_status(self):
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin_dir / "plugin.yaml").write_text(
            "name: hermes-wechat-enhance\nversion: 3.6.0\n", encoding="utf-8"
        )
        (self.state_dir / "enabled").write_text("true", encoding="utf-8")
        h = self.handler("email_watchdog_bridge_360_test")
        async def fake_loop():
            return None
        h._loop = fake_loop
        async def run():
            await h.handle("gateway:startup", {"platforms": ["weixin"]})
            await asyncio.sleep(0)
        asyncio.run(run())
        status = json.loads(self.status.read_text(encoding="utf-8"))
        self.assertEqual("starting", status["state"])
        bridge = status["inbound_bridge"]
        self.assertEqual("present", bridge["status"])
        self.assertEqual("3.6.0", bridge["version"])

    def test_old_bridge_version_warns(self):
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin_dir / "plugin.yaml").write_text(
            "name: hermes-wechat-enhance\nversion: 3.5.5\n", encoding="utf-8"
        )
        (self.state_dir / "enabled").write_text("false", encoding="utf-8")
        h = self.handler("email_watchdog_bridge_old_test")
        with self.assertLogs(h.logger, level="WARNING") as logs:
            asyncio.run(h.handle("gateway:startup", {"platforms": ["weixin"]}))
        self.assertTrue(any("older than required" in line for line in logs.output), logs.output)
        status = json.loads(self.status.read_text(encoding="utf-8"))
        self.assertEqual("3.5.5", status["inbound_bridge"]["version"])

    def test_skill_manifest_is_a_version_fallback(self):
        d = self.state / "skills" / "hermes-wechat-enhance"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            "---\nname: hermes-wechat-enhance\nversion: 3.6.0\n---\n# test\n", encoding="utf-8"
        )
        h = self.handler("email_watchdog_bridge_skill_fallback_test")
        bridge = h._wechat_enhance_bridge_status()
        self.assertEqual("present", bridge["status"])
        self.assertEqual("3.6.0", bridge["version"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
