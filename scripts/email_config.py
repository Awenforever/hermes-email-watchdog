#!/usr/bin/env python3
"""Runtime configuration for Hermes Email Watchdog."""

import copy
import json
import os
import re
import sys
from pathlib import Path

HERMES_HOME_RAW = os.environ.get("HERMES_HOME", "~/.hermes")
HERMES_HOME = Path(os.path.expandvars(os.path.expanduser(HERMES_HOME_RAW)))
STATE_ROOT_RAW = os.environ.get(
    "HERMES_EMAIL_WATCHDOG_STATE_ROOT",
    HERMES_HOME_RAW.rstrip("/\\") + "/plugin-data/hermes-email-watchdog",
)
STATE_ROOT = Path(
    os.path.expandvars(
        os.path.expanduser(STATE_ROOT_RAW)
    )
)
CONFIG_PATH = os.environ.get("EMAIL_WATCHDOG_CONFIG", str(STATE_ROOT / "config.json"))

_STATE_ROOT_FROM_ENV = "HERMES_EMAIL_WATCHDOG_STATE_ROOT" in os.environ


def _state_path(*parts: str) -> str:
    """Join a state-root-relative path with platform-correct separators.

    An explicitly-pinned ``HERMES_EMAIL_WATCHDOG_STATE_ROOT`` is a real host
    path, so it is joined with ``os.path.join`` (native separators on every OS,
    matching ``pathlib``).  The built-in default instead stays a portable,
    forward-slash ``~``-literal so ``DEFAULT_CONFIG`` matches the checked-in
    hermetic template (``references/email_watchdog_config.template.json``)
    byte-for-byte on every platform.
    """
    base = STATE_ROOT_RAW.rstrip("/\\")
    if _STATE_ROOT_FROM_ENV:
        return os.path.join(base, *parts)
    return "/".join([base, *parts])


_WARNED = False
_CACHE = None

DEFAULT_CONFIG = {
    "version": 7,
    "default_account": "",
    "accounts": [],
    "paths": {
        "db": _state_path("email.db"),
        "seen": _state_path("seen.json"),
        "cache_dir": _state_path("email_cache"),
        "threads": _state_path("email_threads.json"),
        "contacts": _state_path("email_contacts.json"),
        "attachment_dir": _state_path("attachments"),
    },
    "watchdog": {
        "lookback": 5,
        "sleep_start": 0,
        "sleep_end": 6,
        "max_cached": 200,
        "seen_max_entries": 5000,
        
            "backfill_page_size": 20,
            "backfill_max_pages": 4,
            "scan_batch_limit": 6,
            "throttle_backoff_seconds": 180,
            "login_budget_per_hour": 60,
            "analysis_workers": 3,
    },
    # EMAIL_WATCHDOG_READABLE_GROUNDED_CORE_CONFIG_SHADOW_V1
    "semantic_engine": {
        "enabled": True,
        "mode": "shadow",
        # Hermes owns providers, credentials and fallback routing. Empty model
        # names inherit the profile's primary/fallback model; users may put any
        # model alias already configured in Hermes here to pin this plugin.
        "provider": "hermes",
        "provider_name": "",
        "endpoint": "",
        "api_key_env": "",
        "model": "",
        "fallback_model": "",
        # Explicit plugin pins are preferences, not a second provider registry.
        # If both pins are unavailable, return to Hermes' live default route.
        "inherit_default_on_failure": True,
        "timeout_seconds": 120,
        "temperature": 0.0,
        "max_body_chars": 16000,
        "max_parallel": 1,
        "cache_by_message_hash": True,
        "protocol": "readable_grounded_core_v1x",
        "num_thread": 5,
        # EMAIL_WATCHDOG_ADAPTIVE_OUTPUT_BUDGET_CONFIG_V1
        "num_predict_mode": "adaptive",
        "num_predict": 1800,
        "num_predict_simple": 700,
        "num_predict_standard": 1200,
        "num_predict_complex": 1800,
        "num_predict_hard_cap": 2048,
        "request_min_interval_seconds": 0.0,
    },
    # EMAIL_WATCHDOG_ADAPTIVE_RENDERER_CONFIG_SHADOW_V1
    "notification": {
        "renderer": "intelligent_v2",
        "mode": "production",
        "production_route_enabled": True,
        "all_mail_push": False,
        "legacy_fallback_enabled": True,
        "editorial_review_enabled": True,
        "editorial_review_version": "model_editorial_gate_v2a",
        "original_policy": "auto",
        "original_max_chars": 900,
        "show_priority": True,
        "show_category": True,
        "show_time": True,
        "show_debug_reason": False,
        "suppress_redundant_summary": True,
        # EMAIL_WATCHDOG_FAST_PATH_REGISTRY_V1: deterministic routing for
        # validated mail families (0.23.0 default-on). Set enabled=false or a
        # per-module false to return that mail to the LLM route.
        "fast_path": {
            "enabled": True,
            "modules": {},
        },
    },
    # EMAIL_WATCHDOG_SEMANTIC_MEMORY_CONFIG_SHADOW_V1
    "semantic_memory": {
        "enabled": True,
        "mode": "shadow",
        "max_examples": 5,
        "max_evidence_keys": 200,
        "learn_from_user_feedback_only": True,
        "runtime_activation": False,
    },
    # EMAIL_WATCHDOG_AGENTLY_KEEPALIVE_V1: periodic refresh of Agently CLI
    # OAuth credentials inside the watchdog loop (silent when CLI/workspace is
    # absent; per-scan ownership/permission preflight; fast retry and edge alerts
    # on invalid_grant/credential-store drift/timeout via the notification outbox).
    "agently_keepalive": {
        "enabled": True,
        "interval_hours": 12,
        "timeout_seconds": 30,
        "retry_minutes": 15,
        "workspaces": ["hermes"],
        "alert_on_failure": True,
        "cli": "",
    },
    "delivery": {
        "auto_download_attachments": True,
        "forward_attachments": True,
        "auto_forward_safe_attachments": True,
        "attachment_max_bytes": 25 * 1024 * 1024,
        "attachment_safe_extensions": [
            ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp",
            ".txt", ".csv", ".doc", ".docx", ".xls", ".xlsx",
            ".ppt", ".pptx", ".zip", ".7z",
        ],
        "create_reminders": True,
        "managed_cron": True,
        "reminder_offsets_minutes": [1440, 60],
        "calendar_path": _state_path("calendar", "email-watchdog.ics"),
        "timezone": "auto",
        "target": {
            "platform": "",
            "chat_id": "",
            "thread_id": "",
            "chat_type": "",
        },
    },
    "reply": {
        "outbound_enabled": False,
        "default_signature": "",
        "signatures": {},
        "confirmation_phrase": "确认发送",
        "cancel_phrase": "取消",
    },
    # Immutable release safety boundary. User config cannot override these.
    "safety": {
        "mailbox_read_only": True,
        "outbound_email_enabled": False,
        "mailbox_mutation_enabled": False,
    },
}


