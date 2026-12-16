#!/usr/bin/env python3
"""Fast-path module: Google account security notices.

Two families are covered:

* ``no-reply@accounts.google.com`` ``Security alert`` messages (direct or the
  recovery-address copy): new sign-in, 2-Step Verification backup codes,
  app password created, and third-party account-data access granted.  Each
  alert type carries its own deterministic importance / risk policy derived
  from the historical gold pushes.
* ``noreply-accounts@google.com`` ``You shared some Google Account data with
  <app>`` notices (account_security / low, summary only).

Unknown alert wording, unknown senders and messages with attachments return
None so the durable semantic model keeps ownership.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

import email_fast_path

NAME = "google_account"
VERSION = "1"
MARKER = "EMAIL_WATCHDOG_FAST_PATH_GOOGLE_V1"

SECURITY_SENDER = "no-reply@accounts.google.com"
SHARING_SENDER = "noreply-accounts@google.com"
SHARING_SUBJECT_RE = re.compile(r"^You shared some Google Account data with (.+?)\s*$", re.I)
_DEVICE_RE = re.compile(r"A new sign-in on (.+?)\s+(?=[A-Za-z0-9._%+-]+@)")
_DEVICE_FALLBACK_RE = re.compile(r"on a (.+?) device", re.I)
_ALLOWED_RE = re.compile(r"You allowed (.+?) access to some of your Google Account data")
_GRANTED_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9 .&+_-]{0,50}?) was granted access to your linked Google Account")
_SHARING_WHEN_RE = re.compile(r"sign in to .+? on ([^.]+?) \. This email", re.I)


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


def _plain(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def classify_security_alert(body: str) -> Optional[Dict[str, Any]]:
    """Return the alert type plus parsed device/app, or None for unknown mail."""
    text = _plain(body)
    if not text:
        return None
    recovery_copy = bool(re.search(r"This is a copy of a security alert sent to", text, re.I))
    match = _DEVICE_RE.search(text)
    if match:
        device = match.group(1).strip(" ,.;")
        if not device:
            fallback = _DEVICE_FALLBACK_RE.search(text)
            device = fallback.group(1).strip() if fallback else ""
        return {"type": "new_signin", "device": device, "app": "", "recovery_copy": recovery_copy}
    if re.search(r"2-Step Verification backup codes generated", text, re.I):
        return {"type": "backup_codes", "device": "", "app": "", "recovery_copy": recovery_copy}
    if re.search(r"App password created", text, re.I):
        return {"type": "app_password", "device": "", "app": "", "recovery_copy": recovery_copy}
    match = _ALLOWED_RE.search(text) or _GRANTED_RE.search(text)
    if match:
        return {"type": "access_grant", "device": "", "app": match.group(1).strip(), "recovery_copy": recovery_copy}
    return None


def _security_decision(message_key: str, alert: Mapping[str, Any]) -> Dict[str, Any]:
    alert_type = str(alert.get("type") or "")
    device = str(alert.get("device") or "")
    app = str(alert.get("app") or "")
    copy = bool(alert.get("recovery_copy"))
    if alert_type == "new_signin":
        where = f"在 {device} 设备上" if device else "在新设备上"
        summary = (
            f"收到发往恢复邮箱的 Google 安全提醒副本：账号{where}出现新的登录；如非本人操作，请检查账户活动并保护账户安全。"
            if copy else
            f"Google 账户{where}出现新的登录；如为本人操作则无需处理，否则请检查账户活动并保护账户安全。"
        )
        return email_fast_path.decision_draft(
            message_key=message_key,
            category="account_security",
            label="账户安全",
            confidence=0.97,
            importance="high",
            importance_reason="fast-path policy: Google new sign-in security alert",
            summary=summary,
            content_mode="summary_only",
            should_notify=True,
            risk_level="medium",
            risk_notes=["如非本人操作，请检查 Google 账户活动并保护账户安全。"],
            source_fields=["subject", "body", "sender"],
        )
    if alert_type == "backup_codes":
        return email_fast_path.decision_draft(
            message_key=message_key,
            category="account_security",
            label="账户安全",
            confidence=0.97,
            importance="high",
            importance_reason="fast-path policy: Google 2-Step Verification backup codes generated",
            summary="Google 账户已生成新的两步验证备用码；如非本人操作，可能有人正在使用该账户，请立即检查并加固账户安全。",
            content_mode="summary_plus_original",
            original_policy="excerpt",
            original_reason="保留两步验证备用码变更的原文依据。",
            should_notify=True,
            risk_level="high",
            risk_notes=["两步验证备用码已生成；若并非本人操作，请立即检查账户安全并重新生成备用码。"],
            source_fields=["subject", "body", "sender"],
        )
    if alert_type == "app_password":
        return email_fast_path.decision_draft(
            message_key=message_key,
            category="account_security",
            label="账户安全",
            confidence=0.97,
            importance="normal",
            importance_reason="fast-path policy: Google app password created",
            summary="Google 通知：账户已创建应用专用密码；如非本人生成，可能有人正在使用你的账户，请立即检查并保护账户安全。",
            content_mode="summary_plus_original",
            original_policy="excerpt",
            original_reason="保留应用专用密码创建通知的原文依据。",
            should_notify=True,
            risk_level="high",
            risk_notes=["应用专用密码已创建；如非本人生成，请立即撤销并修改密码。"],
            source_fields=["subject", "body", "sender"],
        )
    if alert_type == "access_grant":
        target = app or "第三方应用"
        return email_fast_path.decision_draft(
            message_key=message_key,
            category="account_security",
            label="账户安全",
            confidence=0.97,
            importance="high",
            importance_reason="fast-path policy: Google account access granted to a third-party app",
            summary=f"Google 通知：你已允许 {target} 访问部分 Google 账户数据；如非本人授权，请检查账户活动并保护账户安全。",
            content_mode="summary_plus_original",
            original_policy="excerpt",
            original_reason="保留第三方授权通知的原文依据。",
            should_notify=True,
            risk_level="low",
            risk_notes=["如非本人授权，请在 Google 账号的第三方连接中撤销访问。"],
            source_fields=["subject", "body", "sender"],
        )
    return {}


def evaluate(
    email: Mapping[str, Any],
    features: Mapping[str, Any] | None = None,
    facts: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> Optional[Dict[str, Any]]:
    email = dict(email or {})
    facts = dict(facts or {})
    context = dict(context or {})
    if facts.get("attachments_present"):
        return None
    sender = _sender_address(email)
    subject = str(email.get("subject") or "").strip()
    body = str(email.get("body") or email.get("body_plain") or email.get("text") or "")
    message_key = str(context.get("message_key") or "")

    if sender == SHARING_SENDER:
        match = SHARING_SUBJECT_RE.match(subject)
        if not match:
            return None
        app = match.group(1).strip()[:80]
        when_match = _SHARING_WHEN_RE.search(_plain(body))
        when = when_match.group(1).strip() if when_match else ""
        summary = (
            f"Google 通知：你已通过 Google 登录向 {app} 共享了部分 Google 账号数据"
            + (f"（登录时间 {when}）" if when else "")
            + "；当前无需操作，可在 Google 账号中管理已授权的应用。"
        )
        decision = email_fast_path.decision_draft(
            message_key=message_key,
            category="account_security",
            label="账户安全",
            confidence=0.97,
            importance="low",
            importance_reason="fast-path policy: Google account data sharing summary",
            summary=summary,
            content_mode="summary_only",
            should_notify=True,
            risk_level="none",
            source_fields=["subject", "body", "sender"],
        )
        return {
            "module": NAME,
            "version": VERSION,
            "confidence": 0.97,
            "decision": decision,
            "facts": {"google_type": "data_sharing", "app": app, "when": when},
            "reasons": ["sender:noreply-accounts@google.com", "subject:data_sharing", "body_parsed" if when else "subject_only"],
        }

    if sender == SECURITY_SENDER and subject.lower().startswith("security alert"):
        alert = classify_security_alert(body)
        if not alert:
            return None
        decision = _security_decision(message_key, alert)
        if not decision:
            return None
        return {
            "module": NAME,
            "version": VERSION,
            "confidence": 0.97,
            "decision": decision,
            "facts": {
                "google_type": str(alert.get("type") or ""),
                "device": str(alert.get("device") or ""),
                "app": str(alert.get("app") or ""),
                "recovery_copy": bool(alert.get("recovery_copy")),
            },
            "reasons": [
                "sender:no-reply@accounts.google.com",
                "subject:security_alert",
                f"alert:{alert.get('type')}",
            ],
        }
    return None
