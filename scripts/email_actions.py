"""Authorized quote-driven reminder and reply actions for Email Watchdog."""

from __future__ import annotations

import hashlib
import html
import json
import ntpath
import os
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path

import email_config
import email_delivery
import email_store
from portable_lock import acquire_file_lock, release_file_lock


HERMES_HOME = Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
STATE_ROOT = Path(os.getenv("HERMES_EMAIL_WATCHDOG_STATE_ROOT", str(HERMES_HOME / "plugin-data" / "hermes-email-watchdog")))
OUTBOX_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_FILE", str(STATE_ROOT / "outbox.json")))
ACTION_FILE = STATE_ROOT / "mail-actions.json"
_FOOTER_RE = re.compile(r"\n\s*---\s*\n\s*`\d+`\s+`[^`]+`\s*$", re.S)
_THREAD_LOCKS = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock(path):
        lock_path = path.with_name(f".{path.name}.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(lock_path, 0o600)
            acquire_file_lock(fd)
            yield
        finally:
            release_file_lock(fd)
            os.close(fd)


def _atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _load(path: Path, default: dict) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else dict(default)
    except Exception:
        return dict(default)


def _normalized(text: object) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    value = _FOOTER_RE.sub("", value).strip()
    return re.sub(r"[ \t]+\n", "\n", value)


def _fingerprint(text: object) -> str:
    return hashlib.sha256(_normalized(text).encode("utf-8", errors="replace")).hexdigest()


def _matchable_preview(text: object) -> str:
    """Canonical text for an iLink quote preview, which may be truncated."""
    value = _normalized(text)
    heading = value.find("###")
    if heading >= 0:
        value = value[heading:]
    value = re.sub(r"[`*_#\\]", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value.rstrip(" .…")


def _preview_matches(reference: object, full_text: object) -> bool:
    reference_normal = _matchable_preview(reference)
    full_normal = _matchable_preview(full_text)
    if not reference_normal or not full_normal:
        return False
    if reference_normal == full_normal:
        return True
    # iLink's title is a display preview, not a stable full-message field.  A
    # sufficiently long unique prefix is safe; short snippets are not.
    return len(reference_normal) >= 32 and (
        full_normal.startswith(reference_normal) or reference_normal.startswith(full_normal)
    )


def _reference_values(reference_text: str, reference_title: str = "") -> list[str]:
    values = []
    for value in (reference_text, reference_title):
        value = str(value or "").strip()
        if value and value not in values:
            values.append(value)
    return values


def _outbox_actions(reference_text: str, reference_message_id: str = "", reference_title: str = "") -> list[dict]:
    wanted_values = _reference_values(reference_text, reference_title)
    wanted = {_fingerprint(value) for value in wanted_values}
    wanted_id = str(reference_message_id or "").strip()
    with _file_lock(OUTBOX_FILE):
        data = _load(OUTBOX_FILE, {"entries": {}})
    matches = []
    id_matches = []
    for entry in (data.get("entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        actions = [item for item in (metadata.get("mail_actions") or []) if isinstance(item, dict)]
        if not actions:
            continue
        entry_text = entry.get("text")
        entry_match = _fingerprint(entry_text) in wanted or any(
            _preview_matches(value, entry_text) for value in wanted_values
        )
        text_part = (entry.get("parts") or {}).get("text") if isinstance(entry.get("parts"), dict) else {}
        adapter_message_id = str((text_part or {}).get("adapter_message_id") or entry.get("adapter_message_id") or "").strip()
        for action in actions:
            if wanted_id and adapter_message_id and adapter_message_id == wanted_id:
                id_matches.append(dict(action))
                continue
            action_text = action.get("notification_text")
            if entry_match or _fingerprint(action_text) in wanted or any(
                _preview_matches(value, action_text) for value in wanted_values
            ):
                matches.append(dict(action))
    return id_matches or matches


def _looks_like_watchdog_reference(reference_text: str, reference_title: str = "") -> bool:
    for value in _reference_values(reference_text, reference_title):
        normalized = _matchable_preview(value)
        if re.search(r"(?:新邮件|账户确认|账户状态|研究简报|学术快讯|订阅更新|活动与日程|待办与截止时间|学校通知).*｜", normalized):
            return True
    return False


def _state() -> dict:
    value = _load(ACTION_FILE, {"version": 1, "receipts": {}, "drafts": {}})
    value.setdefault("version", 1)
    value.setdefault("receipts", {})
    value.setdefault("drafts", {})
    return value


def _handled(message: str, key: str) -> dict:
    return {"decision": "handled", "message": message, "source": "hermes-email-watchdog", "delivery_id": key}


def _receipt_key(context: dict, action: str) -> str:
    raw = "|".join((str(context.get("platform") or ""), str(context.get("user_id") or ""), str(context.get("message_id") or ""), action))
    return hashlib.sha256(raw.encode()).hexdigest()


def _signature(action: dict) -> str:
    cfg = email_config.load_config()
    reply = cfg.get("reply") if isinstance(cfg.get("reply"), dict) else {}
    signatures = reply.get("signatures") if isinstance(reply.get("signatures"), dict) else {}
    account = str(action.get("account") or "").strip().casefold()
    # Account labels originate in mail backends and are presentation-facing;
    # their casing is not a stable identifier (for example ``USTC`` versus
    # ``ustc``).  Signature selection must therefore be case-insensitive while
    # preserving the configured signature text verbatim.
    normalized_signatures = {
        str(key).strip().casefold(): value for key, value in signatures.items()
    }
    value = normalized_signatures.get(account, reply.get("default_signature", ""))
    return str(value or "").replace("\r\n", "\n").strip()


def _signature_layout(value: str) -> tuple[bool, str]:
    """Interpret a signature separator without leaking Markdown into email.

    A leading line made only of dashes is authoring metadata: chat Markdown may
    render it as a rule, but a plain email client prints three literal dashes.
    Treat it as a semantic divider and compact the deliberately line-separated
    signature fields beneath it. Signatures without that marker retain a
    single intentional blank line between groups.
    """
    lines = str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    divider = bool(lines and re.fullmatch(r"[-—─_]{3,}", lines[0].strip()))
    if divider:
        lines = [line for line in lines[1:] if line.strip()]
    else:
        compact = []
        blank = False
        for line in lines:
            if not line.strip():
                if compact and not blank:
                    compact.append("")
                blank = True
            else:
                compact.append(line)
                blank = False
        while compact and compact[-1] == "":
            compact.pop()
        lines = compact
    return divider, "\n".join(lines)


def _render_signature_preview(body: str, signature: str) -> str:
    divider, content = _signature_layout(signature)
    if not content:
        return body
    separator = "\n\n---\n\n" if divider else "\n\n"
    return body + separator + content


def _render_plain_body(body: str, signature: str) -> str:
    normalized_body = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    divider, signature_text = _signature_layout(signature)
    # MML directives are active even inside the text alternative. Refuse the
    # directive prefix instead of altering user-authored reply text silently.
    if "<#" in normalized_body or "<#" in signature_text:
        raise RuntimeError("邮件正文或签名包含保留的 MML 指令前缀 `<#`，已阻止发送")
    plain = normalized_body
    if signature_text:
        plain += ("\n\n──────────────\n" if divider else "\n\n") + signature_text
    return plain


def _render_reply_mml(body: str, signature: str) -> str:
    """Build safe text/plain + HTML alternatives for a confirmed reply."""
    normalized_body = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    divider, signature_text = _signature_layout(signature)
    plain = _render_plain_body(normalized_body, signature)

    body_html = html.escape(normalized_body, quote=False).replace("\n", "<br>\n")
    signature_lines = [
        f'<div style="margin:0;">{html.escape(line, quote=False)}</div>'
        for line in signature_text.split("\n") if line
    ]
    signature_html = ""
    if signature_lines:
        rule = (
            '<div style="border-top:1px solid #9ca3af;width:140px;'
            'margin:22px 0 8px 0;"></div>'
            if divider else '<div style="height:18px;"></div>'
        )
        signature_html = rule + '<div style="line-height:1.2;font-weight:600;">' + "".join(signature_lines) + "</div>"
    rich = (
        '<!doctype html><html><body style="margin:0;font-family:Arial,\'Microsoft YaHei\',sans-serif;'
        'font-size:14px;line-height:1.6;color:#111827;">'
        f'<div style="white-space:normal;">{body_html}</div>{signature_html}</body></html>'
    )
    return (
        "<#multipart type=alternative>\n"
        + plain
        + "\n<#part type=text/html>\n"
        + rich
        + "\n<#/multipart>"
    )


def _reply_block_reason(action: dict) -> str:
    return email_delivery.reply_block_reason(
        action.get("from_addr"),
        action.get("risk_label"),
        action.get("category"),
        action.get("account_type"),
    )


def _valid_single_recipient(value: str) -> str:
    candidate = str(value or "").strip()
    if not candidate or any(char in candidate for char in ",;\r\n"):
        return ""
    display, address = parseaddr(candidate)
    if display or address != candidate or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", address):
        return ""
    return address


def _ensure_schedule_message_row(schedule: dict, action: dict) -> None:
    """Guarantee the schedules.message_id FK target exists before inserting.

    A reminder can be activated long after the originating message row was
    pruned; without this the NOT NULL + FOREIGN KEY constraint aborts the
    insert and the activation is silently lost.
    """
    msg_id = str(schedule.get("message_id") or action.get("message_id") or "").strip()
    if not msg_id:
        return
    schedule["message_id"] = msg_id
    if email_store.get_message(msg_id):
        return
    email_store.upsert_message({
        "id": msg_id,
        "uid": _transport_uid(action),
        "account": str(action.get("account") or schedule.get("account") or ""),
        "subject": str(action.get("subject") or schedule.get("title") or ""),
        "from_email": str(action.get("from_addr") or ""),
        "from_name": str(action.get("from_name") or ""),
    })


def _reminder_offsets_label(reminders) -> str:
    kinds = [str(item.get("kind")) for item in (reminders or []) if isinstance(item, dict) and item.get("kind")]
    return "、".join(kinds)


def _active_schedule_list(limit: int = 8) -> str:
    """Readable list of schedules still active, showing full title + task.

    Rendered as bold-header + bullet blocks (the same shape as the reminder
    card, which is proven to render in WeChat) rather than a cramped 3-column
    table that forced a 36-char cut. Title and task are shown in full so the
    user can tell at a glance what each schedule actually asks of them.
    """
    try:
        rows = email_store.get_schedules("active", 200)
    except Exception:
        return ""
    if not rows:
        return ""
    total = len(rows)
    blocks = [f"**当前活跃日程**（共 {total} 项）"]
    for index, row in enumerate(rows[:limit], 1):
        when = str(row.get("deadline") or "").replace("T", " ")[:16] or "无明确截止"
        account = str(row.get("account") or "").strip()
        if not account:
            # Legacy schedules predate the account column; recover it from the
            # account-scoped storage key (e.g. message_id "USTC:1599727883").
            scoped = str(row.get("message_id") or row.get("id") or "")
            if ":" in scoped:
                account = scoped.split(":", 1)[0]
        account = account.strip() or "—"
        title = " ".join(str(row.get("title") or "邮件待办").split()) or "邮件待办"
        task = " ".join(str(row.get("action_needed") or "").split())
        block = f"**{index}. {title}**\n- 截止：{when} · 账户：{account}"
        if task:
            block += f"\n- 待办：{task}"
        blocks.append(block)
    if total - limit > 0:
        blocks.append(f"…另有 {total - limit} 项未列出。")
    return "\n\n".join(blocks)


def _activate_reminders(action: dict, selected: list[int]) -> str:
    candidates = [item for item in (action.get("deadlines") or []) if isinstance(item, dict) and item.get("deadline")]
    if not candidates:
        return "这封邮件没有可创建的有效截止时间。"
    chosen = [candidates[index - 1] for index in selected if 1 <= index <= len(candidates)]
    if not chosen:
        return "没有识别到有效编号，请按提示重新选择。"
    account = str(action.get("account") or "").strip()
    created = []
    for item in chosen:
        active = dict(item)
        active["status"] = "active"
        if account:
            active["account"] = account
            original_id = str(active.get("id") or "")
            # Scope the schedule PK by account so two mailboxes that both expose
            # IMAP id "42" cannot overwrite each other's reminder.
            if original_id and not original_id.startswith(f"{account}:"):
                active["id"] = f"{account}:{original_id}"
                try:
                    email_store.update_schedule(original_id, {"status": "superseded"})
                except Exception:
                    pass
        active["reminders"] = active.get("reminders") or email_delivery._default_reminders(
            active.get("deadline"), active.get("title"), email_config.get_delivery_settings()
        )
        active["reminder_json"] = json.dumps(active.get("reminders") or [], ensure_ascii=False)
        _ensure_schedule_message_row(active, action)
        email_store.upsert_schedule(active)
        created.append(active)
    email_delivery._sync_calendar_ics()
    details = []
    for index, item in enumerate(created):
        when = str(item.get("deadline") or "").replace("T", " ")[:16]
        label = " ".join(str(item.get("label") or "").split())
        title = " ".join(str(item.get("title") or "邮件待办").split())
        shown = label or title
        venue = " ".join(str(item.get("venue") or "").split())
        line = f"{index + 1}. `{when}` · {shown}"
        if venue and venue not in shown:
            line += f"（{venue}）"
        offsets = _reminder_offsets_label(item.get("reminders"))
        if offsets:
            line += f"（{offsets}）"
        details.append(line)
    reply = "✅ 已创建邮件提醒\n\n" + "\n".join(details)
    schedule_list = _active_schedule_list()
    if schedule_list:
        reply += "\n\n" + schedule_list
    return reply + "\n\n如已完成可忽略后续提醒。"


def _himalaya_binary() -> str:
    candidates = [os.getenv("HERMES_EMAIL_WATCHDOG_HIMALAYA_BIN", "").strip(), str(HERMES_HOME / "bin" / ("himalaya.exe" if os.name == "nt" else "himalaya")), shutil.which("himalaya") or ""]
    return next((value for value in candidates if value and (Path(value).is_file() or shutil.which(value))), "himalaya")


def _replace_template_body(template: str, body: str) -> str:
    """Retain reply/thread headers while removing implicit quotes/signatures."""
    value = str(template or "").replace("\r\n", "\n").replace("\r", "\n")
    if "\n\n" not in value:
        raise RuntimeError("Himalaya 回复模板缺少正文分隔符")
    headers, _implicit_body = value.split("\n\n", 1)
    if not re.search(r"(?im)^to:\s*\S", headers) or not re.search(r"(?im)^subject:\s*\S", headers):
        raise RuntimeError("Himalaya 回复模板缺少必要收件人或主题")
    return headers.rstrip() + "\n\n" + str(body).replace("\r\n", "\n").replace("\r", "\n") + "\n"


def _replace_forward_template_body(template: str, body: str, recipient: str) -> str:
    """Keep Himalaya's original-message/MML block and add only explicit text."""
    value = str(template or "").replace("\r\n", "\n").replace("\r", "\n")
    if "\n\n" not in value:
        raise RuntimeError("Himalaya 转发模板缺少正文分隔符")
    headers, implicit_body = value.split("\n\n", 1)
    if not re.search(r"(?im)^subject:\s*\S", headers):
        raise RuntimeError("Himalaya 转发模板缺少主题")
    if re.search(r"(?im)^to:", headers):
        headers = re.sub(r"(?im)^to:.*$", f"To: {recipient}", headers, count=1)
    else:
        headers += f"\nTo: {recipient}"
    marker = re.search(r"(?im)^-{2,}\s*Forwarded Message\s*-{2,}\s*$", implicit_body)
    if marker is None:
        raise RuntimeError("Himalaya 转发模板缺少原邮件边界")
    forwarded = implicit_body[marker.start():].lstrip()
    prefix = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    content = (prefix.rstrip() + "\n\n" if prefix else "") + forwarded.rstrip() + "\n"
    return headers.rstrip() + "\n\n" + content


def _himalaya_context(action: dict) -> tuple[list[str], str | None, str]:
    config = str(action.get("himalaya_config") or "").strip()
    if not config or not Path(config).expanduser().is_file():
        raise RuntimeError("Himalaya 配置文件不可用")
    expanded = str(Path(config).expanduser())
    if os.name == "nt":
        config_arg, cwd = ntpath.basename(expanded), ntpath.dirname(expanded) or "."
    else:
        config_arg, cwd = expanded, None
    aliases, default_alias = email_config._himalaya_aliases(expanded)
    account = str(action.get("himalaya_account") or "").strip() or default_alias
    if not account:
        if len(aliases) > 1:
            raise RuntimeError("Himalaya 配置存在多个账号且未标记默认账号，无法确定发件身份")
        raise RuntimeError("无法确定 Himalaya 账号别名，拒绝发送")
    if aliases and account not in aliases:
        raise RuntimeError(f"Himalaya 账号别名 '{account}' 不存在于其配置中，拒绝发送")
    return [_himalaya_binary(), "-c", config_arg], cwd, account


def _transport_result(sent) -> dict:
    output = str(getattr(sent, "stdout", "") or "").strip()
    # Himalaya output varies by release and backend. Preserve a bounded audit
    # receipt, but never invent a provider message id from prose.
    message_id = ""
    for pattern in (
        r"(?im)^(?:message[-_ ]?id|id)\s*[:=]\s*<?([^>\s]+)>?\s*$",
        r"(?i)message[-_ ]?id[=:\s]+<?([^>\s]+)>?",
    ):
        match = re.search(pattern, output)
        if match:
            message_id = match.group(1)
            break
    return {"provider_message_id": message_id, "transport_receipt": output[:500]}


def _transport_uid(action: dict) -> str:
    """Raw Himalaya message id used to address a message on the wire.

    Storage keys are account-scoped (``account:uid``) to guarantee cross-account
    uniqueness, but Himalaya addresses a message by its raw per-mailbox UID within
    the ``-a <alias>``/``-c <config>`` account context. Prefer the explicit ``uid``
    carried on the action; otherwise strip a leading ``account:`` namespace. A bare
    legacy id (no colon) is already a raw UID and passes through unchanged.
    """
    raw = str((action or {}).get("uid") or "").strip()
    if raw:
        return raw
    message_id = str((action or {}).get("message_id") or "").strip()
    if ":" in message_id:
        return message_id.split(":", 1)[1]
    return message_id


def _send_himalaya_reply(draft: dict) -> dict:
    reply_settings = email_config.load_config().get("reply") or {}
    if not isinstance(reply_settings, dict) or not reply_settings.get("outbound_enabled", False):
        raise RuntimeError("该邮箱尚未启用经确认的邮件回复功能")
    action = draft["mail"]
    common, cwd, account = _himalaya_context(action)
    # Do not expose user-authored body text in the process argument list. The
    # generated template is used only for reply/thread headers; its body is
    # replaced below before being passed through stdin-like template content.
    reply_cmd = common + ["template", "reply"] + (["-a", account] if account else []) + [str(_transport_uid(action))]
    generated = subprocess.run(reply_cmd, capture_output=True, text=True, timeout=45, cwd=cwd)
    if generated.returncode != 0 or not generated.stdout.strip():
        raise RuntimeError((generated.stderr or "无法生成回复模板").strip()[:500])
    if "user_body" in draft or "signature" in draft:
        rendered_body = _render_reply_mml(draft.get("user_body", ""), draft.get("signature", ""))
    else:
        rendered_body = draft["body"]
    final_template = _replace_template_body(generated.stdout, rendered_body)
    # Himalaya accepts a short one-line template as an argv value, but its MML
    # parser cannot reliably parse a complete multi-line template that way.
    # Its non-interactive contract is to read the template from stdin.  This
    # also keeps user-authored mail bodies out of process listings.
    sent = subprocess.run(
        common + ["template", "send"] + (["-a", account] if account else []),
        input=final_template,
        capture_output=True, text=True, timeout=60, cwd=cwd,
    )
    if sent.returncode != 0:
        raise RuntimeError((sent.stderr or "邮件发送失败").strip()[:500])
    return _transport_result(sent)


def _send_himalaya_forward(draft: dict) -> dict:
    reply_settings = email_config.load_config().get("reply") or {}
    if not isinstance(reply_settings, dict) or not reply_settings.get("outbound_enabled", False):
        raise RuntimeError("该邮箱尚未启用经确认的邮件发送功能")
    action = draft["mail"]
    recipient = _valid_single_recipient(draft.get("recipient", ""))
    if not recipient:
        raise RuntimeError("转发收件邮箱无效")
    common, cwd, account = _himalaya_context(action)
    command = common + ["template", "forward", "-H", f"To:{recipient}"]
    if account:
        command += ["-a", account]
    command += [str(_transport_uid(action))]
    generated = subprocess.run(command, capture_output=True, text=True, timeout=45, cwd=cwd)
    if generated.returncode != 0 or not generated.stdout.strip():
        raise RuntimeError((generated.stderr or "无法生成转发模板").strip()[:500])
    if "user_body" in draft or "signature" in draft:
        rendered_body = _render_plain_body(draft.get("user_body", ""), draft.get("signature", ""))
    else:
        rendered_body = draft.get("body", "")
    final_template = _replace_forward_template_body(generated.stdout, rendered_body, recipient)
    sent = subprocess.run(
        common + ["template", "send"] + (["-a", account] if account else []),
        input=final_template,
        capture_output=True, text=True, timeout=60, cwd=cwd,
    )
    if sent.returncode != 0:
        raise RuntimeError((sent.stderr or "邮件发送失败").strip()[:500])
    return _transport_result(sent)


def _send_himalaya_draft(draft: dict) -> dict:
    if draft.get("kind") == "forward":
        return _send_himalaya_forward(draft)
    return _send_himalaya_reply(draft)


def _find_draft(reference_text: str, reference_title: str, state: dict) -> tuple[str, dict] | tuple[None, None]:
    wanted_values = _reference_values(reference_text, reference_title)
    wanted = {_fingerprint(value) for value in wanted_values}
    matches = []
    for key, draft in state.get("drafts", {}).items():
        if not isinstance(draft, dict):
            continue
        if draft.get("preview_fingerprint") in wanted or any(
            _preview_matches(value, draft.get("preview_text")) for value in wanted_values
        ):
            matches.append((key, draft))
    if len(matches) == 1:
        return matches[0]
    return None, None


def _draft_source_key(action: dict) -> str:
    """Stable identity of the ORIGINAL email a draft replies to / forwards.

    Keyed on the receiving account + the original message id, NOT the id of the
    command message that created the draft, so re-quoting the same email push
    and re-issuing ``@回复``/``@转发`` maps to the same source.
    """
    account = str((action or {}).get("account") or "").strip()
    message_id = str((action or {}).get("message_id") or "").strip()
    if not account and not message_id:
        return ""
    return f"{account}|{message_id}"


def _supersede_pending_drafts(state: dict, source_key: str, keep_key: str | None = None) -> int:
    """Mark every other PENDING draft for the same source email as superseded.

    Users typically do not ``@取消`` a draft they want to change; they re-quote
    the original push and re-issue the command. This keeps at most one active
    pending draft per source email so the stale one can never be confirmed/sent.
    """
    if not source_key:
        return 0
    superseded = 0
    for key, draft in (state.get("drafts") or {}).items():
        if not isinstance(draft, dict) or key == keep_key:
            continue
        if str(draft.get("status") or "pending") != "pending":
            continue
        draft_source = str(draft.get("source_key") or _draft_source_key(draft.get("mail") or {}))
        if draft_source and draft_source == source_key:
            draft["status"] = "superseded"
            draft["superseded_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            superseded += 1
    return superseded


def _subject_with_prefix(subject: object, prefix: str) -> str:
    value = str(subject or "").strip()
    if prefix.casefold() == "fwd" and re.match(r"(?i)^fw(?:d)?\s*:", value):
        return value
    if prefix.casefold() == "re" and re.match(r"(?i)^re\s*:", value):
        return value
    return f"{prefix}: {value}" if value else f"{prefix}:"


def _delivery_notice(draft: dict) -> str:
    action = draft.get("mail") if isinstance(draft.get("mail"), dict) else {}
    recipient = draft.get("recipient") if draft.get("kind") == "forward" else action.get("from_addr")
    verb = "转发" if draft.get("kind") == "forward" else "回复"
    subject = _subject_with_prefix(action.get("subject"), "Fwd" if verb == "转发" else "Re")
    return (
        f"✅ 邮件已{verb}\n\n"
        f"**收件人** `{recipient}`\n\n"
        f"**主题** `{subject}`\n\n"
        "> 如需尝试召回，请引用本消息发送 `@召回`。"
    )


def _delivery_notice_values(draft: dict) -> list[str]:
    values = [str(draft.get("delivery_notice_text") or ""), _delivery_notice(draft)]
    action = draft.get("mail") if isinstance(draft.get("mail"), dict) else {}
    recipient = draft.get("recipient") if draft.get("kind") == "forward" else action.get("from_addr")
    verb = "转发" if draft.get("kind") == "forward" else "回复"
    values.append(f"✅ 邮件已{verb}给 `{recipient}`。")
    return [value for value in values if value]


def _find_delivery_notice(reference_text: str, reference_title: str, state: dict):
    wanted_values = _reference_values(reference_text, reference_title)
    matches = []
    for key, draft in state.get("drafts", {}).items():
        if not isinstance(draft, dict) or draft.get("status") != "sent":
            continue
        candidates = _delivery_notice_values(draft)
        if any(
            _fingerprint(wanted) == _fingerprint(candidate) or _preview_matches(wanted, candidate)
            for wanted in wanted_values for candidate in candidates
        ):
            matches.append((key, draft))
    return matches[0] if len(matches) == 1 else (None, None)


def _recall_result(draft: dict) -> str:
    # The standard client contract used here is SMTP/IMAP. Neither protocol
    # defines recall, and deleting a Sent copy only changes the sender's
    # mailbox. Provider-specific recall adapters can be added only when they
    # expose an authenticated, documented result that can be verified.
    return (
        "⚠️ 当前邮箱通道是 SMTP/IMAP，未提供可验证的服务端召回能力。请立即到"
        "邮箱 Web 页面打开“已发送”中的这封邮件，检查服务商是否提供召回；"
        "删除本地副本不会撤回收件人已收到的邮件。"
    )


def _explicit_mail_command(raw_typed: str) -> bool:
    typed = str(raw_typed or "").strip()
    return bool(re.match(r"^@(?:回复|转发|原文|提醒|确认发送|取消|召回)(?:\s|$)", typed))


INBOUND_EMITTER = "hermes-wechat-enhance"
INBOUND_CONTRACT = "message-inbound-v1"
WECHAT_ENHANCE_MIN_VERSION = (3, 5, 6)
WECHAT_ENHANCE_EMITTER_MIN_VERSION = "3.6.0"


def _parse_emitter_version(value: object):
    match = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][0-9A-Za-z.\-]+)?\s*$", str(value or ""))
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch or 0))


def _original_question(raw_typed: str) -> bool:
    return raw_typed.startswith("@原文\n") and bool(raw_typed.split("\n", 1)[1].strip())


def _inbound_identity_gate(context: dict, raw_typed: str):
    """Gate explicit mail commands on the message:inbound identity contract.

    IF-wechat-email-inbound-v1: legacy emitters without identity fields keep
    the handled commands working but never receive the rewrite decision;
    identified emitters must match emitter/contract and be at least 3.5.6.
    """
    if not _explicit_mail_command(raw_typed):
        return None
    emitter = str(context.get("emitter") or "").strip()
    raw_version = str(context.get("emitter_version") or "").strip()
    contract = str(context.get("contract") or "").strip()
    if not emitter and not raw_version and not contract:
        if _original_question(raw_typed):
            return _handled(
                "无法确认 hermes-wechat-enhance 版本；请升级到含 emitter 字段的版本（≥ 3.6.0）后再使用 `@原文` + 问题。",
                _receipt_key(context, "inbound-identity:legacy-question"),
            )
        return None
    if emitter != INBOUND_EMITTER:
        return _handled(
            "未验证的 hermes-wechat-enhance 入站协议版本（需要 emitter=hermes-wechat-enhance、contract=message-inbound-v1）；请升级并对齐 hermes-email-watchdog 与 hermes-wechat-enhance 后重试。",
            _receipt_key(context, "inbound-identity:unverified"),
        )
    version = _parse_emitter_version(raw_version)
    if version is None:
        return _handled(
            "未验证的 hermes-wechat-enhance 入站协议版本（emitter_version 无法解析）；请升级并对齐 hermes-email-watchdog 与 hermes-wechat-enhance 后重试。",
            _receipt_key(context, "inbound-identity:unverified"),
        )
    if version < WECHAT_ENHANCE_MIN_VERSION:
        return _handled(
            f"hermes-wechat-enhance 太旧（当前 {raw_version}，需要 ≥ 3.5.6）；请升级后重试。",
            _receipt_key(context, "inbound-identity:too-old"),
        )
    if contract != INBOUND_CONTRACT:
        return _handled(
            "未验证的 hermes-wechat-enhance 入站协议版本（需要 contract=message-inbound-v1）；请升级并对齐 hermes-email-watchdog 与 hermes-wechat-enhance 后重试。",
            _receipt_key(context, "inbound-identity:unverified"),
        )
    return None


def _handle_inbound_locked(context: dict):
    if context.get("authorized") is not True:
        return None
    raw_typed = str(context.get("message") or "").replace("\r\n", "\n").replace("\r", "\n")
    typed = raw_typed.strip()
    identity_gate = _inbound_identity_gate(context, raw_typed)
    if identity_gate is not None:
        return identity_gate
    reference = context.get("reference") if isinstance(context.get("reference"), dict) else {}
    if not reference.get("present"):
        if _explicit_mail_command(raw_typed):
            return _handled(
                "未识别到所引用的邮件或草稿。请长按目标消息选择“引用”后重试。",
                _receipt_key(context, "missing-mail-reference"),
            )
        return None
    reference_text = str(reference.get("text") or "")
    reference_title = str(reference.get("title") or "")
    state = _state()

    if typed == "@召回":
        notice_key, notice_draft = _find_delivery_notice(reference_text, reference_title, state)
        receipt = _receipt_key(context, f"recall:{notice_key or 'unresolved'}")
        if receipt in state["receipts"]:
            return _handled(state["receipts"][receipt], receipt)
        if notice_draft is None:
            response = "未识别到对应的发送成功通知。请引用“邮件已回复”或“邮件已转发”的成功通知后重试。"
        else:
            response = _recall_result(notice_draft)
            notice_draft.setdefault("recall_attempts", []).append({
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "result": response,
            })
        state["receipts"][receipt] = response
        _atomic(ACTION_FILE, state)
        return _handled(response, receipt)

    draft_key, draft = _find_draft(reference_text, reference_title, state)
    if draft is not None and typed in {"确认发送", "取消", "@确认发送", "@取消"}:
        receipt = _receipt_key(context, f"draft:{draft_key}:{typed}")
        if receipt in state["receipts"]:
            return _handled(state["receipts"][receipt], receipt)
        status = str(draft.get("status") or "pending")
        if status == "sent":
            if typed in {"取消", "@取消"}:
                response = "该邮件已经发送，无法再取消。如需尝试召回，请引用发送成功通知并发送 `@召回`。"
            else:
                response = "该草稿已经发送成功，无需重复确认。"
        elif status == "cancelled":
            if typed in {"取消", "@取消"}:
                response = "该草稿已经取消，无需重复操作。"
            else:
                response = "该草稿已经取消，不会发送。请引用原邮件推送重新创建草稿。"
        elif status == "superseded":
            if typed in {"取消", "@取消"}:
                response = "该草稿已被新草稿取代，无需再操作。"
            else:
                response = "该草稿已被你重新创建的草稿取代，不会发送。请引用最新的草稿预览发送 `@确认发送`。"
        elif status in {"transmitting", "delivery_uncertain"}:
            response = "该草稿已进入发送流程，但尚无法安全确认最终投递结果。为避免重复发信，系统不会自动重试；请先检查邮箱“已发送”目录。"
        elif typed in {"取消", "@取消"}:
            draft["status"] = "cancelled"
            response = "已取消，本次邮件草稿不会发送。"
        else:
            draft["status"] = "transmitting"
            draft["transmitting_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            _atomic(ACTION_FILE, state)
            try:
                transport = _send_himalaya_draft(draft)
                draft["status"] = "sent"
                draft["sent_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                draft["transport"] = transport if isinstance(transport, dict) else {}
                response = _delivery_notice(draft)
                draft["delivery_notice_text"] = response
                draft["delivery_notice_fingerprint"] = _fingerprint(response)
            except subprocess.TimeoutExpired:
                draft["status"] = "delivery_uncertain"
                draft["last_error"] = "transport timeout"
                response = "⚠️ 发信通道超时，投递结果不确定。为避免重复发信，系统不会自动重试；请先检查邮箱“已发送”目录。"
            except Exception as exc:
                draft["status"] = "pending"
                draft["last_error"] = str(exc)[:300]
                response = f"❌ 邮件未发送：{str(exc)[:300]}"
        state["receipts"][receipt] = response
        _atomic(ACTION_FILE, state)
        return _handled(response, receipt)

    actions = _outbox_actions(
        reference_text,
        str(reference.get("message_id") or ""),
        reference_title,
    )
    if len(actions) != 1:
        if actions:
            return _handled("该气泡包含多封邮件，无法安全确定操作对象；请引用单封邮件的推送。", _receipt_key(context, "ambiguous"))
        mail_command = (
            typed in {"@提醒", "确认发送", "取消", "@确认发送", "@取消", "@召回", "@原文"}
            or _explicit_mail_command(raw_typed)
            or bool(re.fullmatch(r"\d+(?:\s*[,，、]\s*\d+)*", typed))
        )
        if mail_command and _looks_like_watchdog_reference(reference_text, reference_title):
            return _handled(
                "这条邮件推送已无法还原对应邮件，请引用升级后收到的新推送重试。",
                _receipt_key(context, "unresolved-mail-reference"),
            )
        if _explicit_mail_command(raw_typed):
            return _handled(
                "未识别到所引用的邮件或草稿，请引用对应的邮件推送、草稿或发送成功通知后重试。",
                _receipt_key(context, "unresolved-mail-command"),
            )
        return None
    action = actions[0]

    reminder_inline = None
    if typed == "@提醒" or typed.startswith("@提醒 ") or typed.startswith("@提醒\n"):
        reminder_inline = typed[len("@提醒"):].strip()
    numeric_selection = bool(re.fullmatch(r"\d+(?:\s*[,，、]\s*\d+)*", typed))
    if reminder_inline is not None or numeric_selection:
        candidates = [item for item in (action.get("deadlines") or []) if isinstance(item, dict) and item.get("deadline")]
        if not candidates:
            return _handled("这封邮件没有可创建的有效截止时间。", _receipt_key(context, "reminder-none"))
        if numeric_selection:
            selected = sorted({int(value) for value in re.findall(r"\d+", typed)})
        elif reminder_inline and re.fullmatch(r"\d+(?:\s*[,，、]\s*\d+)*", reminder_inline):
            selected = sorted({int(value) for value in re.findall(r"\d+", reminder_inline)})
        elif reminder_inline == "":
            if len(candidates) == 1:
                selected = [1]
            else:
                return _handled(
                    f"检测到 {len(candidates)} 个截止时间，请回复需要提醒的编号，例如 `@提醒 1,3`。",
                    _receipt_key(context, "reminder-select"),
                )
        else:
            return _handled(
                "请在 `@提醒` 后填写编号，例如 `@提醒 1,3`；或直接回复 `@提醒` 为唯一截止时间创建提醒。",
                _receipt_key(context, "reminder-format"),
            )
        receipt = _receipt_key(context, "reminder:" + ",".join(map(str, selected)))
        if receipt in state["receipts"]:
            return _handled(state["receipts"][receipt], receipt)
        try:
            response = _activate_reminders(action, selected)
        except Exception:
            # Never swallow a recognized command: surface the failure and do not
            # cache a receipt, so the user can retry.
            try:
                import logging
                logging.getLogger("hermes-email-watchdog").exception("reminder activation failed")
            except Exception:
                pass
            return _handled("创建提醒时出错，本次未保存；请稍后重试。", _receipt_key(context, "reminder-error"))
        state["receipts"][receipt] = response
        _atomic(ACTION_FILE, state)
        return _handled(response, receipt)

    question = raw_typed.split("\n", 1)[1].strip() if raw_typed.startswith("@原文\n") else ""
    if question:
        try:
            import email_original
            fetched = email_original.fetch_original(action, _transport_uid(action))
        except Exception:
            return _handled("获取邮件原文失败，请稍后重试。", _receipt_key(context, "original-error"))
        if fetched is None:
            return _handled("这封邮件没有可用的正文，无法据此回答问题。", _receipt_key(context, "original-empty"))
        prompt = email_original.build_question_prompt(action, fetched, question)
        return {
            "decision": "rewrite",
            "message": prompt,
            "source": "hermes-email-watchdog",
        }

    if typed == "@原文" or typed.startswith("@原文\n"):
        receipt = _receipt_key(context, "original")
        try:
            import email_original
            response = email_original.build_original_reply(action, _transport_uid(action))
        except Exception:
            # Read-only fetch; never cache a receipt so the user can retry.
            try:
                import logging
                logging.getLogger("hermes-email-watchdog").exception("original-text fetch failed")
            except Exception:
                pass
            return _handled("获取邮件原文失败，请稍后重试。", _receipt_key(context, "original-error"))
        return _handled(response, receipt)

    if typed == "@回复" or raw_typed.startswith("@回复\n"):
        body = raw_typed.split("\n", 1)[1] if raw_typed.startswith("@回复\n") else ""
        if not body.strip():
            return _handled("请在 `@回复` 后换行输入邮件正文。", _receipt_key(context, "reply-empty"))
        reason = _reply_block_reason(action)
        if reason:
            return _handled(reason, _receipt_key(context, "reply-blocked"))
        signature = _signature(action)
        final_body = _render_signature_preview(body, signature)
        draft_key = hashlib.sha256((str(context.get("message_id")) + _fingerprint(reference_text)).encode()).hexdigest()[:24]
        source_key = _draft_source_key(action)
        superseded_count = _supersede_pending_drafts(state, source_key, keep_key=draft_key)
        superseded_note = f"> 已自动作废你之前为这封邮件创建的 {superseded_count} 份草稿。\n\n" if superseded_count else ""
        reply_subject = _subject_with_prefix(action.get("subject"), "Re")
        preview = f"### ✉️ 回复草稿\n\n**收件人** `{action.get('from_addr')}`\n\n**主题** `{reply_subject}`\n\n**正文**\n\n{final_body}\n\n{superseded_note}> 确认无误后，请引用本草稿回复 `@确认发送`；回复 `@取消` 可放弃。"
        state["drafts"][draft_key] = {"kind": "reply", "status": "pending", "created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "body": final_body, "user_body": body, "signature": signature, "mail": action, "source_key": source_key, "preview_text": preview, "preview_fingerprint": _fingerprint(preview)}
        _atomic(ACTION_FILE, state)
        return _handled(preview, f"email-draft-{draft_key}")

    forward = re.match(r"^@转发[ \t]+([^\s]+)[ \t]*(?:\n([\s\S]*))?$", raw_typed)
    if forward:
        recipient = _valid_single_recipient(forward.group(1))
        if not recipient:
            return _handled("转发收件邮箱格式无效；一次只能填写一个完整邮箱地址。", _receipt_key(context, "forward-recipient-invalid"))
        if str(action.get("account_type") or "").lower() != "himalaya":
            return _handled("该邮箱当前没有可验证的转发通道。", _receipt_key(context, "forward-unavailable"))
        body = forward.group(2) or ""
        signature = _signature(action) if body.strip() else ""
        final_body = _render_signature_preview(body, signature)
        draft_key = hashlib.sha256((str(context.get("message_id")) + recipient + _fingerprint(reference_text)).encode()).hexdigest()[:24]
        source_key = _draft_source_key(action)
        superseded_count = _supersede_pending_drafts(state, source_key, keep_key=draft_key)
        superseded_note = f"> 已自动作废你之前为这封邮件创建的 {superseded_count} 份草稿。\n\n" if superseded_count else ""
        body_preview = final_body if final_body else "_无附言，将直接转发原邮件及其附件。_"
        subject = str(action.get("subject") or "")
        forward_subject = _subject_with_prefix(subject, "Fwd")
        preview = f"### ✉️ 转发草稿\n\n**收件人** `{recipient}`\n\n**主题** `{forward_subject}`\n\n**附言**\n\n{body_preview}\n\n{superseded_note}> 确认无误后，请引用本草稿回复 `@确认发送`；回复 `@取消` 可放弃。"
        state["drafts"][draft_key] = {"kind": "forward", "status": "pending", "created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "recipient": recipient, "body": final_body, "user_body": body, "signature": signature, "mail": action, "source_key": source_key, "preview_text": preview, "preview_fingerprint": _fingerprint(preview)}
        _atomic(ACTION_FILE, state)
        return _handled(preview, f"email-forward-draft-{draft_key}")

    if any(typed.startswith(command) for command in ("@回复", "@转发", "@原文", "@确认发送", "@取消", "@召回")):
        return _handled(
            "命令格式无效。回复请使用 `@回复` 后换行输入正文；转发请使用 `@转发 目标邮箱`，下一行可选填附言；查看原文、确认、取消和召回须分别单独发送 `@原文`、`@确认发送`、`@取消`、`@召回`。",
            _receipt_key(context, "mail-command-invalid"),
        )
    return None


def handle_inbound(context: dict):
    """Serialize state transitions across hook threads and gateway processes."""
    with _file_lock(ACTION_FILE):
        return _handle_inbound_locked(context)
