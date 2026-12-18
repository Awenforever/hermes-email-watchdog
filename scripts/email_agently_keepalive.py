#!/usr/bin/env python3
"""Periodic OAuth keepalive for Agently CLI credentials.

The watchdog hook loop calls :func:`tick` once per scan; the module decides
whether the refresh interval has elapsed, forces ``agently-cli auth refresh``
for each configured Agently workspace, and returns edge-triggered alerts that
the hook enqueues into the normal notification outbox.

A missing CLI or a workspace that was never logged in is a silent no-op.
Definitive credential failures (``invalid_grant``) alert once per failure
cycle; transient transport failures alert only after consecutive failures.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

MARKER = "EMAIL_WATCHDOG_AGENTLY_KEEPALIVE_V1"
STATE_VERSION = 1
STATE_FILENAME = "agently_keepalive.json"

DEFAULT_ENABLED = True
DEFAULT_INTERVAL_HOURS = 12.0
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_WORKSPACES = ("hermes",)
DEFAULT_ALERT_ON_FAILURE = True
TRANSIENT_ALERT_THRESHOLD = 2
DEFAULT_RETRY_MINUTES = 15.0
DEFINITIVE_STATUSES = {"invalid_grant", "credential_store_unwritable"}
DEFINITIVE_ERROR_TYPES = {"invalid_grant", "credential_store_unwritable", "ownership_drift"}

_SECRET_RE = re.compile(r"(?i)((?:access_token|refresh_token|id_token|token|bearer|authorization)\s*[:=]\s*)\S+")


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _load_full_config(config: Mapping[str, Any] | None) -> Dict[str, Any]:
    if isinstance(config, Mapping):
        return dict(config)
    try:
        import email_config
        return dict(email_config.load_config() or {})
    except Exception:
        return {}


def settings(config: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    """Resolve the additive ``agently_keepalive`` block with safe defaults."""
    raw = _load_full_config(config)
    block = raw.get("agently_keepalive")
    block = dict(block) if isinstance(block, Mapping) else {}

    workspaces_raw = block.get("workspaces", DEFAULT_WORKSPACES)
    if isinstance(workspaces_raw, str):
        workspaces_raw = [part.strip() for part in workspaces_raw.split(",")]
    workspaces: List[str] = []
    if isinstance(workspaces_raw, Iterable):
        for item in workspaces_raw:
            name = str(item or "").strip()
            if name and name not in workspaces:
                workspaces.append(name[:64])
    workspaces = workspaces[:16]

    interval = _as_float(block.get("interval_hours"), DEFAULT_INTERVAL_HOURS)
    if interval < 0:
        interval = 0.0
    timeout = _as_float(block.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS)
    timeout = max(5.0, min(timeout, 120.0))
    retry = _as_float(block.get("retry_minutes"), DEFAULT_RETRY_MINUTES)
    retry = max(1.0, min(retry, 240.0))

    return {
        "enabled": _as_bool(block.get("enabled"), DEFAULT_ENABLED),
        "interval_hours": interval,
        "timeout_seconds": timeout,
        "retry_minutes": retry,
        "workspaces": workspaces,
        "alert_on_failure": _as_bool(block.get("alert_on_failure"), DEFAULT_ALERT_ON_FAILURE),
        "cli": str(block.get("cli") or "").strip(),
    }


def default_state_path() -> Path:
    root = os.getenv("HERMES_EMAIL_WATCHDOG_STATE_ROOT")
    if not root:
        home = os.getenv("HERMES_HOME") or str(Path.home() / ".hermes")
        root = str(Path(home) / "plugin-data" / "hermes-email-watchdog")
    return Path(root) / STATE_FILENAME


def _now_dt(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return now


def _iso(now: datetime | None = None) -> str:
    return _now_dt(now).isoformat(timespec="seconds")


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _load_state(path: Path) -> Dict[str, Any]:
    fresh = {"version": STATE_VERSION, "last_tick_at": "", "last_result": "", "stores": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fresh
    if not isinstance(raw, dict):
        return fresh
    state = dict(fresh)
    state["last_tick_at"] = str(raw.get("last_tick_at") or "")
    state["last_result"] = str(raw.get("last_result") or "")
    stores = raw.get("stores")
    if isinstance(stores, dict):
        state["stores"] = {
            str(key): dict(value) for key, value in stores.items() if isinstance(value, dict)
        }
    return state


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True)
    tmp.write_text(payload, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


@contextlib.contextmanager
def _state_lock(path: Path):
    fd = None
    try:
        import portable_lock
    except Exception:
        portable_lock = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name("." + path.name + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        fd = None
    try:
        if fd is not None and portable_lock is not None:
            try:
                portable_lock.acquire_file_lock(fd)
            except Exception:
                pass
        yield
    finally:
        if fd is not None:
            try:
                if portable_lock is not None:
                    portable_lock.release_file_lock(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _sanitize_error(value: Any, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    text = _SECRET_RE.sub(r"\1<redacted>", text)
    return text[:limit]


def _parse_cli_json(stdout: Any) -> Optional[Dict[str, Any]]:
    text = str(stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            parsed, _end = decoder.raw_decode(text[idx:])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return None


def _resolve_cli(cfg: Mapping[str, Any]) -> str:
    for candidate in (
        os.getenv("HERMES_EMAIL_WATCHDOG_AGENTLY_CLI", "").strip(),
        str(cfg.get("cli") or "").strip(),
        shutil.which("agently-cli") or "",
        shutil.which("agently") or "",
        "/usr/local/bin/agently-cli" if os.name != "nt" else "",
    ):
        if not candidate:
            continue
        if os.path.sep in candidate or (os.path.altsep and os.path.altsep in candidate):
            if Path(candidate).exists():
                return candidate
            continue
        return candidate
    return ""


def _build_env(workspace: str, base_env: Mapping[str, str] | None = None) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["AGENTLY_WORKSPACE"] = workspace
    env.pop("HERMES_SESSION_ID", None)
    return env


def _current_uid() -> Optional[int]:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        return None
    try:
        return int(getter())
    except Exception:
        return None


def _store_entries(workspace: str, base_env: Mapping[str, str] | None = None) -> List[tuple[str, Path]]:
    env = os.environ if base_env is None else base_env
    home = str(env.get("HOME") or env.get("HERMES_HOME") or "")
    if not home:
        try:
            home = str(Path.home())
        except Exception:
            home = ""
    if not home:
        return []
    root = Path(home)
    share = root / ".local" / "share" / "agently-cli"
    ws_share = share / "agents" / workspace
    cfg = root / ".agently-cli"
    ws_cfg = cfg / "agents" / workspace
    return [
        ("file", ws_share / "bootstrap_token.enc"),
        ("file", ws_cfg / "config.json"),
        ("file", share / "master.key"),
        ("file", ws_share / "master.key"),
        ("file", ws_cfg / "update-state.json"),
        ("dir", ws_share),
        ("dir", ws_cfg),
        ("dir", share),
        ("dir", cfg),
    ]


def inspect_store(
    workspace: str,
    *,
    base_env: Mapping[str, str] | None = None,
    expected_uid: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Cheap local credential-store preflight (no network, no token reads).

    Detects ownership drift and non-readable/non-writable canonical paths before
    invoking the CLI. This catches an accidental root-run agently-cli (which
    rewrites the token store as root:root 0600) within one watchdog scan, and
    refuses to run refresh under a different uid than the existing store.
    A workspace with no store yet is intentionally silent (never logged in).
    """
    if expected_uid is None:
        expected_uid = _current_uid()
    issues: List[str] = []
    for kind, path in _store_entries(workspace, base_env):
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            issues.append(f"{path}: stat failed ({exc.strerror or exc})")
            continue
        mode = st.st_mode & 0o777
        if expected_uid is not None and st.st_uid != expected_uid:
            issues.append(
                f"{path}: owner uid={st.st_uid} gid={st.st_gid} mode={mode:o}, "
                f"current process uid={expected_uid}; ownership must match the process user"
            )
            continue
        wanted = os.R_OK | os.W_OK | (os.X_OK if kind == "dir" else 0)
        if not os.access(path, wanted):
            uid_text = str(expected_uid) if expected_uid is not None else "?"
            issues.append(
                f"{path}: not readable/writable by current process uid={uid_text} "
                f"(owner uid={st.st_uid} gid={st.st_gid} mode={mode:o})"
            )
    if not issues:
        return None
    owner_issue = any("ownership must match the process user" in item for item in issues)
    return {
        "status": "credential_store_unwritable",
        "error_type": "ownership_drift" if owner_issue else "credential_store_unwritable",
        "error": _sanitize_error("; ".join(issues[:4])),
    }


