#!/usr/bin/env python3
"""Email delivery planner side effects and chat-ready formatting."""

import hashlib
import ipaddress
import json
import ntpath
import os
import re
import socket
import subprocess
import shutil
import tempfile
from html import unescape
import threading
import sys
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

try:
    import email_config
    import email_identity
    import email_store
except ImportError:
    email_config = None
    email_identity = None
    email_store = None

TRUST_DOWNLOAD_TLDS = (".edu.cn", ".ac.cn", ".gov.cn", ".com", ".org", ".net", ".cn")
SUSPICIOUS_TLDS = (".tk", ".ml", ".ga", ".cf", ".gq", ".xyz", ".top", ".club")


from email_timeutil import parse_datetime

def _github_run_failed_silent(email: dict) -> bool:
    """Operator policy 2026-12-18: GitHub Actions run-failed mail never pushes."""
    try:
        import email_fast_path_github
        return bool(email_fast_path_github.is_run_failed_notification(email or {}))
    except Exception:
        return False


def deliver_email(email: dict, rule_result: dict, analysis: dict, account: dict, semantic: dict = None) -> dict:
    """Apply delivery decision and side effects. Returns notification payload."""
    analysis = analysis or {}
    github_silent = _github_run_failed_silent(email)
    if analysis.get("should_notify") is False or github_silent:
        if github_silent:
            analysis = dict(analysis or {})
            analysis["should_notify"] = False
            analysis["suppressed_by_policy"] = "github_run_failed_silent"
        _persist_delivery(email, analysis, "", "skipped")
        return {"notification_text": "", "attachments": [], "schedule": [], "status": "skipped"}

    attachments = download_attachments(email, analysis, account)
    schedule = upsert_schedule(email, analysis)
    cron_entries = install_reminder_cron(schedule)
    text = format_notification(email, analysis, attachments, schedule)
    text = append_interaction_guidance(text, schedule, _compute_replyable(email, account, semantic))
    _persist_delivery(email, analysis, text, "pushed")
    return {
        "notification_text": text,
        "attachments": attachments,
        "schedule": schedule,
        "cron_entries": cron_entries,
        "status": "pushed",
    }


NO_REPLY_RE = re.compile(r"(?i)(?:^|[._+-])(no-?reply|do-?not-?reply|mailer-daemon|bounce)(?:@|[._+-])")
_REPLY_BLOCKED_RISK = {"high", "critical", "高", "严重"}
_REPLY_BLOCKED_CATEGORIES = {
    # Canonical automated/notification categories (email_semantic_schema.CATEGORIES):
    # their mailbox is unattended, so both the @回复 hint and the reply gate suppress.
    "verification_code", "account_security", "account_status_notice",
    "invoice_receipt", "health_check_notice", "system_automation_notice",
    "newsletter_marketing", "delivery_logistics", "data_download_order_notice",
    "academic_report_digest", "academic_alert_digest",
}


def reply_block_reason(sender, risk_label="", category="", account_type="himalaya") -> str:
    """Why the WeChat reply gate would block this message, or "" when it would succeed.

    Shared by the interaction hint and the action layer so the advertised
    ``@回复`` can never disagree with the enforced gate.
    """
    sender = str(sender or "").strip()
    if not sender or NO_REPLY_RE.search(sender):
        return "该邮件来自不可回复或自动发送地址，已阻止创建回复。"
    if str(risk_label or "").lower() in _REPLY_BLOCKED_RISK:
        return "该邮件被标记为高风险，已阻止从微信发起回复。"
    if str(category or "").lower() in _REPLY_BLOCKED_CATEGORIES:
        return "该邮件属于自动通知，默认不允许直接回复。"
    if str(account_type or "").lower() != "himalaya":
        return "该邮箱当前没有可验证的回复发送通道；请先在 Email Watchdog 中配置该账户的发信能力。"
    return ""


def _compute_replyable(email, account=None, semantic=None) -> bool:
    """Mirror email_watch._record_output_action's field derivation exactly.

    ``risk``/``category`` come from the delivery result's ``semantic`` sub-object
    just as the action layer reads them, falling back to ``email.rule_category``.
    Identical derivation keeps the ``@回复`` hint consistent with the reply gate
    on every route (production happy path, route-disabled, and legacy fallback).
    """
    email = email or {}
    account = account or {}
    sender = str(email.get("from_addr") or email.get("from_email") or "").strip()
    account_type = str(account.get("type") or "").strip()
    risk_label = ""
    category = ""
    if isinstance(semantic, dict):
        risk = semantic.get("risk") if isinstance(semantic.get("risk"), dict) else {}
        decision = semantic.get("decision") if isinstance(semantic.get("decision"), dict) else {}
        classification = decision.get("classification") if isinstance(decision.get("classification"), dict) else {}
        risk_label = str(risk.get("level") or "")
        category = str(classification.get("category") or "")
    if not category:
        category = str(email.get("rule_category") or "")
    return not reply_block_reason(sender, risk_label, category, account_type)


def append_interaction_guidance(text: str, schedule: list, replyable: bool = True) -> str:
    """Offer only actions that would succeed: ``@提醒`` iff schedulable deadlines
    exist, ``@回复`` iff replyable; ``@转发``/``@原文`` always. Never creates
    reminders merely from mail content.
    """
    candidates = [item for item in (schedule or []) if isinstance(item, dict) and item.get("deadline")]
    segments = []
    if candidates:
        reminder = "`@提醒 1,2`" if len(candidates) > 1 else "`@提醒`"
        segments.append(f"{reminder}以设置自动提醒")
    if replyable:
        segments.append("`@回复` 换行写正文")
    segments.append("`@转发 目标邮箱` 换行可附言")
    segments.append("`@原文` 查看原文")
    guidance = "> 引用本消息并：" + " ｜ ".join(segments)
    return (str(text or "").rstrip() + "\n\n" + guidance).strip()


