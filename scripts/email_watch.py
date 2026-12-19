#!/usr/bin/env python3
"""
Email Watchdog v2 — multi-account monitoring with 15+ classification categories,
attachment downloading, sleep-time suppression, and WeChat push.

Runs as no_agent cron job. Zero tokens when idle. Silent during sleep hours.
"""

import hashlib
import json
import ntpath
import os
import re
import subprocess
import shutil
import sys
import time
import importlib
from html import unescape
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, time as dtime
from pathlib import Path
import tempfile

# ── New v3 modules ──
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
try:
    import email_config
    import email_store
    import email_trust
    import email_risk
    import email_delivery
    import email_identity
    import email_llm
    # EMAIL_WATCHDOG_DEPENDENCY_RELOAD_LEARNING_SHADOW_V1
    email_delivery = importlib.reload(email_delivery)
    email_llm = importlib.reload(email_llm)
    HAS_V3 = True
except ImportError as e:
    HAS_V3 = False

# ── Shadow learning integration ─────────────────────────────
try:
    import email_learning
    HAS_LEARNING = True
except ImportError:
    HAS_LEARNING = False

# ── Contact & thread integration ──
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
try:
    import email_contacts
    import email_thread_tracker
    HAS_MODULES = True
except ImportError:
    HAS_MODULES = False

try:
    import email_imap_session
    HAS_IMAP_SESSION = True
except Exception:
    email_imap_session = None
    HAS_IMAP_SESSION = False

# ── Configuration ───────────────────────────────────────────────

if HAS_V3:
    _WATCHDOG_SETTINGS = email_config.get_watchdog_settings()
    SEEN_FILE = email_config.get_path("seen")
    LOOKBACK = int(_WATCHDOG_SETTINGS.get("lookback", 5))
    SLEEP_START = int(_WATCHDOG_SETTINGS.get("sleep_start", 0))
    SLEEP_END = int(_WATCHDOG_SETTINGS.get("sleep_end", 6))
    ACCOUNTS = email_config.get_accounts(True)
    SEEN_MAX_ENTRIES = int(_WATCHDOG_SETTINGS.get("seen_max_entries", 5000))
else:
    SEEN_FILE = os.path.expanduser("~/.hermes/email_watch_seen.json")
    LOOKBACK = 5
    SLEEP_START = 0
    SLEEP_END = 6
    ACCOUNTS = []
    SEEN_MAX_ENTRIES = 5000


# Structured attribution for the final notification bytes. This is consumed by
# the Email Watchdog hook; it never changes mailbox state or transport routing.
_LAST_OUTPUT_MODELS = set()
_LAST_OUTPUT_ATTACHMENTS = []
_LAST_OUTPUT_ACTIONS = []
_LAST_OUTPUT_NOTIFICATIONS = []

def _reset_output_metadata():
    _LAST_OUTPUT_MODELS.clear()
    _LAST_OUTPUT_ATTACHMENTS.clear()
    _LAST_OUTPUT_ACTIONS.clear()
    _LAST_OUTPUT_NOTIFICATIONS.clear()

def _spool_alert(notification_text, metadata):
    """Append one notification to the incremental spool consumed by the hook.

    The hook drains this file while the scan is still running, so each email is
    delivered as soon as its analysis finishes instead of at the end of the
    whole batch. The spool is best-effort: a write failure must never block
    mailbox processing (the end-of-scan path still carries the notification).
    """
    import json as _json
    path = str(os.environ.get("EMAIL_WATCHDOG_NOTIFY_SPOOL") or "").strip()
    if not path or not notification_text:
        return
    try:
        payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "text": str(notification_text), "metadata": metadata or {}}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + chr(10))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            import logging
            logging.getLogger(__name__).warning(
                "Hermes Email Watchdog: spooled notification chars=%s", len(str(notification_text))
            )
        except Exception:
            pass
    except Exception as exc:
        try:
            import logging
            logging.getLogger(__name__).warning(
                "Hermes Email Watchdog: spool write failed: %r", exc
            )
        except Exception:
            pass


def _record_output_model(model):
    value = str(model or "").strip()
    if value and value.lower() != "hermes":
        _LAST_OUTPUT_MODELS.add(value)

def _record_output_attachments(items):
    if HAS_V3 and not email_config.get_delivery_settings().get(
        "forward_attachments",
        email_config.get_delivery_settings().get("forward_attachments_to_weixin", True),
    ):
        return
    for item in items or []:
        if not isinstance(item, dict) or not item.get("send_to_weixin"):
            continue
        path = str(item.get("local_path") or "").strip()
        if not path or not os.path.isfile(path):
            continue
        record = {
            "filename": str(item.get("filename") or os.path.basename(path))[:240],
            "local_path": path,
            "size_bytes": int(item.get("size_bytes") or os.path.getsize(path)),
            "download_status": str(item.get("download_status") or "downloaded")[:40],
        }
        if all(existing.get("local_path") != path for existing in _LAST_OUTPUT_ATTACHMENTS):
            _LAST_OUTPUT_ATTACHMENTS.append(record)

def get_last_output_metadata():
    if not _LAST_OUTPUT_MODELS:
        result = {"model_name": "hermes", "model_generated": False}
    elif len(_LAST_OUTPUT_MODELS) == 1:
        result = {"model_name": next(iter(_LAST_OUTPUT_MODELS)), "model_generated": True}
    else:
        result = {"model_name": "mixed-model", "model_generated": True}
    result["attachments"] = list(_LAST_OUTPUT_ATTACHMENTS)
    result["mail_actions"] = list(_LAST_OUTPUT_ACTIONS)
    result["notifications"] = list(_LAST_OUTPUT_NOTIFICATIONS)
    return result


def _record_output_action(email, account, analysis, delivery, notification_text):
    if not notification_text:
        return
    deadline_items = []
    for item in (delivery or {}).get("schedule") or []:
        if isinstance(item, dict) and item.get("deadline"):
            deadline_items.append(dict(item))
    semantic = (delivery or {}).get("semantic") if isinstance((delivery or {}).get("semantic"), dict) else {}
    risk = semantic.get("risk") if isinstance(semantic.get("risk"), dict) else {}
    decision = semantic.get("decision") if isinstance(semantic.get("decision"), dict) else {}
    classification = decision.get("classification") if isinstance(decision.get("classification"), dict) else {}
    editorial = (delivery or {}).get("editorial") if isinstance((delivery or {}).get("editorial"), dict) else {}
    semantic_model = semantic.get("model") if isinstance(semantic, dict) else ""
    model_name = str(editorial.get("model") if editorial.get("ok") else semantic_model or "hermes").strip() or "hermes"
    action_attachments = []
    for item in (delivery or {}).get("attachments") or []:
        if not isinstance(item, dict) or not item.get("send_to_weixin"):
            continue
        path = str(item.get("local_path") or "").strip()
        if path and os.path.isfile(path):
            action_attachments.append({
                "filename": str(item.get("filename") or os.path.basename(path))[:240],
                "local_path": path,
                "size_bytes": int(item.get("size_bytes") or os.path.getsize(path)),
                "download_status": str(item.get("download_status") or "downloaded")[:40],
            })
    _hconfig = str((account or {}).get("himalaya_config") or (account or {}).get("config") or "")
    _halias = str((account or {}).get("himalaya_account") or "").strip()
    if not _halias and _hconfig:
        try:
            _halias = email_config._himalaya_aliases(_hconfig)[1]
        except Exception:
            _halias = ""
    _LAST_OUTPUT_ACTIONS.append({
        "notification_text": str(notification_text),
        "message_id": str((email or {}).get("id") or (email or {}).get("msg_id") or ""),
        "uid": str((email or {}).get("uid") or ""),
        "account": str((email or {}).get("account") or (account or {}).get("id") or ""),
        "account_type": str((account or {}).get("type") or ""),
        "himalaya_config": _hconfig,
        "himalaya_account": _halias,
        "from_addr": str((email or {}).get("from_addr") or (email or {}).get("from_email") or ""),
        "from_name": str((email or {}).get("from_name") or ""),
        "subject": str((email or {}).get("subject") or ""),
        "risk_label": str(risk.get("level") or ""),
        "category": str(classification.get("category") or (email or {}).get("rule_category") or ""),
        "deadlines": deadline_items,
        "attachments": action_attachments,
        "model_name": model_name,
        "model_generated": model_name.lower() != "hermes",
    })


# ── Email Content Cache ──────────────────────────────────────

CACHE_DIR = email_config.get_path("cache_dir") if HAS_V3 else os.path.expanduser("~/.hermes/email_cache")
MAX_CACHED = int(_WATCHDOG_SETTINGS.get("max_cached", 200)) if HAS_V3 else 200

