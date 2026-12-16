#!/usr/bin/env python3
"""Fast-path module: verification-code emails from any sender.

Registered provider profiles (Binance, Bybit, OpenAI, npm, USTC) keep their
deterministic service identity and importance tier.  Any other sender is
eligible through the generic policy when the message carries a grounded
verification code plus explicit verification-code intent in its subject/body;
the code and validity extractors reject anti-fraud education, tax-invoice
check codes, phone numbers, amounts, years and link-only verification mails.
Attachments, missing codes and messages without verification intent return
None so the durable semantic model keeps ownership.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Mapping, Optional

import email_fast_path

NAME = "verification_code"
VERSION = "2"
MARKER = "EMAIL_WATCHDOG_FAST_PATH_CODE_V1"

# Provider profiles: deterministic service identity + importance tier derived
# from the historical gold pushes (Binance security codes are critical;
# Bybit/npm high; OpenAI normal; USTC login verification critical).
PROVIDERS = (
    {
        "id": "binance", "service": "Binance", "importance": "critical",
        "senders": ("ses.binance.com",), "subject_re": r"^\[binance\]",
    },
    {
        "id": "bybit", "service": "Bybit", "importance": "high",
        "senders": ("email-service.bybit.com",), "subject_re": r"^\[bybit\].*(?:验证码|安全码)",
    },
    {
        "id": "openai", "service": "OpenAI", "importance": "normal",
        "senders": ("tm.openai.com",), "subject_re": r"验证码",
    },
    {
        "id": "npm", "service": "npm", "importance": "high",
        "senders": ("support@npmjs.com",), "subject_re": r"^\[npm\].*\botp\b",
    },
    {
        "id": "ustc", "service": "中国科学技术大学统一身份认证", "importance": "critical",
        "senders": ("id@ustc.edu.cn",), "subject_re": r"新环境|非受信设备|验证码",
    },
)

# Multilingual verification-code vocabulary (Chinese simplified/traditional,
# English, Turkish, German, French, Spanish, Russian, Japanese, Korean).
_KW = (
    r"验证码|校验码|确认码|安全码|认证码|登录码|动态码|动态口令|一次性密码|"
    r"短信验证码|短信码|安全代码|驗證碼|認證碼|安全碼|確認碼|"
    r"(?<![a-z])otp(?![a-z])|one[-\s]?time\s+(?:password|passcode|code)|"
    r"verification\s+(?:code|pin)|security\s+code|authentication\s+code|"
    r"authorization\s+code|confirmation\s+code|login\s+code|sign[-\s]?in\s+code|"
    r"access\s+code|passcode|temporary\s+code|verify\s+code|"
    r"use\s+(?:this\s+)?code|enter\s+(?:this\s+)?code|input\s+(?:this\s+)?code|"
    r"\bcode\s+to\s+(?:verify|confirm)\b|"
    r"doğrulama\s+kod\w*|güvenlik\s+kod\w*|bestätigungscode|verifizierungscode|"
    r"code\s+de\s+v[ée]rification|c[óo]digo\s+de\s+verificaci[óo]n|"
    r"код\s+подтверждения|認証コード|認証番号|인증\s*번호"
)
_KW_RE = re.compile(r"(?is)" + _KW)
_ANCHOR_RE = re.compile(
    r"(?is)(?:" + _KW + r")"
    r"(?:\s*(?:code|密码|碼|码))?"
    r"[\s:：=]*(?:(?:is|are|为|是|如下|如下所示)\s*)?"
    r"[\s:：=]*(?P<code>[0-9A-Za-z]{4,8})(?![0-9A-Za-z])"
)
# Weaker anchor: an explicit "code:" label (covers English phrasing such as
# "enter this code: 7YCL9G" where the verification keyword is further away).
_LABEL_ANCHOR_RE = re.compile(
    r"(?is)\bcode\s*(?:is\s*)?[:：]\s*(?P<code>[0-9A-Za-z]{4,8})(?![0-9A-Za-z])"
)
_NUM_CODE_RE = re.compile(r"(?<![0-9A-Za-z])(\d{4,8})(?![0-9A-Za-z])")
_ALNUM_CODE_RE = re.compile(
    r"(?<![0-9A-Za-z])(?=[0-9A-Za-z]{4,8}(?![0-9A-Za-z]))"
    r"(?=[0-9A-Za-z]*[0-9])(?=[0-9A-Za-z]*[A-Za-z])[0-9A-Za-z]{4,8}"
)
_URL_RE = re.compile(r"(?i)https?://[^\s<>\"'）)】>]+")
_EMAIL_RE = re.compile(r"(?i)\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_INVOICE_RE = re.compile(r"(?i)票据|发票|税款|税额|价税|invoice|tax\s+id")
_PROMO_RE = re.compile(
    r"(?i)优惠码|折扣码|优惠券|促销|满减|立减|"
    r"coupon|promo(?:\s+code)?|discount(?:\s+code)?|checkout|shop\s+now|buy\s+now|%\s*off"
)
_AMOUNT_LEFT_RE = re.compile(r"(?i)(?:[¥￥$€£]|cny|usd|rmb|eur|hkd)\s*$")
_AMOUNT_RIGHT_RE = re.compile(r"(?i)^\s*(?:元|美元|块|usd|cny|rmb|eur|hkd)\b")
_PHONE_HINT_RE = re.compile(r"(?i)(?:电话|热线|传真|手机|致电|联系.{0,4}(?:我们|客服)|tel|phone|fax|call)\W{0,6}$")
_ID_HINT_RE = re.compile(r"(?i)(?:订单|单号|编号|邮编|邮编|order|postal|zip)\s*[:：#]?\s*$")
# Intent phrases that identify a verification-code mail even when the core
# keyword vocabulary above is not used verbatim (e.g. "verify your email",
# "Your Code - 123456").
_VC_INTENT_RE = re.compile(
    r"(?is)(?:" + _KW + r")|"
    r"verify\s+(?:your\s+)?(?:e-?mail|account|login|identity|address)|"
    r"confirm\s+(?:your\s+)?(?:e-?mail|account|address)|"
    r"your\s+code\b"
)
_CODE_STOPWORDS = frozenset({
    "below", "above", "please", "confirm", "verify", "account", "security",
    "support", "thanks", "hello", "email", "login", "password", "expired",
    "expires", "valid", "window", "reward", "points", "voucher", "coupon",
    "click", "button", "submit", "continue", "ignore", "here", "your",
    "this", "that", "code", "codes", "using", "enter", "input", "apply",
    "signin",
})

_VALIDITY_PATTERNS = (
    # 有效期为5分钟 / 有效时长为 5 分钟 / valid for 30 minutes / validity period of 10 minutes
    re.compile(
        r"(?is)(?:有效期(?:为|是)?|有效时长(?:为|是)?|有效时间(?:为|是)?|"
        r"valid(?:ity)?\s*(?:period|time)?\s*(?:for|of)?)\s*[:：]?\s*"
        r"(\d+|[一二两三四五六七八九十]+)\s*(分钟|分|小时|minutes?|mins?|hours?)"
    ),
    # 5 分钟内有效 / 10分钟内有效 / 两小时后过期
    re.compile(
        r"(?is)(\d+|[一二两三四五六七八九十]+)\s*(分钟|分|小时|minutes?|mins?|hours?)"
        r"\s*(?:内|之内|后|之后)?\s*(?:有效|过期|失效|expires?)"
    ),
    # valid for 5 minutes / expires in 10 minutes / within 30 minutes
    re.compile(
        r"(?is)(?:valid\s+(?:for|within)|expires?\s+in|expire\s+in|within)\s*"
        r"(\d+|[一二两三四五六七八九十]+)\s*(分钟|分|小时|minutes?|mins?|hours?)"
    ),
    # 10 minutes valid / 5 minutes validity
    re.compile(
        r"(?is)(\d+|[一二两三四五六七八九十]+)\s*(分钟|分|小时|minutes?|mins?|hours?)"
        r"\s*(?:valid|validity|expiry)"
    ),
)
_VALIDITY_DATETIME_RE = re.compile(
    r"(?is)(?:有效期至|有效期到|valid\s+until|expires?\s+(?:at|on|by)|在)\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?)(?:\s*(\d{1,2}:\d{2}(?::\d{2})?))?"
    r"\s*(?:之前|以前|前)?\s*(?:有效)?"
)
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(text: str) -> int:
    text = text.strip()
    if text.isdigit():
        return int(text)
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if text.startswith("十") and len(text) == 1:
        return 10
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return 0


def _mask_noise(text: str) -> str:
    """Blank out URLs and e-mail addresses so their tokens never look like codes."""
    masked = _URL_RE.sub(lambda match: " " * len(match.group(0)), text or "")
    return _EMAIL_RE.sub(lambda match: " " * len(match.group(0)), masked)


def _candidate_rejected(text: str, start: int, end: int, code: str, source: str = "") -> bool:
    if not any(char.isdigit() for char in code):
        # Numeric/mixed-case codes dominate; the only no-digit shape accepted
        # is an explicitly anchored mixed-case token (e.g. "您的验证码 Lfgoyk").
        mixed_case = any(char.isupper() for char in code) and any(char.islower() for char in code)
        if (
            source != "anchored"
            or not (5 <= len(code) <= 8)
            or not mixed_case
            or code.lower() in _CODE_STOPWORDS
        ):
            return True
    elif len(code) == 4 and code.isdigit() and 1900 <= int(code) <= 2099:
        return True
    left = text[max(0, start - 30):start]
    right = text[end:end + 12]
    window = text[max(0, start - 90):min(len(text), end + 90)]
    if _INVOICE_RE.search(window):
        return True
    if _PROMO_RE.search(window):
        return True
    if _AMOUNT_LEFT_RE.search(left) or _AMOUNT_RIGHT_RE.search(right):
        return True
    if _PHONE_HINT_RE.search(left[-24:]) or _ID_HINT_RE.search(left[-24:]):
        return True
    # A phone-like digit group such as 0551-63600800.
    if re.search(r"\d{2,5}[-－]\d{5,}$", text[max(0, start - 8):end]):
        return True
    if text[end:end + 1] == "-" and re.match(r"^-\d{5,}", text[end:]):
        return True
    return False


def extract_code(text: str) -> Optional[Dict[str, Any]]:
    """Return the best grounded verification code, or None.

    Candidates are ranked: explicit ``keyword ... code`` anchors first, then
    an explicit ``code:`` label, then a keyword window around a numeric or
    mixed alphanumeric token.  Tax-invoice check codes, currency amounts,
    phone numbers, years and URL/e-mail tokens are rejected.
    """
    masked = _mask_noise(text or "")
    best: Optional[Dict[str, Any]] = None
    seen: Dict[str, int] = {}

    def consider(code: str, start: int, end: int, score: int, source: str) -> None:
        nonlocal best
        if _candidate_rejected(masked, start, end, code, source):
            return
        # Inside the same e-mail the same code can repeat; keep the best score.
        if code in seen and seen[code] >= score:
            return
        seen[code] = score
        candidate = {
            "code": code,
            "score": score,
            "source": source,
            "index": start,
            "context": re.sub(r"\s+", " ", masked[max(0, start - 40):min(len(masked), end + 40)]).strip(),
        }
        if best is None or (candidate["score"], -candidate["index"]) > (best["score"], -best["index"]):
            best = candidate

    for match in _ANCHOR_RE.finditer(masked):
        consider(match.group("code"), match.start("code"), match.end("code"), 100, "anchored")
    for match in _LABEL_ANCHOR_RE.finditer(masked):
        consider(match.group("code"), match.start("code"), match.end("code"), 70, "label")
    for match in _NUM_CODE_RE.finditer(masked):
        code = match.group(1)
        window = masked[max(0, match.start() - 110):match.end() + 110]
        if _KW_RE.search(window):
            distance = min(
                abs(match.start() - kw.start()) for kw in _KW_RE.finditer(window)
            ) if _KW_RE.search(window) else 999
            consider(code, match.start(), match.end(), 55 if distance <= 60 else 45, "window")
    for match in _ALNUM_CODE_RE.finditer(masked):
        code = match.group(0)
        window = masked[max(0, match.start() - 110):match.end() + 110]
        if _KW_RE.search(window):
            consider(code, match.start(), match.end(), 50, "window-alnum")
    if best is None:
        return None
    return {"code": best["code"], "score": best["score"], "source": best["source"], "context": best["context"]}


def _unit_to_minutes(number_text: str, unit: str) -> int:
    amount = _cn_number(number_text)
    if amount <= 0:
        return 0
    lowered = unit.lower()
    if lowered.startswith(("小时", "hours", "hour", "时")):
        return amount * 60
    return amount


def extract_validity(text: str) -> Dict[str, Any]:
    """Extract the code validity window (minutes or an explicit deadline)."""
    source = text or ""
    for pattern in _VALIDITY_PATTERNS:
        match = pattern.search(source)
        if not match:
            continue
        minutes = _unit_to_minutes(match.group(1), match.group(2))
        if minutes <= 0:
            continue
        return {
            "kind": "minutes",
            "minutes": minutes,
            "text": f"{minutes} 分钟",
            "source": re.sub(r"\s+", " ", match.group(0)).strip()[:120],
        }
    match = _VALIDITY_DATETIME_RE.search(source)
    if match:
        date_text = match.group(1).strip()
        clock = (match.group(2) or "").strip()
        label = f"{date_text} {clock}".strip()
        return {"kind": "datetime", "minutes": None, "text": label, "source": match.group(0).strip()[:120]}
    return {"kind": "none", "minutes": None, "text": "", "source": ""}


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


def match_provider(sender: str, subject: str) -> Optional[Dict[str, Any]]:
    sender = (sender or "").strip().lower()
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    subject = subject or ""
    for profile in PROVIDERS:
        matched = False
        for candidate in profile["senders"]:
            if "@" in candidate:
                matched = sender == candidate
            else:
                matched = domain == candidate or sender.endswith("@" + candidate)
            if matched:
                break
        if not matched:
            continue
        if not re.search(profile["subject_re"], subject, re.I):
            continue
        return profile
    return None


def _generic_service(email: Mapping[str, Any], sender: str) -> str:
    name = str(email.get("from_name") or "").strip()
    if name:
        return name[:80]
    if sender and "@" in sender:
        return sender[:80]
    return "未知服务"


def _generic_intent(subject: str, body: str, found: Mapping[str, Any]) -> bool:
    text = f"{subject}\n{body}"
    if _KW_RE.search(text):
        return True
    # Label-only anchors ("Your code is: 922779") need an explicit verify /
    # confirm phrase to qualify as verification-code intent.
    return str(found.get("source") or "") == "label" and bool(_VC_INTENT_RE.search(text))


def _summary(service: str, code: str, validity: Mapping[str, Any]) -> str:
    tail = "请勿向他人泄露；如非本人操作，请忽略本邮件或检查账户安全。"
    minutes = validity.get("minutes")
    if minutes:
        return f"{service} 验证码 {code}，{minutes} 分钟内有效；{tail}"
    if validity.get("text"):
        return f"{service} 验证码 {code}（{validity['text']}）；{tail}"
    return f"{service} 验证码 {code}；{tail}"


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
    if not sender:
        return None
    subject = str(email.get("subject") or "").strip()
    body = str(email.get("body") or email.get("body_plain") or email.get("text") or "")
    text = subject + "\n" + body
    profile = match_provider(sender, subject)
    found = extract_code(text)
    if not found:
        return None
    if profile is None:
        if not _generic_intent(subject, body, found):
            return None
        profile = {
            "id": "generic",
            "service": _generic_service(email, sender),
            "importance": "high",
        }
    code = str(found["code"])
    validity = extract_validity(text)
    service = str(profile["service"])
    message_key = str(context.get("message_key") or "")
    importance_reason = (
        f"fast-path provider profile: {profile['id']}"
        if profile["id"] != "generic"
        else "fast-path generic verification-code policy: high"
    )
    decision = email_fast_path.decision_draft(
        message_key=message_key,
        category="verification_code",
        label="验证码",
        confidence=0.99 if profile["id"] != "generic" else 0.96,
        importance=str(profile["importance"]),
        importance_reason=importance_reason,
        summary=_summary(service, code, validity),
        content_mode="code_card",
        special_card="code",
        should_notify=True,
        risk_level="none",
        source_fields=["subject", "body", "sender"],
    )
    account = str(email.get("account") or "")
    dedupe_key = hashlib.sha256(f"{account}|{profile['id']}|{code}".encode("utf-8")).hexdigest()[:16]
    return {
        "module": NAME,
        "version": VERSION,
        "confidence": 0.99,
        "decision": decision,
        "card": email_fast_path.card_body(email, f"**验证码**\n```\n{code}\n```"),
        "facts": {
            "provider": str(profile["id"]),
            "service": service,
            "code": code,
            "code_source": str(found.get("source") or ""),
            "validity_minutes": validity.get("minutes"),
            "validity_text": str(validity.get("text") or ""),
            "validity_kind": str(validity.get("kind") or "none"),
            "dedupe_key": dedupe_key,
        },
        "reasons": [
            f"provider:{profile['id']}",
            f"code:{found.get('source')}",
            f"validity:{validity.get('kind')}",
        ],
    }
