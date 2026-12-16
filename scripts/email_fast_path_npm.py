#!/usr/bin/env python3
"""Fast-path module: npm publish confirmations.

Covers ``support@npmjs.com`` ``Successfully published <pkg>@<version>`` mail
only.  Account/security npm notices (token created, 2FA changed, OTP sign-up)
are deliberately left to the durable semantic model: their category and
importance vary in the historical gold and need semantic judgment.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

import email_fast_path

NAME = "npm_publish"
VERSION = "1"
MARKER = "EMAIL_WATCHDOG_FAST_PATH_NPM_V1"

SENDER = "support@npmjs.com"
SUBJECT_RE = re.compile(r"^Successfully published (?P<pkg>.+?)@(?P<version>[^\s@]+)\s*$")
_BODY_RE = re.compile(
    r"A new version of the package (?P<pkg>\S+) \((?P<version>[^)]+)\) was published at "
    r"(?P<published>\S+) from (?P<ip>\S+)\."
)
_SHASUM_RE = re.compile(r"shasum of this package is (?P<sha>[0-9a-f]{40})", re.I)
_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})")


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


def _time_text(value: str) -> str:
    match = _TIME_RE.match(str(value or ""))
    if not match:
        return str(value or "")[:40]
    return f"{match.group(1)} {match.group(2)} UTC"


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
    if _sender_address(email) != SENDER:
        return None
    subject = str(email.get("subject") or "").strip()
    match = SUBJECT_RE.match(subject)
    if not match:
        return None
    pkg = match.group("pkg").strip()
    version = match.group("version").strip()
    body = str(email.get("body") or email.get("body_plain") or email.get("text") or "")
    published = ""
    shasum = ""
    body_match = _BODY_RE.search(body)
    if body_match:
        body_pkg = body_match.group("pkg").strip()
        body_version = body_match.group("version").strip()
        if body_pkg == pkg and body_version == version:
            published = body_match.group("published").strip()
        elif body_pkg == pkg:
            version = body_version
            published = body_match.group("published").strip()
    shasum_match = _SHASUM_RE.search(body)
    if shasum_match and body_match:
        shasum = shasum_match.group("sha")
    detail = []
    if published:
        detail.append(f"发布时间 {_time_text(published)}")
    if shasum:
        detail.append(f"shasum {shasum[:16]}…")
    summary = f"npm 通知：包 {pkg} {version} 已成功发布"
    if detail:
        summary += "（" + "，".join(detail) + "）"
    summary += "；无需收件人操作。"
    decision = email_fast_path.decision_draft(
        message_key=str(context.get("message_key") or ""),
        category="system_automation_notice",
        label="系统自动化通知",
        confidence=0.98,
        importance="low",
        importance_reason="fast-path policy: routine npm publish confirmation",
        summary=summary,
        content_mode="summary_only",
        should_notify=True,
        risk_level="none",
        source_fields=["subject", "body", "sender"],
    )
    return {
        "module": NAME,
        "version": VERSION,
        "confidence": 0.98,
        "decision": decision,
        "facts": {
            "pkg": pkg,
            "version": version,
            "published_at": published,
            "shasum": shasum,
        },
        "reasons": [
            "sender:support@npmjs.com",
            "subject:successfully_published",
            "body_parsed" if published else "subject_only",
        ],
    }
