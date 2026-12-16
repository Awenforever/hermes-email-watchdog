#!/usr/bin/env python3
"""Fast-path module: npm publish confirmations.

Covers ``support@npmjs.com`` ``Successfully published <pkg>@<version>`` mail
only.  Account/security npm notices (token created, 2FA changed, OTP sign-up)
are deliberately left to the durable semantic model: their category and
importance vary in the historical gold and need semantic judgment.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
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
_UTC_RE = re.compile(r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})")
_BEIJING = timezone(timedelta(hours=8))


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


def _time_texts(value: str) -> Dict[str, str]:
    """Return UTC and Beijing renderings for an ISO-8601 publish timestamp."""
    raw = str(value or "").strip()
    match = _UTC_RE.match(raw)
    if not match:
        return {"utc": raw[:40], "beijing": ""}
    utc_text = (
        f"{match.group('year')}-{match.group('month')}-{match.group('day')} "
        f"{match.group('hour')}:{match.group('minute')}:{match.group('second')} UTC"
    )
    try:
        moment = datetime(
            int(match.group("year")), int(match.group("month")), int(match.group("day")),
            int(match.group("hour")), int(match.group("minute")), int(match.group("second")),
            tzinfo=timezone.utc,
        )
        beijing = moment.astimezone(_BEIJING).strftime("%H:%M:%S")
    except ValueError:
        beijing = ""
    return {"utc": utc_text, "beijing": beijing}


def _time_text(value: str) -> str:
    return _time_texts(value)["utc"]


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
    source_ip = ""
    shasum = ""
    body_match = _BODY_RE.search(body)
    if body_match:
        body_pkg = body_match.group("pkg").strip()
        body_version = body_match.group("version").strip()
        if body_pkg == pkg:
            version = body_version
            published = body_match.group("published").strip()
            source_ip = body_match.group("ip").strip()
    shasum_match = _SHASUM_RE.search(body)
    if shasum_match and body_match:
        shasum = shasum_match.group("sha")
    times = _time_texts(published) if published else {"utc": "", "beijing": ""}
    detail = []
    if times["utc"]:
        when = times["utc"] + (f"（北京时间 {times['beijing']}）" if times["beijing"] else "")
        detail.append(f"发布时间 {when}")
    if source_ip:
        detail.append(f"发布来源 IP：`{source_ip}`")
    if shasum:
        detail.append(f"包校验值（shasum）：`{shasum}`")
    summary = f"npm 通知：包 {pkg} {version} 已成功发布"
    if times["utc"]:
        summary += f"，发布时间 {_time_text(published)}"
    if shasum:
        summary += f"，shasum {shasum[:16]}…"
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
    card_lines = [f"**{pkg}@{version} 已成功发布。**", ""]
    if times["utc"]:
        beijing = f"（北京时间 {times['beijing']}）" if times["beijing"] else ""
        card_lines.append(f"- 发布时间：{times['utc']}{beijing}")
    if source_ip:
        card_lines.append(f"- 发布来源 IP：`{source_ip}`")
    if shasum:
        card_lines.append(f"- 包校验值（shasum）：`{shasum}`")
    card_lines.extend(["", "本邮件为自动发布确认，无需收件人操作。"])
    return {
        "module": NAME,
        "version": VERSION,
        "confidence": 0.98,
        "decision": decision,
        "card": email_fast_path.card_body(email, "\n".join(card_lines)),
        "facts": {
            "pkg": pkg,
            "version": version,
            "published_at": published,
            "source_ip": source_ip,
            "shasum": shasum,
        },
        "reasons": [
            "sender:support@npmjs.com",
            "subject:successfully_published",
            "body_parsed" if published else "subject_only",
        ],
    }