_UNDEFINED_ENV_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def _expand(value):
    if not isinstance(value, str):
        return value
    expanded = os.path.expandvars(os.path.expanduser(value))
    # os.path.expandvars leaves an undefined $VAR literal; that token would
    # otherwise become a real directory name and silently split state across two
    # roots. Fail loudly so a missing env var surfaces at config load instead.
    for match in _UNDEFINED_ENV_VAR.finditer(expanded):
        if match.group(1) not in os.environ:
            raise ValueError(
                "path references undefined environment variable "
                f"${match.group(1)}: {value!r}"
            )
    return expanded


def _himalaya_aliases(config_path):
    """Parse a Himalaya TOML config for account aliases.

    Returns (aliases, default_alias):
      aliases        -- account names under [accounts.X], in file order.
      default_alias  -- the alias flagged ``default = true``; if none is
                        flagged but there is exactly one alias, that alias;
                        otherwise "" (ambiguous -- caller must fail closed).

    Uses tomllib when available and falls back to a line scan so it also works
    on Python <3.11 or on TOML that tomllib rejects.
    """
    path = _expand(config_path) if isinstance(config_path, str) else config_path
    if not path or not os.path.isfile(path):
        return [], ""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return [], ""

    aliases, flagged = [], []
    try:
        import tomllib  # Python 3.11+

        data = tomllib.loads(text)
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if isinstance(accounts, dict):
            aliases = [str(name) for name in accounts.keys()]
            flagged = [
                str(name)
                for name, cfg in accounts.items()
                if isinstance(cfg, dict) and cfg.get("default") is True
            ]
        else:
            raise ValueError("no [accounts] table")
    except Exception:
        aliases, flagged = [], []
        current = None
        for line in text.splitlines():
            m = re.match(r"^\s*\[accounts\.([A-Za-z0-9_.\-]+)\]\s*$", line)
            if m:
                current = m.group(1)
                if current not in aliases:
                    aliases.append(current)
                continue
            if re.match(r"^\s*\[", line):
                current = None
                continue
            if current and re.match(r"^\s*default\s*=\s*true\b", line, re.IGNORECASE):
                if current not in flagged:
                    flagged.append(current)

    if len(flagged) == 1:
        return aliases, flagged[0]
    if len(aliases) == 1:
        return aliases, aliases[0]
    return aliases, ""


def _deep_merge(base, override):
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _apply_legacy_schema_keys(cfg):
    """plugin.yaml exposes a few knobs under different names than the"""
    """runtime uses. Honour the declared names instead of silently ignoring them."""
    aliases = {
        "managed_reminder_scheduler": "managed_cron",
    }
    delivery = cfg.setdefault("delivery", {})
    for declared, real in aliases.items():
        if declared in cfg:
            delivery[real] = bool(cfg.pop(declared))
    if "weekly_report_notifications" in cfg:
        delivery["weekly_report_notifications"] = bool(cfg.pop("weekly_report_notifications"))
    return cfg


