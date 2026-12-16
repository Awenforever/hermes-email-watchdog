"""Hermes Email Watchdog readonly scheduler hook."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
import sys
import time
import traceback
import hashlib
import contextlib
import tempfile
import threading
from types import SimpleNamespace
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

HERMES_HOME = Path(os.getenv("HERMES_HOME") or os.getenv("HERMES_EMAIL_WATCHDOG_DATA_ROOT") or str(Path.home() / ".hermes")).expanduser()


def _resolve_skill_dir() -> Path:
    explicit = os.getenv("HERMES_EMAIL_WATCHDOG_SKILL_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    for candidate in (
        HERMES_HOME / "plugins" / "hermes-email-watchdog",
        HERMES_HOME / "skills" / "hermes-email-watchdog",
    ):
        if candidate.is_dir():
            return candidate
    return HERMES_HOME / "skills" / "hermes-email-watchdog"


SKILL_DIR = _resolve_skill_dir()
SCRIPTS_DIR = SKILL_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from portable_lock import acquire_file_lock, release_file_lock
STATE_ROOT = Path(
    os.getenv(
        "HERMES_EMAIL_WATCHDOG_STATE_ROOT",
        str(HERMES_HOME / "plugin-data" / "hermes-email-watchdog"),
    )
)
CONFIG_PATH = os.getenv("EMAIL_WATCHDOG_CONFIG", str(STATE_ROOT / "config.json"))
os.environ.setdefault("HERMES_EMAIL_WATCHDOG_STATE_ROOT", str(STATE_ROOT))
os.environ.setdefault("EMAIL_WATCHDOG_CONFIG", CONFIG_PATH)
ENABLED_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_ENABLED_FILE", str(STATE_ROOT / "enabled")))
INTERVAL_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_INTERVAL_FILE", str(STATE_ROOT / "interval_seconds")))
STATUS_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_STATUS_FILE", str(STATE_ROOT / "status.json")))
SEEN_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_SEEN_FILE", str(STATE_ROOT / "seen.json")))
ONBOARDING_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_ONBOARDING_FILE", str(STATE_ROOT / "onboarding.json")))
# EMAIL_WATCHDOG_OUTBOX_V1
OUTBOX_FILE = Path(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_FILE", str(STATE_ROOT / "outbox.json")))
OUTBOX_MAX_DELIVERED = int(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_MAX_DELIVERED", "200") or "200")
OUTBOX_RETRY_BASE_SECONDS = int(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_RETRY_BASE_SECONDS", "60") or "60")
OUTBOX_RETRY_MAX_SECONDS = int(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_RETRY_MAX_SECONDS", "3600") or "3600")
OUTBOX_MAX_ATTEMPTS = int(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_MAX_ATTEMPTS", "5") or "5")
OUTBOX_DEFAULT_TTL_SECONDS = int(os.getenv("HERMES_EMAIL_WATCHDOG_OUTBOX_TTL_SECONDS", str(72 * 3600)) or str(72 * 3600))

_task: asyncio.Task | None = None
_once_lock = asyncio.Lock()
_LAST_WATCHDOG_ITEMS = []
_LAST_WATCHDOG_METADATA: dict = {
    "model_name": "hermes", "model_generated": False, "attachments": [],
}

# EMAIL_WATCHDOG_STATE_TRANSACTION_LOCK_V1
_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: dict[str, threading.RLock] = {}


def _state_thread_lock(path: Path) -> threading.RLock:
    key = str(path)
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _state_file_lock(path: Path):
    """Serialize JSON read-modify-write across threads and processes."""
    with _state_thread_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(f".{path.name}.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(lock_path, 0o600)
            acquire_file_lock(fd)
            yield
        finally:
            try:
                release_file_lock(fd)
            finally:
                os.close(fd)


def _atomic_write_json_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


INBOUND_BRIDGE_PLUGIN = "hermes-wechat-enhance"
INBOUND_BRIDGE_MIN_VERSION = "3.5.6"
INBOUND_BRIDGE_IDENTITY_VERSION = "3.6.0"


def _version_tuple(value: object):
    match = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?\s*$", str(value or ""))
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch or 0))


def _bridge_candidate_dirs():
    roots = [HERMES_HOME]
    try:
        roots.append(SKILL_DIR.parent.parent)
    except Exception:
        pass
    candidates = []
    try:
        candidates.append(SKILL_DIR.parent / INBOUND_BRIDGE_PLUGIN)
    except Exception:
        pass
    for root in roots:
        for kind in ("plugins", "skills"):
            candidates.append(root / kind / INBOUND_BRIDGE_PLUGIN)
    seen = set()
    unique = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _manifest_version(manifest: Path) -> str:
    try:
        with manifest.open("r", encoding="utf-8", errors="replace") as stream:
            for index, line in enumerate(stream):
                if index > 120:
                    break
                match = re.match(r"^\s*version:\s*[\"']?([^\s\"'#]+)", line)
                if match:
                    return match.group(1).strip()
    except OSError:
        return ""
    return ""


def _wechat_enhance_bridge_status() -> dict:
    """Report whether the optional message:inbound emitter is installed (Q1-A)."""
    base = {
        "plugin": INBOUND_BRIDGE_PLUGIN,
        "min_version": INBOUND_BRIDGE_MIN_VERSION,
        "identity_contract_min_version": INBOUND_BRIDGE_IDENTITY_VERSION,
        "checked_at": _now(),
    }
    for directory in _bridge_candidate_dirs():
        for filename in ("plugin.yaml", "SKILL.md"):
            manifest = directory / filename
            if manifest.is_file():
                return {**base, "status": "present", "version": _manifest_version(manifest) or "unknown"}
    return {**base, "status": "missing"}


def _log_inbound_bridge(bridge: dict) -> None:
    if str(bridge.get("status") or "") != "present":
        logger.warning(
            "Hermes Email Watchdog: hermes-wechat-enhance not detected; inbound email commands "
            "(@回复/@转发/@提醒/@原文) stay unavailable until hermes-wechat-enhance >= 3.5.6 "
            "(identity contract fields need >= 3.6.0) is installed and enabled"
        )
        return
    version = str(bridge.get("version") or "unknown")
    parsed = _version_tuple(version)
    if parsed is None or parsed < _version_tuple(INBOUND_BRIDGE_MIN_VERSION):
        logger.warning(
            "Hermes Email Watchdog: hermes-wechat-enhance version %s is older than required >= %s; "
            "inbound email commands will be rejected with an upgrade hint",
            version, INBOUND_BRIDGE_MIN_VERSION,
        )
    elif parsed < _version_tuple(INBOUND_BRIDGE_IDENTITY_VERSION):
        logger.warning(
            "Hermes Email Watchdog: hermes-wechat-enhance version %s lacks the message-inbound-v1 identity fields; "
            "handled commands work, but @原文 + question needs >= %s",
            version, INBOUND_BRIDGE_IDENTITY_VERSION,
        )


async def handle(event_type: str, context: dict):
    global _task
    if event_type == "message:inbound":
        return await _handle_inbound_action(context or {})
    if event_type == "agent:start":
        _capture_onboarding_target(context or {})
        return
    if event_type != "gateway:startup":
        return

    bridge = _wechat_enhance_bridge_status()
    _log_inbound_bridge(bridge)

    if not _enabled():
        logger.warning("Hermes Email Watchdog: disabled; startup hook loaded but loop not started")
        _write_status({"state": "disabled", "inbound_bridge": bridge, "updated_at": _now()})
        return

    if _task is not None and not _task.done():
        logger.warning("Hermes Email Watchdog: loop already running; skip duplicate startup")
        _write_status({"inbound_bridge": bridge})
        return

    _task = asyncio.create_task(_loop(), name="hermes-email-watchdog-loop")
    _task.add_done_callback(_task_done)
    _write_status({"state": "starting", "started_at": _now(), "inbound_bridge": bridge})
    logger.warning("Hermes Email Watchdog: readonly scheduler task created")


async def _handle_inbound_action(context: dict):
    try:
        import email_actions

        return await asyncio.to_thread(email_actions.handle_inbound, context)
    except Exception:
        logger.exception("Hermes Email Watchdog: inbound mail action failed")
        return None


# EMAIL_WATCHDOG_ONBOARDING_CONTEXT_CAPTURE_V1
def _setup_intent(message: object) -> bool:
    text = str(message or "").strip().lower()
    if not text:
        return False
    patterns = [
        r"(?:安装|配置|设置|启用|接入|开启).{0,12}(?:邮件|邮箱|email|watchdog)",
        r"(?:邮件|邮箱|email).{0,12}(?:监控|提醒|通知|看门狗|watchdog)",
        r"hermes[ -]?email[ -]?watchdog",
        r"email[ -]?watchdog",
        r"(?:install|configure|setup|enable).{0,20}(?:email|mail|watchdog)",
        r"(?:monitor|watch).{0,12}(?:email|mailbox)",
    ]
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _capture_onboarding_target(context: dict) -> None:
    try:
        if not _setup_intent(context.get("message")):
            return
        platform = str(context.get("platform") or "").strip().lower()
        chat_id = str(context.get("chat_id") or "").strip()
        if not platform or not chat_id:
            return
        with _state_file_lock(ONBOARDING_FILE):
            state: dict = {}
            if ONBOARDING_FILE.exists():
                try:
                    loaded = json.loads(ONBOARDING_FILE.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception:
                    state = {}
            message_hash = hashlib.sha256(
                str(context.get("message") or "").encode("utf-8", errors="replace")
            ).hexdigest()
            state.update(
                {
                    "schema_version": 1,
                    "pending_target": {
                        "platform": platform,
                        "chat_id": chat_id,
                        "thread_id": str(context.get("thread_id") or "").strip(),
                        "chat_type": str(context.get("chat_type") or "").strip(),
                    },
                    "capture_source": "agent_start_hook",
                    "captured_at": _now(),
                    "session_id": str(context.get("session_id") or ""),
                    "user_id_sha256": hashlib.sha256(
                        str(context.get("user_id") or "").encode("utf-8", errors="replace")
                    ).hexdigest(),
                    "message_sha256": message_hash,
                }
            )
            state.pop("message", None)
            _atomic_write_json_file(ONBOARDING_FILE, state)
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to capture onboarding target")


def _task_done(task: asyncio.Task):
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        logger.warning("Hermes Email Watchdog: scheduler task cancelled")
        return
    if exc:
        logger.exception("Hermes Email Watchdog: scheduler task died", exc_info=exc)
    else:
        logger.warning("Hermes Email Watchdog: scheduler task exited")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _enabled() -> bool:
    # The profile-owned marker is authoritative once present.  Container
    # images may carry a stale baked HERMES_EMAIL_WATCHDOG_ENABLED=false;
    # allowing that value to override an explicit CLI enable caused repeated
    # production startup failures.
    if ENABLED_FILE.is_file():
        try:
            return ENABLED_FILE.read_text(encoding="utf-8").strip().lower() in {
                "1", "true", "yes", "on",
            }
        except Exception:
            return False
    env = os.getenv("HERMES_EMAIL_WATCHDOG_ENABLED", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    return False


def _interval_seconds() -> int:
    raw = os.getenv("HERMES_EMAIL_WATCHDOG_INTERVAL_SECONDS", "").strip()
    if not raw:
        try:
            raw = INTERVAL_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            raw = ""
    try:
        value = int(raw or "45")
    except Exception:
        value = 45
    return max(30, min(value, 3600))


def _delivery_target() -> dict[str, str]:
    """Resolve an explicit or onboarding-captured Hermes channel target."""
    try:
        data = json.loads(Path(CONFIG_PATH).read_text(encoding="utf-8"))
        delivery = data.get("delivery") if isinstance(data, dict) else {}
        target = delivery.get("target") if isinstance(delivery, dict) else {}
        if isinstance(target, dict):
            platform = str(target.get("platform") or "").strip().lower()
            chat_id = str(target.get("chat_id") or "").strip()
            if platform and chat_id:
                return {
                    "platform": platform,
                    "chat_id": chat_id,
                    "thread_id": str(target.get("thread_id") or "").strip(),
                    "chat_type": str(target.get("chat_type") or "").strip(),
                }
    except Exception:
        pass
    try:
        state = json.loads(ONBOARDING_FILE.read_text(encoding="utf-8"))
        target = state.get("pending_target") if isinstance(state, dict) else {}
        if isinstance(target, dict) and target.get("platform") and target.get("chat_id"):
            return {key: str(target.get(key) or "").strip() for key in (
                "platform", "chat_id", "thread_id", "chat_type"
            )}
    except Exception:
        pass
    platform = os.getenv("HERMES_SESSION_PLATFORM", "").strip().lower()
    chat_id = os.getenv("HERMES_SESSION_CHAT_ID", "").strip()
    if platform and chat_id:
        return {"platform": platform, "chat_id": chat_id, "thread_id": "", "chat_type": ""}
    # Compatibility only for existing installations; new setup persists a
    # platform-neutral target captured from the Hermes conversation.
    legacy_chat = (
        os.getenv("HERMES_EMAIL_WATCHDOG_WEIXIN_CHAT_ID", "").strip()
        or os.getenv("HERMES_PROACTIVE_WEIXIN_CHAT_ID", "").strip()
    )
    return {"platform": "weixin", "chat_id": legacy_chat, "thread_id": "", "chat_type": ""} if legacy_chat else {}


def _chat_id() -> str:
    """Backward-compatible helper retained for older integrations/tests."""
    return str(_delivery_target().get("chat_id") or "")


def _write_status(data: dict):
    try:
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        old = {}
        if STATUS_FILE.exists():
            try:
                old = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            except Exception:
                old = {}
        merged = {**old, **data, "updated_at": _now()}
        if str(data.get("state") or "") in {"starting", "running"}:
            for stale in (
                "disabled_at", "last_error_at", "last_error", "traceback_tail",
                "last_delivery_pending_at", "last_delivery_error",
            ):
                if stale not in data:
                    merged.pop(stale, None)
        tmp = STATUS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, STATUS_FILE)
        try:
            os.chmod(STATUS_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to write status")



# EMAIL_WATCHDOG_SEEN_ACK_GUARD_V1
def _read_seen_snapshot() -> bytes | None:
    try:
        if SEEN_FILE.exists():
            return SEEN_FILE.read_bytes()
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to snapshot seen state")
    return None


def _restore_seen_snapshot(snapshot: bytes | None):
    if snapshot is None:
        return
    try:
        SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SEEN_FILE.with_suffix(".json.restore-tmp")
        tmp.write_bytes(snapshot)
        os.replace(tmp, SEEN_FILE)
        try:
            os.chmod(SEEN_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to restore seen state after send failure")


# EMAIL_WATCHDOG_NOTIFICATION_OUTBOX_V1
def _safe_error_text(exc: object) -> str:
    try:
        text = str(exc)
    except Exception:
        text = type(exc).__name__
    return text[:800]


def _outbox_now() -> str:
    return _now()


def _outbox_load() -> dict:
    try:
        if OUTBOX_FILE.exists():
            data = json.loads(OUTBOX_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("entries", {})
                return data
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to load notification outbox")
    return {"version": 1, "entries": {}}


def _outbox_save(data: dict) -> None:
    data.setdefault("version", 1)
    data.setdefault("entries", {})
    delivered = [
        (k, v) for k, v in data["entries"].items()
        if isinstance(v, dict) and v.get("status") in {"accepted", "delivered", "expired", "dead_letter", "discarded"}
    ]
    if len(delivered) > OUTBOX_MAX_DELIVERED:
        delivered.sort(key=lambda kv: str(kv[1].get("delivered_at") or kv[1].get("updated_at") or ""))
        for k, _ in delivered[: max(0, len(delivered) - OUTBOX_MAX_DELIVERED)]:
            data["entries"].pop(k, None)
    _atomic_write_json_file(OUTBOX_FILE, data)


def _outbox_text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="replace")).hexdigest()


def _outbox_delivery_id(text_hash: str) -> str:
    return f"hermes-email-watchdog-{text_hash[:32]}"


def _outbox_identity_hash(text: str, metadata: dict | None = None) -> str:
    """Keep byte-identical emails distinct without changing legacy retries."""
    metadata = metadata if isinstance(metadata, dict) else {}
    actions = [item for item in (metadata.get("mail_actions") or []) if isinstance(item, dict)]
    if len(actions) == 1:
        action = actions[0]
        identity = f"{action.get('account') or ''}|{action.get('message_id') or ''}"
        if identity != "|":
            return hashlib.sha256((text + "\0" + identity).encode("utf-8", errors="replace")).hexdigest()
    return _outbox_text_hash(text)


def _notification_ttl_seconds(text: str, metadata: dict | None = None) -> int:
    metadata = metadata if isinstance(metadata, dict) else {}
    try:
        explicit = int(metadata.get("ttl_seconds") or 0)
    except Exception:
        explicit = 0
    if explicit > 0:
        return max(60, min(explicit, 30 * 86400))
    sample = (text or "")[:1200].lower()
    if "验证码" in sample or "verification code" in sample or " one-time " in f" {sample} ":
        return 10 * 60
    if "周报" in sample or "weekly" in sample:
        return 7 * 86400
    if "活动" in sample or "会议" in sample or "event" in sample:
        return 24 * 3600
    return max(3600, OUTBOX_DEFAULT_TTL_SECONDS)


def _sanitize_notification(text: str) -> str:
    """Bound transport size and remove internal or secret-bearing noise."""
    value = str(text or "").replace("production semantic route owns analysis", "")
    # Markdown destinations must remain byte-for-byte usable: confirmation,
    # password-reset and invoice links frequently carry required tokens.  Hide
    # them from generic plain-text scrubbing, then restore them.
    protected = []
    def _protect(match):
        protected.append(match.group(0))
        return f"@@EMAIL_WATCHDOG_LINK_{len(protected)-1}@@"
    value = re.sub(r"\[[^\]\n]+\]\(https?://[^)\s]+\)", _protect, value)
    value = re.sub(r"(https?://[^\s?#]+)[?#][^\s]+", r"\1", value)
    value = re.sub(r"\b[A-Za-z0-9_\-+/=]{120,}\b", "[敏感长参数已省略]", value)
    for index, markdown_link in enumerate(protected):
        value = value.replace(f"@@EMAIL_WATCHDOG_LINK_{index}@@", markdown_link)
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    max_chars = int(os.getenv("HERMES_EMAIL_WATCHDOG_MAX_NOTIFICATION_CHARS", "1800") or "1800")
    max_chars = max(400, min(max_chars, 4000))
    if len(value) > max_chars:
        value = _truncate_preserving_guidance(value, max_chars)
    return value


_GUIDANCE_OPENERS = ("> 如需", "> **可选截止时间**", "> 引用本消息")


def _truncate_preserving_guidance(value: str, max_chars: int) -> str:
    """Truncate a too-long notification without dropping the trailing hint.

    The interaction guidance is appended at the very end of the notification, so
    a naive tail cut removes exactly the operation hint on long emails. Split the
    trailing guidance quote block off, truncate only the body, then re-append it.
    """
    suffix = "\n\n（原文过长，已截断）"
    lines = value.split("\n")
    idx = len(lines)
    while idx > 0 and (lines[idx - 1].lstrip().startswith(">") or not lines[idx - 1].strip()):
        idx -= 1
    tail = [ln for ln in lines[idx:] if ln.strip()]
    if tail and tail[0].lstrip().startswith(_GUIDANCE_OPENERS):
        guidance = "\n".join(tail)
        body = "\n".join(lines[:idx]).rstrip()
        budget = max(0, max_chars - len(guidance) - len(suffix) - 2)
        return (body[:budget].rstrip() + suffix + "\n\n" + guidance).strip()
    return value[: max(0, max_chars - len(suffix))].rstrip() + suffix


def _outbox_prepare(text: str, metadata: dict | None = None) -> dict:
    # Persist before calling adapter.send so success=false/exception can be retried safely.
    text = _sanitize_notification(text)
    text_hash = _outbox_text_hash(text)
    delivery_id = _outbox_delivery_id(_outbox_identity_hash(text, metadata))
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        entries = data.setdefault("entries", {})
        entry = entries.get(delivery_id)
        now = _outbox_now()
        if not isinstance(entry, dict):
            entry = {
                "id": delivery_id,
                "delivery_id": delivery_id,
                "text_hash": text_hash,
                "text": text,
                "status": "pending",
                "attempts": 0,
                "created_at": now,
                "updated_at": now,
                "expires_at": (
                    (_outbox_parse_time(now) or datetime.now().astimezone())
                    + timedelta(seconds=_notification_ttl_seconds(text, metadata))
                ).isoformat(timespec="seconds"),
                "source": "hermes-email-watchdog",
                "metadata": dict(metadata or {}),
                "parts": {},
            }
            entries[delivery_id] = entry
        elif entry.get("status") not in {"accepted", "delivered"}:
            entry["text"] = text
            entry["text_hash"] = text_hash
            entry["status"] = "pending"
            entry["updated_at"] = now
            if metadata:
                entry["metadata"] = dict(metadata)
        _outbox_save(data)
        return dict(entry)



# EMAIL_WATCHDOG_OUTBOX_NONBLOCKING_BACKOFF_V1

def _outbox_retry_delay_seconds(attempts: int) -> int:
    base = max(0, int(OUTBOX_RETRY_BASE_SECONDS))
    cap = max(base, int(OUTBOX_RETRY_MAX_SECONDS))
    if base == 0:
        return 0
    exponent = min(max(int(attempts or 1) - 1, 0), 20)
    return min(cap, base * (2 ** exponent))


def _outbox_parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed.astimezone()


def _outbox_due_at(entry: dict) -> datetime | None:
    explicit = _outbox_parse_time(entry.get("next_attempt_at"))
    if explicit is not None:
        return explicit
    attempts = int(entry.get("attempts") or 0)
    if attempts <= 0:
        return None
    anchor = (
        _outbox_parse_time(entry.get("last_attempt_at"))
        or _outbox_parse_time(entry.get("last_error_at"))
        or _outbox_parse_time(entry.get("updated_at"))
        or _outbox_parse_time(entry.get("created_at"))
    )
    if anchor is None:
        return None
    return anchor + timedelta(seconds=_outbox_retry_delay_seconds(attempts))


def _outbox_is_due(entry: dict, now: datetime | None = None) -> bool:
    if entry.get("status") != "pending" or not entry.get("text"):
        return False
    due_at = _outbox_due_at(entry)
    if due_at is None:
        return True
    current = now or datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return current.astimezone() >= due_at.astimezone()


def _outbox_refresh_terminal_states() -> None:
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        changed = False
        now = datetime.now().astimezone()
        for entry in data.get("entries", {}).values():
            if not isinstance(entry, dict) or entry.get("status") != "pending":
                continue
            expires_at = _outbox_parse_time(entry.get("expires_at"))
            if expires_at is not None and now >= expires_at:
                entry["status"] = "expired"
                entry["expired_at"] = _outbox_now()
                entry["updated_at"] = entry["expired_at"]
                entry.pop("next_attempt_at", None)
                changed = True
            elif int(entry.get("attempts") or 0) >= max(1, OUTBOX_MAX_ATTEMPTS):
                entry["status"] = "dead_letter"
                entry["dead_letter_at"] = _outbox_now()
                entry["updated_at"] = entry["dead_letter_at"]
                entry.pop("next_attempt_at", None)
                changed = True
        if changed:
            _outbox_save(data)


def _outbox_pending_entries(limit: int = 10, due_only: bool = True) -> list[dict]:
    _outbox_refresh_terminal_states()
    data = _outbox_load()
    entries = [
        dict(v) for v in data.get("entries", {}).values()
        if isinstance(v, dict) and v.get("status") == "pending" and v.get("text")
    ]
    entries.sort(key=lambda e: str(e.get("created_at") or ""))
    if due_only:
        entries = [entry for entry in entries if _outbox_is_due(entry)]
    return entries[:limit]


def _outbox_pending_state() -> dict:
    pending = _outbox_pending_entries(limit=100000, due_only=False)
    due = [entry for entry in pending if _outbox_is_due(entry)]
    due_times = [value for value in (_outbox_due_at(entry) for entry in pending) if value is not None]
    return {
        "pending_total": len(pending),
        "pending_due": len(due),
        "pending_deferred": max(0, len(pending) - len(due)),
        "next_due_at": min(due_times).isoformat(timespec="seconds") if due_times else None,
    }

def _outbox_already_settled(entry: dict) -> bool:
    """True when this exact notification is already accepted/delivered; re-sending would be a no-op."""
    try:
        stored = (_outbox_load().get("entries") or {}).get(entry.get("delivery_id") or entry.get("id")) or {}
    except Exception:
        return False
    return str(stored.get("status") or "") in {"accepted", "delivered"}


def _outbox_mark_attempt(entry: dict) -> None:
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        entries = data.setdefault("entries", {})
        item = entries.get(entry.get("delivery_id") or entry.get("id"))
        if not isinstance(item, dict):
            item = dict(entry)
            entries[item.get("delivery_id") or item.get("id")] = item
        item["status"] = "pending"
        item["attempts"] = int(item.get("attempts") or 0) + 1
        item["last_attempt_at"] = _outbox_now()
        item["updated_at"] = item["last_attempt_at"]
        _outbox_save(data)



def _outbox_mark_failed(entry: dict, exc: object) -> None:
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        entries = data.setdefault("entries", {})
        key = entry.get("delivery_id") or entry.get("id")
        item = entries.get(key)
        if not isinstance(item, dict):
            item = dict(entry)
            entries[key] = item
        now = _outbox_now()
        attempts = int(item.get("attempts") or 0)
        delay = _outbox_retry_delay_seconds(attempts)
        now_dt = _outbox_parse_time(now) or datetime.now().astimezone()
        terminal = attempts >= max(1, OUTBOX_MAX_ATTEMPTS)
        item["status"] = "dead_letter" if terminal else "pending"
        item["last_error"] = _safe_error_text(exc)
        item["last_error_at"] = now
        item["retry_delay_seconds"] = delay
        if terminal:
            item["dead_letter_at"] = now
            item.pop("next_attempt_at", None)
        else:
            item["next_attempt_at"] = (now_dt + timedelta(seconds=delay)).isoformat(timespec="seconds")
        item["updated_at"] = now
        _outbox_save(data)


def _outbox_mark_delivered(entry: dict, result: object) -> None:
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        entries = data.setdefault("entries", {})
        key = entry.get("delivery_id") or entry.get("id")
        item = entries.get(key)
        if not isinstance(item, dict):
            item = dict(entry)
            entries[key] = item
        now = _outbox_now()
        message_id = str(getattr(result, "message_id", None) or "")
        queued = message_id.startswith("queued:")
        item["status"] = "accepted" if queued else "delivered"
        item["accepted_at"] = now
        if not queued:
            item["delivered_at"] = now
        item["updated_at"] = now
        item["last_error"] = ""
        item.pop("next_attempt_at", None)
        item.pop("retry_delay_seconds", None)
        if message_id:
            item["message_id_present"] = True
            item["adapter_state"] = "queued" if queued else "sent"
        _outbox_save(data)


def _outbox_part_done(delivery_id: str, part_id: str) -> bool:
    try:
        entry = (_outbox_load().get("entries") or {}).get(delivery_id) or {}
        part = (entry.get("parts") or {}).get(part_id) or {}
        return part.get("status") in {"accepted", "delivered"}
    except Exception:
        return False


def _outbox_mark_part_done(delivery_id: str, part_id: str, result: object) -> None:
    """Persist progress after every acknowledged physical part."""
    with _state_file_lock(OUTBOX_FILE):
        data = _outbox_load()
        entry = (data.get("entries") or {}).get(delivery_id)
        if not isinstance(entry, dict):
            return
        now = _outbox_now()
        message_id = str(getattr(result, "message_id", None) or "")
        queued = message_id.startswith("queued:")
        parts = entry.setdefault("parts", {})
        parts[part_id] = {
            "status": "accepted" if queued else "delivered",
            "updated_at": now,
            "message_id_present": bool(message_id),
            "adapter_state": "queued" if queued else "sent",
        }
        if message_id:
            parts[part_id]["adapter_message_id"] = message_id
        entry["updated_at"] = now
        _outbox_save(data)


async def _flush_outbox(limit: int = 3) -> dict:
    summary = {
        "attempted": 0,
        "sent": 0,
        "failed": 0,
        "errors": [],
    }
    for entry in _outbox_pending_entries(limit=limit, due_only=True):
        summary["attempted"] += 1
        _outbox_mark_attempt(entry)
        try:
            result = await _send_weixin(
                entry.get("text", ""), delivery_id=entry.get("delivery_id") or entry.get("id")
            )
        except Exception as exc:
            _outbox_mark_failed(entry, exc)
            summary["failed"] += 1
            summary["errors"].append({
                "delivery_id": entry.get("delivery_id") or entry.get("id"),
                "error": _safe_error_text(exc),
            })
            logger.warning(
                "Hermes Email Watchdog: pending outbox delivery deferred delivery_id=%s error=%s",
                entry.get("delivery_id") or entry.get("id"),
                _safe_error_text(exc),
            )
            continue
        _outbox_mark_delivered(entry, result)
        summary["sent"] += 1
        logger.warning(
            "Hermes Email Watchdog: pending outbox delivered delivery_id=%s chars=%s",
            entry.get("delivery_id") or entry.get("id"),
            len(entry.get("text") or ""),
        )
    summary.update(_outbox_pending_state())
    return summary

_WAKE_EVENT = None


def _wake_scan():
    event = _WAKE_EVENT
    if event is not None:
        event.set()


def _build_watchers(loop):
    watchers = []
    try:
        import sys
        scripts = str(SKILL_DIR / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import email_idle_watch
    except Exception as exc:
        logger.warning("Hermes Email Watchdog: idle watcher unavailable: %r", exc)
        return watchers
    try:
        raw = Path(CONFIG_PATH).read_text(encoding="utf-8") if Path(CONFIG_PATH).is_file() else "{}"
        config = json.loads(raw)
    except Exception:
        return watchers
    for account in (config.get("accounts") or []):
        try:
            watcher = email_idle_watch.watcher_from_account(
                account, wake=lambda: loop.call_soon_threadsafe(_wake_scan)
            )
        except Exception as exc:
            logger.warning("Hermes Email Watchdog: idle watcher build failed: %r", exc)
            continue
        if watcher is not None:
            watcher.start()
            watchers.append(watcher)
            logger.warning("Hermes Email Watchdog: idle watcher started for %s", account.get("label"))
    return watchers


async def _loop():
    global _WAKE_EVENT
    _WAKE_EVENT = asyncio.Event()
    startup_delay = int(os.getenv("HERMES_EMAIL_WATCHDOG_STARTUP_DELAY_SECONDS", "15") or "15")
    await asyncio.sleep(max(0, startup_delay))

    try:
        _build_watchers(asyncio.get_running_loop())
    except Exception as exc:
        logger.warning("Hermes Email Watchdog: watcher startup failed: %r", exc)

    while _enabled():
        started = time.time()
        try:
            await _run_once()
        except Exception as exc:
            logger.exception("Hermes Email Watchdog: run_once failed")
            _write_status({
                "state": "error",
                "last_error_at": _now(),
                "last_error": f"{type(exc).__name__}: {str(exc)[:800]}",
                "traceback_tail": traceback.format_exc()[-1600:],
            })

        elapsed = time.time() - started
        logger.warning("Hermes Email Watchdog: scan finished duration=%.1fs", elapsed)
        wait_seconds = max(5, _interval_seconds() - int(elapsed))
        event = _WAKE_EVENT
        if event is not None:
            try:
                await asyncio.wait_for(event.wait(), timeout=wait_seconds)
                event.clear()
                logger.warning("Hermes Email Watchdog: woken early by imap watcher")
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(wait_seconds)

    _write_status({"state": "disabled", "disabled_at": _now()})
    logger.warning("Hermes Email Watchdog: disabled; loop exited")



def _prepare_spool(path):
    """Clear the spool and return the offset to start reading at."""
    """A failed clear used to be swallowed, after which the drain started at"""
    """zero and delivered every notification the spool had ever accumulated."""
    try:
        path.write_text("", encoding="utf-8")
    except Exception as exc:
        logger.warning(
            "Hermes Email Watchdog: could not clear the notification spool (%r); "
            "starting after existing history instead of replaying it", exc,
        )
    try:
        leftover = path.stat().st_size
    except Exception:
        leftover = 0
    if leftover:
        logger.warning(
            "Hermes Email Watchdog: spool still holds %s bytes; skipping them", leftover,
        )
    return leftover


async def _drain_spool(path, state):
    """Send notifications that the scan has already produced.

    Returns the number of records handled in this pass. Delivery is idempotent:
    the outbox identity hash is the same one the end-of-scan path uses, so a
    record drained here is skipped there.
    """
    try:
        if not path.exists():
            return 0
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            fh.seek(state.get('offset') or 0)
            chunk = fh.read()
            state['offset'] = fh.tell()
    except Exception:
        return 0
    handled = 0
    for line in (chunk or '').splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        text = str(record.get('text') or '')
        metadata = record.get('metadata') if isinstance(record.get('metadata'), dict) else {}
        if not text:
            continue
        try:
            entry = _outbox_prepare(text, metadata)
            if _outbox_already_settled(entry):
                continue
            _outbox_mark_attempt(entry)
            result = await _send_weixin(text, delivery_id=entry['delivery_id'], attribution=metadata)
        except Exception as exc:
            try:
                _outbox_mark_failed(entry, exc)
            except Exception:
                pass
            state['failed'] = (state.get('failed') or 0) + 1
            continue
        _outbox_mark_delivered(entry, result)
        state['sent'] = (state.get('sent') or 0) + 1
        handled += 1
        logger.warning(
            "Hermes Email Watchdog: incremental delivery chars=%s delivery_id=%s",
            len(text), entry['delivery_id'],
        )
    return handled


def _enqueue_agently_keepalive_alerts(alerts: object) -> list[str]:
    """Queue keepalive failure alerts through the normal durable outbox."""
    queued = []
    for alert in alerts or []:  # type: ignore[union-attr]
        if not isinstance(alert, dict):
            continue
        text = str(alert.get("text") or "").strip()
        if not text:
            continue
        metadata = alert.get("metadata") if isinstance(alert.get("metadata"), dict) else {}
        try:
            entry = _outbox_prepare(text, metadata)
        except Exception as exc:
            logger.warning("Hermes Email Watchdog: could not queue agently keepalive alert: %r", exc)
            continue
        queued.append(str(entry.get("delivery_id") or entry.get("id") or ""))
    return queued


async def _agently_keepalive_step() -> dict:
    """Run the due Agently credential refresh and queue any edge alerts."""
    try:
        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        import email_agently_keepalive

        result = await asyncio.to_thread(email_agently_keepalive.tick)
    except Exception as exc:
        logger.warning("Hermes Email Watchdog: agently keepalive tick failed: %r", exc)
        return {}
    if not isinstance(result, dict):
        return {}
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    alerts = result.get("alerts") if isinstance(result.get("alerts"), list) else []
    if alerts:
        queued = _enqueue_agently_keepalive_alerts(alerts)
        logger.warning(
            "Hermes Email Watchdog: agently keepalive queued alerts=%s",
            queued,
        )
    if result.get("ran"):
        logger.warning(
            "Hermes Email Watchdog: agently keepalive refreshed workspaces=%s result=%s",
            list(summary.get("stores") or {}),
            summary.get("last_result"),
        )
    return summary


async def _run_once():
    if _once_lock.locked():
        logger.warning("Hermes Email Watchdog: previous run still active; skip overlap")
        return

    async with _once_lock:
        keepalive_summary = await _agently_keepalive_step()
        flush = await _flush_outbox()
        if flush.get("sent"):
            logger.warning("Hermes Email Watchdog: flushed pending outbox count=%s", flush.get("sent"))
        if flush.get("failed"):
            logger.warning(
                "Hermes Email Watchdog: pending outbox failures deferred count=%s; mailbox polling continues",
                flush.get("failed"),
            )

        seen_snapshot = _read_seen_snapshot()
        spool_path = STATE_ROOT / 'notify-spool.jsonl'
        os.environ['EMAIL_WATCHDOG_NOTIFY_SPOOL'] = str(spool_path)
        drain_state = {'offset': _prepare_spool(spool_path), 'sent': 0, 'failed': 0}

        async def _drain_until_done():
            while True:
                await _drain_spool(spool_path, drain_state)
                if scan_task.done():
                    break
                await asyncio.sleep(0.5)

        scan_task = asyncio.create_task(asyncio.to_thread(_call_watchdog))
        await asyncio.gather(scan_task, _drain_until_done())
        await _drain_spool(spool_path, drain_state)
        # The cycle is complete; leaving records behind would replay them after a restart.
        try:
            spool_path.write_text('', encoding='utf-8')
        except Exception:
            logger.warning('Hermes Email Watchdog: could not clear the notification spool after the scan')
        output = scan_task.result()
        status = {
            "state": "running",
            "last_run_at": _now(),
            "last_output_chars": len(output or ""),
            "interval_seconds": _interval_seconds(),
            "outbox_file": str(OUTBOX_FILE),
            "outbox_flush": flush,
            "agently_keepalive": keepalive_summary,
        }
        delivery_error = ""

        if output:
            try:
                items = list(_LAST_WATCHDOG_ITEMS) or [(output, dict(_LAST_WATCHDOG_METADATA))]
                entries = [_outbox_prepare(text, metadata) for text, metadata in items if text]
            except Exception:
                _restore_seen_snapshot(seen_snapshot)
                raise
            sent_chars = 0
            for entry in entries:
                if _outbox_already_settled(entry):
                    status["last_delivery_id"] = entry["delivery_id"]
                    continue
                try:
                    _outbox_mark_attempt(entry)
                    result = await _send_weixin(
                        entry["text"], delivery_id=entry["delivery_id"],
                        attribution=entry.get("metadata") or {},
                    )
                except Exception as exc:
                    # Every physical notification is already durable before the first send.
                    _outbox_mark_failed(entry, exc)
                    delivery_error = _safe_error_text(exc)
                    status["state"] = "degraded"
                    status["last_delivery_id"] = entry["delivery_id"]
                    status["last_delivery_pending_at"] = _now()
                    status["last_delivery_error"] = delivery_error
                else:
                    _outbox_mark_delivered(entry, result)
                    sent_chars += len(entry.get("text") or "")
                    status["last_sent_at"] = _now()
                    status["last_sent_chars"] = sent_chars
                    status["last_delivery_id"] = entry["delivery_id"]
                    status["last_delivery_error"] = ""

        pending_state = _outbox_pending_state()
        status.update(pending_state)
        status["last_ok_at"] = _now()
        if flush.get("failed") or delivery_error:
            status["state"] = "degraded"
            status["last_error"] = delivery_error or (flush.get("errors") or [{}])[0].get("error", "outbox delivery deferred")
        else:
            status["last_error"] = ""
        _write_status(status)

def _call_watchdog() -> str:
    global _LAST_WATCHDOG_METADATA, _LAST_WATCHDOG_ITEMS
    # EMAIL_WATCHDOG_RELOAD_MODULES_EACH_RUN_V1
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    os.environ["EMAIL_WATCHDOG_CONFIG"] = CONFIG_PATH

    import email_config
    import email_watch

    email_config.reset_cache()
    importlib.reload(email_config)
    email_config.reset_cache()
    email_watch = importlib.reload(email_watch)

    result = email_watch.main()
    getter = getattr(email_watch, "get_last_output_metadata", None)
    try:
        metadata = getter() if callable(getter) else {}
    except Exception:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    model_generated = bool(metadata.get("model_generated"))
    model_name = str(metadata.get("model_name") or "hermes").strip() or "hermes"
    _LAST_WATCHDOG_METADATA = {
        "model_name": model_name if model_generated else "hermes",
        "model_generated": model_generated,
        "attachments": list(metadata.get("attachments") or [])[:12],
        "mail_actions": list(metadata.get("mail_actions") or [])[:20],
    }
    notifications = [str(item) for item in (metadata.get("notifications") or []) if str(item).strip()]
    actions = [item for item in (metadata.get("mail_actions") or []) if isinstance(item, dict)]
    unused = list(actions)
    items = []
    for notification in notifications:
        match = next((item for item in unused if str(item.get("notification_text") or "") == notification), None)
        if match is not None:
            unused.remove(match)
            item_metadata = {
                "model_name": str(match.get("model_name") or "hermes"),
                "model_generated": bool(match.get("model_generated")),
                "attachments": list(match.get("attachments") or [])[:12],
                "mail_actions": [match],
            }
        else:
            item_metadata = {
                "model_name": "hermes", "model_generated": False,
                "attachments": [], "mail_actions": [],
            }
        items.append((notification, item_metadata))
    _LAST_WATCHDOG_ITEMS = items
    return result or ""
def _runner_ref():
    try:
        from gateway.run import _gateway_runner_ref
        return _gateway_runner_ref()
    except Exception:
        logger.exception("Hermes Email Watchdog: failed to resolve gateway runner")
        return None


async def _send_channel(
    text: str, delivery_id: str | None = None, attribution: dict | None = None
):
    text = _sanitize_notification(text)
    target = _delivery_target()
    platform = str(target.get("platform") or "").strip().lower()
    chat_id = str(target.get("chat_id") or "").strip()
    if not chat_id:
        legacy_chat = str(_chat_id() or "").strip()
        if legacy_chat:
            platform, chat_id = "weixin", legacy_chat
    if not platform or not chat_id:
        raise RuntimeError("configured Hermes delivery target is empty")

    runner = _runner_ref()
    if runner is None:
        raise RuntimeError("gateway runner unavailable")

    delivery_id = delivery_id or _outbox_delivery_id(_outbox_text_hash(text or ""))

    if not isinstance(attribution, dict):
        attribution = {}
        try:
            with _state_file_lock(OUTBOX_FILE):
                data = _outbox_load()
                stored = (data.get("entries") or {}).get(delivery_id)
                if isinstance(stored, dict) and isinstance(stored.get("metadata"), dict):
                    attribution = dict(stored.get("metadata") or {})
        except Exception:
            attribution = {}
    model_generated = bool(attribution.get("model_generated"))
    model_name = str(attribution.get("model_name") or "hermes").strip() or "hermes"
    if not model_generated:
        model_name = "hermes"

    adapters = getattr(runner, "adapters", {}) or {}
    for key, adapter in adapters.items():
        key_value = getattr(key, "value", key)
        if str(key_value).strip().lower() == platform:
            transport_metadata = {
                "is_system": not model_generated,
                "model_name": model_name,
                "model": model_name,
                "resolved_model": model_name,
                "routed_model": model_name,
                "source": "hermes-email-watchdog",
                "_delivery_source": "hermes-email-watchdog",
                "_delivery_id": delivery_id,
                "_delivery_ttl_seconds": _notification_ttl_seconds(text, attribution),
            }
            result = SimpleNamespace(success=True, message_id=f"dedup:{delivery_id}", error="")
            if not _outbox_part_done(delivery_id, "text"):
                result = await adapter.send(
                    chat_id,
                    text,
                    metadata=transport_metadata,
                )
                if not getattr(result, "success", False):
                    error = getattr(result, "error", "") or "adapter.send returned success=false"
                    raise RuntimeError(f"{platform} delivery not acknowledged: {str(error)[:800]}")
                _outbox_mark_part_done(delivery_id, "text", result)
            forwarded = 0
            for index, attachment in enumerate(_safe_forward_attachments(attribution), start=1):
                path = attachment["local_path"]
                suffix = Path(path).suffix.lower()
                part_metadata = dict(transport_metadata)
                part_id = (
                    f"{delivery_id}-attachment-{index}-"
                    f"{hashlib.sha256(path.encode('utf-8', errors='replace')).hexdigest()[:12]}"
                )
                part_metadata["_delivery_id"] = part_id
                if _outbox_part_done(delivery_id, part_id):
                    continue
                if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                    sender = getattr(adapter, "send_image_file", None)
                    if not callable(sender):
                        raise RuntimeError(f"{platform} adapter does not support image forwarding")
                    file_result = await sender(
                        chat_id, path, caption=None, metadata=part_metadata
                    )
                else:
                    sender = getattr(adapter, "send_document", None)
                    if not callable(sender):
                        raise RuntimeError(f"{platform} adapter does not support document forwarding")
                    file_result = await sender(
                        chat_id, path, caption=None,
                        file_name=attachment.get("filename") or Path(path).name,
                        metadata=part_metadata,
                    )
                if not getattr(file_result, "success", False):
                    error = getattr(file_result, "error", "") or "attachment send returned success=false"
                    raise RuntimeError(f"{platform} attachment delivery not acknowledged: {str(error)[:800]}")
                _outbox_mark_part_done(delivery_id, part_id, file_result)
                forwarded += 1
                result = file_result
            logger.warning(
                "Hermes Email Watchdog: sent notification chars=%s attachments=%s delivery_id=%s message_id_present=%s",
                len(text or ""), forwarded, delivery_id,
                bool(getattr(result, "message_id", None)),
            )
            return result

    raise RuntimeError(f"{platform} adapter unavailable")


async def _send_weixin(
    text: str, delivery_id: str | None = None, attribution: dict | None = None
):
    """Compatibility alias; delivery is now platform-neutral."""
    return await _send_channel(text, delivery_id, attribution)


def _safe_forward_attachments(metadata: dict | None) -> list[dict]:
    """Validate persisted attachment paths again at the transport boundary."""
    metadata = metadata if isinstance(metadata, dict) else {}
    raw_items = metadata.get("attachments") or []
    try:
        root = HERMES_HOME.resolve(strict=True)
    except Exception:
        root = HERMES_HOME.resolve()
    try:
        max_bytes = int(os.getenv("HERMES_EMAIL_WATCHDOG_ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024)))
    except Exception:
        max_bytes = 25 * 1024 * 1024
    max_bytes = max(1 * 1024 * 1024, min(max_bytes, 100 * 1024 * 1024))
    safe_suffixes = {
        ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt", ".csv",
        ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".7z", ".ofd",
    }
    result = []
    seen = set()
    for item in raw_items[:12]:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("local_path") or "").strip()
        if not raw_path:
            continue
        try:
            path = Path(raw_path).expanduser().resolve(strict=True)
            path.relative_to(root)
            stat = path.stat()
        except Exception:
            continue
        if not path.is_file() or path.is_symlink() or stat.st_size <= 0 or stat.st_size > max_bytes:
            continue
        if path.suffix.lower() not in safe_suffixes or str(path) in seen:
            continue
        seen.add(str(path))
        result.append({
            "local_path": str(path),
            "filename": str(item.get("filename") or path.name)[:240],
            "size_bytes": int(stat.st_size),
        })
    return result
