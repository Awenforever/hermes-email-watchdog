#!/usr/bin/env python3
"""Contract, unit and delivery-integration tests for the email fast path."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import email_assistant_composer
import email_config
import email_delivery
import email_fast_path
import email_fast_path_citic
import email_fast_path_code
import email_fast_path_github
import email_fast_path_google
import email_fast_path_npm
import email_semantic_schema


def _email(subject, body, from_email, from_name="", account="Gmail", **extra):
    data = {
        "id": "test:1",
        "account": account,
        "subject": subject,
        "from_name": from_name,
        "from_email": from_email,
        "body": body,
        "has_attachments": False,
        "attachments": [],
        "links": [],
        "date_received": "2026-12-12T08:41:53+00:00",
        "date_sent": "Sat, 12 Dec 2026 08:41:53 +0000",
    }
    data.update(extra)
    return data


BINANCE_BODY = (
    "96 Login Verification Your verification code 898176 The verification code will be valid "
    "for 30 minutes. Please do not share this code with anyone. Don't recognize this activity? "
    "Please reset your password and contact customer support immediately."
)
BYBIT_BODY = (
    "尊敬的Bybit用户,\n您正在设置防钓鱼码\n您的邮箱验证码为 811675 （有效期为5分钟）。\n"
    "为了您账户的安全，请勿将此验证码共享给他人（包括Bybit工作人员）。"
)
NPM_OTP_BODY = (
    "Welcome to npm, demo-user! To complete your npm sign up, you are requested to enter the "
    "one-time password (OTP) provided in this email. The OTP code is: 13496611"
)
OPENAI_BODY = "你的 OpenAI 临时验证码 输入此临时验证码以继续： 119379 如果你未尝试将电子邮件地址关联到你的账户，请忽略此电子邮件。"

GITHUB_BODY = (
    "[owner/repo] docs-check workflow run\n\nRepository: owner/repo\nWorkflow: docs-check\n"
    "Duration: 23.0 seconds\nFinished: 2026-12-15 16:04:56 UTC\n\n"
    "View results: https://github.com/owner/repo/actions/runs/49584345053\n\nJobs:\n"
    " * check failed (2 annotations)\n"
    " * static succeeded (1 annotation)\n"
)

GOOGLE_SIGNIN_BODY = (
    "[image: Google] A new sign-in on Windows user@example.test We noticed a new sign-in to your "
    "Google Account on a Windows device. If this was you, you don\u2019t need to do anything. "
    "Check activity <https://accounts.google.com/AccountChooser?Email=user@example.test"
    "&continue=https://myaccount.google.com/alert/nt/1> You can also see security activity at "
    "https://myaccount.google.com/notifications"
)
GOOGLE_SIGNIN_COPY_BODY = (
    "This is a copy of a security alert sent to user@example.test. recovery@example.edu is the "
    "recovery email for this account. [image: Google] A new sign-in on MI 8 user@example.test "
    "We noticed a new sign-in to your Google Account on a MI 8 device."
)
GOOGLE_BACKUP_BODY = (
    "[image: Google] 2-Step Verification backup codes generated user@example.test New backup "
    "codes have been created to sign in to your Google Account."
)
GOOGLE_APP_PASSWORD_BODY = (
    "[image: Google] App password created to sign in to your account user@example.test If you "
    "didn't generate this password for Hermes, someone might be using your account."
)
GOOGLE_ACCESS_BODY = (
    "[image: Google] You allowed OpenAI access to some of your Google Account data "
    "user@example.test If you didn\u2019t allow OpenAI access to some of your Google Account data, "
    "someone else may be trying to access your Google Account data."
)
GOOGLE_ACCESS_COPY_BODY = (
    "This is a copy of a security alert sent to user@example.test. recovery@example.edu is the "
    "recovery email for this account. [image: Google] OpenAI was granted access to your linked "
    "Google Account user@example.test If you did not grant access, you should check this activity."
)
GOOGLE_SHARING_BODY = (
    "You're receiving this email because you used Sign in with Google to sign in to OKX-Android "
    "on December 5 at 11:52 PM . This email summarizes the info you shared. There's nothing you "
    "need to do right now."
)
NPM_PUBLISH_BODY = (
    "Hi demo-user!\r\n\r\nA new version of the package demo-pkg (1.2.3) was published at "
    "2026-11-07T06:06:53.482Z from 203.0.113.10.\r\nThe shasum of this package is "
    "d55d81c80ac19ef5f440ba2ff2e6ec99add663f0.\r\n\r\nThanks,\r\nThe npm team.\r\n"
)
CITIC_BODY = (
    "中信银行信用卡中心 \r\n尊敬的客户，\n您20261022交易汇总金额是：\nCNY 204.17\n"
    "点击此处 可查询具体交易明细。\n点击这里取消订阅"
)


class FastPathFrameworkTests(unittest.TestCase):
    def test_01_default_settings_enable_fast_path(self):
        cfg = email_config.DEFAULT_CONFIG["notification"]["fast_path"]
        self.assertEqual(cfg, {"enabled": True, "modules": {}})
        template = json.loads((ROOT / "references" / "email_watchdog_config.template.json").read_text(encoding="utf-8"))
        self.assertEqual(template["notification"]["fast_path"], cfg)
        email = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        route = email_fast_path.route(email)
        self.assertTrue(route["matched"])
        self.assertEqual(route["module"], "verification_code")
        off = email_fast_path.route(email, settings_override={"enabled": False})
        self.assertFalse(off["matched"])
        self.assertIn("disabled", off["reason"])

    def test_02_catalog_lists_registered_modules(self):
        names = [item["name"] for item in email_fast_path.module_catalog()]
        self.assertEqual(names, ["verification_code", "github_actions", "google_account", "npm_publish", "citic_daily"])

    def test_03_module_toggle_disables_one_family_only(self):
        vc = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        gh = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        off = email_fast_path.route(vc, settings_override={"enabled": True, "modules": {"verification_code": False}})
        self.assertFalse(off["matched"])
        self.assertTrue(any(t.get("status") == "disabled" for t in off["tried"]))
        on = email_fast_path.route(vc, settings_override={"enabled": True})
        self.assertEqual(on["module"], "verification_code")
        gh_route = email_fast_path.route(gh, settings_override={"enabled": True, "modules": {"verification_code": False}})
        self.assertEqual(gh_route["module"], "github_actions")

    def test_04_module_exception_falls_through_without_raising(self):
        vc = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        with mock.patch.object(email_fast_path_code, "evaluate", side_effect=RuntimeError("boom")):
            route = email_fast_path.route(vc, settings_override={"enabled": True})
        self.assertFalse(route["matched"])
        self.assertTrue(any(t.get("status") == "error" for t in route["tried"]))

    def test_05_invalid_schema_is_rejected_and_reported(self):
        vc = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        broken = {
            "module": "verification_code",
            "version": "1",
            "decision": {"schema_version": 2, "classification": {"category": "not_a_category"}},
            "facts": {},
        }
        with mock.patch.object(email_fast_path_code, "evaluate", return_value=broken):
            route = email_fast_path.route(vc, settings_override={"enabled": True})
        self.assertFalse(route["matched"])
        self.assertTrue(any(t.get("status") == "invalid_schema" for t in route["tried"]))

    def test_06_every_module_decision_passes_strict_schema_validation(self):
        cases = {
            "verification_code": _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com"),
            "github_actions": _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163"),
            "google_account": _email("Security alert", GOOGLE_SIGNIN_BODY, "no-reply@accounts.google.com"),
            "npm_publish": _email("Successfully published demo-pkg@1.2.3", NPM_PUBLISH_BODY, "support@npmjs.com"),
            "citic_daily": _email("每日交易助手", CITIC_BODY, "service@service.citiccard.com", account="163"),
        }
        for module, email in cases.items():
            route = email_fast_path.route(email, settings_override={"enabled": True})
            self.assertTrue(route["matched"], module)
            self.assertEqual(route["module"], module)
            decision = route["decision"]
            self.assertEqual(decision["schema_version"], 2)
            self.assertTrue(decision["message_key"])
            self.assertEqual(decision["reminders"], [])
            self.assertEqual(decision["memory_observation"]["topic_tags"], [])
            validated, errors = email_semantic_schema.normalize_and_validate(
                decision, message_key=route["message_key"],
                facts={"attachments_present": False, "attachment_names": [], "source_link_inventory": []},
            )
            self.assertEqual(errors, [], module)
            self.assertIsNotNone(validated)
            meta = email_fast_path.semantic_meta(route)
            self.assertTrue(meta["ok"] and meta["schema_valid"])
            self.assertFalse(meta["llm_called"])
            self.assertEqual(meta["decision_source"], "fast_path")
            self.assertEqual(meta["model"], "fastpath")
            self.assertEqual(meta["fast_path"]["module"], module)


class VerificationCodeModuleTests(unittest.TestCase):
    def _route(self, email):
        return email_fast_path.route(email, settings_override={"enabled": True})

    def test_01_registered_provider_profiles_match_gold_tier(self):
        rows = [
            ("[Binance] Login Verification - 2026-12-12 08:41:52(UTC)", BINANCE_BODY, "do-not-reply@ses.binance.com", "critical", "898176", 30),
            ("[Binance] Bind Google 2FA - 2026-12-11 04:16:43(UTC)", BINANCE_BODY, "do-not-reply@ses.binance.com", "critical", "898176", 30),
            ("[Bybit]邮箱验证码", BYBIT_BODY, "noreply@email-service.bybit.com", "high", "811675", 5),
            ("[Bybit]Bybit 账户安全码", "防钓鱼码 vkkm\n您的专属安全码如下：\n\n021722\n\n该安全码有效时长为 5 分钟，是确保您账户安全的重要措施。", "noreply@email-service.bybit.com", "high", "021722", 5),
            ("你的 OpenAI 临时验证码", OPENAI_BODY, "noreply@tm.openai.com", "normal", "119379", None),
            ("[npm] OTP for complete the sign up for you new npm account: demo-user", NPM_OTP_BODY, "support@npmjs.com", "high", "13496611", None),
            ("新环境/非受信设备登录", "请使用以下验证码完成验证：\n验证码：921427（有效期为10分钟）\n切勿转发他人。", "id@ustc.edu.cn", "critical", "921427", 10),
        ]
        for subject, body, sender, importance, code, minutes in rows:
            route = self._route(_email(subject, body, sender))
            self.assertTrue(route["matched"], subject)
            self.assertEqual(route["module"], "verification_code")
            decision = route["decision"]
            self.assertEqual(decision["classification"]["category"], "verification_code")
            self.assertEqual(decision["importance"]["level"], importance)
            self.assertEqual(decision["notification"]["content_mode"], "code_card")
            self.assertEqual(decision["notification"]["special_card"], "code")
            self.assertTrue(decision["notification"]["should_notify"])
            self.assertFalse(decision["action"]["required"])
            self.assertFalse(decision["deadline"]["has_deadline"])
            self.assertEqual(route["facts"]["code"], code)
            self.assertEqual(route["facts"]["validity_minutes"], minutes)
            self.assertIn(code, decision["notification"]["summary"])

    def test_02_unknown_provider_or_missing_code_falls_back(self):
        cases = [
            ("[Bybit]谷歌验证器绑定成功", "您已成功将谷歌验证器绑定至 Bybit 账户。为提升账户安全性，请确保所有密钥均安全存储。", "noreply@email-service.bybit.com"),
            ("[Bybit]新设备登录提示", "新设备登录提示：Windows 设备，IP 203.0.113.5，验证码请勿泄露。", "email-service.bybit.com"),
            ("[Binance] Login Verification", "Your account settings were updated. No code here.", "do-not-reply@ses.binance.com"),
            ("重要提醒：多名同学遭遇境外诈骗，请注意防范！", "诈骗分子会索要银行卡密码、短信验证码，请提高警惕。", "outgoing@ustc.edu.cn"),
            ("Your verification code", "Enter your verification code: Below", "demo-sender@example.test"),
        ]
        for subject, body, sender in cases:
            route = self._route(_email(subject, body, sender))
            self.assertFalse(route["matched"], subject)

    def test_03_code_extraction_multilingual_formats(self):
        cases = [
            ("您的验证码是：070286，两小时内过期。", "070286"),
            ("请输入此验证码以开始使用 Twitter： 070286", "070286"),
            ("The OTP code is: 13496611", "13496611"),
            ("Your IEEE Verification Code is 870093. This code will expire in 10 minutes.", "870093"),
            ("Your code is: 827728", "827728"),
            ("Your Parsec Verification Code: 7YCL9G", "7YCL9G"),
            ("Your AWS account verification code is 445566", "445566"),
            ("Bestätigungscode: 445566", "445566"),
            ("Code de vérification : 445566", "445566"),
            ("Código de verificación: 445566", "445566"),
            ("Код подтверждения: 445566", "445566"),
            ("認証コード: 445566", "445566"),
            ("인증번호 445566", "445566"),
            ("Doğrulama kodunuz: 445566", "445566"),
            ("Güvenlik kodunuz 445566", "445566"),
            ("安全代码\n验证码为 445566 （有效期为15分钟）", "445566"),
            ("您的登录验证码为 445566，10 分钟内有效", "445566"),
            ("验证码是 445566，十分钟内有效", "445566"),
        ]
        for text, expected in cases:
            found = email_fast_path_code.extract_code(text)
            self.assertIsNotNone(found, text)
            self.assertEqual(found["code"], expected, text)

    def test_04_negative_cases_never_yield_a_code(self):
        cases = [
            # Anti-fraud education mentions verification codes without issuing one.
            "诈骗分子要求将资金转入安全账户，或索要银行卡密码、短信验证码；请提高警惕。更多支持请联系 0551-63600800。",
            # Tax-invoice check code (票据校验码) is not a login code.
            "票据代码00010124票据号码0044564005校验码fd7dbc金额1,200 查验网站: http://example.test/invoice",
            # Link-only verification mail with the code-like token only inside the URL.
            "Click the link below to verify your email address: https://example.test/verify/445566/code",
            # Phone / hotline numbers near the verification keyword.
            "验证码问题请致电 0551-63600800 或联系客服。",
            # Currency amount and year are not codes.
            "验证码订单金额 445566 元，活动截至 2026 年。",
            "Is your code 2026? 验证码活动 2026。",
            # Promotional coupon codes are not verification codes.
            "Use code SAVE20 at checkout for 20% off. 优惠码 SAVE20，立减 20 元。",
            "Your promo code: WELCOME10 — shop now.",
        ]
        for text in cases:
            self.assertIsNone(email_fast_path_code.extract_code(text), text)

    def test_05_validity_parsing(self):
        self.assertEqual(email_fast_path_code.extract_validity("您的邮箱验证码为 811675 （有效期为5分钟）。")["minutes"], 5)
        self.assertEqual(email_fast_path_code.extract_validity("该安全码有效时长为 5 分钟")["minutes"], 5)
        self.assertEqual(email_fast_path_code.extract_validity("验证码 1 分钟内有效")["minutes"], 1)
        self.assertEqual(email_fast_path_code.extract_validity("The verification code will be valid for 30 minutes.")["minutes"], 30)
        self.assertEqual(email_fast_path_code.extract_validity("This code will expire in 10 minutes.")["minutes"], 10)
        self.assertEqual(email_fast_path_code.extract_validity("验证码 10 分钟内有效")["minutes"], 10)
        self.assertEqual(email_fast_path_code.extract_validity("验证码两小时后过期")["minutes"], 120)
        explicit = email_fast_path_code.extract_validity("本验证代码在 2021-07-12 12:10:00 之前有效")
        self.assertEqual(explicit["kind"], "datetime")
        self.assertIn("2021-07-12", explicit["text"])
        self.assertEqual(email_fast_path_code.extract_validity("No validity stated")["kind"], "none")

    def test_06_duplicate_code_candidates_collapse_and_dedupe_key_is_stable(self):
        body = "验证码：898176（有效期为30分钟）。请勿泄露 898176。\n再次提示：验证码 898176"
        found = email_fast_path_code.extract_code(body)
        self.assertEqual(found["code"], "898176")
        email = _email("[Binance] Login Verification", body, "do-not-reply@ses.binance.com")
        first = self._route(email)
        second = self._route(email)
        self.assertEqual(first["facts"]["dedupe_key"], second["facts"]["dedupe_key"])
        other_account = self._route(_email("[Binance] Login Verification", body, "do-not-reply@ses.binance.com", account="163"))
        self.assertNotEqual(first["facts"]["dedupe_key"], other_account["facts"]["dedupe_key"])

    def test_07_attachments_prevent_fast_path(self):
        email = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        email["attachments"] = [{"filename": "invoice.pdf"}]
        email["has_attachments"] = True
        route = self._route(email)
        self.assertFalse(route["matched"])

    def test_08_generic_sender_content_anchored_codes_match(self):
        cases = [
            ("[GLAT-01] 登录验证码 482913",
             "你好，\n\n你的登录验证码是 482913，10 分钟内有效。请在登录页面输入此验证码完成验证。",
             "valentines@agent.qq.com", "482913", 10),
            ("[Bybit]邮箱验证码 R20-lat-1-826237",
             "您的邮箱验证码是 826237，5 分钟内有效。为保障账户安全，请勿向他人透露。",
             "king_wedo@163.com", "826237", 5),
            ("[verifi-2-87013] 登录验证码 2",
             "您的验证码是 87013，5 分钟内有效。如非本人操作请忽略本邮件。",
             "valentines@agent.qq.com", "87013", 5),
            ("[CLEAN:code-054136] 登录验证码 054136",
             "您的验证码是 054136，5 分钟内有效。",
             "valentines@agent.qq.com", "054136", 5),
            ("Use 067977 to set up recovery email",
             "Google Verify recovery email wants to use your email address as their recovery email. "
             "Use this code to finish setting up your recovery email: 067977 This code will expire in 24 hours.",
             "noreply@google.com", "067977", 1440),
            ("Your email confirmation code",
             "Your email confirmation code 96 Confirm your email, please "
             "Your email confirmation code: QwET7H Best suppliers, best solutions.",
             "no-reply@mg.hero-sms.com", "QwET7H", None),
            ("您的用于确认邮箱的验证码",
             "您的用于确认邮箱的验证码 96 \r\n请确认您的邮箱\r\n您的用于确认邮箱的验证码\r\nLfgoyk\r\nBest suppliers",
             "no-reply@mg.hero-sms.com", "Lfgoyk", None),
            ("Fwd: Your Code - 922779",
             "> Hello Your code is: 922779. Use it to verify your email for Login.",
             "someone@example.test", "922779", None),
        ]
        for subject, body, sender, code, minutes in cases:
            route = self._route(_email(subject, body, sender))
            self.assertTrue(route["matched"], subject)
            self.assertEqual(route["module"], "verification_code")
            self.assertEqual(route["facts"]["provider"], "generic")
            self.assertEqual(route["facts"]["code"], code)
            self.assertEqual(route["facts"]["validity_minutes"], minutes, subject)
            self.assertEqual(route["decision"]["importance"]["level"], "high")
            self.assertEqual(route["decision"]["notification"]["content_mode"], "code_card")
            self.assertIn(code, route["decision"]["notification"]["summary"])
            self.assertIn(f"```\n{code}\n```", route["card"])

    def test_09_generic_service_name_uses_from_name_then_sender(self):
        named = self._route(_email("登录验证码 482913", "您的验证码是 482913，10 分钟内有效。",
                                   "valentines@agent.qq.com", from_name="VaLentines"))
        self.assertEqual(named["facts"]["service"], "VaLentines")
        unnamed = self._route(_email("登录验证码 482913", "您的验证码是 482913，10 分钟内有效。",
                                     "sender@example.test"))
        self.assertEqual(unnamed["facts"]["service"], "sender@example.test")


class GitHubModuleTests(unittest.TestCase):
    def _route(self, email):
        return email_fast_path.route(email, settings_override={"enabled": True})

    def test_01_run_failed_and_pr_run_failed_parse(self):
        self.assertEqual(
            email_fast_path_github.parse_subject("[owner/repo] Run failed: docs-check - main (27134a8)"),
            {"repo": "owner/repo", "workflow": "docs-check", "branch": "main", "pr": False, "pr_title": "", "commit": "27134a8"},
        )
        pr = email_fast_path_github.parse_subject(
            "[owner/repo] PR run failed: Candidate Validation - fix: correct model attribution (3.1.1) (f9fe256)"
        )
        self.assertTrue(pr["pr"])
        self.assertEqual(pr["workflow"], "Candidate Validation")
        self.assertEqual(pr["pr_title"], "fix: correct model attribution (3.1.1)")
        self.assertEqual(pr["commit"], "f9fe256")
        self.assertIsNone(email_fast_path_github.parse_subject("Re: [owner/repo] something else"))
        self.assertIsNone(email_fast_path_github.parse_subject("[owner/repo] Run failed: docs-check - main"))

    def test_02_decision_and_summary_facts(self):
        route = self._route(_email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163"))
        self.assertTrue(route["matched"])
        self.assertEqual(route["module"], "github_actions")
        decision = route["decision"]
        self.assertEqual(decision["classification"]["category"], "system_automation_notice")
        self.assertEqual(decision["importance"]["level"], "normal")
        self.assertEqual(decision["notification"]["content_mode"], "summary_only")
        self.assertFalse(decision["notification"]["should_notify"])
        self.assertFalse(decision["action"]["required"])
        self.assertFalse(decision["deadline"]["has_deadline"])
        summary = decision["notification"]["summary"]
        for fact in ("owner/repo", "docs-check", "main", "27134a8", "23.0 秒", "check", "2 条注解"):
            self.assertIn(fact, summary)
        expected_sections = "\n".join([
            "**docs-check 工作流运行失败**",
            "",
            "- 仓库：`owner/repo`",
            "- 分支：`main`",
            "- 提交：`27134a8`",
            "- 耗时：23.0 秒",
            "- 结果：`check` 作业失败，含 2 条注解",
            "- 通过作业：`static`",
            "",
            "可查看运行结果以定位失败原因。",
            "",
            "**快捷操作**",
            "- [查看运行结果](https://github.com/owner/repo/actions/runs/49584345053)",
        ])
        self.assertTrue(route["card"].startswith("**发件人** `notifications@github.com`"))
        self.assertIn("**主题** `[owner/repo] Run failed: docs-check - main (27134a8)`", route["card"])
        self.assertTrue(route["card"].endswith(expected_sections))
        self.assertEqual(route["facts"]["duration_seconds"], 23.0)
        self.assertEqual(route["facts"]["run_url"], "https://github.com/owner/repo/actions/runs/49584345053")
        self.assertEqual(route["facts"]["failed_jobs"], ["check"])

    def test_03_pr_run_failed_and_subject_only_fallback(self):
        subject = "[owner/repo] PR run failed: Candidate Validation - fix: correct attribution (f9fe256)"
        route = self._route(_email(subject, "", "notifications@github.com", account="163"))
        self.assertTrue(route["matched"])
        summary = route["decision"]["notification"]["summary"]
        self.assertIn("PR 运行", summary)
        self.assertIn("Candidate Validation", summary)
        self.assertIn("f9fe256", summary)
        self.assertEqual(route["decision"]["importance"]["level"], "normal")
        self.assertIn("**Candidate Validation 运行失败**", route["card"])
        self.assertIn("仓库 `owner/repo` 的 `Candidate Validation` 工作流在 PR「fix: correct attribution」上运行失败。", route["card"])
        self.assertIn("- 仓库：`owner/repo`", route["card"])
        self.assertIn("- PR：fix: correct attribution", route["card"])

    def test_04_non_github_and_other_github_mail_fall_back(self):
        self.assertFalse(self._route(_email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "other@example.test"))["matched"])
        self.assertFalse(self._route(_email("Re: [owner/repo] CI failure discussion", "body", "notifications@github.com", account="163"))["matched"])
        email = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        email["attachments"] = [{"filename": "log.txt"}]
        email["has_attachments"] = True
        self.assertFalse(self._route(email)["matched"])

    def test_05_inconsistent_body_repository_is_ignored(self):
        body = GITHUB_BODY.replace("Repository: owner/repo", "Repository: someone/else")
        route = self._route(_email("[owner/repo] Run failed: docs-check - main (27134a8)", body, "notifications@github.com", account="163"))
        summary = route["decision"]["notification"]["summary"]
        self.assertIn("owner/repo", summary)
        self.assertNotIn("someone/else", summary)


    def test_06_is_run_failed_notification_matches_sender_and_subject_only(self):
        base = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        self.assertTrue(email_fast_path_github.is_run_failed_notification(base))
        with_attachment = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        with_attachment["attachments"] = [{"filename": "log.txt"}]
        with_attachment["has_attachments"] = True
        self.assertTrue(email_fast_path_github.is_run_failed_notification(with_attachment))
        self.assertTrue(email_fast_path_github.is_run_failed_notification(_email("[owner/repo] PR run failed: Candidate Validation - fix (f9fe256)", "", "notifications@github.com")))
        self.assertFalse(email_fast_path_github.is_run_failed_notification(_email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "other@example.test")))
        self.assertFalse(email_fast_path_github.is_run_failed_notification(_email("Re: [owner/repo] CI failure discussion", "body", "notifications@github.com")))


class GoogleModuleTests(unittest.TestCase):
    def _route(self, subject, body, sender="no-reply@accounts.google.com"):
        return email_fast_path.route(_email(subject, body, sender), settings_override={"enabled": True})

    def test_01_new_signin_direct_and_recovery_copy(self):
        direct = self._route("Security alert", GOOGLE_SIGNIN_BODY)
        self.assertTrue(direct["matched"])
        self.assertEqual(direct["facts"]["google_type"], "new_signin")
        self.assertEqual(direct["facts"]["device"], "Windows")
        self.assertFalse(direct["facts"]["recovery_copy"])
        self.assertEqual(direct["decision"]["classification"]["category"], "account_security")
        self.assertEqual(direct["decision"]["importance"]["level"], "high")
        self.assertEqual(direct["decision"]["notification"]["content_mode"], "summary_only")
        self.assertEqual(direct["decision"]["risk"]["level"], "medium")
        self.assertIn("Windows", direct["decision"]["notification"]["summary"])
        self.assertIn("**新登录提醒**", direct["card"])
        self.assertIn("Google 账户在 **Windows** 设备上出现新的登录。", direct["card"])
        self.assertIn(
            "- [检查账户活动](https://accounts.google.com/AccountChooser?Email=user@example.test"
            "&continue=https://myaccount.google.com/alert/nt/1)",
            direct["card"],
        )
        self.assertIn("- [查看账户安全通知](https://myaccount.google.com/notifications)", direct["card"])

        copy = self._route("Security alert for user@example.test", GOOGLE_SIGNIN_COPY_BODY)
        self.assertTrue(copy["matched"])
        self.assertTrue(copy["facts"]["recovery_copy"])
        self.assertEqual(copy["facts"]["device"], "MI 8")
        self.assertIn("恢复邮箱", copy["decision"]["notification"]["summary"])
        self.assertIn("Google 账户在 **MI 8** 设备上出现新的登录，这是发送至恢复邮箱的提醒副本。", copy["card"])

    def test_02_special_alert_types_follow_gold_modes(self):
        backup = self._route("Security alert", GOOGLE_BACKUP_BODY)
        self.assertEqual(backup["facts"]["google_type"], "backup_codes")
        self.assertEqual(backup["decision"]["importance"]["level"], "high")
        self.assertEqual(backup["decision"]["risk"]["level"], "high")
        self.assertEqual(backup["decision"]["notification"]["content_mode"], "summary_plus_original")
        self.assertEqual(backup["decision"]["notification"]["original_policy"], "excerpt")
        self.assertIn("**两步验证备用码已生成**", backup["card"])

        app_pw = self._route("Security alert", GOOGLE_APP_PASSWORD_BODY)
        self.assertEqual(app_pw["facts"]["google_type"], "app_password")
        self.assertEqual(app_pw["decision"]["importance"]["level"], "normal")
        self.assertEqual(app_pw["decision"]["risk"]["level"], "high")
        self.assertEqual(app_pw["decision"]["notification"]["content_mode"], "summary_plus_original")
        self.assertIn("**应用专用密码已创建**", app_pw["card"])

        grant = self._route("Security alert", GOOGLE_ACCESS_BODY)
        self.assertEqual(grant["facts"]["google_type"], "access_grant")
        self.assertEqual(grant["facts"]["app"], "OpenAI")
        self.assertEqual(grant["decision"]["importance"]["level"], "high")
        self.assertEqual(grant["decision"]["risk"]["level"], "low")
        self.assertEqual(grant["decision"]["notification"]["content_mode"], "summary_plus_original")
        self.assertIn("**第三方应用访问授权**", grant["card"])
        self.assertIn("你已允许 **OpenAI** 访问部分 Google 账户数据", grant["card"])

        grant_copy = self._route("Security alert for user@example.test", GOOGLE_ACCESS_COPY_BODY)
        self.assertEqual(grant_copy["facts"]["google_type"], "access_grant")
        self.assertEqual(grant_copy["facts"]["app"], "OpenAI")

    def test_03_data_sharing_notice(self):
        route = self._route("You shared some Google Account data with OKX-Android", GOOGLE_SHARING_BODY, sender="noreply-accounts@google.com")
        self.assertTrue(route["matched"])
        self.assertEqual(route["facts"]["google_type"], "data_sharing")
        self.assertEqual(route["facts"]["app"], "OKX-Android")
        self.assertIn("OKX-Android", route["decision"]["notification"]["summary"])
        self.assertEqual(route["decision"]["classification"]["category"], "account_security")
        self.assertEqual(route["decision"]["importance"]["level"], "low")
        self.assertEqual(route["decision"]["risk"]["level"], "none")
        self.assertIn("**共享摘要**", route["card"])
        self.assertIn("- 应用：`OKX-Android`", route["card"])
        self.assertIn("- 共享时间：December 5 at 11:52 PM", route["card"])

    def test_04_unknown_alerts_and_support_mail_fall_back(self):
        self.assertFalse(self._route("Security alert", "A brand new alert type we have never seen before.")["matched"])
        self.assertFalse(self._route("Your Google Support request", "We changed the region on your account.")["matched"])
        self.assertFalse(self._route("Security alert", GOOGLE_SIGNIN_BODY, sender="phish@example.test")["matched"])


class NpmAndCiticModuleTests(unittest.TestCase):
    def _route(self, email):
        return email_fast_path.route(email, settings_override={"enabled": True})

    def test_01_npm_publish_confirmation(self):
        route = self._route(_email("Successfully published demo-pkg@1.2.3", NPM_PUBLISH_BODY, "support@npmjs.com"))
        self.assertTrue(route["matched"])
        self.assertEqual(route["module"], "npm_publish")
        decision = route["decision"]
        self.assertEqual(decision["classification"]["category"], "system_automation_notice")
        self.assertEqual(decision["importance"]["level"], "low")
        summary = decision["notification"]["summary"]
        self.assertIn("demo-pkg", summary)
        self.assertIn("1.2.3", summary)
        self.assertIn("2026-11-07 06:06:53 UTC", summary)
        self.assertEqual(route["facts"]["shasum"][:8], "d55d81c8")
        self.assertIn("**demo-pkg@1.2.3 已成功发布。**", route["card"])
        self.assertIn("- 发布时间：2026-11-07 06:06:53 UTC（北京时间 14:06:53）", route["card"])
        self.assertIn("- 发布来源 IP：`203.0.113.10`", route["card"])
        self.assertIn("- 包校验值（shasum）：`d55d81c80ac19ef5f440ba2ff2e6ec99add663f0`", route["card"])

    def test_02_npm_scoped_package_and_non_publish_fallback(self):
        body = NPM_PUBLISH_BODY.replace("demo-pkg", "@scope/demo-pkg").replace("(1.2.3)", "(2.0.0)")
        route = self._route(_email("Successfully published @scope/demo-pkg@2.0.0", body, "support@npmjs.com"))
        self.assertTrue(route["matched"])
        self.assertEqual(route["facts"]["pkg"], "@scope/demo-pkg")
        self.assertEqual(route["facts"]["version"], "2.0.0")
        for subject in ("[npm] Granular access token created", "[npm] Two-factor authentication enabled", "[npm] OTP for complete the sign up"):
            self.assertFalse(self._route(_email(subject, "body", "support@npmjs.com"))["matched"], subject)

    def test_03_citic_daily_summary(self):
        route = self._route(_email("每日交易助手", CITIC_BODY, "service@service.citiccard.com", account="163"))
        self.assertTrue(route["matched"])
        self.assertEqual(route["module"], "citic_daily")
        decision = route["decision"]
        self.assertEqual(decision["classification"]["category"], "invoice_receipt")
        self.assertEqual(decision["importance"]["level"], "low")
        self.assertIn("2026-10-22", decision["notification"]["summary"])
        self.assertIn("CNY 204.17", decision["notification"]["summary"])
        self.assertIn("**10月22日交易汇总**", route["card"])
        self.assertIn("当日交易合计 **CNY 204.17**", route["card"])
        self.assertFalse(self._route(_email("每日交易助手", "unparseable body", "service@service.citiccard.com", account="163"))["matched"])
        self.assertFalse(self._route(_email("其他主题", CITIC_BODY, "service@service.citiccard.com", account="163"))["matched"])


class LegacyKeyCleanupTests(unittest.TestCase):
    """The retired pre-0.14 fast_lane_enabled key must be dropped, not carried."""

    def test_01_helper_drops_only_the_retired_key(self):
        import email_onboarding
        source = {"version": 7, "notification": {"fast_lane_enabled": False, "renderer": "intelligent_v2"}}
        migrated, changed = email_onboarding._migrate_retired_fast_lane_key(source)
        self.assertTrue(changed)
        self.assertNotIn("fast_lane_enabled", migrated["notification"])
        self.assertEqual(migrated["notification"]["renderer"], "intelligent_v2")
        self.assertIn("fast_lane_enabled", source["notification"])
        again, changed_again = email_onboarding._migrate_retired_fast_lane_key(migrated)
        self.assertFalse(changed_again)

    def test_02_sanitize_drops_retired_key_keeps_live_switches(self):
        import email_onboarding
        raw = {
            "version": 7,
            "notification": {
                "fast_lane_enabled": False,
                "renderer": "intelligent_v2",
                "mode": "production",
                "fast_path": {"enabled": True, "modules": {"citic_daily": False}},
            },
        }
        cleaned = email_onboarding._sanitize_existing_config(raw)
        self.assertNotIn("fast_lane_enabled", cleaned["notification"])
        self.assertEqual(cleaned["notification"]["renderer"], "intelligent_v2")
        self.assertEqual(cleaned["notification"]["fast_path"], {"enabled": True, "modules": {"citic_daily": False}})

    def test_03_migrate_current_rewrites_custom_config_and_backs_up(self):
        import email_onboarding
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            backup_dir = root / "backups"
            lock_path = root / "onboarding.lock"
            config_path.write_text(json.dumps({
                "version": 7,
                "default_account": "ustc",
                "accounts": [{"id": "ustc", "label": "USTC", "email": "user@example.edu", "enabled": True}],
                "notification": {
                    "renderer": "intelligent_v2",
                    "mode": "production",
                    "fast_lane_enabled": False,
                    "editorial_review_enabled": True,
                },
            }), encoding="utf-8")
            with mock.patch.object(email_onboarding, "CONFIG_PATH", config_path), \
                 mock.patch.object(email_onboarding, "BACKUP_DIR", backup_dir), \
                 mock.patch.object(email_onboarding, "TRANSACTION_LOCK_FILE", lock_path), \
                 mock.patch.object(email_onboarding, "STATE_ROOT", root):
                result = email_onboarding.migrate_current_config()
            self.assertTrue(result["passed"])
            self.assertTrue(result["changed"])
            stored = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertNotIn("fast_lane_enabled", stored["notification"])
            self.assertEqual(stored["notification"]["renderer"], "intelligent_v2")
            self.assertEqual(stored["notification"]["editorial_review_enabled"], True)
            self.assertEqual(stored["default_account"], "ustc")
            self.assertTrue(list(backup_dir.glob("migration-*")))
            with mock.patch.object(email_onboarding, "CONFIG_PATH", config_path), \
                 mock.patch.object(email_onboarding, "BACKUP_DIR", backup_dir), \
                 mock.patch.object(email_onboarding, "TRANSACTION_LOCK_FILE", lock_path), \
                 mock.patch.object(email_onboarding, "STATE_ROOT", root):
                second = email_onboarding.migrate_current_config()
            self.assertTrue(second["passed"])
            self.assertFalse(second["changed"])


class DeliveryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(json.dumps({
            "version": 7,
            "notification": {"fast_path": {"enabled": True, "modules": {}}},
        }), encoding="utf-8")
        self.addCleanup(lambda: email_config.reset_cache())
        patcher = mock.patch.object(email_config, "CONFIG_PATH", str(self.config_path))
        patcher.start()
        self.addCleanup(patcher.stop)
        email_config.reset_cache()

    def _common(self):
        return mock.patch.multiple(
            email_delivery,
            production_route_enabled=mock.DEFAULT,
            download_attachments=mock.DEFAULT,
            upsert_schedule=mock.DEFAULT,
            install_reminder_cron=mock.DEFAULT,
            _persist_delivery=mock.DEFAULT,
            _ew_prod_record_learning=mock.DEFAULT,
            _ew_prod_record_memory=mock.DEFAULT,
        )

    def test_01_verification_code_delivers_without_model_calls(self):
        email = _email("[Binance] Login Verification - 2026-12-12 08:41:52(UTC)", BINANCE_BODY, "do-not-reply@ses.binance.com")
        with self._common() as m, \
             mock.patch("importlib.reload", side_effect=lambda mod: mod), \
             mock.patch("email_semantic_engine.analyze_email", side_effect=AssertionError("LLM must not run")) as analyze, \
             mock.patch("email_editorial_review.review_notification", side_effect=AssertionError("editorial must not run")) as review, \
             mock.patch("email_semantic_engine.persist_production_observation", return_value={"ok": True}) as persist, \
             mock.patch.object(email_delivery, "_ew_v4_original_deliver_email") as legacy:
            m["production_route_enabled"].return_value = True
            m["download_attachments"].return_value = []
            m["upsert_schedule"].return_value = []
            m["install_reminder_cron"].return_value = []
            result = email_delivery.deliver_email(email, {"action": "needs_llm"}, {"should_notify": True}, {"label": "Gmail"})
        analyze.assert_not_called()
        review.assert_not_called()
        legacy.assert_not_called()
        self.assertEqual(result["status"], "pushed")
        self.assertEqual(result["production_route"], "intelligent_v2")
        self.assertFalse(result["legacy_fallback_used"])
        self.assertEqual(result["fast_path"]["module"], "verification_code")
        self.assertEqual(result["route_reasons"], ["fast_path:verification_code"])
        self.assertIn("🔐 验证码", result["notification_text"])
        self.assertIn("**验证码**", result["notification_text"])
        self.assertIn("```\n898176\n```", result["notification_text"])
        self.assertIn("紧急", result["notification_text"])
        self.assertIn("@原文", result["notification_text"])
        self.assertNotIn("@回复", result["notification_text"])
        self.assertEqual(result["semantic"]["decision_source"], "fast_path")
        self.assertEqual(result["semantic"]["model"], "fastpath")
        self.assertFalse(result["semantic"]["llm_called"])
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["production_route"], "intelligent_v2")
        semantic_arg = persist.call_args.args[1]
        self.assertEqual(semantic_arg["decision_source"], "fast_path")
        m["_persist_delivery"].assert_called_once()
        persisted_analysis = m["_persist_delivery"].call_args.args[1]
        self.assertEqual(persisted_analysis["fast_path_module"], "verification_code")
        self.assertTrue(persisted_analysis["should_notify"])

    def test_02_github_fast_path_silences_run_failed(self):
        email = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        with self._common() as m, \
             mock.patch("importlib.reload", side_effect=lambda mod: mod), \
             mock.patch("email_semantic_engine.analyze_email", side_effect=AssertionError("LLM must not run")), \
             mock.patch("email_semantic_engine.persist_production_observation", return_value={"ok": True}), \
             mock.patch.object(email_delivery, "_ew_v4_original_deliver_email") as legacy:
            m["production_route_enabled"].return_value = True
            result = email_delivery.deliver_email(email, {"action": "needs_llm"}, {"should_notify": True}, {"label": "163"})
        legacy.assert_not_called()
        self.assertEqual(result["status"], "suppressed")
        self.assertEqual(result["notification_text"], "")
        self.assertEqual(result["fast_path"]["module"], "github_actions")
        self.assertEqual(result["fast_path"]["version"], "2")
        self.assertEqual(result["attachments"], [])
        self.assertEqual(result["schedule"], [])
        m["download_attachments"].assert_not_called()
        m["upsert_schedule"].assert_not_called()
        m["install_reminder_cron"].assert_not_called()
        m["_persist_delivery"].assert_called_once()
        persist_args = m["_persist_delivery"].call_args.args
        persisted_analysis = persist_args[1]
        self.assertFalse(persisted_analysis["should_notify"])
        self.assertEqual(persisted_analysis["suppressed_by_policy"], "github_run_failed_silent")
        self.assertEqual(persisted_analysis["fast_path_module"], "github_actions")
        self.assertEqual(persist_args[2], "")
        self.assertEqual(persist_args[3], "suppressed")

    def test_02b_github_run_failed_silenced_on_llm_route_with_attachments(self):
        email = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        email["attachments"] = [{"filename": "log.txt"}]
        email["has_attachments"] = True
        decision = {
            "classification": {"category": "personal_or_general", "label": "个人/一般邮件", "confidence": 0.9},
            "importance": {"level": "normal", "reason": "x"},
            "notification": {"should_notify": True, "content_mode": "summary_only", "summary_style": "paragraph",
                             "summary": "llm", "key_points": [], "original_policy": "none", "original_reason": "",
                             "special_card": "none"},
            "action": {"required": False, "type": "", "description": "", "next_step": ""},
            "deadline": {"has_deadline": False, "datetime": "", "date_text": "", "confidence": 0.0},
            "attachments": {"present": True, "policy": "none", "important_names": [], "reason": ""},
            "risk": {"level": "none", "notes": []},
            "evidence": {"source_fields": ["subject"], "uncertainties": []},
        }
        with self._common() as m, \
             mock.patch("importlib.reload", side_effect=lambda mod: mod), \
             mock.patch("email_semantic_engine.analyze_email", return_value={
                 "ok": True, "schema_valid": True, "fallback_used": False, "timeout": False,
                 "decision": decision, "message_key": "m", "model": "deepseek-flash",
             }) as analyze, \
             mock.patch("email_semantic_engine.persist_production_observation", return_value={"ok": True}), \
             mock.patch("email_editorial_review.review_notification", return_value={"ok": False, "errors": ["offline"]}), \
             mock.patch.object(email_delivery, "_ew_v4_original_deliver_email") as legacy:
            m["production_route_enabled"].return_value = True
            result = email_delivery.deliver_email(email, {"action": "needs_llm"}, {"should_notify": True}, {"label": "163"})
        analyze.assert_called_once()
        legacy.assert_not_called()
        self.assertEqual(result["status"], "suppressed")
        self.assertEqual(result["notification_text"], "")
        self.assertEqual(result["fast_path"], {})
        m["download_attachments"].assert_not_called()
        persisted_analysis = m["_persist_delivery"].call_args.args[1]
        self.assertFalse(persisted_analysis["should_notify"])
        self.assertEqual(persisted_analysis["suppressed_by_policy"], "github_run_failed_silent")

    def test_03_disabled_fast_path_keeps_llm_route(self):
        self.config_path.write_text(json.dumps({
            "version": 7,
            "notification": {"fast_path": {"enabled": False}},
        }), encoding="utf-8")
        email_config.reset_cache()
        decision = {
            "classification": {"category": "verification_code", "label": "验证码", "confidence": 0.9},
            "importance": {"level": "high", "reason": "x"},
            "notification": {"should_notify": True, "content_mode": "code_card", "summary_style": "paragraph",
                             "summary": "llm", "key_points": [], "original_policy": "none", "original_reason": "",
                             "special_card": "code"},
            "action": {"required": False, "type": "", "description": "", "next_step": ""},
            "deadline": {"has_deadline": False, "datetime": "", "date_text": "", "confidence": 0.0},
            "attachments": {"present": False, "policy": "none", "important_names": [], "reason": ""},
            "risk": {"level": "none", "notes": []},
            "evidence": {"source_fields": ["subject"], "uncertainties": []},
        }
        email = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        with self._common() as m, \
             mock.patch("importlib.reload", side_effect=lambda mod: mod), \
             mock.patch("email_semantic_engine.analyze_email", return_value={
                 "ok": True, "schema_valid": True, "fallback_used": False, "timeout": False,
                 "decision": decision, "message_key": "m", "model": "deepseek-flash",
             }) as analyze, \
             mock.patch("email_editorial_review.review_notification", return_value={"ok": False, "errors": ["offline"]}), \
             mock.patch("email_semantic_engine.persist_production_observation", return_value={"ok": True}), \
             mock.patch.object(email_delivery, "_ew_v4_original_deliver_email") as legacy:
            m["production_route_enabled"].return_value = True
            m["download_attachments"].return_value = []
            m["upsert_schedule"].return_value = []
            m["install_reminder_cron"].return_value = []
            result = email_delivery.deliver_email(email, {"action": "needs_llm"}, {"should_notify": True}, {"label": "Gmail"})
        analyze.assert_called_once()
        legacy.assert_not_called()
        self.assertEqual(result["fast_path"], {})
        self.assertNotEqual(result["semantic"].get("decision_source"), "fast_path")

    def test_04_module_crash_falls_back_to_llm(self):
        decision = {
            "classification": {"category": "personal_or_general", "label": "个人/一般邮件", "confidence": 0.9},
            "importance": {"level": "normal", "reason": "x"},
            "notification": {"should_notify": True, "content_mode": "summary_only", "summary_style": "paragraph",
                             "summary": "llm", "key_points": [], "original_policy": "none", "original_reason": "",
                             "special_card": "none"},
            "action": {"required": False, "type": "", "description": "", "next_step": ""},
            "deadline": {"has_deadline": False, "datetime": "", "date_text": "", "confidence": 0.0},
            "attachments": {"present": False, "policy": "none", "important_names": [], "reason": ""},
            "risk": {"level": "none", "notes": []},
            "evidence": {"source_fields": ["subject"], "uncertainties": []},
        }
        email = _email("[Binance] Login Verification", BINANCE_BODY, "do-not-reply@ses.binance.com")
        with self._common() as m, \
             mock.patch("importlib.reload", side_effect=lambda mod: mod), \
             mock.patch.object(email_fast_path_code, "evaluate", side_effect=RuntimeError("boom")), \
             mock.patch("email_semantic_engine.analyze_email", return_value={
                 "ok": True, "schema_valid": True, "fallback_used": False, "timeout": False,
                 "decision": decision, "message_key": "m", "model": "deepseek-flash",
             }) as analyze, \
             mock.patch("email_editorial_review.review_notification", return_value={"ok": False, "errors": ["offline"]}), \
             mock.patch("email_semantic_engine.persist_production_observation", return_value={"ok": True}), \
             mock.patch.object(email_delivery, "_ew_v4_original_deliver_email") as legacy:
            m["production_route_enabled"].return_value = True
            m["download_attachments"].return_value = []
            m["upsert_schedule"].return_value = []
            m["install_reminder_cron"].return_value = []
            result = email_delivery.deliver_email(email, {"action": "needs_llm"}, {"should_notify": True}, {"label": "Gmail"})
        analyze.assert_called_once()
        legacy.assert_not_called()
        self.assertEqual(result["fast_path"], {})

    def test_05_prewarm_semantics_uses_fast_path_and_skips_llm(self):
        github_email = _email("[owner/repo] Run failed: docs-check - main (27134a8)", GITHUB_BODY, "notifications@github.com", account="163")
        other_email = _email("Weekly digest", "Newsletter content", "news@example.test")
        with mock.patch("email_semantic_engine.analyze_email", return_value={"ok": True, "decision": {"x": 1}}) as analyze:
            warmed = email_delivery.prepare_delivery_semantics(github_email, {"action": "needs_llm"}, {})
            self.assertTrue(warmed["ok"])
            self.assertEqual(warmed["decision_source"], "fast_path")
            analyze.assert_not_called()
            fallback = email_delivery.prepare_delivery_semantics(other_email, {"action": "needs_llm"}, {})
            analyze.assert_called_once()
            self.assertEqual(fallback, {"ok": True, "decision": {"x": 1}})


class GoldRegressionHarnessTests(unittest.TestCase):
    """Self-test the harness: a clean row passes, a tampered gold row errors."""

    def _build_snapshot(self, root: Path, gold_importance: str):
        root.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(root / "email.db"))
        con.execute(
            "CREATE TABLE messages (id TEXT, account TEXT, uid TEXT, subject TEXT, from_name TEXT, from_email TEXT, "
            "from_domain TEXT, date_sent TEXT, date_received TEXT, date_seen TEXT, has_attachment INTEGER, has_links INTEGER, "
            "final_category TEXT, importance TEXT, needs_reply INTEGER, has_deadline INTEGER, deadline TEXT, "
            "format_decision TEXT, summary_short TEXT, summary_long TEXT, push_status TEXT, attachment_policy TEXT, "
            "analysis_json TEXT)"
        )
        analysis = json.dumps({"code": "898176", "service": "Binance"})
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("gmail:1", "Gmail", "1", "[Binance] Login Verification", "Binance", "do-not-reply@ses.binance.com",
             "ses.binance.com", "Sat, 12 Dec 2026 08:41:53 +0000", "2026-12-12T08:41:53+00:00",
             "2026-12-12T08:45:24+00:00", 0, 0, "verification_code", gold_importance, 0, 0, "",
             "code_card", "summary", "summary", "pushed", "none", analysis),
        )
        con.commit()
        con.close()
        (root / "mailbox_scan.json").write_text(json.dumps({
            "targets": {"Gmail": {"1": {"text": BINANCE_BODY}}},
        }), encoding="utf-8")
        learning = root / "learning"
        learning.mkdir(exist_ok=True)
        lcon = sqlite3.connect(str(learning / "email_learning.sqlite"))
        lcon.execute("CREATE TABLE semantic_observations (message_key TEXT, decision_source TEXT, production_route TEXT, "
                     "model TEXT, category TEXT, importance TEXT, content_mode TEXT, llm_called INTEGER, cache_hit INTEGER, "
                     "decision_json TEXT)")
        decision = {
            "classification": {"category": "verification_code", "label": "验证码", "confidence": 0.9},
            "importance": {"level": gold_importance, "reason": ""},
            "notification": {"should_notify": True, "content_mode": "code_card", "summary_style": "paragraph",
                             "summary": "s", "key_points": [], "original_policy": "none", "original_reason": "",
                             "special_card": "code"},
            "action": {"required": False, "type": "", "description": "", "next_step": ""},
            "deadline": {"has_deadline": False, "datetime": "", "date_text": "", "confidence": 0.0},
            "attachments": {"present": False, "policy": "none", "important_names": [], "reason": ""},
            "risk": {"level": "none", "notes": []},
            "evidence": {"source_fields": ["subject", "body", "sender"], "uncertainties": []},
        }
        import hashlib
        message_key = "Gmail:gmail:1"
        lcon.execute(
            "INSERT INTO semantic_observations VALUES (?,?,?,?,?,?,?,?,?,?)",
            (message_key, "llm_validated", "intelligent_v2", "test-model", "verification_code", gold_importance,
             "code_card", 1, 0, json.dumps(decision, ensure_ascii=False)),
        )
        lcon.execute("CREATE TABLE message_decisions (message_key TEXT, decision_json TEXT)")
        lcon.execute(
            "INSERT INTO message_decisions VALUES (?,?)",
            (message_key, json.dumps({"delivery": {"notification_text": "### 🔐 验证码｜Gmail\n\n**验证码**\n```\n898176\n```"}})),
        )
        lcon.commit()
        lcon.close()

    def test_01_clean_snapshot_reports_zero_errors(self):
        import fast_path_gold_regression
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "snap"
            self._build_snapshot(root, "critical")
            report = fast_path_gold_regression.run(root, render_cards=False)
        self.assertTrue(report["ok"])
        self.assertEqual(report["conformance"]["errors"], 0)
        self.assertEqual(report["conformance"]["llm_rows_fired"], 1)
        self.assertEqual(report["conformance"]["aligned_rows"], 1)
        self.assertEqual(report["coverage"]["matched_by_module"], {"verification_code": 1})

    def test_02_tampered_gold_is_reported_as_error(self):
        import fast_path_gold_regression
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "snap"
            self._build_snapshot(root, "low")
            report = fast_path_gold_regression.run(root, render_cards=False)
        self.assertFalse(report["ok"])
        self.assertEqual(report["conformance"]["errors"], 1)
        self.assertEqual(report["conformance"]["errors_detail"][0]["field"], "importance")


if __name__ == "__main__":
    unittest.main(verbosity=2)