def refresh_store(
    workspace: str,
    cli_path: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    runner: Callable[..., Any] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    """Force one ``agently-cli auth refresh`` for a single workspace."""
    runner = runner or subprocess.run
    env = _build_env(workspace, base_env)
    cmd = [cli_path, "auth", "refresh"]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "error_type": "timeout", "error": f"auth refresh timed out after {timeout:g}s"}
    except Exception as exc:
        return {"status": "error", "error_type": "runner_error", "error": _sanitize_error(repr(exc))}

    stdout = getattr(proc, "stdout", "")
    stderr = getattr(proc, "stderr", "")
    returncode = getattr(proc, "returncode", 0)
    payload = _parse_cli_json(stdout)
    if not isinstance(payload, dict):
        detail = _sanitize_error(stderr or stdout or f"exit code {returncode}")
        return {"status": "error", "error_type": f"exit_{returncode}", "error": detail}
    if payload.get("ok") is True:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        return {
            "status": "ok",
            "error_type": "",
            "error": "",
            "expires_at": str(data.get("expires_at") or ""),
            "refresh_at": str(data.get("refresh_at") or ""),
            "granted_at": str(data.get("granted_at") or ""),
            "token_status": str(data.get("token_status") or ""),
            "storage": str(data.get("storage") or ""),
        }
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    error_type = _sanitize_error(error.get("type") or "error", 80)
    message = str(error.get("message") or "")
    lowered = message.lower()
    if (
        error_type == "invalid_grant"
        or "invalid or expired" in lowered
        or "re-authenticate" in lowered
        or "reauth" in lowered
    ):
        status = "invalid_grant"
    elif (
        error_type in {"credential_store_unwritable", "ownership_drift"}
        or "permission denied" in lowered
        or "credential_store" in error_type.lower()
    ):
        status = "credential_store_unwritable"
    elif error_type == "auth" or "authorization required" in lowered or "not logged in" in lowered:
        status = "not_logged_in"
    else:
        status = "error"
    return {"status": status, "error_type": error_type, "error": _sanitize_error(message or error_type)}


