"""IF-wechat-email-inbound-v1: identity/contract gate for message:inbound."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import email_actions
import email_original

FETCHED = {
    "text": "请在下周五前评审草稿。\n数据在附件表里。",
    "date_sent": "2026-11-17T09:00:00+08:00",
    "attachments": [],
}


class InboundIdentityGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        email_actions.OUTBOX_FILE = root / "outbox.json"
        email_actions.ACTION_FILE = root / "actions.json"
        self.notification = (
            "### 📬 新邮件｜USTC\n\n`普通` · `账户状态` · `2026-10-08 10:24`\n\n"
            "**发件人** `person@example.com`\n\n**主题** `测试`"
        )
        metadata = {"mail_actions": [{
            "notification_text": self.notification,
            "message_id": "USTC:42", "uid": "42", "account": "USTC",
            "account_type": "himalaya",
            "himalaya_config": str(root / "himalaya.toml"), "himalaya_account": "ustc",
            "from_addr": "person@example.com", "from_name": "张三", "subject": "测试",
            "risk_label": "low", "deadlines": [],
        }]}
        email_actions.OUTBOX_FILE.write_text(
            json.dumps({"entries": {"x": {"text": self.notification, "metadata": metadata}}}),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def plain_context(self, text, mid="in-1"):
        return {
            "platform": "weixin", "authorized": True, "user_id": "paired",
            "message_id": mid, "message": text,
            "reference": {"present": True, "text": self.notification},
        }

    def identified(self, text, version="3.6.0", mid="in-1"):
        context = self.plain_context(text, mid=mid)
        context.update({
            "emitter": "hermes-wechat-enhance",
            "emitter_version": version,
            "contract": "message-inbound-v1",
        })
        return context

    @patch("email_original.fetch_original", return_value=FETCHED)
    def test_supported_emitter_allows_question_rewrite(self, fetch):
        result = email_actions.handle_inbound(self.identified("@原文\n这封邮件要我做什么？"))
        self.assertEqual("rewrite", result["decision"])
        self.assertIn("这封邮件要我做什么？", result["message"])
        self.assertIn("请在下周五前评审草稿。", result["message"])
        self.assertEqual("42", fetch.call_args[0][1])

    @patch("email_original.build_original_reply", return_value="### 📄 邮件原文\n---\n正文。")
    def test_feature_minimum_version_allows_handled_command(self, build):
        result = email_actions.handle_inbound(self.identified("@原文", version="3.5.6"))
        self.assertEqual("handled", result["decision"])
        self.assertIn("### 📄 邮件原文", result["message"])
        build.assert_called_once()

    @patch("email_original.build_original_reply", return_value="### 📄 邮件原文\n---\n正文。")
    def test_same_contract_newer_major_is_allowed(self, build):
        result = email_actions.handle_inbound(self.identified("@原文", version="4.0.0"))
        self.assertEqual("handled", result["decision"])
        build.assert_called_once()

    def test_old_version_gets_upgrade_hint_without_state_change(self):
        result = email_actions.handle_inbound(self.identified("@原文", version="3.5.5"))
        self.assertEqual("handled", result["decision"])
        self.assertIn("3.5.5", result["message"])
        self.assertIn("3.5.6", result["message"])
        self.assertIn("请升级", result["message"])
        self.assertFalse(email_actions.ACTION_FILE.exists())

    def test_contract_mismatch_is_unverified(self):
        context = self.identified("@原文")
        context["contract"] = "message-inbound-v2"
        result = email_actions.handle_inbound(context)
        self.assertEqual("handled", result["decision"])
        self.assertIn("未验证", result["message"])
        self.assertIn("contract=message-inbound-v1", result["message"])
        self.assertFalse(email_actions.ACTION_FILE.exists())

    def test_missing_contract_with_partial_identity_is_unverified(self):
        context = self.identified("@原文")
        context.pop("contract")
        result = email_actions.handle_inbound(context)
        self.assertEqual("handled", result["decision"])
        self.assertIn("未验证", result["message"])
        self.assertFalse(email_actions.ACTION_FILE.exists())

    def test_wrong_emitter_is_unverified(self):
        context = self.identified("@原文")
        context["emitter"] = "some-other-emitter"
        result = email_actions.handle_inbound(context)
        self.assertEqual("handled", result["decision"])
        self.assertIn("未验证", result["message"])
        self.assertFalse(email_actions.ACTION_FILE.exists())

    def test_unparsable_version_is_unverified(self):
        result = email_actions.handle_inbound(self.identified("@原文", version="abc"))
        self.assertEqual("handled", result["decision"])
        self.assertIn("未验证", result["message"])
        self.assertFalse(email_actions.ACTION_FILE.exists())

    @patch("email_original.build_original_reply", return_value="### 📄 邮件原文\n---\n正文。")
    def test_legacy_handled_command_still_works(self, build):
        result = email_actions.handle_inbound(self.plain_context("@原文"))
        self.assertEqual("handled", result["decision"])
        self.assertIn("### 📄 邮件原文", result["message"])
        build.assert_called_once()

    @patch("email_original.fetch_original", return_value=FETCHED)
    def test_legacy_question_is_refused_with_upgrade_hint(self, fetch):
        result = email_actions.handle_inbound(self.plain_context("@原文\n这封邮件要我做什么？"))
        self.assertEqual("handled", result["decision"])
        self.assertNotEqual("rewrite", result["decision"])
        self.assertIn("3.6.0", result["message"])
        self.assertIn("无法确认", result["message"])
        fetch.assert_not_called()
        self.assertFalse(email_actions.ACTION_FILE.exists())

    @patch("email_original.build_original_reply", return_value="### 📄 邮件原文\n---\n正文。")
    def test_legacy_plain_original_without_question_still_works(self, build):
        result = email_actions.handle_inbound(self.plain_context("@原文\n"))
        self.assertEqual("handled", result["decision"])
        build.assert_called_once()

    def test_non_command_chat_is_not_gated(self):
        self.assertIsNone(email_actions.handle_inbound(self.identified("今天天气如何")))
        self.assertIsNone(email_actions.handle_inbound(self.plain_context("今天天气如何")))
        self.assertIsNone(email_actions.handle_inbound(self.identified("今天天气如何", version="3.5.5")))

    def test_unauthorized_context_returns_none_before_gate(self):
        context = self.identified("@原文", version="3.5.5")
        context["authorized"] = False
        self.assertIsNone(email_actions.handle_inbound(context))
        context.pop("authorized")
        self.assertIsNone(email_actions.handle_inbound(context))


if __name__ == "__main__":
    unittest.main(verbosity=2)