def _cache_full_email(acct_name, msg_id, subject, from_addr, from_name, body, has_attachments,
                      attachments=None, links=None, date_sent="", date_received="", date_seen=""):
    """Save full email body to disk for later retrieval via WeChat commands."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        cache_file = os.path.join(CACHE_DIR, f"{msg_id}.json")
        data = {
            "account": acct_name, "msg_id": msg_id,
            "subject": subject, "from_addr": from_addr, "from_name": from_name,
            "body": body, "has_attachments": has_attachments,
            "attachments": list(attachments or [])[:40],
            "links": list(links or [])[:40],
            "date_sent": date_sent,
            "date_received": date_received,
            "date_seen": date_seen,
            "cached_at": datetime.now().isoformat(),
        }
        with open(cache_file, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        # Cleanup old cache
        files = sorted(Path(CACHE_DIR).glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[MAX_CACHED:]:
            old.unlink()
    except:
        pass


def _is_trusted_sender(from_addr):
    """Check if sender is trusted for auto-download of attachments."""
    trusted_domains = ["ustc.edu.cn", "mail.ustc.edu.cn", "edu.cn",
                       "agent.qq.com", "accounts.google.com", "google.com"]
    if any(from_addr.lower().endswith(d) for d in trusted_domains):
        return True
    try:
        import email_contacts as _ec
        contacts = _ec.load_contacts()
        if from_addr.lower() in contacts.get("contacts", {}):
            return True
    except:
        pass
    return False


def _extract_calendar_hints(subject, body):
    """Extract date/deadline hints from email for inline display."""
    text = f"{subject} {body[:1000]}"
    hints = []
    for pat in [r'(\d{1,2})月(\d{1,2})[日号]', r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})']:
        m = re.search(pat, text)
        if m:
            ctx = text[max(0,m.start()-20):m.end()+30].strip()[:70]
            if re.search(r'截止|deadline|请于.*前|之前|due|before', text[max(0,m.start()-40):m.end()]):
                hints.append(f"⏰ 截止: {m.group(0)}")
            elif re.search(r'时间|date|召开|举行', text[max(0,m.start()-40):m.end()]):
                hints.append(f"📅 时间: {m.group(0)}")
            break
    return "\n".join(hints) if hints else ""

def run(cmd, timeout=30, cwd=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return r.stdout.strip(), r.returncode
    except subprocess.TimeoutExpired:
        return "", 124
    except FileNotFoundError:
        return "", 127


# EMAIL_WATCHDOG_HIMALAYA_FAILURE_CLASSIFICATION_V1
# Transport / server-side-cap / timeout signatures. A different CLI spelling of
# the same himalaya command cannot resolve these, and retrying only opens more
# IMAP sessions against Gmail's per-account concurrent-connection cap.
_TRANSIENT_FAILURE_MARKERS = (
    "too many simultaneous connections",
    "simultaneous connection",
    "code: some(alert)",
    "connection refused",
    "os error 111",
    "cannot connect to tcp stream",
    "cannot connect to tls stream",
    "cannot connect to imap server",
    "cannot connect to smtp server",
    "tls handshake eof",
    "handshake eof",
    "peer closed connection",
    "close_notify",
    "stream error",
    "connection reset",
    "broken pipe",
    "network is unreachable",
    "network unreachable",
    "temporary failure in name resolution",
    "timed out",
    "timeout",
    "try again later",
    "service unavailable",
    "eof",
)

# CLI / config / account / wizard signatures. These MAY succeed under a different
# variant spelling (long-form flag, with/without -a account), so callers fall back.
_CONFIG_FAILURE_MARKERS = (
    "cannot prompt",
    "not a tty",
    "input device is not a tty",
    "unexpected argument",
    "unrecognized",
    "unknown argument",
    "unknown flag",
    "invalid value",
    "invalid argument",
    "account not found",
    "no account",
    "missing account",
    "cannot parse",
    "parse error",
    "invalid toml",
    "configuration error",
    "no such file or directory",
    "config",
)


def _classify_himalaya_failure(rc, stdout="", stderr=""):
    """Classify a himalaya failure as ``transient`` / ``config`` / ``unknown``.

    ``transient`` (transport / connection-cap / timeout / TLS-stream): retrying a
    different CLI spelling cannot help and only opens more IMAP sessions, so
    callers MUST fail fast without trying fallback variants. ``config`` (CLI arg /
    account / wizard / TTY / parse): a different variant may succeed, so callers
    may fall back. ``unknown``: treated as non-retryable-by-variant (fail fast) to
    avoid burning connections on an unrecognised error.
    """
    if rc == 124:
        return "transient"
    blob = ("%s\n%s" % (stdout or "", stderr or "")).lower()
    if not blob.strip():
        return "unknown"
    for marker in _TRANSIENT_FAILURE_MARKERS:
        if marker in blob:
            return "transient"
    for marker in _CONFIG_FAILURE_MARKERS:
        if marker in blob:
            return "config"
    return "unknown"


# EMAIL_WATCHDOG_HIMALAYA_CONNECTION_CAP_V1
# Gmail's per-account concurrent IMAP session cap. These markers are a SUBSET of
# the transient markers, but must be singled out: a cap failure must NEVER be
# retried (a retry opens yet another session and deepens the cap), whereas other
# transient blips (TLS handshake eof, stream error, connection reset, timeout) are
# worth one bounded retry.
_CAP_FAILURE_MARKERS = (
    "too many simultaneous connections",
    "simultaneous connection",
    "code: some(alert)",
)


def _is_cap_failure(rc, stdout="", stderr=""):
    """True when the failure is the IMAP server's concurrent-connection cap.

    ``rc == 124`` (our own timeout) is never a cap: a slow-but-alive server is a
    transient blip worth one retry, while a cap needs back-off, not another
    session.
    """
    if rc == 124:
        return False
    blob = ("%s\n%s" % (stdout or "", stderr or "")).lower()
    return any(marker in blob for marker in _CAP_FAILURE_MARKERS)


# EMAIL_WATCHDOG_HIMALAYA_GRACEFUL_TIMEOUT_V1
def _run_himalaya_subprocess(cmd, timeout, cwd):
    _charge_himalaya_login()
    """Run himalaya, letting it close the IMAP session cleanly on timeout.

    The default subprocess timeout helper SIGKILLs immediately, so himalaya never sends
    IMAP LOGOUT and Gmail may keep the half-open session counted against the
    per-account concurrent-connection cap (a zombie session). Send SIGTERM first,
    wait a short grace period for a clean logout, then SIGKILL only if it is still
    alive. Returns ``(returncode, stdout, stderr, timed_out)``.
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, cwd=cwd,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        stdout, stderr = proc.communicate(timeout=5)
        return proc.returncode, stdout or "", stderr or "", True
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        stdout, stderr = proc.communicate(timeout=5)
    except Exception:
        stdout, stderr = "", ""
    rc = proc.returncode if proc.returncode is not None else 124
    return rc, stdout or "", stderr or "", True


def load_json(path):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}