def _normalize_account(account):
    acct = dict(account)
    acct.setdefault("id", str(acct.get("label") or acct.get("name") or acct.get("email") or "account").lower())
    acct.setdefault("label", acct.get("name") or acct["id"])
    acct.setdefault("name", acct.get("label") or acct["id"])
    acct.setdefault("enabled", True)
    if acct.get("himalaya_config") and not acct.get("config"):
        acct["config"] = acct["himalaya_config"]
    if acct.get("config") and not acct.get("himalaya_config"):
        acct["himalaya_config"] = acct["config"]
    for key in ("config", "himalaya_config"):
        if acct.get(key):
            acct[key] = _expand(acct[key])
    if not str(acct.get("himalaya_account") or "").strip():
        cfg = acct.get("himalaya_config") or acct.get("config")
        if cfg:
            _aliases, default_alias = _himalaya_aliases(cfg)
            if default_alias:
                acct["himalaya_account"] = default_alias
    # One long-lived read-only IMAP connection per account, with a NOOP
    # count check, replaces a fresh login every poll. Mail providers
    # throttle repeated logins (Gmail: too many simultaneous connections).
    # Opt out per account with idle_watch: false.
    if str(acct.get("backend") or "imap").strip().lower() == "imap":
        acct.setdefault("idle_watch", True)
        acct.setdefault("idle_interval", 5)
    acct.setdefault("display_name", acct.get("name") or acct.get("label") or acct.get("email", ""))
    return acct


def load_config() -> dict:
    global _CACHE, _WARNED
    if _CACHE is not None:
        return copy.deepcopy(_CACHE)

    path = _expand(CONFIG_PATH)
    data = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception as exc:
            if not _WARNED:
                print(f"email_config: failed to read {path}: {exc}; using defaults", file=sys.stderr)
                _WARNED = True
    elif not _WARNED:
        print(f"email_config: {path} not found; using built-in defaults", file=sys.stderr)
        _WARNED = True

    cfg = _deep_merge(DEFAULT_CONFIG, data)
    cfg = _apply_legacy_schema_keys(cfg)
    # Safety settings are immutable for the read-only release candidate.
    cfg["safety"] = copy.deepcopy(DEFAULT_CONFIG["safety"])
    cfg["accounts"] = [_normalize_account(a) for a in cfg.get("accounts", [])]
    cfg["paths"] = {k: _expand(v) for k, v in cfg.get("paths", {}).items()}
    _CACHE = cfg
    return copy.deepcopy(_CACHE)


def reset_cache():
    global _CACHE
    _CACHE = None


def get_accounts(enabled_only=True) -> list:
    accounts = load_config().get("accounts", [])
    return [a for a in accounts if a.get("enabled", True)] if enabled_only else accounts


def get_account_map() -> dict:
    result = {}
    for acct in get_accounts(False):
        for key in {acct.get("id"), acct.get("label"), acct.get("name")}:
            if key:
                result[str(key).lower()] = acct
    return result


def get_default_account() -> dict:
    cfg = load_config()
    default_id = str(cfg.get("default_account") or "").lower()
    amap = get_account_map()
    return amap.get(default_id) or (get_accounts(True)[0] if get_accounts(True) else {})


def get_path(name: str) -> str:
    return load_config().get("paths", {}).get(name, "")


def get_watchdog_settings() -> dict:
    return load_config().get("watchdog", {})


def get_llm_settings() -> dict:
    """Legacy view of the ONE model configuration.

    `semantic_engine` is the only model configuration the plugin keeps. The old
    `llm` block is retired: legacy callers read the same model/provider/timeout
    values, while the legacy analysis path stays disabled (the durable route
    owns analysis). Keeping this as a derived view is what prevents a second,
    silently divergent model setting from existing again.
    """
    semantic = dict(load_config().get("semantic_engine") or {})
    return {
        "enabled": False,
        "provider": semantic.get("provider", "hermes"),
        "model": semantic.get("model", ""),
        "fallback_model": semantic.get("fallback_model", ""),
        "temperature": semantic.get("temperature", 0.1),
        "max_tokens": int(semantic.get("num_predict_standard") or 1200),
        "timeout_seconds": int(semantic.get("timeout_seconds") or 300),
        "max_body_chars": int(semantic.get("max_body_chars") or 16000),
    }


def get_semantic_engine_settings() -> dict:
    """Return additive LLM-first semantic shadow settings."""
    return load_config().get("semantic_engine", {})


def get_notification_settings() -> dict:
    """Return additive Adaptive Renderer shadow settings."""
    return load_config().get("notification", {})


def get_semantic_memory_settings() -> dict:
    """Return additive semantic-memory shadow settings."""
    return load_config().get("semantic_memory", {})


def get_delivery_settings() -> dict:
    return load_config().get("delivery", {})


def get_safety_settings() -> dict:
    return load_config().get("safety", {})


def get_account_emails() -> list:
    return [a.get("email", "") for a in get_accounts(False) if a.get("email")]
