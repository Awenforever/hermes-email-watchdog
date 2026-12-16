#!/usr/bin/env python3
"""Fast-path module: CITIC credit-card daily transaction summaries.

Covers ``service@service.citiccard.com`` ``每日交易助手`` mail: a fixed
template that reports one date and one CNY transaction total.  The body must
parse into the expected date/amount pair; otherwise the message falls back to
the durable semantic model.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

import email_fast_path

NAME = "citic_daily"
VERSION = "1"
MARKER = "EMAIL_WATCHDOG_FAST_PATH_CITIC_V1"

SENDER = "service@service.citiccard.com"
SUBJECT = "每日交易助手"
BODY_RE = re.compile(
    r"您\s*(?P<date>\d{8})\s*交易汇总金额是\s*[：:]\s*CNY\s*(?P<amount>[\d,]+(?:\.\d+)?)"
)


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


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
    if str(email.get("subject") or "").strip() != SUBJECT:
        return None
    body = str(email.get("body") or email.get("body_plain") or email.get("text") or "")
    match = BODY_RE.search(body)
    if not match:
        return None
    date_text = match.group("date")
    amount = match.group("amount")
    month_day = f"{int(date_text[4:6])}月{int(date_text[6:8])}日"
    readable_date = f"{date_text[0:4]}-{date_text[4:6]}-{date_text[6:8]}"
    summary = (
        f"中信银行信用卡每日交易汇总：{readable_date} 交易汇总金额 CNY {amount}，"
        "可点击链接查询具体交易明细。"
    )
    decision = email_fast_path.decision_draft(
        message_key=str(context.get("message_key") or ""),
        category="invoice_receipt",
        label="发票/收据",
        confidence=0.97,
        importance="low",
        importance_reason="fast-path policy: routine daily transaction summary",
        summary=summary,
        content_mode="summary_only",
        should_notify=True,
        risk_level="none",
        source_fields=["subject", "body", "sender"],
    )
    card_lines = [
        f"**{month_day}交易汇总**",
        "",
        f"中信银行信用卡中心每日交易汇总：{readable_date} 当日交易合计 **CNY {amount}**。",
        "",
        "可打开交易明细页面核对具体消费记录。",
    ]
    return {
        "module": NAME,
        "version": VERSION,
        "confidence": 0.97,
        "decision": decision,
        "card": email_fast_path.card_body(email, "\n".join(card_lines)),
        "facts": {"date": date_text, "amount": amount},
        "reasons": ["sender:service@service.citiccard.com", "subject:每日交易助手", "body_parsed"],
    }