def save_json(path, data):
    """Write atomically: a truncated state file used to crash every account."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def load_seen():
    try:
        data = load_json(SEEN_FILE)
    except Exception:
        # A corrupt file must not take every account down; start fresh and say so.
        try:
            import logging
            logging.getLogger(__name__).warning(
                """seen state unreadable at %s; starting with an empty set""", SEEN_FILE,
            )
        except Exception:
            pass
        return {}
    return data if isinstance(data, dict) else {}

def save_seen(data):
    """Persist seen IDs with bounded retention to avoid unbounded JSON growth."""
    if isinstance(data, dict) and len(data) > SEEN_MAX_ENTRIES:
        data = dict(list(data.items())[-SEEN_MAX_ENTRIES:])
    save_json(SEEN_FILE, data)



def is_sleep_time(now=None):
    # EMAIL_WATCHDOG_SLEEP_SEMANTICS_V2
    try:
        start = int(SLEEP_START or 0) % 24
        end = int(SLEEP_END or 0) % 24
    except Exception:
        return False

    # Equal start/end means the quiet window is disabled, not all-day quiet.
    if start == end:
        return False

    if now is None:
        now = datetime.now()

    try:
        hour = int(getattr(now, "hour")) % 24
    except Exception:
        return False

    if start < end:
        return start <= hour < end

    # Cross-midnight window, e.g. 22 -> 6.
    return hour >= start or hour < end

def _json_loads_flexible(text):
    """Parse normal JSON, double-encoded JSON, or JSONL-ish Himalaya output."""
    raw = (text or "").strip()
    if not raw:
        return None
    for candidate in (raw, raw.replace("\\n", "\n")):
        try:
            data = json.loads(candidate)
            if isinstance(data, str):
                try:
                    return json.loads(data)
                except Exception:
                    return data
            return data
        except json.JSONDecodeError:
            pass
    items = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return items or None


def _unwrap_himalaya_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("envelopes", "messages", "items", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = _unwrap_himalaya_list(value)
                if nested:
                    return nested
    return []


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


def _account_qualified_args(args, account):
    """Insert ``-a <account>`` after the leading subcommand words.

    ``-a/--account`` is a per-subcommand option in Himalaya (not global), so it
    must follow the subcommand tokens. We place it immediately before the first
    option token (``-*``), or append it when there are none.
    """
    args = list(args)
    account = str(account or "").strip()
    if not account:
        return args
    insert_at = len(args)
    for idx, token in enumerate(args):
        if isinstance(token, str) and token.startswith("-"):
            insert_at = idx
            break
    return args[:insert_at] + ["-a", account] + args[insert_at:]


def _himalaya_cmd_variants(config_path, args, account=None):
    cfg = os.path.expanduser(config_path or "")
    base = _himalaya_binary()
    variants = []
    qualified = _account_qualified_args(args, account)
    if cfg:
        config_argument, _ = _himalaya_config_context(cfg)
        if qualified != list(args):
            variants.append([base, "-c", config_argument] + qualified)
            variants.append([base, "--config", config_argument] + qualified)
        variants.append([base, "-c", config_argument] + list(args))
        variants.append([base, "--config", config_argument] + list(args))
    else:
        # Only invoke himalaya bare when NO config path is known. With a known
        # config, a bare call would either select a different default account
        # (cross-account leak) or — when no default config.toml exists — drop
        # himalaya into its interactive config wizard, which on a TTY-less daemon
        # fails as "cannot prompt boolean / The input device is not a TTY" and
        # masks the real per-account error behind a confusing fallback message.
        if qualified != list(args):
            variants.append([base] + qualified)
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



# EMAIL_WATCHDOG_HIMALAYA_ERROR_PROPAGATION_V1
class HimalayaCommandError(RuntimeError):
    """Raised when Himalaya fails instead of silently treating the mailbox as empty."""
    def __init__(self, cmd_args, attempts):
        self.cmd_args = list(cmd_args or [])
        self.attempts = list(attempts or [])
        super().__init__(self._format())

    def _format(self):
        if not self.attempts:
            return f"himalaya failed for args={self.cmd_args!r}: no attempts"
        # Surface the PRIMARY invocation's error (the account's real config), not
        # the last fallback. A trailing bare/no-config attempt can fail inside
        # himalaya's interactive wizard, and its "cannot prompt boolean" message
        # would otherwise mask the true cause of the account check failure.
        primary = next(
            (a for a in self.attempts
             if (a.get("stderr") or a.get("stdout") or a.get("error") or a.get("parse_error"))),
            self.attempts[0],
        )
        rc = primary.get("rc")
        detail = primary.get("stderr") or primary.get("stdout") or primary.get("error") or primary.get("parse_error") or ""
        detail = _himalaya_error_snippet(detail)
        tried = f" [{len(self.attempts)} variant(s) tried]" if len(self.attempts) > 1 else ""
        return f"himalaya failed for args={self.cmd_args!r}: rc={rc}; {detail}{tried}"


def _himalaya_error_snippet(value, limit=500):
    text = str(value or "")
    text = re.sub(r"\x1B\[[0-9;]*[A-Za-z]", "", text)
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "***REDACTED_EMAIL***", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = "..." + text[-limit:]
    return text


# EMAIL_WATCHDOG_HIMALAYA_BOUNDED_TRANSIENT_RETRY_V1
# One short-backoff retry of the canonical command for a NON-cap transient blip
# (TLS handshake eof / stream error / connection reset / timeout). This restores
# the incidental retry that masked blips before fail-fast, but bounded to +1 IMAP
# session — NOT the old +3 from trying every CLI variant, which is what amplified
# Gmail's per-account connection cap. Cap-class and unknown failures still fail
# fast with no retry; config/CLI/parse errors still fall back to other variants.
_TRANSIENT_RETRY_BACKOFF_SECONDS = float(
    os.getenv("HERMES_EMAIL_WATCHDOG_TRANSIENT_RETRY_BACKOFF", "2") or "2"
)


def _invoke_himalaya_once(cmd, config_path, args, timeout):
    """Run one himalaya command.

    Returns ``(attempt, status, parsed, klass, is_cap)`` where status is:
    ``"ok"`` (parsed valid, including an empty-envelope ``[]``), ``"fail"``
    (rc != 0 or timeout), ``"parse"`` (rc == 0 but stdout unusable — treated like
    config so callers may try another variant), or ``"missing"`` (binary absent).
    """
    try:
        rc, stdout, stderr, timed_out = _run_himalaya_subprocess(
            cmd, timeout, _himalaya_cwd(config_path)
        )
    except FileNotFoundError as exc:
        return {"cmd": cmd[:3], "rc": 127, "error": str(exc)}, "missing", None, "config", False

    attempt = {
        "cmd": cmd[:3],
        "rc": 124 if timed_out else rc,
        "stdout": _himalaya_error_snippet(stdout, 800),
        "stderr": _himalaya_error_snippet(stderr, 800),
    }
    if timed_out:
        attempt["error"] = f"timeout after {timeout}s"

    if timed_out or rc != 0:
        eff_rc = 124 if timed_out else rc
        klass = _classify_himalaya_failure(eff_rc, stdout, stderr)
        return attempt, "fail", None, klass, _is_cap_failure(eff_rc, stdout, stderr)

    raw = stdout.strip()
    if not raw:
        if list(args[:2]) == ["envelope", "list"]:
            return attempt, "ok", [], "ok", False
        attempt["parse_error"] = "empty stdout"
        return attempt, "parse", None, "config", False

    parsed = _json_loads_flexible(stdout)
    if parsed is not None:
        return attempt, "ok", parsed, "ok", False
    attempt["parse_error"] = "stdout was not parseable JSON"
    return attempt, "parse", None, "config", False


def _run_himalaya_json(config_path, args, timeout=30, account=None):
    global _CURRENT_CONFIG
    _CURRENT_CONFIG = config_path
    """Run Himalaya and return parsed JSON. Command/auth failures are explicit.

    Variant fallback is reserved for config/CLI/parse errors. Transport failures
    fail fast on the canonical command, EXCEPT a non-cap transient blip which gets
    one bounded short-backoff retry (see ``_TRANSIENT_RETRY_BACKOFF_SECONDS``).
    Retrying a different spelling cannot resolve a server-side cap and only opens
    additional IMAP sessions, which is what amplifies "Too many simultaneous
    connections".
    """
    attempts = []
    variants = _himalaya_cmd_variants(config_path, args, account=account)
    for index, cmd in enumerate(variants):
        attempt, status, parsed, klass, is_cap = _invoke_himalaya_once(
            cmd, config_path, args, timeout
        )
        attempts.append(attempt)

        if status == "ok":
            return parsed

        if status in ("parse", "missing") or klass == "config":
            # A different variant spelling may resolve a CLI/config/parse issue.
            continue

        # Non-config failure (transient or unknown). Only the canonical command's
        # non-cap transient blip earns the single bounded retry.
        if (
            index == 0
            and klass == "transient"
            and not is_cap
            and _TRANSIENT_RETRY_BACKOFF_SECONDS > 0
        ):
            time.sleep(_TRANSIENT_RETRY_BACKOFF_SECONDS)
            r_attempt, r_status, r_parsed, _r_klass, _r_cap = _invoke_himalaya_once(
                cmd, config_path, args, timeout
            )
            attempts.append(r_attempt)
            if r_status == "ok":
                return r_parsed
        raise HimalayaCommandError(args, attempts)

    raise HimalayaCommandError(args, attempts)


_HIMALAYA_BUDGET_KEY = None
_CONFIG_BUDGET_KEYS = {}
_CURRENT_CONFIG = None


def _charge_himalaya_login():
    """Every himalaya invocation authenticates once; account for it."""
    key = _HIMALAYA_BUDGET_KEY
    if not key or not HAS_IMAP_SESSION:
        return
    email_imap_session.reserve_login(key)


def list_himalaya(config_path, account=None):
    data = _run_himalaya_json(config_path, ["envelope", "list", "--page-size", str(LOOKBACK), "--output", "json"], timeout=30, account=account)
    return _unwrap_himalaya_list(data)

def _account_key(acct):
    """Stable per-account identity for session, budget and cooldown keys."""
    return str(acct.get('id') or acct.get('label') or acct.get('name') or 'account')


def _imap_session_for(acct):
    """Return a cached long-lived session for an IMAP account."""
    if not HAS_IMAP_SESSION:
        return None
    key = _account_key(acct)
    cfg = acct.get('himalaya_config') or acct.get('config')
    if not cfg:
        return None
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    try:
        data = tomllib.loads(Path(cfg).read_text(encoding='utf-8'))
    except Exception:
        return None
    alias = str(acct.get('himalaya_account') or '').strip()
    accounts = data.get('accounts') or {}
    entry = accounts.get(alias) if alias else None
    if entry is None:
        entry = next((v for v in accounts.values() if isinstance(v, dict)), None)
    if not isinstance(entry, dict):
        return None
    backend = entry.get('backend') or {}
    host = str(backend.get('host') or '')
    port = int(backend.get('port') or 993)
    login = str(backend.get('login') or '')
    auth = (backend.get('auth') or {})
    cmd = str(auth.get('cmd') or '')
    password = ''
    if cmd:
        try:
            password = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:
            password = ''
    if not (host and login and password):
        return None
    try:
        db_path = email_config.get_path('db')
        if db_path:
            email_imap_session.set_state_path(Path(db_path).parent / 'login_budget.json')
    except Exception:
        pass
    _budget = int(_WATCHDOG_SETTINGS.get('login_budget_per_hour', 60))
    _CONFIG_BUDGET_KEYS[str(cfg)] = key
    session = email_imap_session.get_session(key, host, port, login, password, budget_per_hour=_budget)
    return session


def list_himalaya_backfill(config_path, seen_keys, prefix, account=None, page_size=None, max_pages=None):
    """List envelopes newest-first, paging back until a known message is reached.

    A single page is not enough. When several messages arrive between scans, or
    a scan fails and retries later, a fixed page silently pushes older mail out
    of the window and it is never processed. Paging stops as soon as a page
    contains a message already recorded, so normal scans still cost one page.
    """
    size = int(page_size or _WATCHDOG_SETTINGS.get("backfill_page_size", 20))
    limit = int(max_pages or _WATCHDOG_SETTINGS.get("backfill_max_pages", 4))
    collected = []
    for page in range(1, max(1, limit) + 1):
        data = _run_himalaya_json(
            config_path,
            ["envelope", "list", "--page", str(page), "--page-size", str(size), "--output", "json"],
            timeout=30,
            account=account,
        )
        page_rows = _unwrap_himalaya_list(data)
        if not page_rows:
            break
        collected.extend(page_rows)
        if len(page_rows) < size:
            break
        if seen_keys:
            known = any(
                (prefix + str(row.get("id") or row.get("message_id", ""))) in seen_keys
                for row in page_rows
            )
            if known:
                return collected
    try:
        import logging
        logging.getLogger(__name__).warning(
            """Hermes Email Watchdog: backfill hit its page cap (%d pages x %d) and the oldest page still held unknown mail; newer scans will pick it up""",
            limit, size,
        )
    except Exception:
        pass
    return collected


def _html_to_text(value):
    text = str(value or "")
    text = text.replace("\\n", "\n").replace("\\t", "\t")
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?is)<img\b[^>]*>", " ", text)
    def anchor(match):
        href = unescape(match.group(1) or "").strip()
        label = re.sub(r"(?s)<[^>]+>", " ", match.group(2) or "")
        label = re.sub(r"\s+", " ", unescape(label)).strip()
        if not href.lower().startswith(("http://", "https://")):
            return label
        rendered = f"{label}: {href}" if label and label.casefold() not in href.casefold() else href
        return f"\n{rendered}\n"
    text = re.sub(
        r"(?is)<a\b[^>]*?href=[\"'](https?://[^\"']+)[\"'][^>]*>(.*?)</a>",
        anchor,
        text,
    )
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    text = re.sub(r"(?i)\[image(?::[^\]]*)?\]", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _clean_extracted_url(value):
    url = re.sub("[" + "".join(chr(code) for code in (0x200B, 0x200C, 0x200D, 0xFEFF)) + "]", "", unescape(str(value or ""))).strip()
    url = re.split(r"[）】》」』]", url, maxsplit=1)[0].rstrip()
    if url.startswith("<") and url.endswith(">"):
        url = url[1:-1].strip()
    url = url.rstrip(".,;:，。；!！?？")
    for opener, closer in (("(", ")"), ("[", "]"), ("{", "}")):
        while url.endswith(closer) and url.count(closer) > url.count(opener):
            url = url[:-1].rstrip()
    return url


def _extract_links_from_text(value):
    text = str(value or "")
    labels = {}
    for label, url in re.findall(r"\[([^\]]{1,160})\]\((https?://[^\s]+)\)", text, re.I):
        labels[_clean_extracted_url(url)] = re.sub(r"\s+", " ", label).strip()
    for label, url in re.findall(r"(?im)^\s*([^\n:]{1,160})\s*:\s*(https?://\S+)", text):
        labels.setdefault(_clean_extracted_url(url), re.sub(r"\s+", " ", label).strip())
    # A URL can legitimately be embedded as the value of another URL's
    # ``url=`` query parameter (Google Scholar uses this heavily). Do not split
    # that nested target into a second, contextless link.
    text = re.sub(r"(?<!^)(?<!\s)(?<!=)(https?://)", r"\n\1", text, flags=re.I)
    out = []
    seen = set()
    for url in re.findall(r"https?://[^\s<>\"'\u4e00-\u9fff]+", text, re.I):
        url = _clean_extracted_url(url)
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "display_text": labels.get(url, "")})
        if len(out) >= 40:
            break
    return out


def _parse_exported_message(path):
    message = BytesParser(policy=email_policy.default).parsebytes(Path(path).read_bytes())
    plain_parts, html_parts, attachments = [], [], []
    parts = message.walk() if message.is_multipart() else [message]
    for part in parts:
        content_type = part.get_content_type()
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if disposition == "attachment" or filename:
            attachments.append({
                "filename": str(filename or "attachment")[:240],
                "content_type": content_type,
                "size_bytes": len(payload),
            })
            continue
        if content_type not in {"text/plain", "text/html"}:
            continue
        try:
            value = part.get_content()
        except Exception:
            value = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if content_type == "text/html":
            html_parts.append(str(value))
        else:
            plain_parts.append(str(value))
    plain = _html_to_text("\n\n".join(plain_parts))
    html_text = _html_to_text("\n\n".join(html_parts))
    links = _extract_links_from_text(html_text)
    body = plain or html_text
    if links and not _extract_links_from_text(body):
        body = (body + "\n\n" + "\n".join(
            f"{item.get('display_text') or '链接'}: {item['url']}" for item in links
        )).strip()
    received_at = ""
    # Received fields are prepended by each hop. The first parseable field is
    # the destination-side arrival time, unlike sender time or replay time.
    for header in message.get_all("Received", []):
        header_text = str(header)
        candidate = header_text.rsplit(";", 1)[-1].strip() if ";" in header_text else ""
        if not candidate:
            continue
        try:
            received_at = parsedate_to_datetime(candidate).isoformat()
            break
        except Exception:
            continue
    return {
        "text": body,
        "html_text": html_text,
        "links": links or _extract_links_from_text(body),
        "attachments": attachments,
        "has_attachments": bool(attachments),
        "date_sent": str(message.get("Date") or "").strip(),
        "date_received": received_at,
    }


def _export_himalaya_message(config_path, msg_id, account=None):
    global _CURRENT_CONFIG
    _CURRENT_CONFIG = config_path
    attempts = []
    with tempfile.TemporaryDirectory(prefix="hermes-email-read-") as tmp:
        destination = Path(tmp) / "message.eml"
        args = ["message", "export", str(msg_id), "--full", "--destination", str(destination)]
        for cmd in _himalaya_cmd_variants(config_path, args, account=account):
            try:
                rc, _out, stderr, timed_out = _run_himalaya_subprocess(
                    cmd, 30, _himalaya_cwd(config_path)
                )
            except FileNotFoundError as exc:
                attempts.append({"rc": 127, "error": str(exc)})
                continue
            attempts.append({"rc": 124 if timed_out else rc, "stderr": _himalaya_error_snippet(stderr)})
            if rc == 0 and not timed_out and destination.is_file():
                return _parse_exported_message(destination)
            if _classify_himalaya_failure(124 if timed_out else rc, "", stderr) != "config":
                raise HimalayaCommandError(["message", "export", str(msg_id)], attempts)
    raise HimalayaCommandError(["message", "export", str(msg_id)], attempts)


def _extract_message_body(msg):
    if isinstance(msg, str):
        return _html_to_text(msg)
    if not isinstance(msg, dict):
        return ""
    for key in ("text", "body", "plain", "plain_text", "content"):
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return _html_to_text(value)
    for key in ("html", "html_body"):
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return _html_to_text(value)
    for key in ("parts", "body_parts"):
        parts = msg.get(key)
        if isinstance(parts, list):
            collected = []
            for part in parts:
                if isinstance(part, dict):
                    collected.append(_extract_message_body(part))
                elif isinstance(part, str):
                    collected.append(_html_to_text(part))
            body = "\n".join(x for x in collected if x)
            if body:
                return body
    return _html_to_text(json.dumps(msg, ensure_ascii=False))



def read_himalaya(config_path, msg_id, account=None):
    try:
        return _export_himalaya_message(config_path, msg_id, account=account)
    except Exception:
        # Preview is essential: a watchdog must never mutate the mailbox's Seen flag.
        data = _run_himalaya_json(
            config_path,
            ["message", "read", str(msg_id), "--preview", "--output", "json"],
            timeout=30,
            account=account,
        )
    if data is None:
        return None
    if isinstance(data, dict):
        data = dict(data)
        data["text"] = _extract_message_body(data)
        return data
    return {"text": _extract_message_body(data)}


# ── Attachment downloading ──────────────────────────────────────

def download_himalaya_attachments(config_path, msg_id, save_dir):
    """Download attachments from a Himalaya message. Returns newly saved paths."""
    before = set(os.listdir(save_dir)) if os.path.isdir(save_dir) else set()
    os.makedirs(save_dir, exist_ok=True)
    succeeded = False
    for cmd in _himalaya_cmd_variants(config_path, ["attachment", "download", str(msg_id), "--downloads-dir", save_dir]):
        try:
            rc, _out, err, timed_out = _run_himalaya_subprocess(cmd, 60, _himalaya_cwd(config_path))
        except FileNotFoundError:
            continue
        if rc == 0 and not timed_out:
            succeeded = True
            break
        # Transport / cap / timeout: a different spelling cannot help; stop instead
        # of opening more IMAP sessions. Only config/CLI errors fall back.
        if _classify_himalaya_failure(124 if timed_out else rc, "", err) != "config":
            break
    if not succeeded:
        return []
    after = set(os.listdir(save_dir))
    saved = []
    for name in sorted(after - before):
        fp = os.path.join(save_dir, name)
        if os.path.isfile(fp):
            saved.append(fp)
    return saved


# ── Classification ──────────────────────────────────────────────

def _has_non_negated_match(pattern, text):
    """Return true when a regex match is outside a negated clause."""
    boundary = re.compile(
        r"(?:[\n\r.!?。！？;；]+|\bbut\b|\bhowever\b|\bnevertheless\b|"
        r"\byet\b|但|但是|不过|然而)",
        re.I,
    )
    negation = re.compile(
        r"(?:\bno\b|\bnot\b|\bnone\b|\bwithout\b|\bneither\b|\bnor\b|"
        r"没有|并无|不含|不包含|不涉及|不存在|未包含|未涉及|未要求|"
        r"无需|无须|无)",
        re.I,
    )
    post_negation = re.compile(
        r"^\s*(?:(?:is|are|was|were|be|being|been|has|have|had)\s+)?"
        r"(?:not\b|absent\b|unavailable\b)|"
        r"^\s*(?:不存在|未包含|不需要|无需|无须)",
        re.I,
    )
    for match in re.finditer(pattern, text or "", re.I | re.S):
        left = (text or "")[max(0, match.start() - 240):match.start()]
        parts = boundary.split(left)
        clause_left = parts[-1] if parts else left
        right = (text or "")[match.end():match.end() + 100]
        if negation.search(clause_left):
            continue
        if post_negation.search(right):
            continue
        return True
    return False


def classify(email_data):
    """
    Returns (emoji, category, priority, summary, action).
    
    action is one of:
      - "push": push summary via WeChat
      - "push_full": push summary + full body excerpt
      - "download_invoice": download attachments to invoice dir, push
      - "download_attach": download all attachments, push
      - "extract_code": extract verification code, push
      - "push_urgent": high-priority immediate push
      - "skip": silently ignore
    """
    subject = email_data.get("subject", "") or ""
    body = email_data.get("body", "") or ""
    from_addr = email_data.get("from_addr", "") or ""
    from_name = email_data.get("from_name", "") or ""
    from_name = from_name.strip('"\' ').strip()
    has_attachments = email_data.get("has_attachments", False)
    
    # ── Strip auto-generated footers and HTML before classification ──
    # Agently Mail footer: "此邮件由...通过Agent Mail自动发送。举报退订"
    body = re.sub(r'此邮件由.*?Agent Mail自动发送[。.]?\s*举报退订\s*', '', body)
    # Email headers in raw text (himalaya returns full MIME with headers before body)
    # Handle himalaya JSON double-escaping: literal \n → actual newline
    body = body.replace('\\n', '\n').replace('\\t', '\t')
    # Match headers at start of body: "From: xxx\nTo: xxx\nSubject: xxx\n\nbody"
    body = re.sub(r'^"?(?:From|To|Cc|Bcc|Subject|Date|Reply-To|Message-ID|MIME-Version|Content-Type|Content-Transfer-Encoding|Return-Path|Received|DKIM-Signature|X-[A-Za-z-]+):[^\n]*\n?', '', body, flags=re.MULTILINE | re.IGNORECASE)
    # Also strip leading quotes from JSON encoding
    body = re.sub(r'^"', '', body)
    body = re.sub(r'"$', '', body)
    # Strip leading blank lines
    body = re.sub(r'^\s*\n+', '', body)
    # HTML tags and CSS
    body = re.sub(r'<[^>]+>', ' ', body)
    body = re.sub(r'&[a-z]+;', ' ', body)
    body = re.sub(r'/\*.*?\*/', '', body, flags=re.DOTALL)
    body = re.sub(r'\.[a-z-]+\s*\{[^}]*\}', '', body, flags=re.DOTALL)
    # Common email client footers
    body = re.sub(r'--+\s*\nSent from.*', '', body)
    body = re.sub(r'Get Outlook for.*', '', body)
    body = re.sub(r'Sent from my iPhone.*', '', body)
    # Collapse excessive whitespace (keep paragraph breaks)
    body = re.sub(r'\n{4,}', '\n\n\n', body)
    body = body.strip()
    
    subject_lower = subject.lower()
    body_lower = body.lower()
    from_addr_lower = from_addr.lower()
    from_name_lower = from_name.lower()
    full_text = f"{subject_lower} {body_lower}"
    
    s = subject  # shorthand

    # ═══════════════════════════════════════════════════════════
    # 🔐 Verification Codes
    # ═══════════════════════════════════════════════════════════
    vc_kw = ["verification code", "security code", "验证码", "确认码",
             "auth code", "login code", "authentication code", "短信验证",
             "verify your", "验证你的", "邮箱验证", "手机验证"]
    anti_fraud_notice = bool(re.search(
        r"反诈|防骗|诈骗.{0,24}(?:提醒|通知|教育)|anti[- ]?fraud|fraud awareness",
        full_text,
        re.IGNORECASE,
    ))
    grounded_codes = []
    if HAS_V3:
        try:
            grounded_codes = email_feature_extractor.extract_code_candidates(full_text)
        except Exception:
            grounded_codes = []
    if not grounded_codes:
        # Conservative fallback for installations without the V3 extractor:
        # the authentication phrase and number must be in the same short span.
        for match in re.finditer(r"(?<!\d)(\d{4,8})(?!\d)", full_text):
            window = full_text[max(0, match.start() - 80):match.end() + 80]
            if any(kw in window for kw in vc_kw):
                grounded_codes.append(match.group(1))
                break
    if grounded_codes and not anti_fraud_notice and any(kw in full_text for kw in vc_kw):
        code = grounded_codes[0]
        summary = f"{s}\n码: {code}"
        return ("🔐", "验证码", "urgent", summary, "extract_code")

    # ═══════════════════════════════════════════════════════════
    # 🚨 Suspicious / Phishing — uses dynamic trust model (BEFORE security check)
    # ═══════════════════════════════════════════════════════════
    if HAS_V3:
        trust_result = email_trust.compute_trust(
            from_addr_lower, own_domains=email_trust.get_own_domains_cached(),
            contact_data=email_trust.is_known_contact(from_addr_lower) and email_store.get_contact(from_addr_lower) or None
        )
        if trust_result.get("label") in ("suspicious", "blocked"):
            return ("🚨", "⚠️ 高风险发件人", "high",
                    f"{s}\n发件人: {from_addr}\n信任: {trust_result['label']} (评分{trust_result['score']})", "push_urgent")
        
        risk_result = email_risk.compute_risk(
            {"subject": s, "from_email": from_addr_lower, "body": body, "has_attachment": has_attachments},
            trust_result
        )
        if risk_result.get("label") in ("high", "critical"):
            flags_str = ", ".join(risk_result.get("flags", [])[:3])
            return ("🚨", "⚠️ 高风险邮件", "high",
                    f"{s}\n风险: {risk_result['label']} (评分{risk_result['score']})\n原因: {flags_str}", "push_urgent")

    # ═══════════════════════════════════════════════════════════
    # ⚠️ Account Security  
    # ═══════════════════════════════════════════════════════════
    sec_pats = [(r"密码.*(?:修改|更改|重置|change)", "密码修改"),
                (r"(?:password|passwd).*(?:chang|reset|modif)", "Password Change"),
                (r"(?:异常|陌生|新).*(?:登录|设备|sign.?in)", "异常登录"),
                (r"(?:new|unusual).*(?:sign.?in|login|device)", "New Sign-in"),
                (r"security alert", "安全提醒"),
                (r"两步验证", "两步验证"),
                (r"2(?:fa|step).*(?:verif|auth)", "2FA"),
                (r"account.*recover", "账户恢复"),
                (r"login attempt", "登录尝试"),
                (r"您的.*账户", "账户提醒"),
                ]
    for pat, label in sec_pats:
        if re.search(pat, full_text):
            return ("⚠️", f"账户安全-{label}", "high", s, "push_urgent")

    # ═══════════════════════════════════════════════════════════
    # 📄 Paper / Academic Decisions
    # ═══════════════════════════════════════════════════════════
    paper_pats = [
        (r"(?:paper|manuscript|submission).*(?:accept|接收|录用|accepted)", "🎉 论文接收"),
        (r"congratulations.*(?:paper|manuscript|accept)", "🎉 论文接收"),
        (r"(?:decision|editorial decision).*(?:accept|接收|minor|major)", "📋 论文决定"),
        (r"(?:review|审稿).*(?:invitation|邀请|request)", "📬 审稿邀请"),
        (r"(?:invited|邀请).*(?:review|审稿)", "📬 审稿邀请"),
        (r"(?:paper|manuscript).*(?:reject|拒稿|declin)", "📋 论文被拒"),
        (r"(?:major|minor)\s+revision", "✏️ 修改意见"),
        (r"decision\s+on\s+(?:your|the)\s+(?:paper|manuscript|submission)", "📋 论文决定"),
        (r"(?:submission|paper)\s+(?:status|update)", "📋 论文状态"),
        (r"editorial\s+decision", "📋 编辑决定"),
        (r"under\s+review", "📋 送审通知"),
        (r"proofs?\s+(?:available|ready)", "📝 校样"),
        (r"galley\s+proof", "📝 校样"),
    ]
    for pat, label in paper_pats:
        if re.search(pat, full_text):
            excerpt = body[:500] if len(body) > 500 else body
            return ("📄", label, "high", f"{s}\n---\n{excerpt}", "push_full")

    # ═══════════════════════════════════════════════════════════
    # 🧾 Invoices & Receipts  
    # ═══════════════════════════════════════════════════════════
    invoice_kw = ["发票", "invoice", "receipt", "收据", "电子发票", "e-invoice",
                  "开票", "报账", "报销", "税号", "纳税人", "fapiao",
                  "账单", "bill", "payment receipt", "电子回单"]
    for kw in invoice_kw:
        if _has_non_negated_match(re.escape(kw), full_text):
            action = "download_invoice" if has_attachments else "push"
            return ("🧾", "发票/收据", "high", s, action)

    # ═══════════════════════════════════════════════════════════
    # 📅 Calendar / Meeting / Events (BEFORE payment to catch "registration")
    # ═══════════════════════════════════════════════════════════
    cal_kw = ["invitation.*meeting", "calendar", "日程", "会议邀请", "meeting.*invit",
              "zoom", "teams meeting", "腾讯会议", "webinar", "seminar.*invit",
              "workshop.*invit", "conference.*invit", "讲座", "学术报告",
              "symposium", "deadline.*approaching", "abstract.*deadline", "deadline.*reminder",
              "registration.*open", "register.*conference", "early.?bird.*deadline"]
    for kw in cal_kw:
        if re.search(kw, full_text):
            dt_match = re.search(r'(\d{4}[-/]\d{1,2}[-/]\d{1,2}).*?(\d{1,2}:\d{2})', body[:500])
            dt_str = f" 时间: {dt_match.group(0)}" if dt_match else ""
            return ("📅", "会议/活动", "medium", f"{s}{dt_str}", "push")

    # ═══════════════════════════════════════════════════════════
    # 💰 Payments / Registration / Fees
    # ═══════════════════════════════════════════════════════════
    pay_kw = ["registration", "register now", "报名", "注册费", "版面费",
              "article processing", "apc", "payment due", "缴费", "汇款",
              "order confirm", "purchase", "订单", "transaction",
              "conference.*fee", "会议.*费", "会务费"]
    for kw in pay_kw:
        if _has_non_negated_match(kw, full_text):
            # Try to extract amount
            amount = ""
            am = re.search(r"(?:¥|￥|CNY|USD|\$)\s*([\d,.]+)", full_text)
            if am:
                amount = f" 金额: {am.group(0)}"
            # Try deadline
            deadline = ""
            dl = re.search(r"(?:deadline|截止|due|before)[：:\s]*([\d\-/]+)", full_text)
            if dl:
                deadline = f" 截止: {dl.group(1)}"
            return ("💰", "付款/缴费", "high", f"{s}{amount}{deadline}", "push_urgent")

    # ═══════════════════════════════════════════════════════════
    # 🏫 School / Institution Notices — by domain OR content
    # ═══════════════════════════════════════════════════════════
    official_kw = ["通知", "公告", "notice", "announcement", "办公", "行政",
                   "研究生院", "教务处", "图书馆", "网络中心", "信息化",
                   "保卫", "后勤", "财务处", "人事", "科研", "学位",
                   "答辩", "毕业", "奖学金", "助学金", "选课", "考试",
                   "考核", "课程", "成绩", "学籍", "注册", "报到"]
    official_content_kw = ["研究生院", "教务处", "财务处", "人事处", "学位论文",
                           "中期检查", "培养方案", "学位授予", "学籍", "注册中心",
                           "一卡通", "网络中心", "信息化", "保卫处", "后勤",
                           "答辩.*通知", "毕业.*通知", "选课.*通知", "考试.*通知",
                           "课程.*考核", "课程.*安排", "开展.*工作.*通知"]
    if from_addr_lower.endswith("@ustc.edu.cn") or "ustc" in from_addr_lower:
        for kw in official_kw:
            if kw in subject_lower:
                excerpt = body[:300] if len(body) > 300 else body
                return ("🏫", "学校通知", "medium", f"{s}\n{excerpt}", "push_full")
    
    # Also detect by content keywords (for notices forwarded from non-USTC senders)
    for kw in official_content_kw:
        if re.search(kw, full_text) and ("通知" in s or "公告" in s or "安排" in s):
            excerpt = body[:300] if len(body) > 300 else body
            return ("🏫", "学校通知", "medium", f"{s}\n{excerpt}", "push_full")

    # ═══════════════════════════════════════════════════════════
    # 📚 Academic Alerts / Weekly Briefings
    # ═══════════════════════════════════════════════════════════
    scholar_senders = ["scholaralerts", "google scholar", "google 学术",
                       "arxiv", "researchgate", "semanticscholar", "academia.edu",
                       "connected papers", "scopus", "web of science"]
    for sender in scholar_senders:
        if sender in from_addr_lower or sender in from_name_lower:
            # Body is already cleaned; extract paper titles (skip Subject/From/To lines)
            titles = re.findall(r'(?:^|\n)\s*(?!Subject:|From:|To:|Date:)(?:[\d]+\.\s*)?(.{30,200}?)(?:\n|$)', body[:2000])
            title_list = "\n".join([f"  • {t.strip()[:120]}" for t in titles[:5]]) if titles else ""
            summary = f"{s}{title_list}"
            return ("📚", "学术快讯", "low", summary, "push")
    
    # Weekly briefings from agent.qq.com
    briefing_kw = ["周报", "学术研究", "weekly.*brief", "研究.*简报", "科研.*周报"]
    for kw in briefing_kw:
        if re.search(kw, full_text):
            sender_info = from_name.strip('"\' ') if from_name else from_addr
            return ("📚", "学术周报", "low", f"[{sender_info}] {s}", "push")

    # ═══════════════════════════════════════════════════════════
    # 📝 Forms / Surveys to fill
    form_kw = ["问卷", "调查", "填写", "填报", "统计表", "信息采集",
               "请于.*前.*填写", "在线.*填", "survey", "form.*submit",
               "questionnaire", "信息确认", "数据.*上报"]
    for kw in form_kw:
        if re.search(kw, full_text):
            dl_match = re.search(r'(?:截止|deadline|请于|before)[：:\s]*(\d{1,2}[/月]\d{1,2}[日号]?)', full_text)
            dl_str = f" 截止: {dl_match.group(1)}" if dl_match else ""
            return ("📝", "表格/问卷", "medium", f"{s}{dl_str}", "push")

    # ═══════════════════════════════════════════════════════════
    # 📎 Important attachments from known senders  
    # ═══════════════════════════════════════════════════════════
    if has_attachments:
        important_attach_kw = ["合同", "协议", "contract", "agreement", "简历",
                               "cv", "resume", "证书", "certificate", "成绩单",
                               "transcript", "推荐信", "recommendation", "批文"]
        for kw in important_attach_kw:
            if kw in full_text:
                return ("📎", "重要附件", "medium", s, "download_attach")

    # ═══════════════════════════════════════════════════════════
    # 🚚 Package / Delivery
    # ═══════════════════════════════════════════════════════════
    pkg_kw = [r'\b快递\b', r'\b包裹\b', r'\b物流\b', r'\bshipment\b', r'\bdelivery\b',
              r'\btracking\b', r'\b菜鸟\b', r'\b顺丰\b', r'\b中通\b', r'\b圆通\b',
              r'\b韵达\b', r'\bems\b', r'\bdhl\b', r'\bfedex\b']
    for kw in pkg_kw:
        if re.search(kw, full_text):
            return ("📦", "快递物流", "low", s, "push")

    # ═══════════════════════════════════════════════════════════
    # 🗑️ Ads / Spam  
    # ═══════════════════════════════════════════════════════════
    spam_kw = ["unsubscribe", "退订", "discount", "折扣", "promotion",
               "促销", "sale", "newsletter", "deal", "offer", "limited time",
               "优惠", "广告", "subscribe now", "免费领取", "限时",
               "双11", "618", "大促", "满减", "秒杀", "团购", "直播"]
    for kw in spam_kw:
        if kw in full_text:
            return ("🗑️", "广告", "skip", None, "skip")

    marketing_domains = ["mailchimp", "sendgrid", "hubspot", "marketo",
                         "campaign", "litmus", "constantcontact", "mailgun",
                         "emarsys", "salesforce.com"]
    for d in marketing_domains:
        if d in from_addr_lower:
            return ("🗑️", "广告", "skip", None, "skip")

    # ═══════════════════════════════════════════════════════════
    # 🤖 Auto-generated / Noreply / Service / Receipts
    # ═══════════════════════════════════════════════════════════
    noreply_patterns = ["noreply@", "no-reply@", "donotreply@", "mailer-daemon@",
                        "bounce@", "auto-reply@", "notification@github.com"]
    for p in noreply_patterns:
        if p in from_addr_lower:
            return ("🤖", "自动通知", "skip", None, "skip")
    
    # Service welcome/confirmation/platform reminders
    service_kw = [r"welcome to", r"confirmation instructions", r"confirm your",
                  r"verify your email", r"get started", r"thank you for sign",
                  r"已读:", r"阅读回执", r"学员.*提醒", r"学时提醒",
                  r"^\w+提醒$", r"系统.*通知", r"自动.*提醒", r"你有一封.*提醒"]
    for kw in service_kw:
        if re.search(kw, full_text):
            return ("🤖", "自动通知", "skip", None, "skip")

    # ═══════════════════════════════════════════════════════════
    # 📰 Newsletters (non-spam, user might have subscribed)
    # ═══════════════════════════════════════════════════════════
    newsletter_kw = ["weekly digest", "monthly digest", "newsletter", "周报",
                     "月刊", "订阅", "substack", "medium daily"]
    for kw in newsletter_kw:
        if kw in full_text:
            return ("📰", "订阅推送", "low", s, "push")

    # ═══════════════════════════════════════════════════════════
    # 💬 Personal / Catch-all — preserve full body
    # ═══════════════════════════════════════════════════════════
    sender_info = from_name.strip('"\' ') if from_name else from_addr
    # Preserve full body for personal emails (up to 500 chars for WeChat, full text cached)
    max_preview = 500
    snippet = body[:max_preview].strip() if body else ""
    truncated = len(body) > max_preview
    summary = f"发件人: {sender_info}\n主题: {s}"
    if snippet:
        summary += f"\n{snippet}"
        if truncated:
            summary += "\n[📋 内容较长，已缓存全文，回复'查看'获取]"
    return ("💬", "个人邮件", "medium", summary, "push")


def classify_rule(email_data):
    """RuleResult compatibility wrapper for the semantic delivery pipeline."""
    emoji, category, priority, summary, action = classify(email_data)
    if action == "skip" or priority == "skip":
        rule_action = "skip"
    elif action == "extract_code":
        rule_action = "simple_code"
    elif action in ("push_urgent", "push_full", "download_invoice", "download_attach", "push"):
        rule_action = "needs_llm"
    else:
        rule_action = "needs_llm"
    return {
        "emoji": emoji,
        "category": category,
        "priority": priority,
        "summary": summary,
        "legacy_action": action,
        "action": rule_action,
    }


def _simple_code_analysis(email_data, rule_result):
    code = ""
    text = f"{email_data.get('subject','')}\n{email_data.get('body','')}"
    for pat in [r"(?:code|码|验证码)[：:\s]*(\d{4,8})", r"\b(\d{6})\b", r"(\d{4,8})"]:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            code = m.group(1)
            break
    return {
        "id": str(email_data.get("id") or email_data.get("msg_id") or ""),
        "semantic_category": "verification_code",
        "user_relevance": "urgent",
        "confidence": 0.95,
        "should_notify": True,
        "should_show_full_body": False,
        "format_decision": "code_extraction",
        "formatted_summary": rule_result.get("summary") or email_data.get("subject", ""),
        "code": code,
        "service": email_data.get("from_name") or email_data.get("from_addr") or "verification",
        "action_needed": {"required": False, "description": None, "type": "none", "next_step": None},
        "deadline": {"has_deadline": False, "datetime": None, "date_text": None, "timezone": "Asia/Shanghai", "confidence": 0},
        "reminder_schedule": [],
        "attachment_handling": {"policy": "none", "wanted_types": [], "reason": "verification code"},
        "body_rendering": {"header_lines": [], "body_sections": [], "signature": None},
        "risk_notes": [],
        "llm_notes": "rule bypass: high-confidence verification code",
    }


def _delivery_owns_learning_record(delivery):
    """The production delivery route persists the canonical semantic decision.

    Avoid overwriting that row later with the legacy placeholder analysis that
    merely existed as a formatter fallback input.
    """
    if not isinstance(delivery, dict):
        return False
    return str(delivery.get("production_route") or "") in {
        "adaptive_v1e", "adaptive_v1f", "adaptive_v1g", "intelligent_v2", "legacy_fallback",
    }


def _ambiguous_mail_domains():
    """Mail domains shared by 2+ enabled accounts.

    A bare alias (``Gmail``) cannot tell two same-domain mailboxes apart, so the
    card adds an explicit 收件邮箱 line only for those accounts. Recomputed from
    live config; cheap (one read per account check).
    """
    from collections import Counter
    try:
        accounts = email_config.get_accounts(True)
    except Exception:
        accounts = ACCOUNTS if isinstance(globals().get("ACCOUNTS"), list) else []
    domains = []
    for entry in accounts or []:
        addr = str((entry or {}).get("email") or "").strip().lower()
        if "@" in addr:
            domains.append(addr.split("@", 1)[1])
    return {domain for domain, count in Counter(domains).items() if count > 1}


# ── Process single account ──────────────────────────────────────
def _analysis_workers():
    """Bounded parallelism for the semantic pre-warm (1 disables it)."""
    try:
        value = int(email_config.get_watchdog_settings().get("analysis_workers", 3))
    except Exception:
        value = 3
    return max(1, min(6, value))


def _prewarm_semantics(jobs):
    """Warm the semantic decision cache for several emails in parallel.

    Only the cache is written here; mailbox state, delivery rows and outbox
    entries stay on the single serial path. A failure is non-fatal: the
    delivery call simply computes that email inline as before.
    """
    helper = getattr(email_delivery, "prepare_delivery_semantics", None)
    workers = _analysis_workers()
    if not callable(helper) or workers < 2 or len(jobs) < 2:
        return
    try:
        route_on = bool(
            HAS_V3 and hasattr(email_delivery, "production_route_enabled")
            and email_delivery.production_route_enabled()
        )
    except Exception:
        route_on = False
    if not route_on:
        return

    def warm(job):
        try:
            pre = email_llm.fallback_analysis(job["email_data"], job["rule_result"], "") if HAS_V3 else {}
            helper(job["email_data"], job["rule_result"], dict(pre or {}))
        except Exception:
            return

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        list(pool.map(warm, jobs))


def _deliver_and_notify(job):
    """Run analysis, delivery and alert construction for one parsed email.

    The envelope loop only parses and persists; this helper runs after the
    concurrent semantic pre-warm so the expensive model work of several
    emails overlaps instead of stacking serially.
    """
    email_data = job["email_data"]
    rule_result = job["rule_result"]
    acct = job["acct"]
    subject = job["subject"]
    production_route_active = bool(
        HAS_V3
        and hasattr(email_delivery, "production_route_enabled")
        and email_delivery.production_route_enabled()
    )
    if rule_result.get("action") == "simple_code":
        analysis = _simple_code_analysis(email_data, rule_result)
    elif production_route_active:
        # The new durable production route owns semantic analysis. The legacy
        # analysis is retained only as a safe formatter fallback input.
        analysis = email_llm.fallback_analysis(
            email_data, rule_result, ""
        ) if HAS_V3 else {}
        analysis = dict(analysis or {})
        analysis["llm_notes"] = ""
        analysis["should_notify"] = True
        analysis["production_semantic_route_pending"] = True
    elif HAS_V3 and email_llm.should_use_llm(rule_result, email_data):
        analysis = email_llm.analyze_email(email_data, rule_result)
    else:
        analysis = email_llm.fallback_analysis(email_data, rule_result, "llm unavailable") if HAS_V3 else {}

    if HAS_V3:
        delivery = email_delivery.deliver_email(email_data, rule_result, analysis, acct)
        # EMAIL_WATCHDOG_SHADOW_LEARNING_LOGGER_V1
        # The active production route records its canonical semantic decision
        # inside email_delivery. Do not overwrite it here with the legacy
        # placeholder analysis retained only for fallback formatting.
        if HAS_LEARNING and not _delivery_owns_learning_record(delivery):
            try:
                email_learning.record_decision(email_data, rule_result, analysis, delivery, acct)
            except Exception:
                pass
        alert = delivery.get("notification_text", "")
        semantic_meta = delivery.get("semantic") if isinstance(delivery, dict) else {}
        editorial_meta = delivery.get("editorial") if isinstance(delivery, dict) else {}
        if (
            isinstance(semantic_meta, dict)
            and delivery.get("route_lane") == "durable"
            and not delivery.get("legacy_fallback_used")
        ):
            final_model = (
                editorial_meta.get("model")
                if isinstance(editorial_meta, dict) and editorial_meta.get("ok")
                else semantic_meta.get("model")
            )
            _record_output_model(final_model)
    else:
        alert = rule_result.get("summary") or subject

    if alert:
        if HAS_V3:
            _record_output_attachments(delivery.get("attachments") or [])
            _record_output_action(email_data, acct, analysis, delivery, alert)
            action = _LAST_OUTPUT_ACTIONS[-1] if _LAST_OUTPUT_ACTIONS else {}
            _spool_alert(alert, {
                "model_name": str(action.get("model_name") or "hermes"),
                "model_generated": bool(action.get("model_generated")),
                "attachments": list(action.get("attachments") or [])[:12],
                "mail_actions": [action] if action else [],
            })
        if (
            analysis.get("user_relevance") == "urgent"
            or rule_result.get("priority") == "urgent"
        ):
            urgent = True
        else:
            urgent = False
        return alert, urgent
    return "", False



def _is_transient_direct_imap_error(exc):
    """True when a direct-IMAP failure is a transport/TLS blip.

    Falling back to the himalaya CLI after such a failure only opens more
    IMAP sessions against the same endpoint (each himalaya invocation charges
    the hourly login budget), which is how a tunnel outage drained the Gmail
    60/h budget. Callers should surface the failure instead of falling back.
    """
    text = str(exc or "").lower()
    if not text:
        return False
    return any(marker in text for marker in _TRANSIENT_FAILURE_MARKERS)


def check_account(acct, pushed_count=None):
    """Check one account for new emails. Returns list of notification strings."""
    alerts = []
    jobs = []
    acct_name = acct.get("label") or acct.get("name") or acct.get("id") or "account"
    acct_email = str(acct.get("email") or "").strip()
    acct_domain = acct_email.lower().split("@", 1)[1] if "@" in acct_email.lower() else ""
    account_domain_shared = bool(acct_domain and acct_domain in _ambiguous_mail_domains())

    hconfig = acct.get("himalaya_config") or acct.get("config")
    acct_alias = str(acct.get("himalaya_account") or "").strip()
    if not acct_alias and hconfig:
        try:
            acct_alias = email_config._himalaya_aliases(hconfig)[1]
        except Exception:
            acct_alias = ""
    seen = load_seen()
    budget_key = _account_key(acct)
    global _HIMALAYA_BUDGET_KEY
    _HIMALAYA_BUDGET_KEY = budget_key
    session = _imap_session_for(acct) if acct.get('direct_imap', True) else None
    if session is not None:
        try:
            size = int(_WATCHDOG_SETTINGS.get('backfill_page_size', 20)) * int(_WATCHDOG_SETTINGS.get('backfill_max_pages', 4))
            envelopes = session.list_recent(size)
            _check_uidvalidity(acct_name, session)
        except Exception as exc:
            if HAS_IMAP_SESSION and isinstance(exc, getattr(email_imap_session, 'ImapThrottled', ())):
                raise
            transient_direct = _is_transient_direct_imap_error(exc)
            try:
                import logging
                logging.getLogger(__name__).warning(
                    'Hermes Email Watchdog: %s direct imap failed (%r); %s', acct_name, exc,
                    'not falling back to himalaya (transient transport failure)'
                    if transient_direct else 'falling back to himalaya',
                )
            except Exception:
                pass
            if transient_direct:
                raise
            session = None
            envelopes = list_himalaya_backfill(
                hconfig, seen, f"{acct_name}:", account=acct_alias,
            )
    else:
        envelopes = list_himalaya_backfill(
            hconfig, seen, f"{acct_name}:", account=acct_alias,
        )

    if not envelopes:
        return alerts

    # Keyed by the stable account id: renaming a label used to orphan every key,
    # which then replayed the whole window as new mail.
    storage_prefix = f"{budget_key}:"
    legacy_prefix = f"{acct_name}:"
    if storage_prefix != legacy_prefix:
        _migrate_seen_prefix(seen, legacy_prefix, storage_prefix, acct_name)
    prefix = storage_prefix
    updated = False
    unreadable = []

    # A shared session reads over one connection, so the old cap (meant to bound
    # connection churn) no longer applies there; the CLI fallback still needs it.
    _batch_key = "scan_batch_limit_session" if session is not None else "scan_batch_limit"
    batch_limit = int(_WATCHDOG_SETTINGS.get(_batch_key, 24 if session is not None else 6))
    unseen_now = [e for e in envelopes if (storage_prefix + str(e.get("id") or e.get("message_id", ""))) not in seen]
    if len(unseen_now) > batch_limit:
        try:
            import logging
            logging.getLogger(__name__).warning(
                """Hermes Email Watchdog: %s has %d unseen messages but only %d are handled per scan; the rest stay queued in the mailbox window""",
                acct_name, len(unseen_now), batch_limit,
            )
        except Exception:
            pass
    processed = 0
    for env in envelopes:
        if processed >= batch_limit:
            break
        msg_id = str(env.get("id") or env.get("message_id", ""))
        key = f"{prefix}{msg_id}"
        # Account-scoped storage identity. Himalaya envelope ids are per-mailbox
        # UIDs with no cross-account uniqueness guarantee, so the storage primary
        # key (and every FK child) is namespaced by account. The raw UID is kept
        # in ``msg_id``/``uid`` because Himalaya transport addresses messages by it.
        storage_id = key

        if key in seen:
            continue

        processed += 1

        if session is not None:
            try:
                msg = session.read_message(msg_id)
            except Exception:
                msg = read_himalaya(acct.get("himalaya_config") or acct.get("config"), msg_id, account=acct_alias)
        else:
            msg = read_himalaya(acct.get("himalaya_config") or acct.get("config"), msg_id, account=acct_alias)

        if msg is None:
            # An unreadable body is usually transient. Marking it seen here
            # would drop the message forever while the scan still reported
            # success, so leave it for the next scan and say so.
            unreadable.append(acct_name + ':' + msg_id)
            try:
                import logging
                logging.getLogger(__name__).warning(
                    '''Hermes Email Watchdog: %s could not read message %s; will retry next scan''',
                    acct_name, msg_id,
                )
            except Exception:
                pass
            continue

        body = _extract_message_body(msg)
        from_addr = email_identity.address_from(env.get("from"))
        from_name = email_identity.name_from(env.get("from"))
        subject = env.get("subject", "")
        has_attachments = bool(
            env.get("has_attachment", False)
            or env.get("has_attachments", False)
            or (msg.get("has_attachment") if isinstance(msg, dict) else False)
            or (msg.get("has_attachments") if isinstance(msg, dict) else False)
        )
        to_addr = env.get("to", {}).get("addr", "") if isinstance(env.get("to"), dict) else ""
        attachments = (
            env.get("attachments")
            or (msg.get("attachments") if isinstance(msg, dict) else None)
            or (msg.get("attachment_list") if isinstance(msg, dict) else None)
            or []
        )
        links = (msg.get("links") if isinstance(msg, dict) else None) or _extract_links_from_text(body)

        scan_time = datetime.now(timezone.utc).isoformat()
        message_sent = msg.get("date_sent", "") if isinstance(msg, dict) else ""
        message_received = msg.get("date_received", "") if isinstance(msg, dict) else ""
        envelope_received = next((str(env.get(key) or "").strip() for key in (
            "date_received", "received_at", "internal_date", "internalDate"
        ) if env.get(key)), "")
        date_sent = message_sent or env.get("date", "")
        date_received = envelope_received or message_received

        from_addr_lower = (from_addr or "").lower()
        from_domain = from_addr_lower.split("@", 1)[1] if "@" in from_addr_lower else ""
        email_data = {
            "id": storage_id, "msg_id": storage_id, "uid": msg_id, "account": acct_name,
            "account_email": acct_email, "account_domain_shared": account_domain_shared,
            "subject": subject, "from_addr": from_addr, "from_email": from_addr_lower,
            "from_domain": from_domain, "from_name": from_name,
            "body": body[:12000], "to_addr": to_addr,
            "has_attachments": has_attachments, "has_attachment": has_attachments,
            "attachments": attachments, "links": links, "has_links": bool(links),
            "date_sent": date_sent,
            "date_received": date_received,
            "date_seen": scan_time,
        }

        _cache_full_email(
            acct_name, storage_id, subject, from_addr, from_name, body,
            has_attachments, attachments=attachments, links=links,
            date_sent=date_sent, date_received=date_received, date_seen=scan_time,
        )

        if HAS_V3:
            own_domains = email_trust.get_own_domains_cached()
            contact_data = email_store.get_contact(from_addr_lower)
            trust_result = email_trust.compute_trust(from_addr_lower, from_domain, own_domains, contact_data)
            risk_result = email_risk.compute_risk(
                {
                    "subject": subject,
                    "from_email": from_addr_lower,
                    "body": body,
                    "has_attachment": has_attachments,
                    "attachments": attachments,
                    "has_links": bool(links),
                    "links": links,
                },
                trust_result,
            ) if trust_result.get("label") != "blocked" else {"score": 100, "label": "critical", "flags": ["trust_blocked"]}
            email_store.upsert_message({
                "id": storage_id, "uid": msg_id, "account": acct_name, "subject": subject, "from_name": from_name,
                "from_email": from_addr_lower, "from_domain": from_domain,
                "date_sent": date_sent, "date_received": date_received, "date_seen": scan_time,
                "has_attachment": 1 if has_attachments else 0,
                "has_links": 1 if links else 0,
                "trust_score": trust_result["score"], "trust_label": trust_result["label"],
                "risk_score": risk_result["score"], "risk_label": risk_result["label"], "push_status": "pending",
            })
            email_trust.learn_contact(from_addr_lower, from_name, own_domains)
            for index, link in enumerate(links or []):
                if not isinstance(link, dict) or not link.get("url"):
                    continue
                email_store.add_link({
                    "id": hashlib.sha256(f"{storage_id}:{index}:{link['url']}".encode()).hexdigest()[:24],
                    "message_id": storage_id,
                    "url": str(link.get("url"))[:4000],
                    "display_text": str(link.get("display_text") or "")[:500],
                    "domain": re.sub(r"^https?://", "", str(link.get("url")), flags=re.I).split("/", 1)[0][:255],
                    "link_type": "source",
                    "risk_label": "unknown",
                    "extract_status": "extracted",
                })
        else:
            trust_result = {}
            risk_result = {}

        rule_result = classify_rule(email_data)

        if HAS_MODULES and from_addr:
            email_contacts.learn_contact(from_addr, from_name)

        if HAS_MODULES and rule_result.get("action") != "skip":
            thread_id = email_thread_tracker.update_thread_on_reply(from_addr, subject, (body or "")[:200])

        if HAS_V3:
            email_store.update_message_fields(storage_id, {
                "rule_category": rule_result.get("category"),
                "importance": rule_result.get("priority") if rule_result.get("priority") != "skip" else "low",
            })

        production_route_active = bool(
            HAS_V3
            and hasattr(email_delivery, "production_route_enabled")
            and email_delivery.production_route_enabled()
        )

        if rule_result.get("action") == "skip" and not production_route_active:
            seen[key] = True
            updated = True
            if HAS_V3:
                email_store.update_message_fields(storage_id, {"push_status": "skipped"})
                try:
                    email_delivery.observe_shadow_only(
                        email_data, rule_result, acct, legacy_reason="legacy_rule_skip"
                    )
                except Exception as exc:
                    try:
                        import logging
                        logging.getLogger(__name__).warning(
                            "Hermes Email Watchdog legacy-skip shadow observation failed: %r", exc
                        )
                    except Exception:
                        pass
            continue

        jobs.append({
            "email_data": email_data,
            "rule_result": rule_result,
            "acct": acct,
            "subject": subject,
            "seen_key": key,
        })

    if jobs:
        _prewarm_semantics(jobs)
        for job in jobs:
            try:
                alert, urgent = _deliver_and_notify(job)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("email processing failed: %r", exc)
                continue
            # Only now is the message genuinely handled; marking it seen
            # earlier turned a delivery failure into permanent mail loss.
            seen[job.get("seen_key") or job["email_data"].get("id")] = True
            updated = True
            if not alert:
                continue
            if urgent:
                alerts.insert(0, alert)
            else:
                alerts.append(alert)

    if updated:
        save_seen(seen)
    try:
        import logging
        logging.getLogger(__name__).warning(
            'Hermes Email Watchdog: %s path=%s budget=%d',
            acct_name, 'session' if session is not None else 'himalaya',
            email_imap_session.login_count(budget_key) if HAS_IMAP_SESSION else 0,
        )
    except Exception:
        pass
    if session is not None:
        try:
            import logging
            logging.getLogger(__name__).warning(
                'Hermes Email Watchdog: %s direct imap stats connects=%s logins=%s lists=%s reads=%s dropped=%s',
                acct_name, session.stats.get('connects'), session.stats.get('logins'),
                session.stats.get('lists'), session.stats.get('reads'), session.stats.get('missing_uid'),
            )
        except Exception:
            pass
    return alerts

def _due_reminder_alerts() -> list:
    """Due reminders for this poll; a collection failure must stay visible.

    Swallowing this exception silently (the previous bare ``except``) stopped
    every reminder forever with zero trace in the logs.
    """
    if not (HAS_V3 and hasattr(email_delivery, "collect_due_reminder_notifications")):
        return []
    try:
        return list(email_delivery.collect_due_reminder_notifications() or [])
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "due-reminder collection failed; no due alerts this poll: %r", exc
        )
        return []


# EMAIL_WATCHDOG_CHECK_FAILURE_COOLDOWN_V2
# The gateway reloads this module on EVERY poll (importlib.reload), so module
# level state cannot carry a cooldown across polls. Persist the per-account streak
# + last-emitted failure signature in the plugin state dir instead; it survives both
# reloads and restarts. V2 adds a consecutive-failure DEBOUNCE: a single blip that
# recovers next poll stays silent, and success resets only the streak (not the
# cooldown memory), so a flapping account no longer re-alerts on every fail-after-
# success (#130 + the 2026-10-19 alert-frequency regression). A genuinely new
# failure class still surfaces at once.
_THROTTLE_UNTIL = {}
_LAST_ACCOUNT_SCAN = {}

_CHECK_FAILURE_COOLDOWN_SECONDS = int(
    os.getenv("HERMES_EMAIL_WATCHDOG_CHECK_FAILURE_COOLDOWN", "900") or "900"
)

# Consecutive failures of the SAME account required before a 检查失败 card is
# emitted. At the 45s poll cadence, N=3 means an outage must persist ~2min before
# alerting, so a single dropped TLS handshake that recovers on the next poll stays
# silent. Set to 1 to alert on the first failure (pre-debounce behaviour).
_CHECK_FAILURE_MIN_CONSECUTIVE = int(
    os.getenv("HERMES_EMAIL_WATCHDOG_CHECK_FAILURE_MIN_CONSECUTIVE", "3") or "3"
)


def _check_failure_state_path():
    return os.path.join(os.path.dirname(os.path.abspath(SEEN_FILE)), "check_failure_cooldown.json")


def _load_check_failure_state():
    try:
        with open(_check_failure_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_check_failure_state(state):
    try:
        path = _check_failure_state_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _failure_signature(exc):
    """Collapse a check failure to a coarse class so varying transport wording
    (cap / refused / TLS-eof / timeout) maps to ONE signature and stops the
    per-poll card spam, while a genuinely different failure still surfaces."""
    text = str(exc or "")
    m = re.search(r"rc=(-?\d+)", text)
    rc = int(m.group(1)) if m else 0
    klass = _classify_himalaya_failure(rc, "", text)
    if klass in ("transient", "config"):
        return klass
    norm = re.sub(r"\d+", "#", text)[:200]
    return "unknown:" + hashlib.sha256(norm.encode("utf-8", "replace")).hexdigest()[:12]


def _throttle_seconds(exc):
    """A provider that rejects logins needs a longer pause, not a faster retry.

    Gmail answers a burst of new connections with "Too many simultaneous
    connections". Retrying on the normal interval just re-enters the throttle,
    so the account never catches up; a longer pause lets the slots drain.
    """
    text = str(exc or "").lower()
    for needle in ("too many simultaneous", "rate limit", "throttl"):
        if needle in text:
            return int(_WATCHDOG_SETTINGS.get("throttle_backoff_seconds", 180))
    return 0


def _throttle_state_path():
    try:
        db = email_config.get_path('db')
    except Exception:
        db = ''
    base = Path(db).parent if db else Path(os.path.expanduser('~/.hermes'))
    return base / 'throttle_state.json'


def _load_throttle_state():
    try:
        return json.loads(_throttle_state_path().read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save_throttle_state(state):
    try:
        _throttle_state_path().parent.mkdir(parents=True, exist_ok=True)
        _throttle_state_path().write_text(json.dumps(state), encoding='utf-8')
    except Exception:
        pass

def _scan_state_path():
    try:
        db = email_config.get_path('db')
    except Exception:
        db = ''
    base = Path(db).parent if db else Path(os.path.expanduser('~/.hermes'))
    return base / 'scan_state.json'


def _load_scan_state():
    try:
        return json.loads(_scan_state_path().read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save_scan_state(state):
    try:
        _scan_state_path().parent.mkdir(parents=True, exist_ok=True)
        _scan_state_path().write_text(json.dumps(state), encoding='utf-8')
    except Exception:
        pass


def _migrate_seen_prefix(seen, old_prefix, new_prefix, acct_name):
    """Rewriting keys when the identity changes keeps history across a rename."""
    moved = [k for k in list(seen) if k.startswith(old_prefix)]
    if not moved:
        return 0
    for key in moved:
        seen[new_prefix + key[len(old_prefix):]] = seen.pop(key)
    try:
        save_seen(seen)
        import logging
        logging.getLogger(__name__).warning(
            """Hermes Email Watchdog: %s identity changed; migrated %d seen keys to %s""",
            acct_name, len(moved), new_prefix,
        )
    except Exception:
        pass
    return len(moved)


def _uidvalidity_path():
    return _scan_state_path().parent / "uidvalidity.json"


def _check_uidvalidity(acct_name, session):
    """A mailbox rebuild invalidates every UID. Detect it, clear seen for"""
    """that account and say so, otherwise old UIDs silently suppress new mail."""
    current = int(getattr(session, "uidvalidity", 0) or 0)
    if not current:
        return
    path = _uidvalidity_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    previous = int(state.get(acct_name, 0) or 0)
    if previous and previous != current:
        try:
            seen = load_seen()
            prefix = acct_name + ":"
            stale = [k for k in seen if k.startswith(prefix)]
            for key in stale:
                seen.pop(key, None)
            save_seen(seen)
        except Exception:
            stale = []
        try:
            import logging
            logging.getLogger(__name__).warning(
                """Hermes Email Watchdog: %s UIDVALIDITY changed (%s -> %s); cleared %d seen entries so new mail is not suppressed""",
                acct_name, previous, current, len(stale),
            )
        except Exception:
            pass
    if previous != current:
        state[acct_name] = current
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(state), encoding="utf-8")
        except Exception:
            pass


def _should_emit_check_failure(name, exc):
    """Debounce + rate-limit the 检查失败 card per account.

    Emits only after ``_CHECK_FAILURE_MIN_CONSECUTIVE`` consecutive failures of the
    same account, then caps repeats by the cooldown window. A single transient blip
    that recovers on the next poll no longer surfaces a card — the pre-debounce
    behaviour re-alerted on every fail-after-success because success wiped the whole
    cooldown entry. A genuinely different failure class bypasses both the streak
    threshold and the cooldown so a new problem surfaces at once.

    The persisted per-account entry carries ``consecutive`` (streak length),
    ``signature`` (class of the last EMITTED alert) and ``ts`` (when it was
    emitted). Returns True when this failure should surface now.
    """
    sig = _failure_signature(exc)
    state = _load_check_failure_state()
    now = time.time()
    entry = state.get(name)
    if not isinstance(entry, dict):
        entry = {}
    try:
        consecutive = int(entry.get("consecutive", 0) or 0) + 1
    except Exception:
        consecutive = 1
    entry["consecutive"] = consecutive

    prev_sig = entry.get("signature")
    try:
        prev_ts = float(entry.get("ts") or 0)
    except Exception:
        prev_ts = 0.0

    signature_changed = prev_sig is not None and prev_sig != sig

    emit = False
    if signature_changed:
        emit = True
    elif _CHECK_FAILURE_MIN_CONSECUTIVE <= 1 or consecutive >= _CHECK_FAILURE_MIN_CONSECUTIVE:
        if (
            _CHECK_FAILURE_COOLDOWN_SECONDS <= 0
            or prev_ts == 0
            or (now - prev_ts) >= _CHECK_FAILURE_COOLDOWN_SECONDS
        ):
            emit = True

    if emit:
        entry["signature"] = sig
        entry["ts"] = now
    state[name] = entry
    _save_check_failure_state(state)
    return emit


def _note_check_success(name):
    """Reset the consecutive-failure streak on success WITHOUT wiping the cooldown
    memory (signature/ts). Wiping the whole entry — the previous behaviour — let a
    flapping account (fail -> ok -> fail) re-arm and re-alert on every blip. Keeping
    ts means the cooldown still caps repeat alerts across a flap; only the streak
    counter resets, so a fresh outage must again prove N consecutive failures."""
    try:
        state = _load_check_failure_state()
        entry = state.get(name)
        if isinstance(entry, dict) and int(entry.get("consecutive", 0) or 0) != 0:
            entry["consecutive"] = 0
            state[name] = entry
            _save_check_failure_state(state)
    except Exception:
        pass


def main():
    _reset_output_metadata()
    due_alerts = _due_reminder_alerts()
    if is_sleep_time():
        _LAST_OUTPUT_NOTIFICATIONS.extend(str(item) for item in due_alerts if item)
        return "\n\n---\n\n".join(due_alerts)

    all_alerts = list(due_alerts)
    accounts_seen = set()

    try:
        _now = time.time()
        _THROTTLE_UNTIL.update({k: v for k, v in _load_throttle_state().items() if v > _now})
    except Exception:
        pass
    try:
        _LAST_ACCOUNT_SCAN.update(_load_scan_state())
    except Exception:
        pass
    skipped_accounts = []
    for acct in ACCOUNTS:
        _pause_name = str(acct.get('label') or acct.get('name') or acct.get('id') or 'account')
        _min_interval = float(acct.get('min_interval_seconds') or 0)
        if _min_interval and (time.time() - _LAST_ACCOUNT_SCAN.get(_pause_name, 0)) < _min_interval:
            skipped_accounts.append((_pause_name, "interval"))
            continue
        _LAST_ACCOUNT_SCAN[_pause_name] = time.time()
        try:
            _save_scan_state(_LAST_ACCOUNT_SCAN)
        except Exception:
            pass
        if _THROTTLE_UNTIL.get(_pause_name, 0) > time.time():
            skipped_accounts.append((_pause_name, "throttled"))
            continue
        name = acct.get("label") or acct.get("name") or acct.get("id") or "account"
        try:
            acct_alerts = check_account(acct)
            if acct_alerts:
                all_alerts.extend(acct_alerts)
                accounts_seen.add(name)
            _note_check_success(name)
        except Exception as e:
            pause = _throttle_seconds(e)
            if pause:
                _THROTTLE_UNTIL[name] = time.time() + pause
                _save_throttle_state(_THROTTLE_UNTIL)
                try:
                    import logging
                    logging.getLogger(__name__).warning(
                        'Hermes Email Watchdog: %s throttled, pausing %.0fs', name, pause
                    )
                except Exception:
                    pass
            if _should_emit_check_failure(name, e):
                all_alerts.append(f"### ⚠️ {name} 检查失败\n\n{e}")
            accounts_seen.add(name)

    if skipped_accounts:
        try:
            import logging
            logging.getLogger(__name__).warning(
                "Hermes Email Watchdog: accounts not checked this scan: %s",
                ", ".join("%s(%s)" % (n, r) for n, r in skipped_accounts),
            )
        except Exception:
            pass

    if not all_alerts:
        return ""

    # Each message retains its own category, mailbox and timestamps. Batching
    # is a transport detail and must not replace them with the replay time.
    _LAST_OUTPUT_NOTIFICATIONS.extend(str(item) for item in all_alerts if item)
    return "\n\n---\n\n".join(all_alerts)


if __name__ == "__main__":
    output = main()
    if output:
        print(output)