def _failure_reason(status: str, error_type: str) -> str:
    if status == "invalid_grant":
        return "refresh token 已失效（invalid_grant）"
    if status == "credential_store_unwritable" or error_type in {"credential_store_unwritable", "ownership_drift"}:
        return "凭据库不可读写（常见原因：曾被 root 运行 agently-cli 改写属主/权限）"
    if status == "not_logged_in":
        return "凭据不存在或未登录"
    if status == "timeout":
        return "刷新请求超时"
    return f"刷新返回错误（{error_type or 'error'}）"


def _remediation(status: str, error_type: str) -> str:
    if status == "credential_store_unwritable" or error_type in {"credential_store_unwritable", "ownership_drift"}:
        return (
            "先确认凭据路径属主为运行 Hermes 的服务用户（容器内通常 hermes:hermes 10000），"
            "修复属主后再重试 auth refresh；不要以 root 运行 agently-cli。"
            "若修复后仍 invalid_grant，再用同一服务用户、HOME=/opt/data、AGENTLY_WORKSPACE=hermes 重新完成一次 auth login。"
        )
    if status == "invalid_grant":
        return (
            "重新完成一次 Agently 设备登录授权（auth login），登录与刷新必须使用同一服务用户和 workspace；"
            "保活任务恢复后会自动清除告警。"
        )
    return "保活会在 retry_minutes（默认 15 分钟）后自动重试；连续失败两次仍失败会告警，恢复后自动清除告警状态。"


