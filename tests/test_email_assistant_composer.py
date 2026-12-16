#!/usr/bin/env python3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import email_assistant_composer as composer


class AssistantComposerTests(unittest.TestCase):
    def invoice_email(self):
        return {
            "account": "USTC",
            "subject": "Fwd: Invoice Overdue Notice",
            "from_name": "Miracle",
            "from_addr": "sender@example.test",
            "date": "2026-09-23 20:11 SGT",
            "body": """---------- Forwarded message ---------
From: Mitce
Dear Edward King,

This is a billing notice that your invoice no. 21770340 which was generated on 2026/08/28 is now overdue.

Your payment method is: Alipay支付寶
Invoice: 21770340
Balance Due: $3.00 USD
Due Date: 2026/09/07
You can login to your client area to view and pay the invoice.
Copyright © Mitce, All rights reserved.""",
            "attachments": [{"filename": "Invoice-21770340.pdf", "size_bytes": 167658}],
            "links": [{"url": "https://mitce.io/viewinvoice.php?id=21770340", "display_text": ""}],
        }

    def invoice_decision(self):
        return {
            "classification": {"category": "invoice_receipt", "label": "发票/收据"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "deadline_card",
                "summary_style": "bullets",
                "summary": "",
                "key_points": [
                    "---------- Forwarded message ---------",
                    "这是一封转发的账单通知：发票号21770340现已逾期。",
                    "应付余额$3.00 USD，到期日2026/09/07。",
                ],
                "original_policy": "excerpt",
            },
            "action": {"required": False},
            "deadline": {"has_deadline": True, "date_text": "2026-09-07"},
            "risk": {"level": "none", "notes": []},
        }

    def test_invoice_is_an_intent_card_not_a_body_template(self):
        result = composer.render_notification(
            self.invoice_email(), self.invoice_decision(),
            {"attachments": [{
                "filename": "Invoice-21770340.pdf",
                "download_status": "downloaded",
                "send_to_weixin": True,
            }]},
            {},
        )
        text = result["text"]
        self.assertIn("### 💳 账单已逾期｜USTC", text)
        self.assertIn("**发件人** `Miracle <sender@example.test>`", text)
        self.assertIn("**主题** `Fwd: Invoice Overdue Notice`", text)
        self.assertIn("**发票号**：`21770340`", text)
        self.assertIn("**应付金额**：`$3.00 USD`", text)
        self.assertIn("**到期日**：`2026/09/07`", text)
        self.assertIn("**付款方式**：`Alipay支付寶`", text)
        self.assertIn("[查看并处理账单](https://mitce.io/viewinvoice.php?id=21770340)", text)
        self.assertIn("**Invoice-21770340.pdf** · 已附上", text)
        self.assertNotIn("Forwarded message", text)
        self.assertNotIn("**要点**", text)
        self.assertNotIn("原文", text)
        self.assertNotIn("Dear Edward", text)

    def test_transport_and_negative_inventory_are_not_highlights(self):
        email = {
            "account": "USTC", "subject": "Fwd: Confirmation instructions",
            "from_name": "Miracle", "from_addr": "person@example.test",
            "body": "---------- Forwarded message ---------\nConfirm your email",
            "links": [{"url": "https://example.test/confirm?t=abc", "display_text": "Confirm your email"}],
        }
        decision = {
            "classification": {"category": "account_status_notice", "label": "账户状态"},
            "importance": {"level": "normal"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "bullets", "summary": "",
                "key_points": [
                    "邮件为转发内容，正文含 Confirm your email 确认链接。",
                    "无附件，无验证码数字，无明确截止时间。",
                    "请通过链接确认邮箱。",
                ],
                "original_policy": "none",
            },
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("请通过链接确认邮箱", text)
        self.assertIn("[确认账户或邮箱]", text)
        self.assertNotIn("无附件", text)
        self.assertNotIn("转发内容", text)

    def test_verification_card_ignores_year_and_shows_contextual_code(self):
        email = {
            "account": "USTC", "subject": "Confirm your Mozilla account to sync",
            "from_addr": "accounts@firefox.com",
            "body": "Copyright 2026 Mozilla. Your confirmation code is 943433 and expires in 5 minutes.",
        }
        decision = {
            "classification": {"category": "verification_code", "label": "验证码"},
            "importance": {"level": "high"},
            "notification": {"content_mode": "code_card", "summary": "", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("```\n943433\n```", text)
        self.assertNotIn("```\n2026\n```", text)

    def test_footer_mechanics_inside_model_point_are_not_highlights(self):
        email = {
            "account": "USTC",
            "subject": "[DeepSeek Service status] Confirm your subscription",
            "from_addr": "noreply@statuspage.io",
            "body": "Confirm subscription\nhttps://status.deepseek.com/subscriptions/confirm/token",
            "links": [{
                "url": "https://status.deepseek.com/subscriptions/confirm/token",
                "display_text": "Confirm subscription",
            }],
        }
        decision = {
            "classification": {"category": "system_automation_notice", "label": "系统自动化通知"},
            "importance": {"level": "low"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "bullets", "summary": "",
                "key_points": [
                    "DeepSeek Service 状态通知订阅确认邮件，需点击链接激活订阅。",
                    "邮件说明订阅状态更新，并附状态页与退订链接。",
                ],
                "original_policy": "none",
            },
            "action": {"required": True}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("需点击链接激活订阅", text)
        self.assertNotIn("退订", text)

    def test_fraud_awareness_is_not_rendered_as_a_task(self):
        email = {
            "account": "USTC", "subject": "重要提醒：多名同学遭遇境外诈骗，请注意防范！",
            "from_addr": "outgoing@ustc.edu.cn",
            "body": "请增强防范意识，遇可疑情况通过官方渠道核实，绝不转账。",
        }
        decision = {
            "classification": {"category": "school_notice", "label": "学校通知"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "bullets", "summary": "",
                "key_points": ["学校提醒境外交流同学注意防范电信诈骗。"],
                "original_policy": "none",
            },
            "action": {"required": True, "description": "请务必高度重视，增强防范意识"},
            "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("通知重点", text)
        self.assertNotIn("**需要处理**", text)

    def test_stale_action_without_deadline_requires_status_check(self):
        email = {
            "account": "USTC", "subject": "URGENT - article is ready for review",
            "from_addr": "editor@example.org", "date_sent": "2026-06-06 15:34 +0800",
            "body": "Please download the proof and return your corrections.",
        }
        decision = {
            "classification": {"category": "paper_manuscript_feedback", "label": "论文/稿件反馈"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "paragraph",
                "summary": "编辑要求下载校对稿并返回修改。", "key_points": [],
                "original_policy": "none",
            },
            "action": {"required": True, "description": "请尽快下载校对稿并回复编辑"},
            "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("这是一封历史邮件", text)
        self.assertNotIn("请尽快下载", text)

    def test_stale_relative_deadline_is_not_presented_as_live(self):
        email = {
            "account": "USTC", "subject": "Revision reminder",
            "from_addr": "editor@example.org", "date_sent": "2026-01-25 13:53 +0800",
            "body": "Please submit your revision within two weeks.",
        }
        decision = {
            "classification": {"category": "paper_manuscript_feedback", "label": "论文/稿件反馈"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "bullets", "summary": "",
                "key_points": ["期刊要求在两周内提交返修。"], "original_policy": "none",
            },
            "action": {"required": True, "description": "尽快提交返修"},
            "deadline": {"has_deadline": True, "date_text": "两周内"},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("邮件中的截止日期已过", text)
        self.assertIn("原截止时间：`两周内`", text)
        self.assertNotIn("尽快提交返修", text)
        self.assertNotIn("截止时间：`两周内`", text.replace("原截止时间：`两周内`", ""))

    def test_stale_validity_period_is_not_presented_as_live(self):
        email = {
            "account": "USTC", "subject": "订单处理完成",
            "from_addr": "orders@example.org", "date_sent": "2026-01-11 09:05 +0800",
            "body": "订单已处理完成，下载链接有效期为15天。",
        }
        decision = {
            "classification": {"category": "data_download_order_notice", "label": "数据/下载通知"},
            "importance": {"level": "normal"},
            "notification": {"summary": "订单已处理完成。", "key_points": [], "original_policy": "none"},
            "action": {"required": False},
            "deadline": {"has_deadline": True, "date_text": "15天"},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("邮件中的截止日期已过", text)
        self.assertIn("原截止时间：`15天`", text)

    def test_scholar_wrapper_uses_article_title_and_drops_share_chrome(self):
        title = "KT-LLM: an evidence-grounded framework"
        target = "https://www.nature.com/articles/s41746-025-02323-5"
        email = {
            "account": "USTC", "subject": "Kaiming He - 新的结果",
            "from_addr": "scholaralerts-noreply@google.com",
            "body": (
                f"{title}: https://scholar.google.com/scholar_url?url={target}&hl=zh-CN&sa=X\n"
                "which often leads to inconsistent reporting and poor policy compliance …\n"
                "https://scholar.google.com/citations?hl=zh-CN&update_op=email_library_add&info=abc\n"
                f"https://scholar.google.com/scholar_share?hl=zh-CN&oi=scholaralrt&ss=tw&url={target}&rt=KT-LLM"
            ),
            "links": [],
        }
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "low"},
            "notification": {"summary": "新增一篇论文。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn(f"[{title}]({target})", text)
        self.assertNotIn("scholar_share", text)
        self.assertNotIn("email_library_add", text)
        self.assertNotIn("which often leads", text)

    def test_curated_original_is_one_coherent_quote_not_mail_chrome(self):
        email = {
            "subject": "Fwd: Please review the draft", "from_addr": "person@example.test",
            "body": """---------- Forwarded message ---------
From: Person

Dear Edward,

Please review sections two and three and send comments before Friday.

The revised figures are attached for comparison.

Best regards""",
        }
        decision = {
            "classification": {"category": "personal_or_general", "label": "个人邮件"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "summary_plus_original", "summary_style": "paragraph",
                "summary": "请审阅第二、三节并在周五前反馈。", "key_points": [],
                "original_policy": "excerpt",
            },
            "action": {"required": True, "description": "审阅第二、三节", "next_step": "周五前反馈"},
            "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("**原文依据**", text)
        self.assertEqual(text.count("> "), 1)
        self.assertNotIn("Forwarded message", text)
        self.assertNotIn("Dear Edward", text)

    def test_academic_digest_unwraps_model_points_and_drops_footer_links(self):
        email = {
            "account": "USTC",
            "subject": "Fw: 学术研究周报 2026-W33",
            "from_name": "吴金宏",
            "from_addr": "vive@mail.ustc.edu.cn",
            "body": "本期关注 HighFM 与真实数据质量。",
            "links": [
                {"url": "https://agent.qq.com/page/identity?token=x", "display_text": "valentines@agent.qq.com"},
                {"url": "https://agent.qq.com/page/report?type=report", "display_text": "举报"},
                {"url": "https://agent.qq.com/page/report?type=unsubscribe", "display_text": "退订"},
            ],
            "attachments": [{"filename": "report.pdf"}],
        }
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "normal"},
            "notification": {
                "summary": "", "key_points": [
                    {"text": "本期聚焦 HighFM。", "evidence": "HighFM 那篇尤其值得关注"},
                    {"text": "真实数据质量比数量更重要。", "evidence": "AI 合成数据不如真实数据"},
                ],
                "original_policy": "none",
            },
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(
            email, decision,
            {"attachments": [{"filename": "report.pdf", "download_status": "downloaded", "send_to_weixin": True}]},
        )["text"]
        self.assertIn("本期聚焦 HighFM。", text)
        self.assertIn("真实数据质量比数量更重要。", text)
        self.assertNotIn("{'text'", text)
        self.assertNotIn("快捷操作", text)
        self.assertNotIn("agent.qq.com", text)
        self.assertIn("**report.pdf** · 已附上", text)

    def test_weekly_report_fallback_understands_document_structure(self):
        body = """# 学术研究周报 2026-W39

## 流水线统计
| 论文 | 研究问题 | 方法路径 |
|---|---|---|
| Broken table payload | must never become a chat bullet | raw |

## 入选论文
### 1. [A General Paper About Robust Vision](https://openreview.net/forum?id=paper-one)
- **来源：** OpenReview
- **作者：** Example Author

**研究问题：** 如何在分布变化下提升视觉模型的可靠性。

**为什么值得关注：** 该工作给出了可复现的跨数据集验证。

### 2. [A Journal Paper Beyond Preprints](https://doi.org/10.1000/example-two)
- **来源：** DOI / Crossref

**研究问题：** 如何校准多模态模型的不确定性。

### 3. [A Third Paper](https://arxiv.org/abs/2609.00001)
**研究问题：** 如何压缩大模型。
"""
        email = {
            "account": "USTC", "subject": "⚚ 学术研究周报 2026-W39",
            "from_name": "Weekly", "body": body,
            "attachments": [{"filename": "report.pdf"}], "links": [],
        }
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "low"},
            "notification": {
                "summary_style": "bullets", "summary": "",
                "key_points": [
                    "| 论文 | 研究问题 | 方法路径 | |---|---|---|",
                    "## 入选论文 ### 1. [A General Paper About Robust Vision](https://openreview.net/forum?id=paper-one)",
                ],
                "original_policy": "none",
            },
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(
            email, decision,
            {"attachments": [{"filename": "report.pdf", "download_status": "downloaded", "send_to_weixin": True}]},
        )["text"]
        self.assertIn("本期收录 3 篇论文", text)
        self.assertIn("《A General Paper About Robust Vision》", text)
        self.assertIn("首篇关注：如何在分布变化下提升视觉模型的可靠性", text)
        self.assertIn("[A General Paper About Robust Vision](https://openreview.net/forum?id=paper-one)", text)
        self.assertIn("[A Journal Paper Beyond Preprints](https://doi.org/10.1000/example-two)", text)
        self.assertNotIn("| 论文 |", text)
        self.assertNotIn("## 入选论文", text)
        self.assertNotIn("### 1.", text)
        self.assertNotIn("作者画像", text)

    def test_weekly_report_links_are_primary_papers_not_author_related_works(self):
        email = {
            "account": "USTC", "subject": "学术研究周报 2026-W39",
            "body": """## 入选论文
### 1. [Primary Paper One](https://arxiv.org/abs/2609.00001)
- **作者团队：** Example Lab
- [An author's older work (2023)](https://doi.org/10.1000/old)
### 2. [Primary Paper Two](https://openreview.net/forum?id=paper-two)
- **研究问题：** 第二篇研究什么？
### 3. [Primary Paper Three](https://doi.org/10.1000/primary-three)
""",
            "links": [{"url": "https://openalex.org/A123", "display_text": "Author profile"}],
        }
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "normal"},
            "notification": {"summary": "", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("[Primary Paper One](https://arxiv.org/abs/2609.00001)", text)
        self.assertIn("[Primary Paper Two](https://openreview.net/forum?id=paper-two)", text)
        self.assertIn("[Primary Paper Three](https://doi.org/10.1000/primary-three)", text)
        self.assertNotIn("older work", text)
        self.assertNotIn("openalex.org/A123", text)

    def test_legacy_weekly_report_pairs_plain_headings_with_following_links(self):
        email = {
            "account": "USTC", "subject": "学术研究周报 2026-W28",
            "body": """## 入选论文
### 1. First Plain Heading Paper
- **DOI：** 10.1000/first
- **链接：** https://doi.org/10.1000/first
### 2. Second Plain Heading Paper
- **原文：** https://openreview.net/forum?id=second
""",
        }
        view = composer._academic_document_view(email["body"])
        self.assertEqual(2, view["paper_count"])
        self.assertEqual("https://doi.org/10.1000/first", view["papers"][0]["url"])
        self.assertEqual("https://openreview.net/forum?id=second", view["papers"][1]["url"])
        links = composer._links(email, "academic_report_digest")
        self.assertEqual([
            ("First Plain Heading Paper", "https://doi.org/10.1000/first"),
            ("Second Plain Heading Paper", "https://openreview.net/forum?id=second"),
        ], links)

    def test_attachment_failure_is_explicit_not_silent(self):
        email = {"subject": "周报", "from_addr": "x@example.test", "attachments": [{"filename": "report.pdf"}]}
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "normal"},
            "notification": {"summary": "本期研究周报。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(
            email, decision,
            {"attachments": [{"filename": "report.pdf", "download_status": "download_failed"}]},
        )["text"]
        self.assertIn("**report.pdf** · 下载失败，请在邮箱查看", text)

    def test_truncated_model_action_is_replaced_by_complete_security_guidance(self):
        email = {
            "account": "USTC", "subject": "[GitHub] OAuth application added",
            "from_name": "GitHub", "body": "OpenCode was authorized with read:user.",
            "links": [{"url": "https://github.com/settings/security-log", "display_text": "security log"}],
        }
        decision = {
            "classification": {"category": "account_security", "label": "账户安全"},
            "importance": {"level": "high"},
            "notification": {"summary": "OpenCode 已获授权访问账户。", "key_points": [], "original_policy": "none"},
            "action": {"required": True, "description": "please co", "next_step": ""},
            "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertNotIn("please co", text)
        self.assertIn("如非本人操作", text)

    def test_scholar_alert_uses_titles_and_cleans_tracking_urls(self):
        email = {
            "account": "USTC", "subject": "Kaiming He - 新的结果", "from_addr": "scholaralerts-noreply@google.com",
            "body": "A Useful Paper on Vision\n( https://example.org/paper.pdf&hl=zh-CN&sa=X&scisig=secret )",
            "links": [{"url": "https://example.org/paper.pdf&hl=zh-CN&sa=X&scisig=secret", "display_text": ""}],
        }
        decision = {
            "classification": {"category": "academic_report_digest", "label": "学术报告摘要"},
            "importance": {"level": "low"},
            "notification": {"summary": "新增一条检索结果。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("[A Useful Paper on Vision](https://example.org/paper.pdf)", text)
        self.assertNotIn("scisig", text)

    def test_academic_alert_category_uses_same_scholar_link_quality(self):
        email = {
            "account": "USTC", "subject": "Kaiming He - 新的结果",
            "from_addr": "scholaralerts-noreply@google.com",
            "body": "A Useful Paper on Vision\n( https://example.org/paper.pdf&hl=zh-CN&sa=X&scisig=secret )",
            "links": [{"url": "https://example.org/paper.pdf&hl=zh-CN&sa=X&scisig=secret", "display_text": ""}],
        }
        decision = {
            "classification": {"category": "academic_alert_digest", "label": "学术快讯"},
            "importance": {"level": "low"},
            "notification": {"summary": "新增一条检索结果。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("### 🔎 学术快讯", text)
        self.assertIn("[A Useful Paper on Vision](https://example.org/paper.pdf)", text)
        self.assertNotIn("scisig", text)

    def test_balanced_parentheses_in_odata_link_are_preserved(self):
        email = {
            "account": "USTC", "subject": "Product checksum corrected",
            "from_addr": "support@example.test", "body": "The checksum is now correct.",
            "links": [{
                "url": "https://download.example.test/odata/v1/Products(20e7a65d-6997-470c-b727-9750c97012c3)/$value",
                "display_text": "Download corrected product",
            }],
        }
        decision = {
            "classification": {"category": "system_automation_notice", "label": "系统通知"},
            "importance": {"level": "low"},
            "notification": {"summary": "服务方已修正产品校验和。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("Products%2820e7a65d-6997-470c-b727-9750c97012c3%29/$value", text)
        self.assertNotIn("Products(20e7a65d-6997-470c-b727-9750c97012c3)/$value", text)

    def test_invoice_policy_link_is_not_presented_as_payment_action(self):
        email = {
            "account": "USTC", "subject": "网上购票系统-电子发票通知", "from_addr": "12306@rails.com.cn",
            "body": "发票号码：26349119423004141192，车次：G7449，票价：32.00元。",
            "links": [{"url": "https://www.12306.cn/mormhweb/mobile_zxdt/notice.html", "display_text": "铁路电子发票政策公告"}],
        }
        decision = {
            "classification": {"category": "invoice_receipt", "label": "发票/收据"},
            "importance": {"level": "normal"},
            "notification": {"summary": "", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("`26349119423004141192`", text)
        self.assertIn("`G7449`", text)
        self.assertNotIn("快捷操作", text)
        self.assertNotIn("政策公告", text)

    def test_apc_notice_uses_summary_and_payment_link_not_fake_date(self):
        email = {
            "account": "USTC", "subject": "Reminder: PAST DUE - Please Submit Your IEEE Article Processing Charge(s)",
            "from_addr": "no-reply@email.copyright.com",
            "body": "Please verify the charges and follow the steps to make a payment or generate an invoice.",
            "links": [{
                "url": "https://oa.copyright.com/apc-payment-ui/overview?id=abc&chargeset=CHARGES",
                "display_text": "Pay charges now / Raise an invoice",
            }],
        }
        decision = {
            "classification": {"category": "invoice_receipt", "label": "发票/收据"},
            "importance": {"level": "high"},
            "notification": {
                "content_mode": "summary_only", "summary_style": "bullets", "summary": "",
                "key_points": [
                    "IEEE通过RightsLink催缴已逾期的文章处理费。",
                    "请核实费用并付款或生成发票。",
                ],
                "original_policy": "none",
            },
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertIn("**账单摘要**", text)
        self.assertIn("IEEE通过RightsLink催缴", text)
        self.assertIn("[查看并处理账单]", text)
        self.assertNotIn("生成日期", text)

    def test_english_model_action_is_rewritten_for_orcid_authorization(self):
        email = {
            "account": "USTC", "subject": "[ORCID] You have new notifications",
            "from_addr": "DoNotReply@notify.orcid.org",
            "body": "Crossref would like to auto-update your ORCID record. Please click Grant permissions.",
            "links": [{"url": "https://orcid.org/inbox/encrypted/token/action", "display_text": "Grant permission"}],
        }
        decision = {
            "classification": {"category": "account_status_notice", "label": "账户状态"},
            "importance": {"level": "normal"},
            "notification": {"summary": "Crossref 请求更新 ORCID 成果。", "key_points": [], "original_policy": "none"},
            "action": {"required": True, "description": "please visit your ORCID", "next_step": ""},
            "deadline": {"has_deadline": False}, "risk": {"level": "none", "notes": []},
        }
        text = composer.render_notification(email, decision)["text"]
        self.assertNotIn("please visit", text)
        self.assertIn("确认是否授权 Crossref", text)
        # Legacy decisions without evidence IDs retain the source label instead
        # of inventing a semantic label and binding it to a URL by guesswork.
        self.assertIn("[Grant permission]", text)

    def test_runtime_chrome_preserves_mailbox_and_distinguishes_received_from_sent(self):
        email = {
            "account": "USTC", "subject": "账户状态更新", "from_addr": "notice@example.test",
            "body": "Your account status changed.",
            "date_sent": "Wed, 23 Sep 2026 20:11:00 +0800",
            "date_received": "Wed, 23 Sep 2026 20:12:34 +0800",
        }
        decision = {
            "classification": {"category": "account_status_notice", "label": "账户状态"},
            "importance": {"level": "high"},
            "notification": {"summary": "账户状态已更新。", "key_points": [], "original_policy": "none"},
            "action": {"required": False}, "deadline": {"has_deadline": False},
            "risk": {"level": "none", "notes": []},
        }
        text = composer.ensure_card_chrome(
            "**发件人** `notice@example.test`\n\n**主题** `账户状态更新`",
            email, decision,
        )
        self.assertTrue(text.startswith("### 📌 账户状态更新｜USTC"))
        self.assertIn("`重要` · `账户状态` · `2026-09-23 20:12`", text)
        self.assertIn(" · `2026-09-23 20:12`", text)
        self.assertNotIn("**收到**", text)
        self.assertNotIn("**发出**", text)
        self.assertNotIn("cached", text.lower())

    def test_runtime_chrome_replaces_old_generic_header_without_duplication(self):
        email = {"account": "USTC", "subject": "账单", "body": "invoice", "date_received": "2026-09-25T01:40:00+08:00"}
        decision = {
            "classification": {"category": "invoice_receipt", "label": "发票/收据"},
            "importance": {"level": "normal"},
        }
        old = "### 📬 新邮件｜USTC\n\n`普通` · `邮件`\n\n**发件人** `billing@example.test`\n\n**主题** `账单`"
        text = composer.ensure_card_chrome(old, email, decision)
        self.assertEqual(text.count("｜USTC"), 1)
        self.assertTrue(text.startswith("### 💳 账单与凭据｜USTC"))

    def test_invisible_format_characters_are_removed_from_action_links(self):
        self.assertEqual(
            composer._clean_url("https://example.test/form.doc\u200b"),
            "https://example.test/form.doc",
        )


if __name__ == "__main__":
    unittest.main()