def format_notification(email: dict, analysis: dict, attachments: list, schedule: list) -> str:
    analysis = analysis or {}
    attachments = attachments or []
    schedule = schedule or []
    import re
    from html import unescape as _html_unescape

    def clean(value, default=""):
        if value is None:
            return default
        text = str(value)
        text = text.replace("\\n", "\n").replace("\\t", "\t")
        text = _html_unescape(text)
        text = re.sub(r"<(br|BR)\s*/?>", "\n", text)
        text = re.sub(r"</(p|div|li|tr|h[1-6])\s*>", "\n", text, flags=re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = text.replace("\u00a0", " ")
        text = re.sub(r"[ \t\f\v]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip() or default

    def inline(value, default="", limit=260):
        text = clean(value, default)
        text = re.sub(r"\s+", " ", text).strip()
        text = text.replace("`", "'")
        if limit and len(text) > limit:
            return text[: max(0, limit - 1)].rstrip() + "…"
        return text

    def strip_headers_footers(text):
        kept = []
        for raw in clean(text).splitlines():
            line = raw.strip()
            if not line:
                kept.append("")
                continue
            if re.match(r"(?i)^(from|to|cc|bcc|subject|body|date|sent)\s*[:：]", line):
                continue
            if re.match(r"^(发件人|收件人|抄送|主题|正文|时间)\s*[:：]", line):
                continue
            if line.lower() in {"body:", "summary:", "正文:", "摘要:"}:
                continue
            if re.search(r"(举报退订|unsubscribe|auto[- ]?sent|automatically sent|此邮件由.*自动发送)", line, re.I):
                continue
            kept.append(line)
        text = "\n".join(kept)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def is_heading_or_list(line):
        s = line.strip()
        if not s:
            return True
        if re.match(r"^([#>*\-•·]|\d+[.)、]|[一二三四五六七八九十]+[、.])\s*", s):
            return True
        if re.match(r"^(附件|摘要|要点|正文|原文|建议|截止|提醒|风险提示)\s*[:：]?$", s):
            return True
        if re.match(r"^[A-Z][A-Z0-9 _/\-]{2,}$", s):
            return True
        return False

    def is_soft_break(prev, curr):
        p = prev.rstrip()
        c = curr.lstrip()
        if not p or not c:
            return False
        if is_heading_or_list(c):
            return False
        if re.search(r"[。！？!?；;：:]$", p):
            return False
        if re.search(r"[.!?]$", p) and re.search(r"^[A-Z0-9\"'“‘]", c):
            return False
        if re.match(r"^(Best|Regards|Thanks|Sincerely|此致|敬礼|署名|落款)$", c, re.I):
            return False
        if re.search(r"[A-Za-z0-9,，、)\]）]$", p) and re.search(r"^[A-Za-z0-9(（]", c):
            return True
        if re.search(r"[\u4e00-\u9fffA-Za-z0-9,，、]$", p) and re.search(r"^[\u4e00-\u9fffA-Za-z0-9]", c):
            return True
        return False

    def paragraphize(text, max_paragraphs=None, max_chars=None):
        text = strip_headers_footers(text)
        if not text:
            return []
        raw_lines = [x.strip() for x in text.splitlines()]
        paragraphs = []
        cur = ""
        for line in raw_lines:
            if not line:
                if cur:
                    paragraphs.append(cur.strip())
                    cur = ""
                continue
            if not cur:
                cur = line
                continue
            if is_soft_break(cur, line):
                glue = "" if re.search(r"[\u4e00-\u9fff]$", cur) and re.search(r"^[\u4e00-\u9fff]", line) else " "
                cur = cur.rstrip() + glue + line.lstrip()
            else:
                paragraphs.append(cur.strip())
                cur = line
        if cur:
            paragraphs.append(cur.strip())

        cleaned = []
        seen = set()
        total = 0
        for p in paragraphs:
            p = re.sub(r"\s+", " ", p).strip()
            p = re.sub(r"\s+([，。！？；：,.!?;:])", r"\1", p)
            p = re.sub(r"([（(])\s+", r"\1", p)
            p = re.sub(r"\s+([）)])", r"\1", p)
            if not p:
                continue
            key = re.sub(r"\s+", "", p.lower())[:80]
            if key in seen:
                continue
            seen.add(key)
            if max_chars and total + len(p) > max_chars:
                remain = max_chars - total
                if remain > 60:
                    cleaned.append(p[: remain - 1].rstrip() + "…")
                break
            cleaned.append(p)
            total += len(p)
            if max_paragraphs and len(cleaned) >= max_paragraphs:
                break
        return cleaned

    def norm(value):
        text = clean(value)
        text = re.sub(r"[`*_>\-\s\"'“”‘’\[\]（）()<>：:，,。.!！?？|｜]+", "", text)
        return text.lower()

    def quote_block(text, max_paragraphs=6, max_chars=1200):
        paras = paragraphize(text, max_paragraphs=max_paragraphs, max_chars=max_chars)
        if not paras:
            return ""
        # Preserve paragraph boundaries inside Markdown blockquote.
        # A plain blank line would end the quote; `>` keeps the visual gap within it.
        # Visible blank quote line: Weixin may collapse a bare '>' line, so use ideographic space.
        # Separate blockquote paragraphs with a real Markdown blank line for Weixin-visible spacing.
        return "\n\n".join("> " + p for p in paras)

    def sender_text():
        if email_identity is not None:
            return email_identity.canonical_sender(email)
        return inline(_sender_display(email), "未知发件人", 220)

    def level_text(value):
        value = inline(value, "medium", 60).lower()
        return {"urgent": "紧急", "high": "重要", "medium": "普通", "low": "低优先级", "ignore": "低优先级", "skip": "跳过"}.get(value, value or "普通")

    subject = inline(email.get("subject"), "无主题", 260)
    account = inline(email.get("account"), "Email", 80)
    sender = sender_text()
    raw_sender = (email.get("from_addr") or email.get("from_email") or "") + " " + (email.get("from_name") or "")
    body_raw = email.get("body") or email.get("body_plain") or email.get("plain") or email.get("text") or ""
    body = strip_headers_footers(body_raw)
    summary_raw = strip_headers_footers(analysis.get("formatted_summary") or email.get("summary") or "")

    def is_weekly_report():
        # plugin.yaml exposes weekly_report_notifications; when a user turns it
        # off, a weekly report is treated as ordinary mail instead of a digest.
        try:
            _settings_blob = settings() or {}
            _switch = (_settings_blob.get("delivery", {}) or {}).get("weekly_report_notifications")
        except Exception:
            _switch = None
        if _switch is False:
            return False
        blob = f"{subject}\n{sender}\n{raw_sender}".lower()
        return ("周报" in blob or "weekly briefing" in blob or "weekly-briefing" in blob or "agent mail" in body.lower())

    def category_text(value):
        if is_weekly_report():
            return "学术周报"
        value = inline(value, "email", 80)
        return {
            "verification_code": "验证码", "invoice_receipt": "发票/收据", "school_notice": "学校通知",
            "personal_task": "个人邮件", "paper_feedback": "论文/审稿", "meeting_event": "会议/活动",
            "marketing": "营销", "security_alert": "安全提醒", "system_notification": "系统通知",
            "email": "邮件", "other": "邮件",
        }.get(value, value)

    def local_time_text(value):
        raw = inline(value, limit=180)
        if not raw:
            return ""
        try:
            from datetime import datetime, timezone, timedelta
            from email.utils import parsedate_to_datetime
            s = raw.replace("Z", "+00:00")
            try:
                d = parse_datetime(s)
            except Exception:
                d = parsedate_to_datetime(raw)
            if d.tzinfo is None:
                return raw
            return d.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M SGT")
        except Exception:
            return raw

    def action_text():
        action = analysis.get("action_needed") if isinstance(analysis.get("action_needed"), dict) else {}
        if not action:
            return ""
        return inline(action.get("description") or action.get("next_step") or ("需要处理" if action.get("required") else ""), limit=220)

    def has_deadline():
        deadline = analysis.get("deadline") if isinstance(analysis.get("deadline"), dict) else {}
        return bool(deadline.get("has_deadline") or deadline.get("datetime") or deadline.get("date_text"))

    def should_drop_summary(summary):
        if not summary:
            return True
        s_norm = norm(summary)
        subj_norm = norm(subject)
        if len(s_norm) < 12:
            return True
        if subj_norm and (s_norm in subj_norm or subj_norm in s_norm):
            return True
        if re.match(r"^\[[^\]]+\]\s*", summary.strip()) and subj_norm in s_norm:
            return True
        return False

    def make_bullets():
        kp = analysis.get("key_points") or analysis.get("points")
        if isinstance(kp, list):
            items = [inline(x, limit=120) for x in kp if inline(x, limit=120)]
            if items:
                return items[:4]
        paras = paragraphize(body, max_paragraphs=8, max_chars=1800)
        if len(body) < 360 and not is_weekly_report():
            return []
        keywords = [
            "arxiv", "crossref", "web_search", "search", "irrelevant", "dataset", "benchmark", "satellite",
            "realtime", "real-time", "hyperspectral", "segmentation", "detection", "smoke", "wildfire",
            "paper", "review", "submission", "attachment", "pdf", "report", "deadline", "submit",
            "meeting", "need", "完成", "报告", "周报", "数据集", "星载", "实时", "高光谱", "分割", "检测", "论文", "附件",
        ]
        scored = []
        for idx, p in enumerate(paras):
            low = p.lower()
            score = max(0, 5 - idx) * 0.3
            score += min(4, len(re.findall(r"[A-Z][A-Za-z0-9\-]{2,}", p))) * 0.6
            score += min(3, len(re.findall(r"\d+", p))) * 0.4
            for kw in keywords:
                if kw.lower() in low:
                    score += 1.0
            if len(p) < 16:
                score -= 2.0
            if re.match(r"^(hey|hi|hello|dear)\b", p, re.I):
                score -= 2.0
            scored.append((score, idx, p))
        scored.sort(key=lambda x: (-x[0], x[1]))
        picked = []
        seen = set()
        for score, idx, p in scored:
            if score < 0.8 and picked:
                continue
            item = inline(p, limit=130)
            key = norm(item)[:70]
            if not key or key in seen:
                continue
            seen.add(key)
            picked.append((idx, item))
            if len(picked) >= (4 if is_weekly_report() else 3):
                break
        picked.sort()
        return [x for _, x in picked]

    def attachment_name(att):
        name = inline(att.get("filename") or att.get("name") or "", limit=180)
        bad = {"", "(attachments present)", "attachments present", "attachment present", "listed", "unknown"}
        if name.strip().lower() in bad:
            return ""
        return name

    importance = analysis.get("user_relevance") or email.get("importance") or "medium"
    category = analysis.get("semantic_category") or analysis.get("final_category") or email.get("rule_category") or "email"
    level = level_text(importance)
    category_label = category_text(category)
    date_sent = local_time_text(email.get("date_sent"))
    action = action_text()

    if (analysis.get("format_decision") or "") == "code_extraction":
        code = inline(analysis.get("code") or _extract_code(f"{subject}\n{body}"), "未识别", 80)
        lines = [f"### 🔐 验证码｜{account}", "", f"`{level}` · `{category_label}`", "", f"**验证码**  \n{code}", "", f"**发件人**  \n{sender}", "", f"**主题**  \n{subject}"]
        if date_sent:
            lines.extend(["", f"**时间**  \n{date_sent}"])
        return "\n".join(lines).strip()

    icon = "🚨" if level == "紧急" else ("📌" if level == "重要" else ("📰" if is_weekly_report() else "📬"))
    title = "学术周报" if is_weekly_report() else "新邮件"
    meta = f"`{level}` · `{category_label}`"
    if date_sent:
        meta += f" · `{date_sent}`"

    lines = [f"### {icon} {title}｜{account}", "", meta, "", "**发件人**", sender, "", "**主题**", subject]

    summary_ok = not should_drop_summary(summary_raw)
    bullets = make_bullets()
    excerpt = quote_block(body, max_paragraphs=(7 if is_weekly_report() else 5), max_chars=(1400 if is_weekly_report() else 1100))

    if summary_ok:
        summary_block = quote_block(summary_raw, max_paragraphs=3, max_chars=420)
        if summary_block:
            lines.extend(["", "**摘要**", summary_block])

    if bullets:
        lines.extend(["", "**要点**"])
        for i, item in enumerate(bullets, 1):
            lines.append(f"{i}. {item}")

    show_excerpt = bool(excerpt) and (not bullets or level in {"重要", "紧急"} or action or has_deadline() or len(body) <= 1400 or is_weekly_report())
    if show_excerpt:
        lines.extend(["", "**原文摘录**", excerpt])

    if action:
        lines.extend(["", f"**建议**  \n{action}"])

    deadline = analysis.get("deadline") if isinstance(analysis.get("deadline"), dict) else {}
    if deadline.get("has_deadline") or deadline.get("datetime") or deadline.get("date_text"):
        lines.append(f"**截止 / 时间**  \n{inline(deadline.get('datetime') or deadline.get('date_text') or '未明确', limit=180)}")

    if attachments:
        good = []
        generic_count = 0
        for att in attachments[:6]:
            name = attachment_name(att)
            if name:
                local_path = inline(att.get("local_path"), limit=220)
                good.append(f"- 📎 {name}" + (f"｜已保存：`{local_path}`" if local_path else ""))
            else:
                generic_count += 1
        lines.extend(["", "**附件**"])
        if good:
            lines.extend(good)
            if len(attachments) > len(good):
                lines.append(f"- 📎 另有 {len(attachments) - len(good)} 个附件未展开")
        else:
            count = len(attachments) or generic_count
            lines.append(f"- 📎 有附件 {count} 个，文件名未解析，请在邮箱查看")
    elif email.get("has_attachments") or email.get("has_attachment"):
        lines.extend(["", "**附件**", "- 📎 有附件，文件名未解析，请在邮箱查看"])

    reminder_lines = []
    for item in schedule:
        if not isinstance(item, dict):
            continue
        for reminder in item.get("reminders", []) or []:
            if not isinstance(reminder, dict):
                continue
            when = inline(reminder.get("time"), limit=120)
            kind = inline(reminder.get("kind"), limit=80)
            msg = inline(reminder.get("message"), limit=180)
            line = " ".join(x for x in [when, kind, msg] if x)
            if line:
                reminder_lines.append(line)
            if len(reminder_lines) >= 4:
                break
        if len(reminder_lines) >= 4:
            break
    if reminder_lines:
        lines.extend(["", "**提醒 / Reminders:**"])
        lines.extend([f"- {x}" for x in reminder_lines])

    risk_notes = []
    for x in analysis.get("risk_notes", []) or []:
        note = inline(x, limit=180)
        if not note:
            continue
        if note.lower() in {"llm disabled", "llm_disabled", "local llm disabled"}:
            continue
        risk_notes.append(note)
    if risk_notes:
        lines.extend(["", "**风险提示**"])
        lines.extend([f"- {x}" for x in risk_notes[:3]])

    text = "\n".join(line.rstrip() for line in lines if line is not None).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _transport_uid(email: dict) -> str:
    """Raw per-mailbox Himalaya UID used to address a message on the wire.

    Storage keys are account-scoped (``account:uid``) for cross-account
    uniqueness, but Himalaya addresses a message by its raw UID within the
    ``-c <config>``/``-a <alias>`` account context. Passing the scoped key makes
    every transport call fail (``invalid digit found in string``). Prefer the
    explicit ``uid``; otherwise strip a leading ``account:`` namespace. A bare
    legacy id (no colon) is already raw and passes through unchanged.
    """
    raw = str((email or {}).get("uid") or "").strip()
    if raw:
        return raw
    for key in ("msg_id", "id"):
        value = str((email or {}).get(key) or "").strip()
        if value:
            return value.split(":", 1)[1] if ":" in value else value
    return ""


def download_attachments(email: dict, analysis: dict, account: dict) -> list:
    """Download allowed attachments and persist paths in email_store.attachments."""
    attachments = email.get("attachments") or []
    has_attachments = email.get("has_attachments") or email.get("has_attachment") or bool(attachments)
    settings = email_config.get_delivery_settings() if email_config else {}
    category = str(
        analysis.get("semantic_category") or analysis.get("final_category") or ""
    ).strip().lower()
    if not has_attachments:
        if (
            category == "invoice_receipt"
            and settings.get("auto_download_attachments", True)
            and settings.get("forward_attachments", settings.get("forward_attachments_to_weixin", True))
        ):
            return _download_linked_invoice_pdfs(email, settings)
        return []

    policy = (analysis.get("attachment_handling") or {}).get("policy") or "none"
    policy = _policy_after_domain_guard(policy, email)
    # A weekly research report is incomplete without its report document.  The
    # semantic model may conservatively choose list_only for an unfamiliar
    # sender, but a bounded PDF still passes the normal extension, size and
    # content checks below and is safe to deliver as a document.  Keep this
    # override narrow so stale QR images and unrelated attachments remain
    # governed by the model's list_only decision.
    if policy in ("none", "list_only") and category == "academic_report_digest":
        names = [
            str(item.get("filename") or item.get("name") or "").strip().lower()
            for item in attachments if isinstance(item, dict)
        ]
        if any(name.endswith(".pdf") for name in names):
            policy = "download_safe"
    if policy in ("none", "list_only") and category in {
        "personal_or_general", "research_feedback_thread", "paper_manuscript_feedback",
    }:
        names = [
            str(item.get("filename") or item.get("name") or "").strip().lower()
            for item in attachments if isinstance(item, dict)
        ]
        if any(Path(name).suffix in {".pdf", ".png", ".jpg", ".jpeg", ".doc", ".docx"} for name in names):
            policy = "download_safe"
    if (
        policy in ("none", "list_only")
        and not analysis.get("production_semantic_route")
        and settings.get("auto_forward_safe_attachments", True)
        and settings.get("forward_attachments", settings.get("forward_attachments_to_weixin", True))
    ):
        policy = "download_safe"
    if policy in ("none", "list_only"):
        listed = _list_attachments(email, attachments, policy)
        for att in listed:
            _persist_attachment(email, att)
        return listed

    if settings.get("auto_download_attachments", True) is False:
        return _list_attachments(email, attachments, "listed")

    save_root = _save_root(policy)
    message_part = re.sub(
        r"[^A-Za-z0-9._-]+", "_", str(email.get("msg_id") or email.get("id") or "message")
    ).strip("._")[:96] or "message"
    # A per-message directory avoids filename collisions and makes a repeated
    # attachment command observable even when another mail used the same name.
    save_dir = os.path.join(save_root, datetime.now().strftime("%Y-%m"), message_part)
    os.makedirs(save_dir, exist_ok=True)
    saved_paths = []

    if account.get("type") == "himalaya":
        cfg = account.get("himalaya_config") or account.get("config")
        if cfg:
            saved_paths = _download_himalaya_with_retry(
                cfg, _transport_uid(email), save_dir,
                account_key=str(account.get('id') or account.get('label') or 'account'),
            )

    saved_paths = [_normalize_extensionless_attachment(path) for path in saved_paths]
    result = []
    if saved_paths:
        # Invoice providers often wrap PDF/OFD receipts in a ZIP.  Expand only
        # a tightly bounded, traversal-safe set of document members so Weixin
        # can deliver the actual receipt instead of an opaque archive.
        expanded = []
        expanded_archives = set()
        for path in list(saved_paths):
            if str(path).lower().endswith(".zip"):
                children = _extract_safe_archive_documents(path, save_dir, settings)
                if children:
                    expanded_archives.add(str(path))
                    expanded.extend(children)
        saved_paths.extend(expanded)
        invoice_primary_present = category == "invoice_receipt" and any(
            Path(str(path)).suffix.lower() in {".pdf", ".ofd"} for path in saved_paths
        )
        for path in saved_paths:
            allowed, reason, size_bytes = _attachment_forward_policy(path, settings)
            if str(path) in expanded_archives:
                allowed, reason = False, "archive_expanded"
            suffix = Path(str(path)).suffix.lower()
            if category == "invoice_receipt" and suffix == ".xml":
                allowed, reason = False, "auxiliary_invoice_xml"
            elif invoice_primary_present and suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                allowed, reason = False, "invoice_inline_asset"
            att = {
                "filename": os.path.basename(path),
                "local_path": path,
                "download_status": "downloaded",
                "policy": policy,
                "size_bytes": size_bytes,
                "send_to_weixin": allowed,
                "forward_reason": reason,
            }
            _persist_attachment(email, att)
            result.append(att)
    else:
        result = _list_attachments(email, attachments, "download_failed")
        for att in result:
            _persist_attachment(email, att)
    return result


def _normalize_extensionless_attachment(path: str) -> str:
    """Give trustworthy magic-identified files an extension before forwarding."""
    try:
        source = Path(path).expanduser().resolve(strict=True)
        if source.suffix or not source.is_file() or source.is_symlink():
            return str(source)
        with source.open("rb") as stream:
            magic = stream.read(16)
        extension = ""
        if magic.startswith(b"%PDF-"):
            extension = ".pdf"
        elif magic.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        elif magic.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif magic.startswith((b"GIF87a", b"GIF89a")):
            extension = ".gif"
        elif magic.startswith(b"RIFF") and magic[8:12] == b"WEBP":
            extension = ".webp"
        if not extension:
            return str(source)
        target = source.with_name(source.name + extension)
        if target.exists():
            if target.stat().st_size == source.stat().st_size:
                source.unlink(missing_ok=True)
                return str(target)
            target = source.with_name(source.name + "-detected" + extension)
        os.replace(source, target)
        return str(target)
    except Exception:
        return str(path)


def _public_https_url(value):
    """Reject local/private destinations before and after HTTP redirects."""
    try:
        parsed = urlparse(str(value or ""))
        host = (parsed.hostname or "").strip().lower()
        if parsed.scheme.lower() != "https" or not host or host in {"localhost", "localhost.localdomain"}:
            return False
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = [
                ipaddress.ip_address(row[4][0])
                for row in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            ]
        return bool(addresses) and all(
            not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                 or ip.is_multicast or ip.is_unspecified)
            for ip in addresses
        )
    except Exception:
        return False


def _download_linked_invoice_pdfs(email, settings=None):
    """Fetch a direct, bounded PDF invoice when the mail only contains a link."""
    settings = settings or (email_config.get_delivery_settings() if email_config else {})
    candidates = []
    for item in email.get("links") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        label = str(item.get("display_text") or item.get("label") or "").strip()
        path = unquote(urlparse(url).path or "")
        if (
            (re.search(r"(?i)(?:invoice|发票).{0,20}(?:pdf|下载)", f"{label} {path}") or path.lower().endswith(".pdf"))
            and _public_https_url(url)
        ):
            candidates.append((url, label, path))
    if not candidates:
        return []
    try:
        max_bytes = int(settings.get("attachment_max_bytes") or 25 * 1024 * 1024)
    except Exception:
        max_bytes = 25 * 1024 * 1024
    max_bytes = max(1 * 1024 * 1024, min(max_bytes, 50 * 1024 * 1024))
    message_part = re.sub(
        r"[^A-Za-z0-9._-]+", "_", str(email.get("msg_id") or email.get("id") or "message")
    ).strip("._")[:96] or "message"
    save_dir = Path(_save_root("download_safe")) / datetime.now().strftime("%Y-%m") / message_part
    save_dir.mkdir(parents=True, exist_ok=True)
    for url, _label, raw_path in candidates[:2]:
        name = Path(raw_path).name or f"invoice-{message_part}.pdf"
        name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", name)[:180]
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        target = save_dir / name
        partial = target.with_suffix(target.suffix + ".part")
        try:
            request = Request(url, headers={"User-Agent": "Hermes-Email-Watchdog/0.6"})
            with urlopen(request, timeout=20) as response:
                if not _public_https_url(response.geturl()):
                    continue
                length = int(response.headers.get("Content-Length") or 0)
                if length > max_bytes:
                    continue
                data = response.read(max_bytes + 1)
            if len(data) > max_bytes or not data.startswith(b"%PDF-"):
                continue
            partial.write_bytes(data)
            os.replace(partial, target)
            allowed, reason, size_bytes = _attachment_forward_policy(str(target), settings)
            att = {
                "filename": target.name,
                "local_path": str(target),
                "download_status": "downloaded",
                "policy": "download_safe",
                "size_bytes": size_bytes,
                "send_to_weixin": allowed,
                "forward_reason": reason,
                "source": "invoice_pdf_link",
            }
            _persist_attachment(email, att)
            return [att]
        except Exception:
            try:
                partial.unlink(missing_ok=True)
            except Exception:
                pass
    return []


def _extract_safe_archive_documents(archive_path, save_dir, settings=None):
    """Extract safe invoice/report files from a small ZIP without traversal."""
    import zipfile
    settings = settings or (email_config.get_delivery_settings() if email_config else {})
    allowed = {".pdf", ".ofd", ".xml", ".txt", ".png", ".jpg", ".jpeg"}
    try:
        max_bytes = min(int(settings.get("attachment_max_bytes") or 25 * 1024 * 1024), 50 * 1024 * 1024)
    except Exception:
        max_bytes = 25 * 1024 * 1024
    root = Path(save_dir).resolve()
    output = []
    try:
        with zipfile.ZipFile(archive_path) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if len(members) > 20 or sum(max(0, m.file_size) for m in members) > max_bytes:
                return []
            for member in members:
                leaf = Path(member.filename.replace("\\", "/")).name
                if not leaf or Path(leaf).suffix.lower() not in allowed or member.file_size <= 0:
                    continue
                target = (root / (Path(archive_path).stem + "_contents") / leaf).resolve()
                if root not in target.parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as source, target.open("wb") as destination:
                    remaining = max_bytes
                    while remaining > 0:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        destination.write(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        target.unlink(missing_ok=True)
                        continue
                output.append(str(target))
    except Exception:
        return []
    return output


def _attachment_forward_policy(path: str, settings: dict | None = None) -> tuple[bool, str, int]:
    """Return whether a downloaded file is safe and bounded for Weixin forwarding."""
    settings = settings or (email_config.get_delivery_settings() if email_config else {})
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
        if not resolved.is_file() or resolved.is_symlink():
            return False, "not_regular_file", 0
        size = int(resolved.stat().st_size)
    except Exception:
        return False, "file_unavailable", 0

    try:
        max_bytes = int(settings.get("attachment_max_bytes") or 25 * 1024 * 1024)
    except Exception:
        max_bytes = 25 * 1024 * 1024
    max_bytes = max(1 * 1024 * 1024, min(max_bytes, 100 * 1024 * 1024))
    if size <= 0:
        return False, "empty_file", size
    if size > max_bytes:
        return False, "file_too_large", size

    configured = settings.get("attachment_safe_extensions") or []
    safe_exts = {
        str(item).strip().lower() if str(item).strip().startswith(".") else "." + str(item).strip().lower()
        for item in configured if str(item).strip()
    }
    if not safe_exts:
        safe_exts = {
            ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt", ".csv",
            ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".7z", ".ofd",
        }
    # OFD is the official structured e-invoice format used by Chinese tax and
    # railway systems.  It is a data document, not executable content.
    safe_exts.add(".ofd")
    suffix = resolved.suffix.lower()
    if suffix not in safe_exts:
        return False, "unsafe_extension", size
    return True, "safe_bounded_attachment", size


def _concise_label(value, limit: int = 42) -> str:
    """Collapse multi-line/bullet text into one concise, boundary-aware line.

    Schedule titles default to the full ``formatted_summary`` (a multi-bullet
    block) that renders poorly in a table cell and, when hard-cut, reads as a
    dangling fragment. Cut at a sentence/clause boundary so the label stays
    meaningful instead of truncated mid-word.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    text = text.lstrip("-*•·").strip()
    if not text:
        return ""
    sentence_end = re.search(r"[。；;！!？?]", text)
    if sentence_end and sentence_end.end() <= limit:
        return text[:sentence_end.end()].rstrip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in ("，", ",", "、", " "):
        idx = head.rfind(sep)
        if idx >= int(limit * 0.6):
            return head[:idx].rstrip("，,、 ") + "…"
    return head.rstrip() + "…"


_META_SUMMARY_MARKERS = (
    "主题为", "是关于", "关于《", "内容包括", "内容明确", "正文内容",
    "这符合", "的特点", "明确提到", "该事项存在", "该邮件", "这封邮件",
    "本邮件", "邮件主题", "邮件称", "邮件要求", "邮件说明",
)


def _is_meta_summary(text) -> bool:
    """True when text describes the email itself rather than the user's task.

    The model frequently fills ``action_needed.description`` with commentary
    like "邮件主题为《…》内容包括…" or "该邮件是关于…的特点". That tells the
    user nothing about what they must do, so it must not become the label.
    """
    t = str(text or "")
    return any(marker in t for marker in _META_SUMMARY_MARKERS)


def _schedule_action_text(analysis: dict) -> str:
    """The imperative task for a schedule, or "" when the model gave nothing.

    ``next_step`` is the model's "do this" phrasing; ``description`` is often
    meta-commentary about the email, so non-meta text wins. Meta text is kept
    as a last resort: an imperfect task line beats an empty one, which would
    leave the user guessing what the schedule actually demands.
    """
    action = analysis.get("action_needed") if isinstance(analysis.get("action_needed"), dict) else {}
    meta_fallback = ""
    for raw in (action.get("next_step"), action.get("description")):
        text = " ".join(str(raw or "").split()).strip()
        if not text:
            continue
        if not _is_meta_summary(text):
            return text
        meta_fallback = meta_fallback or text
    return meta_fallback


def _concise_schedule_title(analysis: dict, email: dict) -> str:
    """Recognizable one-line label for a schedule.

    Lead with the email subject — it is what the user recognizes in their inbox
    — and show it in full: the user asked for complete text, and a subject is
    bounded by the mail itself. Only the model's multi-bullet summary fallback
    gets the boundary-aware cut, since that blob has no natural end.
    """
    subject = " ".join(str((email or {}).get("subject") or "").split())
    if subject:
        return subject
    action = _schedule_action_text(analysis)
    if action:
        return action
    return _concise_label(analysis.get("formatted_summary"), 160) or "邮件待办"


def upsert_schedule(email: dict, analysis: dict) -> list:
    """Build inert reminder candidates. Activation requires an authorized quote action.

    Fans out over ``analysis['deadlines']`` so one email can offer several
    distinct schedules (e.g. a CFP with separate abstract and full-paper due
    dates). Falls back to the singular ``analysis['deadline']`` — emitting one
    ``:main`` candidate exactly as before — when no list is present, so cached
    decisions keep working unchanged.
    """
    if not email_store:
        return []
    settings = email_config.get_delivery_settings() if email_config else {}
    if settings.get("create_reminders", True) is False:
        return []

    msg_id = email.get("id") or email.get("msg_id")
    base_title = _concise_schedule_title(analysis, email)
    action_text = _schedule_action_text(analysis)
    default_reminders = analysis.get("reminder_schedule") or []
    message_date = email.get("date_sent") or email.get("date")
    singular = analysis.get("deadline") if isinstance(analysis.get("deadline"), dict) else {}

    deadline_items = [d for d in (analysis.get("deadlines") or []) if isinstance(d, dict)]
    if not deadline_items:
        if singular.get("has_deadline") or singular.get("datetime") or singular.get("date_text"):
            deadline_items = [{
                "datetime": singular.get("datetime") or "",
                "date_text": singular.get("date_text") or "",
                "label": "",
                "venue": "",
                "timezone": singular.get("timezone") or "",
            }]
    if not deadline_items:
        return []

    multi = len(deadline_items) > 1
    items = []
    for index, entry in enumerate(deadline_items, start=1):
        timezone_name = _effective_timezone_name(
            entry.get("timezone") or singular.get("timezone") or settings.get("timezone", "auto")
        )
        deadline_value = entry.get("datetime") or entry.get("date_text") or ""
        deadline_value = _resolve_deadline_value(deadline_value, message_date, timezone_name)
        resolved_deadline = _parse_datetime(deadline_value, timezone_name)
        if resolved_deadline is None or resolved_deadline <= datetime.now(resolved_deadline.tzinfo):
            # Never create active calendar/reminder state for an ambiguous or
            # already expired historical deadline.
            continue
        label = " ".join(str(entry.get("label") or "").split())[:120]
        venue = " ".join(str(entry.get("venue") or "").split())[:120]
        title = base_title
        if label and label not in title:
            title = f"{base_title}｜{label}"
        if venue:
            title = f"{title}（{venue}）"
        reminders = list(default_reminders)
        if not reminders and deadline_value:
            reminders = _default_reminders(deadline_value, title, settings)
        sched_id = f"{msg_id}:{index}" if multi else f"{msg_id}:main"
        # Per-item task text: for a multi-deadline email each schedule is its own
        # task, so the reminder 待办 must be that task's label, not the shared
        # whole-email action summary. Single-deadline items keep action_text.
        item_action = label or action_text
        item = {
            "id": sched_id,
            "message_id": msg_id,
            "title": title,
            "label": label,
            "venue": venue,
            "action_needed": item_action,
            "deadline": deadline_value,
            "timezone": timezone_name,
            "status": "offered",
            "reminder_json": json.dumps(reminders, ensure_ascii=False),
        }
        items.append({**item, "reminders": reminders})
    return items


def install_reminder_cron(schedule_items: list) -> list:
    """Describe reminders owned by the portable persistent watchdog scheduler."""
    settings = email_config.get_delivery_settings() if email_config else {}
    entries = []
    for item in schedule_items:
        if str(item.get("status") or "") != "active":
            continue
        for reminder in item.get("reminders", []):
            entries.append({
                "schedule_id": item.get("id"),
                "time": reminder.get("time"),
                "kind": reminder.get("kind"),
                "managed": bool(settings.get("managed_cron", False)),
            })
    return entries


def _zone_or_beijing(name="Asia/Shanghai"):
    """``ZoneInfo(name)`` with a safe fallback when tzdata is absent (e.g. Windows).

    ``zoneinfo`` needs the tzdata package on hosts without a system tz database.
    Asia/Shanghai (and common aliases) is a fixed UTC+8 with no DST since 1991,
    so it maps to a fixed offset; an unrecognised zone falls back to UTC rather
    than crashing the reminder/render path.
    """
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        norm = str(name or "").strip().casefold()
        if norm in {
            "asia/shanghai", "shanghai", "prc", "asia/chongqing",
            "asia/harbin", "asia/urumqi", "etc/gmt-8", "gmt+8", "utc+8",
        }:
            return timezone(timedelta(hours=8))
        return timezone.utc


def _parse_datetime(value, tz_name="Asia/Shanghai"):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = parse_datetime(raw)
    except Exception:
        return None
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=_zone_or_beijing(_effective_timezone_name(tz_name)))
        except Exception:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt


def _effective_timezone_name(value="auto"):
    requested = str(value or "auto").strip()
    if requested and requested.lower() != "auto":
        return requested
    try:
        from hermes_time import get_timezone_name
        profile = str(get_timezone_name() or "").strip()
        if profile:
            return profile
    except Exception:
        pass
    profile = str(os.getenv("HERMES_TIMEZONE") or os.getenv("TZ") or "").strip()
    return profile or "Asia/Shanghai"


def _resolve_deadline_value(value, message_date="", tz_name="auto"):
    """Resolve common Chinese/ISO deadline text using the message year."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    # A bare ISO date parses successfully in Python, but our user contract
    # assigns it 09:00 rather than silently treating midnight as the deadline.
    if _parse_datetime(raw) is not None and re.search(r"[T\s]\d{1,2}(?::|点|时)", raw):
        return raw
    relative = re.fullmatch(
        r"(?i)\s*(?:有效期(?:为)?\s*)?"
        r"(\d+|[一二三四五六七八九十两半]+)\s*"
        r"(小时|天|日|周|星期|个月|月|hours?|days?|weeks?|months?)\s*(?:内|之内)?\s*",
        raw,
    )
    if relative:
        number_text = relative.group(1)
        chinese_numbers = {
            "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "半": 0.5,
        }
        try:
            amount = float(number_text)
        except ValueError:
            amount = chinese_numbers.get(number_text, 0)
        try:
            sent = datetime.fromisoformat(str(message_date).strip().replace("Z", "+00:00"))
        except Exception:
            try:
                sent = parsedate_to_datetime(str(message_date))
            except Exception:
                sent = None
        if amount > 0 and sent is not None:
            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=_zone_or_beijing(_effective_timezone_name(tz_name)))
            unit = relative.group(2).casefold()
            if unit in {"小时", "hour", "hours"}:
                delta = timedelta(hours=amount)
            elif unit in {"周", "星期", "week", "weeks"}:
                delta = timedelta(weeks=amount)
            elif unit in {"个月", "月", "month", "months"}:
                delta = timedelta(days=30 * amount)
            else:
                delta = timedelta(days=amount)
            return (sent + delta).isoformat(timespec="minutes")
    match = re.search(r"(?:(20\d{2})\s*[年/-]\s*)?(\d{1,2})\s*[月/-]\s*(\d{1,2})\s*日?(?:\s*(\d{1,2})\s*[:：点时]\s*(\d{2})?)?", raw)
    if not match:
        return raw
    year = int(match.group(1)) if match.group(1) else None
    if year is None:
        try:
            sent = parsedate_to_datetime(str(message_date))
            year = sent.year
        except Exception:
            iso = re.search(r"(20\d{2})", str(message_date))
            year = int(iso.group(1)) if iso else datetime.now().year
    month, day = int(match.group(2)), int(match.group(3))
    # A date-only deadline is an action day, not the end of that day.  The
    # interaction contract uses 09:00 in the active Hermes profile timezone.
    hour, minute = int(match.group(4) or 9), int(match.group(5) or 0)
    try:
        return datetime(year, month, day, hour, minute, tzinfo=_zone_or_beijing(_effective_timezone_name(tz_name))).isoformat(timespec="minutes")
    except Exception:
        return raw


def _default_reminders(deadline_value, title, settings):
    tz_name = str(settings.get("timezone") or "Asia/Shanghai")
    deadline = _parse_datetime(deadline_value, tz_name)
    if deadline is None:
        return []
    now = datetime.now(deadline.tzinfo)
    offsets = settings.get("reminder_offsets_minutes") or [1440, 60]
    reminders = []
    for raw in offsets:
        try:
            minutes = max(1, int(raw))
        except Exception:
            continue
        when = deadline - timedelta(minutes=minutes)
        if when <= now:
            continue
        kind = "提前1天" if minutes == 1440 else ("提前1小时" if minutes == 60 else f"提前{minutes}分钟")
        reminders.append({
            "time": when.isoformat(timespec="seconds"),
            "kind": kind,
            "message": f"{str(title or '邮件待办').strip()}（如已完成请忽略）",
        })
    return reminders


def _ics_escape(value):
    return str(value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _sync_calendar_ics():
    if not email_store or not email_config:
        return ""
    settings = email_config.get_delivery_settings()
    target = str(settings.get("calendar_path") or "").strip()
    if not target:
        return ""
    path = Path(os.path.expanduser(target))
    events = []
    for item in email_store.get_schedules("active", 500):
        dt = _parse_datetime(item.get("deadline"), item.get("timezone") or "Asia/Shanghai")
        if dt is None:
            continue
        events.extend([
            "BEGIN:VEVENT",
            f"UID:{_ics_escape(item.get('id'))}@hermes-email-watchdog",
            f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART:{dt.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{_ics_escape(item.get('title') or '邮件待办')}",
            f"DESCRIPTION:{_ics_escape(item.get('action_needed') or '如已完成请忽略')}",
            "END:VEVENT",
        ])
    content = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Hermes//Email Watchdog//ZH", *events, "END:VCALENDAR", ""])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return str(path)


def collect_due_reminder_notifications(now=None):
    """Return due reminders once; the hook's durable outbox owns final delivery."""
    if not email_store or not email_config:
        return []
    settings = email_config.get_delivery_settings()
    if not settings.get("create_reminders", True) or not settings.get("managed_cron", True):
        return []
    current = now or datetime.now().astimezone()
    alerts = []
    for item in email_store.get_schedules("active", 500):
        deadline = _parse_datetime(item.get("deadline"), item.get("timezone") or "Asia/Shanghai")
        if deadline is not None and current.astimezone(deadline.tzinfo) > deadline:
            email_store.update_schedule(item["id"], {"status": "expired"})
            continue
        try:
            reminders = json.loads(item.get("reminder_json") or "[]")
        except Exception:
            reminders = []
        try:
            sent = set(json.loads(item.get("reminders_sent_json") or "[]"))
        except Exception:
            sent = set()
        changed = False
        for reminder in reminders:
            if not isinstance(reminder, dict):
                continue
            when = _parse_datetime(reminder.get("time"), item.get("timezone") or "Asia/Shanghai")
            key = f"{reminder.get('time','')}|{reminder.get('kind','')}"
            if when is None or key in sent or current.astimezone(when.tzinfo) < when:
                continue
            title = " ".join(str(item.get("title") or "邮件待办").split())
            action = " ".join(
                str(item.get("action_needed") or reminder.get("message") or "请及时处理").split()
            )
            deadline_text = deadline.astimezone(_zone_or_beijing("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M") if deadline else str(item.get("deadline") or "")
            alerts.append(
                "### ⏰ 邮件待办提醒\n\n"
                f"**{title}**\n\n"
                f"- 截止：`{deadline_text} 北京时间`\n"
                f"- 待办：{action}\n"
                f"- 提醒：{reminder.get('kind') or '到期前'}\n\n"
                "如已完成请忽略。"
            )
            sent.add(key)
            changed = True
        if changed:
            email_store.update_schedule(item["id"], {"reminders_sent_json": json.dumps(sorted(sent), ensure_ascii=False)})
    if alerts:
        _sync_calendar_ics()
    return alerts


def _policy_after_domain_guard(policy: str, email: dict) -> str:
    domain = (email.get("from_domain") or _domain(email.get("from_addr") or email.get("from_email") or "")).lower()
    if not domain:
        return "list_only" if policy not in ("none", "list_only") else policy
    if any(domain.endswith(tld) for tld in SUSPICIOUS_TLDS):
        return "list_only"
    if any(domain.endswith(tld) for tld in TRUST_DOWNLOAD_TLDS):
        return policy
    return "list_only" if policy not in ("none", "list_only") else policy


# EMAIL_WATCHDOG_HIMALAYA_BIN_RESOLUTION_V1
def _himalaya_binary():
    hermes_home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    candidates = [
        os.environ.get("HIMALAYA_BIN", "").strip(),
        str(hermes_home / "bin" / ("himalaya.exe" if os.name == "nt" else "himalaya")),
        shutil.which("himalaya") or "",
        "himalaya",
    ]
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        expanded = os.path.expanduser(candidate)
        if expanded == "himalaya" or os.path.exists(expanded):
            return expanded
    return "himalaya"

def _himalaya_config_context(config_path, platform=None):
    cfg = os.path.expanduser(config_path or "")
    if cfg and (platform or os.name) == "nt":
        return ntpath.basename(cfg), ntpath.dirname(cfg) or "."
    return cfg, None


def _himalaya_cmd_variants(config_path, args):
    cfg = os.path.expanduser(config_path or "")
    base = _himalaya_binary()
    variants = []
    if cfg:
        config_argument, _ = _himalaya_config_context(cfg)
        variants.append([base, "-c", config_argument] + list(args))
        variants.append([base, "--config", config_argument] + list(args))
    else:
        # Never invoke himalaya bare when a config path is known: with no default
        # config.toml a bare call enters himalaya's interactive wizard and fails
        # on a TTY-less daemon ("cannot prompt boolean / not a TTY"), masking the
        # real error — and a bare call could otherwise hit a wrong default account.
        variants.append([base] + list(args))
    unique = []
    seen = set()
    for cmd in variants:
        key = tuple(cmd)
        if key not in seen:
            unique.append(cmd)
            seen.add(key)
    return unique


def _himalaya_cwd(config_path):
    return _himalaya_config_context(config_path)[1]


# A single himalaya invocation does a fresh IMAP login, so one poll can hit a
# transient timeout or provider hiccup (seen live as Gmail rc=124). Zero retries
# meant a single blip permanently marked the attachment download_failed and it
# was never re-fetched. Bound the retries so a genuine outage still terminates.
_ATTACHMENT_DOWNLOAD_ATTEMPTS = 3
_ATTACHMENT_DOWNLOAD_BACKOFF_SECONDS = 2.0


def _download_himalaya_with_retry(config_path, msg_id, save_dir, account_key=None):
    """Bounded-retry wrapper around :func:`_download_himalaya`.

    Retries the whole download a bounded number of times with a short linear
    backoff, stopping as soon as any file lands. A missing himalaya binary
    (``FileNotFoundError``) is not transient, so bail immediately without burning
    retries. Every attempt is logged so a persistent failure is observable rather
    than silently swallowed.
    """
    import logging
    import time

    log = logging.getLogger(__name__)
    for attempt in range(1, _ATTACHMENT_DOWNLOAD_ATTEMPTS + 1):
        try:
            saved = _download_himalaya(config_path, msg_id, save_dir, account_key=account_key)
        except FileNotFoundError:
            log.warning(
                "Hermes Email Watchdog attachment download: himalaya binary unavailable (uid=%s)", msg_id,
            )
            return []
        if saved:
            if attempt > 1:
                log.warning(
                    "Hermes Email Watchdog attachment download recovered on attempt %d/%d (uid=%s)",
                    attempt, _ATTACHMENT_DOWNLOAD_ATTEMPTS, msg_id,
                )
            return saved
        if attempt < _ATTACHMENT_DOWNLOAD_ATTEMPTS:
            backoff = _ATTACHMENT_DOWNLOAD_BACKOFF_SECONDS * attempt
            log.warning(
                "Hermes Email Watchdog attachment download attempt %d/%d returned nothing (uid=%s); retrying in %.1fs",
                attempt, _ATTACHMENT_DOWNLOAD_ATTEMPTS, msg_id, backoff,
            )
            time.sleep(backoff)
    log.warning(
        "Hermes Email Watchdog attachment download failed after %d attempts (uid=%s)",
        _ATTACHMENT_DOWNLOAD_ATTEMPTS, msg_id,
    )
    return []


def _download_from_session(account_key, config_path, msg_id, save_dir):
    """Fetch the raw message over the shared session and decode its MIME parts."""
    try:
        import email_watch
        session = email_watch._imap_session_for(
            {'id': account_key, 'himalaya_config': config_path, 'direct_imap': True}
        )
    except Exception:
        return None
    if session is None:
        return None
    try:
        raw = session.read_raw(msg_id)
    except Exception:
        return None
    if not raw:
        return None
    try:
        return _decode_attachments_from_bytes(raw, save_dir)
    except Exception:
        return None


def _decode_attachments_from_bytes(raw, save_dir):
    os.makedirs(save_dir, exist_ok=True)
    import email as _email
    msg = _email.message_from_bytes(raw)
    saved = []
    for part in msg.walk():
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        target = Path(save_dir) / os.path.basename(filename)
        target.write_bytes(payload)
        saved.append(str(target))
    return sorted(saved)


def _download_himalaya(config_path, msg_id, save_dir, account_key=None):
    os.makedirs(save_dir, exist_ok=True)
    # Both the raw export and the download command authenticate; charge the
    # login once up front so a failure midway is still accounted for.
    try:
        import email_watch as _ew
        _ew._CURRENT_CONFIG = config_path
        account_hint = account_key
        if account_hint:
            _ew._HIMALAYA_BUDGET_KEY = str(account_hint)
        _ew._charge_himalaya_login()
    except Exception:
        pass
    # Himalaya v1.2.0's attachment download command can corrupt arbitrary
    # binary payloads. Exporting the original RFC 822 message and decoding its
    # MIME parts in Python preserves bytes exactly and also gives us one
    # portable implementation across Windows, Linux, WSL and Docker.
    if account_key:
        direct = _download_from_session(account_key, config_path, msg_id, save_dir)
        if direct:
            return direct
    exported = _download_himalaya_from_raw_message(config_path, msg_id, save_dir)
    if exported is not None:
        return exported
    for cmd in _himalaya_cmd_variants(config_path, ["attachment", "download", str(msg_id), "--downloads-dir", save_dir]):
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60,
                cwd=_himalaya_cwd(config_path), stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return []
        except Exception:
            continue
        if result.returncode == 0:
            # The directory is scoped to one message.  Himalaya may overwrite
            # an existing attachment during an idempotent retry; set-diffing
            # filenames would incorrectly report that successful retry as an
            # empty download.  Return the complete post-download file set.
            return sorted(_snapshot(save_dir))
    return []


def _download_himalaya_from_raw_message(config_path, msg_id, save_dir):
    """Return decoded MIME attachments, or ``None`` when export is unsupported."""
    attempts = []
    with tempfile.TemporaryDirectory(prefix="hermes-email-attachment-export-") as raw:
        message_path = Path(raw) / "message.eml"
        args = ["message", "export", str(msg_id), "--full", "--destination", str(message_path)]
        for cmd in _himalaya_cmd_variants(config_path, args):
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=60,
                    cwd=_himalaya_cwd(config_path), stdin=subprocess.DEVNULL,
                )
            except FileNotFoundError:
                # himalaya binary is missing — not a transient blip. Propagate so
                # the retry wrapper bails immediately instead of burning retries.
                raise
            except subprocess.TimeoutExpired as exc:
                attempts.append(exc)
                continue
            if result.returncode == 0 and message_path.is_file():
                break
        else:
            return None

        try:
            message = BytesParser(policy=email_policy.default).parsebytes(message_path.read_bytes())
        except Exception:
            return None

        root = Path(save_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        saved = []
        total_bytes = 0
        for index, part in enumerate(message.walk(), start=1):
            filename = part.get_filename()
            if part.get_content_disposition() != "attachment" and not filename:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            total_bytes += len(payload)
            if len(payload) > 100 * 1024 * 1024 or total_bytes > 200 * 1024 * 1024:
                return []
            leaf = Path(str(filename or f"attachment-{index}").replace("\\", "/")).name
            leaf = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", leaf).strip(" .")[:220]
            if not leaf:
                leaf = f"attachment-{index}"
            target = root / leaf
            suffix = 2
            while target.exists() and target.read_bytes() != payload:
                target = root / f"{Path(leaf).stem}-{suffix}{Path(leaf).suffix}"
                suffix += 1
            stage = target.with_name(f".{target.name}.{os.getpid()}.part")
            stage.write_bytes(payload)
            os.replace(stage, target)
            saved.append(str(target))
        return sorted(dict.fromkeys(saved))


def _snapshot(path):
    if not os.path.isdir(path):
        return set()
    return {os.path.join(path, name) for name in os.listdir(path) if os.path.isfile(os.path.join(path, name))}


def _save_root(policy):
    if email_config:
        return email_config.get_path("invoice_dir" if policy == "download_invoices_only" else "attachment_dir")
    return os.path.expanduser("~/Documents/Invoices" if policy == "download_invoices_only" else "~/Documents/EmailAttachments")


def _list_attachments(email, attachments, status):
    if attachments:
        return [
            {
                "filename": a.get("filename") or a.get("name") or a.get("id") or "attachment",
                "download_status": status,
                "policy": status,
            }
            for a in attachments
        ]
    return [{"filename": "(attachments present)", "download_status": status, "policy": status}]


def _persist_attachment(email, att):
    if not email_store:
        return
    msg_id = email.get("id") or email.get("msg_id")
    filename = att.get("filename") or "attachment"
    local_path = att.get("local_path") or ""
    att_id = hashlib.sha256(f"{msg_id}:{filename}:{local_path}".encode()).hexdigest()[:24]
    email_store.add_attachment({
        "id": att_id,
        "message_id": msg_id,
        "filename": filename,
        "content_type": att.get("content_type"),
        "size_bytes": att.get("size_bytes"),
        "local_path": local_path,
        "download_status": att.get("download_status", "listed"),
        "source": "watchdog",
        "risk_label": "low" if att.get("send_to_weixin") else "unknown",
        "risk_reason": att.get("forward_reason"),
    })


def _persist_delivery(email, analysis, text, status):
    if not email_store:
        return
    msg_id = email.get("id") or email.get("msg_id")
    deadline = analysis.get("deadline") or {}
    action = analysis.get("action_needed") or {}
    data = {
        "push_status": status,
        "llm_category": analysis.get("semantic_category", ""),
        "final_category": analysis.get("semantic_category") or email.get("rule_category", ""),
        "semantic_category": analysis.get("semantic_category", ""),
        "importance": analysis.get("user_relevance", "medium"),
        "needs_reply": 1 if action.get("type") == "reply" or action.get("required") else 0,
        "has_deadline": 1 if deadline.get("has_deadline") or deadline.get("datetime") else 0,
        "deadline": deadline.get("datetime"),
        "deadline_timezone": deadline.get("timezone"),
        "summary_short": (analysis.get("formatted_summary") or "")[:500],
        "summary_long": analysis.get("formatted_summary") or "",
        "action_summary": action.get("description") or action.get("next_step") or "",
        "format_decision": analysis.get("format_decision"),
        "analysis_json": json.dumps(analysis, ensure_ascii=False),
        "attachment_policy": (analysis.get("attachment_handling") or {}).get("policy"),
        "delivered_text_hash": hashlib.sha256((text or "").encode()).hexdigest() if text else "",
    }
    email_store.update_message_fields(msg_id, data)
    if status == "pushed":
        email_store.mark_pushed(msg_id)


def _clean_body(body):
    text = (body or "").replace("\\n", "\n").replace("\\t", "\t")
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = re.sub(r'^(?:From|To|Cc|Bcc|Subject|Date|Reply-To|Message-ID|MIME-Version|Content-Type|Content-Transfer-Encoding|Return-Path|Received|X-[A-Za-z-]+):[^\n]*\n?', '', text, flags=re.MULTILINE | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def _extract_code(text):
    for pat in [r"(?:code|码|验证码)[：:\s]*(\d{4,8})", r"\b(\d{6})\b", r"(\d{4,8})"]:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


def _sender_display(email):
    if email_identity is not None:
        return email_identity.canonical_sender(email, unknown="?")
    return email.get("from_addr") or email.get("from_email") or email.get("from_name") or "?"


def _domain(addr):
    return addr.split("@", 1)[1] if "@" in addr else ""

# EMAIL_WATCHDOG_STRUCTURED_FORMAT_AND_LEARNING_FIX_V4
# Safe appended wrappers. They do not change mailbox state or seen state.

def _ew_v4_clean(value, default=""):
    import re
    from html import unescape as _html_unescape
    if value is None:
        return default
    text = str(value)
    text = text.replace("\\n", "\n").replace("\\t", "\t")
    text = _html_unescape(text)
    text = re.sub(r"<(br|BR)\s*/?>", "\n", text)
    text = re.sub(r"</(p|div|li|tr|h[1-6])\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() or default


def _ew_v4_inline(value, default="", limit=260):
    import re
    text = _ew_v4_clean(value, default)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("`", "'").replace("**", "").replace("__", "")
    if limit and len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _ew_v4_norm(value):
    import re
    text = _ew_v4_clean(value)
    text = re.sub(r"[`*_>\-\s\"'“”‘’\[\]（）()<>：:，,。.!！?？|｜#]+", "", text)
    return text.lower()


def _ew_v4_strip_headers_footers(text):
    import re
    kept = []
    for raw in _ew_v4_clean(text).splitlines():
        line = raw.strip()
        if not line:
            kept.append("")
            continue
        if re.match(r"(?i)^(from|to|cc|bcc|subject|body|date|sent)\s*[:：]", line):
            continue
        if re.match(r"^(发件人|收件人|抄送|主题|正文|时间)\s*[:：]", line):
            continue
        if line.lower() in {"body:", "summary:", "正文:", "摘要:"}:
            continue
        if re.search(r"(举报退订|unsubscribe|auto[- ]?sent|automatically sent|此邮件由.*自动发送)", line, re.I):
            continue
        kept.append(line)
    text = "\n".join(kept)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _ew_v4_shape(text):
    import re
    raw = _ew_v4_strip_headers_footers(text)
    lines0 = [x.strip() for x in raw.splitlines() if x.strip()]
    headings = sum(1 for x in lines0 if re.match(r"^#{1,6}\s+\S", x))
    bullets = sum(1 for x in lines0 if re.match(r"^\s*[-*•]\s+\S", x))
    numbered = sum(1 for x in lines0 if re.match(r"^\s*\d+[.)、]\s+\S", x))
    quote = sum(1 for x in lines0 if x.startswith(">"))
    markers = headings + bullets + numbered + quote
    return {"headings": headings, "bullets": bullets, "numbered": numbered, "markers": markers, "lines": len(lines0)}


def _ew_v4_is_weekly(email, body):
    subject = _ew_v4_inline((email or {}).get("subject"), limit=260).lower()
    sender = ((email or {}).get("from_addr") or (email or {}).get("from_email") or "") + " " + ((email or {}).get("from_name") or "")
    blob = f"{subject}\n{sender}\n{body}".lower()
    return ("周报" in blob or "weekly briefing" in blob or "weekly-briefing" in blob or "agent mail" in blob)


def _ew_v4_is_structured(email, body):
    body = body or ""
    shape = _ew_v4_shape(body)
    weekly = _ew_v4_is_weekly(email, body)
    # v2 failed because the sample was only 289 chars. Use content shape first, length second.
    if weekly and (shape["headings"] >= 1 or shape["bullets"] >= 2 or shape["numbered"] >= 2) and len(body) >= 120:
        return True
    if shape["headings"] >= 2 and len(body) >= 160:
        return True
    if (shape["bullets"] >= 4 or shape["numbered"] >= 3) and len(body) >= 180:
        return True
    if shape["lines"] and (shape["markers"] / max(1, shape["lines"])) >= 0.28 and shape["markers"] >= 3 and len(body) >= 160:
        return True
    return False


def _ew_v4_plain_line(line, limit=220):
    import re
    line = _ew_v4_clean(line)
    line = re.sub(r"^\s*>+\s*", "", line)
    line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
    line = re.sub(r"^\s*[-*•]\s+", "", line)
    line = re.sub(r"^\s*(\d+)[.)、]\s+", r"\1. ", line)
    line = line.replace("**", "").replace("__", "").replace("`", "")
    line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
    line = re.sub(r"\s+", " ", line).strip()
    return _ew_v4_inline(line, limit=limit) if line else ""


def _ew_v4_skip_title(text, subject, out_len):
    n = _ew_v4_norm(text)
    subj = _ew_v4_norm(subject)
    if not n:
        return True
    if out_len == 0 and subj and (n in subj or subj in n):
        return True
    if out_len == 0 and ("学术研究周报" in text or "weekly briefing" in text.lower()):
        return True
    return False


def _ew_v4_structured_excerpt(text, subject="", max_lines=12, max_chars=1500):
    import re
    raw = _ew_v4_strip_headers_footers(text)
    out = []
    seen = set()
    total = 0
    in_fence = False
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^#{1,6}\s+(.+)$", line)
        if m:
            title = _ew_v4_plain_line(m.group(1), limit=80)
            if _ew_v4_skip_title(title, subject, len(out)):
                continue
            item = f"【{title}】" if title else ""
        elif re.match(r"^\s*[-*•]\s+\S", line):
            item = "• " + _ew_v4_plain_line(line, limit=180)
        elif re.match(r"^\s*\d+[.)、]\s+\S", line):
            item = _ew_v4_plain_line(line, limit=180)
        else:
            item = _ew_v4_plain_line(line, limit=220)
        if not item:
            continue
        key = _ew_v4_norm(item)[:90]
        if not key or key in seen:
            continue
        seen.add(key)
        if total + len(item) > max_chars:
            break
        out.append(item)
        total += len(item)
        if len(out) >= max_lines:
            break
    return "\n".join(out).strip()


def _ew_v4_key_points(text, subject="", max_items=4):
    import re
    raw = _ew_v4_strip_headers_footers(text)
    out = []
    seen = set()
    last_heading = ""
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```"):
            continue
        m = re.match(r"^#{1,6}\s+(.+)$", line)
        if m:
            title = _ew_v4_plain_line(m.group(1), limit=80)
            if _ew_v4_skip_title(title, subject, len(out)):
                continue
            last_heading = title
            continue
        item = _ew_v4_plain_line(line, limit=130)
        if not item:
            continue
        if last_heading and not re.match(r"^\d+\.\s", item) and not re.match(r"^[A-Za-z0-9_\- ]+[:：]", item):
            item = f"{last_heading}：{item}"
            last_heading = ""
        key = _ew_v4_norm(item)[:80]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= max_items:
            break
    return out


def _ew_v4_level(value):
    value = _ew_v4_inline(value, "medium", 60).lower()
    return {"urgent": "紧急", "high": "重要", "medium": "普通", "low": "低优先级", "ignore": "低优先级", "skip": "跳过"}.get(value, value or "普通")


def _ew_v4_category(value, weekly=False):
    if weekly:
        return "学术周报"
    value = _ew_v4_inline(value, "email", 80)
    return {"verification_code": "验证码", "invoice_receipt": "发票/收据", "school_notice": "学校通知", "personal_task": "个人邮件", "paper_feedback": "论文/审稿", "meeting_event": "会议/活动", "marketing": "营销", "security_alert": "安全提醒", "system_notification": "系统通知", "newsletter": "邮件", "email": "邮件", "other": "邮件"}.get(value, value)


def _ew_v4_time(value):
    raw = _ew_v4_inline(value, limit=180)
    if not raw:
        return ""
    try:
        from datetime import datetime, timezone, timedelta
        from email.utils import parsedate_to_datetime
        s = raw.replace("Z", "+00:00")
        try:
            d = parse_datetime(s)
        except Exception:
            d = parsedate_to_datetime(raw)
        if d.tzinfo is None:
            return raw
        return d.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M SGT")
    except Exception:
        return raw


def _ew_v4_sender(email):
    if email_identity is not None:
        return email_identity.canonical_sender(email or {})
    return _ew_v4_inline((email or {}).get("from_addr") or (email or {}).get("from_email"), "未知发件人", 160)


def _ew_v4_attachment_name(att):
    if not isinstance(att, dict):
        return ""
    name = _ew_v4_inline(att.get("filename") or att.get("name") or "", limit=180)
    if name.strip().lower() in {"", "(attachments present)", "attachments present", "attachment present", "listed", "unknown"}:
        return ""
    return name


def _ew_v4_format_structured(email, analysis, attachments, schedule):
    email = email or {}
    analysis = analysis or {}
    attachments = attachments or []
    subject = _ew_v4_inline(email.get("subject"), "无主题", 260)
    account = _ew_v4_inline(email.get("account"), "Email", 80)
    sender = _ew_v4_sender(email)
    body = _ew_v4_strip_headers_footers(email.get("body") or email.get("body_plain") or email.get("plain") or email.get("text") or "")
    summary_raw = _ew_v4_strip_headers_footers(analysis.get("formatted_summary") or email.get("summary") or "")
    weekly = _ew_v4_is_weekly(email, body)
    level = _ew_v4_level(analysis.get("user_relevance") or email.get("importance") or "medium")
    category_label = _ew_v4_category(analysis.get("semantic_category") or analysis.get("final_category") or email.get("rule_category") or "email", weekly=weekly)
    received = _ew_v4_time(
        email.get("date_received") or email.get("received_at")
        or email.get("internal_date") or email.get("date_sent")
    )
    icon = "🚨" if level == "紧急" else ("📌" if level == "重要" else ("📰" if weekly else "📬"))
    title = "学术周报" if weekly else "新邮件"
    meta = f"`{level}` · `{category_label}`"
    if received:
        meta += f" · `{received}`"
    lines = [f"### {icon} {title}｜{account}", "", meta, "", "**发件人**", sender, "", "**主题**", subject]

    if summary_raw:
        summary_lines = []
        ex = _ew_v4_structured_excerpt(summary_raw, subject=subject, max_lines=5, max_chars=360)
        for x in ex.splitlines():
            if x.startswith("【") and x.endswith("】"):
                continue
            if x.startswith("• "):
                x = x[2:]
            if x:
                summary_lines.append(_ew_v4_inline(x, limit=180))
            if len(summary_lines) >= 2:
                break
        if summary_lines:
            lines.extend(["", "**摘要**"] + summary_lines)

    bullets = _ew_v4_key_points(body, subject=subject, max_items=4)
    if bullets:
        lines.extend(["", "**要点**"])
        for idx, item in enumerate(bullets, 1):
            lines.append(f"{idx}. {item}")

    excerpt = _ew_v4_structured_excerpt(body, subject=subject, max_lines=(12 if weekly else 10), max_chars=(1500 if weekly else 1200))
    if excerpt:
        lines.extend(["", "**结构化摘录**", excerpt])

    if attachments:
        good = []
        generic_count = 0
        for att in attachments[:6]:
            name = _ew_v4_attachment_name(att)
            if name:
                local_path = _ew_v4_inline(att.get("local_path"), limit=220)
                good.append(f"- 📎 {name}" + (f"｜已保存：`{local_path}`" if local_path else ""))
            else:
                generic_count += 1
        lines.extend(["", "**附件**"])
        if good:
            lines.extend(good)
            if len(attachments) > len(good):
                lines.append(f"- 📎 另有 {len(attachments) - len(good)} 个附件未展开")
        else:
            count = len(attachments) or generic_count
            lines.append(f"- 📎 有附件 {count} 个，文件名未解析，请在邮箱查看")
    elif email.get("has_attachments") or email.get("has_attachment"):
        lines.extend(["", "**附件**", "- 📎 有附件，文件名未解析，请在邮箱查看"])

    return "\n".join(lines).strip()


try:
    _ew_v4_original_format_notification = format_notification
except NameError:
    _ew_v4_original_format_notification = None

if _ew_v4_original_format_notification is not None and not getattr(_ew_v4_original_format_notification, "_email_watchdog_structured_wrapper_v4", False):
    def format_notification(email, analysis, attachments, schedule):
        body0 = _ew_v4_strip_headers_footers((email or {}).get("body") or (email or {}).get("body_plain") or (email or {}).get("plain") or (email or {}).get("text") or "")
        if _ew_v4_is_structured(email or {}, body0):
            return _ew_v4_format_structured(email or {}, analysis or {}, attachments or [], schedule or [])
        return _ew_v4_original_format_notification(email, analysis, attachments, schedule)
    format_notification._email_watchdog_structured_wrapper_v4 = True


# EMAIL_WATCHDOG_DELIVERY_LEARNING_WRAPPER_V4
try:
    _ew_v4_deliver_for_learning_wrap = deliver_email
except NameError:
    _ew_v4_deliver_for_learning_wrap = None

if _ew_v4_deliver_for_learning_wrap is not None and not getattr(_ew_v4_deliver_for_learning_wrap, "_email_watchdog_learning_wrapper_v4", False):
    _ew_v4_original_deliver_email = _ew_v4_deliver_for_learning_wrap

    def deliver_email(email, rule_result, analysis, account):
        result = _ew_v4_original_deliver_email(email, rule_result, analysis, account)
        try:
            import email_learning
            rec = email_learning.record_decision(email or {}, rule_result or {}, analysis or {}, result or {}, account or {})
            try:
                import logging
                logging.getLogger(__name__).warning("Hermes Email Watchdog learning shadow record ok=%s", rec.get("ok"))
            except Exception:
                pass
        except Exception as exc:
            try:
                import logging
                logging.getLogger(__name__).warning("Hermes Email Watchdog learning shadow record failed: %r", exc)
            except Exception:
                pass
        return result
    deliver_email._email_watchdog_learning_wrapper_v4 = True



# EMAIL_WATCHDOG_SEMANTIC_ENGINE_AND_ADAPTIVE_RENDERER_SHADOW_V3
# Normal delivery and legacy-rule skip paths share one observation-only pipeline.
# The helper never changes production notification bytes and never calls mailbox,
# attachment, reminder, cron, outbox, or Weixin side effects.
def _ew_run_semantic_renderer_memory_shadow(email, rule_result, analysis, result, account):
    semantic_rec = {}
    renderer_rec = {}
    memory_rec = {}
    decision = None
    try:
        # EMAIL_WATCHDOG_SEMANTIC_ENGINE_RELOAD_EACH_DELIVERY_V1
        # email_delivery itself is reloaded each watchdog poll. Reload the semantic
        # engine here so source/config upgrades take effect without restarting the
        # Hermes container; production notification bytes remain untouched.
        import importlib
        import email_semantic_engine
        email_semantic_engine = importlib.reload(email_semantic_engine)
        semantic_rec = email_semantic_engine.shadow_observe(
            email or {}, rule_result or {}, analysis or {}, result or {}, account or {}
        )
        decision = semantic_rec.get("decision") if isinstance(semantic_rec, dict) else None
        if semantic_rec.get("ok") and isinstance(decision, dict):
            try:
                import email_notification_renderer
                renderer_rec = email_notification_renderer.shadow_compare(
                    email or {},
                    decision,
                    result or {},
                    account or {},
                    message_key=semantic_rec.get("message_key") or "",
                )
            except Exception as exc:
                renderer_rec = {"ok": False, "error": repr(exc), "production_notification_changed": False}
            try:
                # EMAIL_WATCHDOG_SEMANTIC_MEMORY_SHADOW_INTEGRATION_V1
                import email_semantic_memory
                memory_rec = email_semantic_memory.shadow_observe(
                    email or {},
                    decision,
                    account or {},
                    message_key=semantic_rec.get("message_key") or "",
                    renderer=renderer_rec,
                    semantic_meta=semantic_rec,
                )
            except Exception as exc:
                memory_rec = {"ok": False, "error": repr(exc), "runtime_activation": False}
        try:
            import logging
            classification = decision.get("classification") if isinstance(decision, dict) else {}
            render_meta = renderer_rec.get("render") if isinstance(renderer_rec, dict) else {}
            logging.getLogger(__name__).warning(
                "Hermes Email Watchdog semantic+renderer+memory shadow semantic_ok=%s llm_called=%s category=%s fallback=%s cache_hit=%s renderer_ok=%s mode=%s chars=%s duplicate_suppressions=%s memory_ok=%s memory_observations=%s runtime_activation=%s source=%s",
                semantic_rec.get("ok"), semantic_rec.get("llm_called"), classification.get("category"),
                semantic_rec.get("fallback_used"), semantic_rec.get("cache_hit"), renderer_rec.get("ok"),
                render_meta.get("content_mode"), render_meta.get("notification_chars"),
                render_meta.get("duplicate_suppression_count"), memory_rec.get("ok"),
                memory_rec.get("observation_count"), memory_rec.get("runtime_activation"),
                (result or {}).get("shadow_source") or "normal_delivery",
            )
        except Exception:
            pass
    except Exception as exc:
        try:
            import logging
            logging.getLogger(__name__).warning("Hermes Email Watchdog semantic+renderer shadow failed: %r", exc)
        except Exception:
            pass
    return {
        "ok": bool(semantic_rec.get("ok")) and (not renderer_rec or bool(renderer_rec.get("ok"))),
        "semantic": semantic_rec,
        "renderer": renderer_rec,
        "memory": memory_rec,
        "production_notification_changed": False,
        "weixin_send": False,
        "mailbox_write": False,
        "attachment_side_effect": False,
        "reminder_side_effect": False,
    }


def observe_shadow_only(email, rule_result, account, *, legacy_reason="legacy_rule_skip"):
    """Observe a legacy-skipped email without invoking production delivery.

    This is the bridge that removes the old rule-classifier blind spot while the
    LLM-first engine remains shadow-only. The semantic decision may recommend a
    notification, but this function intentionally returns no production text and
    performs no delivery side effects.
    """
    analysis = {
        "semantic_category": "",
        "user_relevance": "",
        "should_notify": None,
        "formatted_summary": "",
        "action_needed": None,
        "deadline": None,
        "risk_notes": [],
        "shadow_only": True,
        "shadow_source": str(legacy_reason or "legacy_rule_skip")[:80],
    }
    result = {
        "notification_text": "",
        "attachments": [],
        "schedule": [],
        "status": "legacy_skipped_shadow_only",
        "shadow_only": True,
        "shadow_source": str(legacy_reason or "legacy_rule_skip")[:80],
    }
    observed = _ew_run_semantic_renderer_memory_shadow(
        email or {}, rule_result or {}, analysis, result, account or {}
    )
    return {
        "ok": bool(observed.get("ok")),
        "status": "legacy_skipped_shadow_only",
        "notification_text": "",
        "production_delivery_called": False,
        "production_notification_changed": False,
        "weixin_send": False,
        "mailbox_write": False,
        "attachment_side_effect": False,
        "reminder_side_effect": False,
        "observation": observed,
    }


try:
    _ew_phase3_deliver_for_shadow_wrap = deliver_email
except NameError:
    _ew_phase3_deliver_for_shadow_wrap = None

if _ew_phase3_deliver_for_shadow_wrap is not None and not getattr(_ew_phase3_deliver_for_shadow_wrap, "_email_watchdog_semantic_renderer_shadow_v3", False):
    _ew_phase3_original_deliver_email = _ew_phase3_deliver_for_shadow_wrap

    def deliver_email(email, rule_result, analysis, account):
        result = _ew_phase3_original_deliver_email(email, rule_result, analysis, account)
        _ew_run_semantic_renderer_memory_shadow(
            email or {}, rule_result or {}, analysis or {}, result or {}, account or {}
        )
        return result

    deliver_email._email_watchdog_semantic_renderer_shadow_v3 = True


# EMAIL_WATCHDOG_PRODUCTION_ADAPTIVE_ROUTE_V1
# One route owns the final notification bytes. Fast deterministic decisions and
# durable semantic decisions both feed Adaptive Renderer V1b. Any failure calls
# the legacy base delivery exactly once. The existing scheduler/outbox remains
# the sole Weixin delivery owner.
def prepare_delivery_semantics(email, rule_result, analysis):
    """Warm the semantic decision cache for one email, with no side effects.

    The concurrent pre-warm path calls this before the serial delivery pass.
    Only the observation cache is written here: mailbox state, delivery rows
    and outbox entries remain on the single serial path.
    """
    try:
        # No reload here: the serial delivery wrapper reloads modules for source
        # upgrades, and reloading inside a concurrent pre-warm would race.
        import email_fast_path
        fast_route = email_fast_path.route(email or {}, rule_result or {}, analysis or {})
        if fast_route.get("matched"):
            return email_fast_path.semantic_meta(fast_route)
        import email_semantic_engine
        return email_semantic_engine.analyze_email(
            email or {}, rule_result or {}, analysis or {},
            settings_override={"mode": "shadow", "cache_by_message_hash": True},
        )
    except Exception:
        return {}


def production_route_enabled():
    try:
        import email_production_router
        return bool(email_production_router.production_enabled())
    except Exception:
        return False


def _ew_prod_record_learning(email, rule_result, analysis, result, account):
    try:
        import email_learning
        email_learning.record_decision(email or {}, rule_result or {}, analysis or {}, result or {}, account or {})
    except Exception:
        pass


def _ew_prod_record_memory(email, decision, account, semantic_meta, renderer_meta):
    try:
        import email_semantic_memory
        email_semantic_memory.shadow_observe(
            email or {}, decision or {}, account or {},
            message_key=(semantic_meta or {}).get("message_key") or "",
            renderer=renderer_meta or {}, semantic_meta=semantic_meta or {},
        )
    except Exception:
        pass


try:
    _ew_prod_previous_deliver_email = deliver_email
except NameError:
    _ew_prod_previous_deliver_email = None

if _ew_prod_previous_deliver_email is not None and not getattr(_ew_prod_previous_deliver_email, "_email_watchdog_production_adaptive_route_v1", False):
    def deliver_email(email, rule_result, analysis, account):
        if not production_route_enabled():
            return _ew_prod_previous_deliver_email(email, rule_result, analysis, account)

        import importlib
        import email_fast_path
        import email_production_router
        import email_assistant_composer
        import email_evidence_contract
        import email_editorial_review
        import email_notification_renderer
        import email_semantic_engine

        email_fast_path = importlib.reload(email_fast_path)
        for _fast_module_name in getattr(email_fast_path, "MODULE_IMPORTS", ()):
            try:
                importlib.reload(importlib.import_module(_fast_module_name))
            except Exception:
                pass
        email_production_router = importlib.reload(email_production_router)
        email_assistant_composer = importlib.reload(email_assistant_composer)
        email_evidence_contract = importlib.reload(email_evidence_contract)
        email_editorial_review = importlib.reload(email_editorial_review)
        email_notification_renderer = importlib.reload(email_notification_renderer)
        email_semantic_engine = importlib.reload(email_semantic_engine)

        semantic_meta = {}
        editorial_meta = {}
        renderer_meta = {}
        draft_meta = {}
        route_lane = "durable"
        route_reason = []
        evidence_fallback_reason = ""
        fast_path_meta = {}
        fast_path_card = ""
        try:
            fast_path_route = email_fast_path.route(email or {}, rule_result or {}, analysis or {})
            if fast_path_route.get("matched"):
                semantic_meta = email_fast_path.semantic_meta(fast_path_route)
                fast_path_meta = dict(semantic_meta.get("fast_path") or {})
                fast_path_card = str(fast_path_route.get("card") or "")
                route_reason = ["fast_path:" + str(fast_path_route.get("module") or "")]
            else:
                semantic_meta = email_semantic_engine.analyze_email(
                    email or {}, rule_result or {}, analysis or {},
                    settings_override={"mode": "shadow", "cache_by_message_hash": True},
                )
            if not semantic_meta.get("ok") or not semantic_meta.get("schema_valid"):
                raise RuntimeError("semantic engine did not return a valid decision")
            decision = semantic_meta.get("decision")
            if not isinstance(decision, dict):
                raise RuntimeError("semantic decision missing")

            if semantic_meta.get("fallback_used") or semantic_meta.get("timeout"):
                evidence_fallback_reason = (
                    "semantic model routes unavailable: "
                    + str(semantic_meta.get("error_code") or "unknown")
                )

            # A verification code is a credential, not a task: a deadline would
            # present the code's validity window as something the user must act
            # on later. Force it off for code cards before any renderer sees it.
            _classification = decision.get("classification")
            _notification = decision.get("notification")
            _category = str((_classification or {}).get("category") or "") if isinstance(_classification, dict) else ""
            _content_mode = str((_notification or {}).get("content_mode") or "") if isinstance(_notification, dict) else ""
            _is_code_card = _category == "verification_code" or _content_mode == "code_card"
            editorial_skipped = False
            if _is_code_card:
                decision = dict(decision)
                decision["deadline"] = {"has_deadline": False, "datetime": "", "date_text": "", "confidence": 0.0}
                semantic_meta["decision"] = decision

            # A second model pass owns the final editorial judgment and
            # presentation.  The deterministic composer is supplied only
            # as a criticizable draft and remains the safe fallback if the
            # editorial model or its compact contract fails.
            try:
                if fast_path_meta:
                    editorial_skipped = True
                    raise RuntimeError("editorial skipped: fast path decision is final")
                if evidence_fallback_reason:
                    raise RuntimeError(evidence_fallback_reason)
                editorial_enabled = bool(
                    email_config.get_notification_settings().get("editorial_review_enabled", True)
                )
                if not editorial_enabled:
                    raise RuntimeError("model editorial review disabled by configuration")
                if _is_code_card:
                    editorial_skipped = True
                    raise RuntimeError("editorial skipped: verification code card")
                draft_meta = email_assistant_composer.render_notification(
                    email or {}, decision, {"attachments": [], "schedule": []}, account or {}
                )
                editorial_meta = email_editorial_review.review_notification(
                    email or {}, decision, str(draft_meta.get("text") or ""),
                    settings_override={"timeout_seconds": 300},
                )
                if editorial_meta.get("ok"):
                    decision = email_editorial_review.apply_review(decision, editorial_meta)
                    semantic_meta["decision"] = decision
                    semantic_meta["editorial"] = {
                        key: value for key, value in editorial_meta.items()
                        if key not in {"markdown", "links"}
                    }
            except Exception as editorial_exc:
                editorial_meta = {
                    "ok": False,
                    "version": "model_editorial_gate_v2a",
                    "errors": [repr(editorial_exc)[:400]],
                }

            prod_analysis = email_production_router.decision_to_legacy_analysis(decision, analysis or {})
            if fast_path_meta:
                # A fast-path decision is terminal (like an editorial review):
                # honour its notification.should_notify instead of re-deriving
                # suppression from the conservative default policy.
                prod_analysis["should_notify"] = bool(
                    ((decision or {}).get("notification") or {}).get("should_notify", True)
                )
                prod_analysis["fast_path_module"] = str(fast_path_meta.get("module") or "")
                prod_analysis["fast_path_version"] = str(fast_path_meta.get("version") or "")
            # A semantic outage cannot be allowed to make the suppression
            # decision: that would convert model/schema failure into silent
            # mail loss. Publish the transparent evidence-only card instead.
            if evidence_fallback_reason:
                prod_analysis["should_notify"] = True
            # Operator policy (2026-12-18): GitHub Actions run-failed mails are
            # silently recorded for audit and never pushed, on any route.
            if _github_run_failed_silent(email or {}):
                prod_analysis["should_notify"] = False
                prod_analysis["suppressed_by_policy"] = "github_run_failed_silent"
            if prod_analysis.get("should_notify") is False:
                _persist_delivery(email or {}, prod_analysis, "", "suppressed")
                result = {
                    "notification_text": "",
                    "attachments": [],
                    "schedule": [],
                    "cron_entries": [],
                    "status": "suppressed",
                    "production_route": "intelligent_v2",
                    "route_lane": route_lane,
                    "route_reasons": route_reason,
                    "fast_path": fast_path_meta,
                    "semantic": semantic_meta,
                    "renderer": {},
                    "editorial": editorial_meta,
                    "legacy_fallback_used": False,
                }
                _ew_prod_record_learning(email, rule_result, prod_analysis, result, account)
                _ew_prod_record_memory(email, decision, account, semantic_meta, {})
                return result
            # Once a model decision has passed grounding/schema validation, a
            # failure in an optional side effect must never throw the message
            # back into the mechanical legacy formatter.  Each phase degrades
            # independently while preserving the semantic presentation.
            delivery_warnings = []
            try:
                attachments = download_attachments(email or {}, prod_analysis, account or {})
            except Exception as phase_exc:
                delivery_warnings.append("attachments:" + repr(phase_exc)[:300])
                attachments = _list_attachments(
                    email or {}, list((email or {}).get("attachments") or []), "processing_failed"
                )
            try:
                schedule = upsert_schedule(email or {}, prod_analysis)
                cron_entries = install_reminder_cron(schedule)
            except Exception as phase_exc:
                delivery_warnings.append("schedule:" + repr(phase_exc)[:300])
                schedule, cron_entries = [], []
            try:
                if fast_path_card:
                    # Deterministic gold-style module template; chrome and
                    # interaction guidance are still applied by the shared
                    # pipeline below.
                    renderer_meta = {
                        "ok": True,
                        "renderer_version": "fast_path_card_v1",
                        "model": "fastpath",
                        "text": fast_path_card,
                        "blocks": [],
                        "content_mode": str(
                            ((decision or {}).get("notification") or {}).get("content_mode") or ""
                        ),
                        "original_policy": "none",
                    }
                elif evidence_fallback_reason:
                    renderer_meta = email_evidence_contract.render_lossless_fallback(
                        email or {}, account or {}, reason=evidence_fallback_reason,
                        delivered_attachments=attachments,
                    )
                elif editorial_meta.get("ok"):
                    renderer_meta = email_editorial_review.finalize_markdown(
                        editorial_meta,
                        {"attachments": attachments, "schedule": schedule},
                        decision,
                        email or {},
                        account or {},
                    )
                elif editorial_skipped:
                    # A skipped review is a policy decision, not an outage: the
                    # evidence-only fallback would drop the credential itself.
                    renderer_meta = email_assistant_composer.render_notification(
                        email or {}, decision,
                        {"attachments": attachments, "schedule": schedule},
                        account or {},
                    )
                elif email_evidence_contract.has_publishable_evidence(
                    email or {}, attachments
                ):
                    renderer_meta = email_evidence_contract.render_evidence_complete_draft(
                        email or {}, str(draft_meta.get("text") or ""),
                        reason="; ".join(str(item) for item in editorial_meta.get("errors", [])),
                        delivered_attachments=attachments,
                    )
                else:
                    renderer_meta = email_assistant_composer.render_notification(
                        email or {}, decision,
                        {"attachments": attachments, "schedule": schedule},
                        account or {},
                    )
            except Exception as phase_exc:
                delivery_warnings.append("composer:" + repr(phase_exc)[:300])
                # The old adaptive renderer remains a semantic-only emergency
                # renderer for this release; it is not the legacy body slicer.
                try:
                    renderer_meta = email_notification_renderer.render_notification(
                        email or {}, decision,
                        {"attachments": attachments, "schedule": schedule},
                        account or {},
                        settings_override={
                            "renderer": "adaptive_v1g", "mode": "production",
                            "original_policy": "never", "show_debug_reason": False,
                        },
                    )
                except Exception as emergency_exc:
                    delivery_warnings.append("emergency_renderer:" + repr(emergency_exc)[:300])
                    classification = decision.get("classification") or {}
                    notification = decision.get("notification") or {}
                    brief = str(notification.get("summary") or "").strip()
                    if not brief:
                        brief = "；".join(
                            str(item).strip() for item in list(notification.get("key_points") or [])[:3]
                            if str(item).strip()
                        )
                    sender = _sender_display(email or {})
                    subject = str((email or {}).get("subject") or "无主题").replace("`", "′")
                    renderer_meta = {
                        "ok": True,
                        "renderer_version": "semantic_emergency_v1",
                        "text": (
                            "### 📬 新邮件\n\n"
                            f"**发件人** `{sender.replace('`', '′')}`\n\n"
                            f"**主题** `{subject}`\n\n"
                            f"**邮件摘要**\n{brief or classification.get('label') or '请查看邮件内容。'}"
                        ),
                        "blocks": ["发件人", "主题", "邮件摘要"],
                    }
            renderer_meta = dict(renderer_meta or {})
            renderer_meta["text"] = email_assistant_composer.ensure_card_chrome(
                renderer_meta.get("text") or "", email or {}, decision, account or {}
            )
            text = str(renderer_meta.get("text") or "").strip()
            if not renderer_meta.get("ok") or not text:
                raise RuntimeError("semantic renderers returned empty or invalid text")
            text = append_interaction_guidance(text, schedule, _compute_replyable(email, account, semantic_meta))
            renderer_meta["text"] = text

            try:
                _persist_delivery(email or {}, prod_analysis, text, "pushed")
            except Exception as phase_exc:
                delivery_warnings.append("persist:" + repr(phase_exc)[:300])
            result = {
                "notification_text": text,
                "attachments": attachments,
                "schedule": schedule,
                "cron_entries": cron_entries,
                "status": "pushed",
                "production_route": "intelligent_v2",
                "route_lane": route_lane,
                "route_reasons": route_reason,
                "fast_path": fast_path_meta,
                "semantic": semantic_meta,
                "renderer": renderer_meta,
                "editorial": editorial_meta,
                "delivery_warnings": delivery_warnings,
                "legacy_fallback_used": False,
            }
            try:
                semantic_meta["production_persist"] = email_semantic_engine.persist_production_observation(
                    email or {}, semantic_meta, production_route="intelligent_v2"
                )
            except Exception:
                pass
            _ew_prod_record_learning(email, rule_result, prod_analysis, result, account)
            _ew_prod_record_memory(email, decision, account, semantic_meta, renderer_meta)
            return result
        except Exception as exc:
            fallback_analysis = email_production_router.legacy_fallback_analysis(
                email or {}, rule_result or {}, analysis or {}, repr(exc)
            )
            # Call the unwrapped legacy base once. This preserves attachment,
            # reminder and persistence behavior without running a second semantic
            # observation or producing a second notification candidate.
            result = _ew_v4_original_deliver_email(
                email or {}, rule_result or {}, fallback_analysis, account or {},
                semantic=semantic_meta,
            )
            result = dict(result or {})
            result.update({
                "production_route": "legacy_fallback",
                "route_lane": route_lane,
                "route_reasons": route_reason,
                "fast_path": fast_path_meta,
                "semantic": semantic_meta,
                "editorial": editorial_meta,
                "legacy_fallback_used": True,
                "production_route_error": repr(exc)[:800],
            })
            if isinstance(semantic_meta, dict) and semantic_meta.get("decision"):
                semantic_meta["production_route_error"] = repr(exc)[:800]
                try:
                    semantic_meta["production_persist"] = email_semantic_engine.persist_production_observation(
                        email or {}, semantic_meta, production_route="legacy_fallback"
                    )
                except Exception:
                    pass
            _ew_prod_record_learning(email, rule_result, fallback_analysis, result, account)
            try:
                import logging
                logging.getLogger(__name__).warning(
                    "Hermes Email Watchdog production adaptive route fell back to legacy: %r", exc
                )
            except Exception:
                pass
            return result

    deliver_email._email_watchdog_production_adaptive_route_v1 = True