def _alert_text(
    workspace: str,
    status: str,
    error_type: str,
    alert_id: str,
    failures: int,
    error: str = "",
) -> str:
    lines = [
        "⚠️ **Agently 授权保活失败**",
        "",
        f"- workspace：`{workspace}`",
        f"- 状态：{_failure_reason(status, error_type)}",
        f"- 首次发现：{alert_id}",
        f"- 连续失败：{failures} 次",
    ]
    if error:
        lines.append(f"- 详情：{error}")
    lines += [
        "",
        "影响：该 workspace 的 Agently 发信将无法投递；周期性刷新无法恢复失效的 refresh token。",
        f"处理：{_remediation(status, error_type)}",
    ]
    return "\n".join(lines)


def _update_store(
    workspace: str,
    previous: Mapping[str, Any],
    result: Mapping[str, Any],
    now_iso: str,
    alert_on_failure: bool,
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    prev = dict(previous or {})
    status = str(result.get("status") or "error")
    entry: Dict[str, Any] = {
        "status": status,
        "last_attempt_at": now_iso,
        "last_ok_at": str(prev.get("last_ok_at") or ""),
        "expires_at": str(prev.get("expires_at") or ""),
        "refresh_at": str(prev.get("refresh_at") or ""),
        "granted_at": str(prev.get("granted_at") or ""),
        "token_status": str(prev.get("token_status") or ""),
        "error_type": "",
        "error": "",
        "consecutive_failures": 0,
        "alert_id": str(prev.get("alert_id") or ""),
        "last_alert_at": str(prev.get("last_alert_at") or ""),
    }
    if status == "ok":
        entry.update({
            "last_ok_at": now_iso,
            "expires_at": str(result.get("expires_at") or ""),
            "refresh_at": str(result.get("refresh_at") or ""),
            "granted_at": str(result.get("granted_at") or ""),
            "token_status": str(result.get("token_status") or "valid"),
            "consecutive_failures": 0,
            "alert_id": "",
        })
        return entry, None

    error_type = str(result.get("error_type") or status)
    previously_healthy = bool(prev.get("last_ok_at")) or str(prev.get("status") or "") == "ok"
    if status in DEFINITIVE_STATUSES or error_type in DEFINITIVE_ERROR_TYPES:
        failures = int(prev.get("consecutive_failures") or 0) + 1
        alertable = True
    elif status == "not_logged_in":
        # A workspace that was never logged in is simply unused: stay silent
        # and do not accumulate failure counts. Losing credentials after a
        # healthy state is a real failure and must alert.
        failures = int(prev.get("consecutive_failures") or 0) + 1 if previously_healthy else 0
        alertable = previously_healthy
    else:
        failures = int(prev.get("consecutive_failures") or 0) + 1
        alertable = failures >= TRANSIENT_ALERT_THRESHOLD

    entry.update({
        "error_type": error_type,
        "error": str(result.get("error") or ""),
        "consecutive_failures": failures,
    })

    alert = None
    if alertable and alert_on_failure and not entry["alert_id"]:
        alert_id = now_iso
        entry["alert_id"] = alert_id
        entry["last_alert_at"] = alert_id
        alert = {
            "workspace": workspace,
            "status": status,
            "error_type": error_type,
            "alert_id": alert_id,
            "text": _alert_text(workspace, status, error_type, alert_id, failures, str(result.get("error") or "")),
            "metadata": {
                "kind": "agently_keepalive_alert",
                "workspace": workspace,
                "status": status,
                "error_type": error_type,
                "alert_id": alert_id,
            },
        }
    return entry, alert


def summarize(state: Mapping[str, Any], cfg: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    stores = state.get("stores") if isinstance(state.get("stores"), Mapping) else {}
    summary: Dict[str, Any] = {
        "enabled": bool((cfg or {}).get("enabled", DEFAULT_ENABLED)),
        "interval_hours": (cfg or {}).get("interval_hours", DEFAULT_INTERVAL_HOURS),
        "retry_minutes": (cfg or {}).get("retry_minutes", DEFAULT_RETRY_MINUTES),
        "workspaces": list((cfg or {}).get("workspaces") or []),
        "last_tick_at": str(state.get("last_tick_at") or ""),
        "last_result": str(state.get("last_result") or ""),
        "stores": {},
    }
    for workspace, value in stores.items():
        if not isinstance(value, Mapping):
            continue
        summary["stores"][str(workspace)] = {
            "status": str(value.get("status") or ""),
            "last_attempt_at": str(value.get("last_attempt_at") or ""),
            "last_ok_at": str(value.get("last_ok_at") or ""),
            "expires_at": str(value.get("expires_at") or ""),
            "refresh_at": str(value.get("refresh_at") or ""),
            "error_type": str(value.get("error_type") or ""),
            "consecutive_failures": int(value.get("consecutive_failures") or 0),
            "alerted": bool(value.get("alert_id")),
        }
    return summary


def _stores_attention(stores: Any) -> bool:
    if not isinstance(stores, Mapping):
        return False
    for value in stores.values():
        if not isinstance(value, Mapping):
            continue
        status = str(value.get("status") or "")
        error_type = str(value.get("error_type") or "")
        if status in {"invalid_grant", "credential_store_unwritable", "error", "timeout"} or error_type in DEFINITIVE_ERROR_TYPES:
            return True
        if status == "not_logged_in" and int(value.get("consecutive_failures") or 0) > 0:
            return True
    return False


def _state_attention(state: Mapping[str, Any]) -> bool:
    if str(state.get("last_result") or "") == "attention":
        return True
    return _stores_attention(state.get("stores"))


def _is_due(
    state: Mapping[str, Any],
    interval_hours: float,
    now: datetime,
    retry_minutes: float = DEFAULT_RETRY_MINUTES,
) -> bool:
    last = _parse_time(state.get("last_tick_at"))
    if last is None:
        return True
    try:
        elapsed = (now - last).total_seconds()
    except Exception:
        return True
    if elapsed < 0:
        return True
    if _state_attention(state):
        return elapsed >= max(0.0, float(retry_minutes)) * 60.0
    return elapsed >= max(0.0, float(interval_hours)) * 3600.0


def tick(
    config: Mapping[str, Any] | None = None,
    *,
    state_path: str | Path | None = None,
    now: datetime | None = None,
    runner: Callable[..., Any] | None = None,
    force: bool = False,
    base_env: Mapping[str, str] | None = None,
) -> Dict[str, Any]:
    """Refresh due Agently workspaces and return alerts to enqueue.

    A cheap local store preflight runs on every watchdog scan (no network), so
    ownership/permission drift raises an immediate edge alert even between the
    12-hour refresh cadence. After any failure the next attempt uses
    retry_minutes (default 15) instead of waiting a full interval; once a local
    ownership problem is fixed, the very next scan retries immediately.
    """
    cfg = settings(config)
    path = Path(state_path) if state_path else default_state_path()
    now_dt = _now_dt(now)
    now_iso = _iso(now_dt)

    with _state_lock(path):
        state = _load_state(path)
        if not cfg["enabled"]:
            return {"ran": False, "reason": "disabled", "alerts": [], "summary": summarize(state, cfg)}
        cli_path = _resolve_cli(cfg)
        if not cli_path or not cfg["workspaces"]:
            return {
                "ran": False,
                "reason": "cli_missing" if not cli_path else "no_workspaces",
                "alerts": [],
                "summary": summarize(state, cfg),
            }
        stores = state.setdefault("stores", {})
        workspaces = list(cfg["workspaces"])
        preflight = {workspace: inspect_store(workspace, base_env=base_env) for workspace in workspaces}
        due = force or _is_due(state, cfg["interval_hours"], now_dt, cfg["retry_minutes"])

        if not due:
            new_failures: List[tuple[str, Dict[str, Any]]] = []
            for workspace in workspaces:
                issue = preflight.get(workspace)
                if not issue:
                    continue
                prev = stores.get(workspace) if isinstance(stores.get(workspace), Mapping) else {}
                same = (
                    str(prev.get("status") or "") == str(issue.get("status") or "")
                    and str(prev.get("error_type") or "") == str(issue.get("error_type") or "")
                )
                if not same:
                    new_failures.append((workspace, issue))
            if new_failures:
                alerts: List[Dict[str, Any]] = []
                for workspace, issue in new_failures:
                    entry, alert = _update_store(
                        workspace,
                        stores.get(workspace) or {},
                        issue,
                        now_iso,
                        cfg["alert_on_failure"],
                    )
                    stores[workspace] = entry
                    if alert is not None:
                        alerts.append(alert)
                state["last_tick_at"] = now_iso
                state["last_result"] = "attention" if _stores_attention(stores) else "ok"
                _save_state(path, state)
                return {
                    "ran": True,
                    "reason": "store_preflight_failed",
                    "alerts": alerts,
                    "summary": summarize(state, cfg),
                }
            recovered_local = False
            for workspace in workspaces:
                if preflight.get(workspace) is not None:
                    continue
                prev = stores.get(workspace) if isinstance(stores.get(workspace), Mapping) else {}
                if str(prev.get("error_type") or "") in {"credential_store_unwritable", "ownership_drift"}:
                    recovered_local = True
                    break
            if not recovered_local:
                return {"ran": False, "reason": "not_due", "alerts": [], "summary": summarize(state, cfg)}

        alerts = []
        refreshed = False
        for workspace in workspaces:
            issue = preflight.get(workspace)
            if issue is not None:
                result = issue
            else:
                refreshed = True
                result = refresh_store(
                    workspace,
                    cli_path,
                    timeout=cfg["timeout_seconds"],
                    runner=runner,
                    base_env=base_env,
                )
            entry, alert = _update_store(
                workspace,
                stores.get(workspace) or {},
                result,
                now_iso,
                cfg["alert_on_failure"],
            )
            stores[workspace] = entry
            if alert is not None:
                alerts.append(alert)
        state["last_tick_at"] = now_iso
        state["last_result"] = "attention" if _stores_attention(stores) else "ok"
        _save_state(path, state)
        return {
            "ran": True,
            "reason": "refreshed" if refreshed else "store_preflight_failed",
            "alerts": alerts,
            "summary": summarize(state, cfg),
        }


def _main(argv: List[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Refresh Agently CLI credentials (keepalive).")
    parser.add_argument("--force", action="store_true", help="ignore interval_hours")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--state", default="", help="override keepalive state path")
    args = parser.parse_args(argv)

    result = tick(state_path=args.state or None, force=args.force)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        summary = result.get("summary") or {}
        print(f"ran={result.get('ran')} reason={result.get('reason')} last_tick_at={summary.get('last_tick_at')}")
        for workspace, info in (summary.get("stores") or {}).items():
            print(f"  {workspace}: {info.get('status')} expires_at={info.get('expires_at')} error_type={info.get('error_type')}")
        for alert in result.get("alerts") or []:
            print("ALERT:", alert.get("text", "").splitlines()[0], alert.get("workspace"))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
