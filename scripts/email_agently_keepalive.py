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

    return {
        "enabled": _as_bool(block.get("enabled"), DEFAULT_ENABLED),
        "interval_hours": interval,
        "timeout_seconds": timeout,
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
    elif error_type == "auth" or "authorization required" in lowered or "not logged in" in lowered:
        status = "not_logged_in"
    else:
        status = "error"
    return {"status": status, "error_type": error_type, "error": _sanitize_error(message or error_type)}


def _failure_reason(status: str, error_type: str) -> str:
    if status == "invalid_grant":
        return "refresh token 已失效（invalid_grant）"
    if status == "not_logged_in":
        return "凭据不存在或未登录"
    if status == "timeout":
        return "刷新请求超时"
    return f"刷新返回错误（{error_type or 'error'}）"


def _alert_text(workspace: str, status: str, error_type: str, alert_id: str, failures: int) -> str:
    lines = [
        "⚠️ **Agently 授权保活失败**",
        "",
        f"- workspace：`{workspace}`",
        f"- 状态：{_failure_reason(status, error_type)}",
        f"- 首次发现：{alert_id}",
        f"- 连续失败：{failures} 次",
        "",
        "影响：该 workspace 的 Agently 发信将无法投递；周期性刷新无法恢复失效的 refresh token。",
        "处理：重新完成一次 Agently 设备登录授权（auth login），保活任务恢复后会自动清除告警。",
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
    if status == "invalid_grant":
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
            "text": _alert_text(workspace, status, error_type, alert_id, failures),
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


def _is_due(state: Mapping[str, Any], interval_hours: float, now: datetime) -> bool:
    last = _parse_time(state.get("last_tick_at"))
    if last is None:
        return True
    try:
        elapsed = (now - last).total_seconds()
    except Exception:
        return True
    if elapsed < 0:
        return True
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
    """Refresh due Agently workspaces and return alerts to enqueue."""
    cfg = settings(config)
    path = Path(state_path) if state_path else default_state_path()
    now_dt = _now_dt(now)
    now_iso = _iso(now_dt)

    with _state_lock(path):
        state = _load_state(path)
        if not cfg["enabled"]:
            return {"ran": False, "reason": "disabled", "alerts": [], "summary": summarize(state, cfg)}
        if not force and not _is_due(state, cfg["interval_hours"], now_dt):
            return {"ran": False, "reason": "not_due", "alerts": [], "summary": summarize(state, cfg)}
        cli_path = _resolve_cli(cfg)
        if not cli_path or not cfg["workspaces"]:
            return {
                "ran": False,
                "reason": "cli_missing" if not cli_path else "no_workspaces",
                "alerts": [],
                "summary": summarize(state, cfg),
            }

        alerts: List[Dict[str, Any]] = []
        stores = state.setdefault("stores", {})
        for workspace in cfg["workspaces"]:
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
        attention = bool(alerts) or any(
            str(v.get("status") or "") in {"invalid_grant", "error", "timeout"}
            or (str(v.get("status") or "") == "not_logged_in" and int(v.get("consecutive_failures") or 0) > 0)
            for v in stores.values()
            if isinstance(v, Mapping)
        )
        state["last_tick_at"] = now_iso
        state["last_result"] = "attention" if attention else "ok"
        _save_state(path, state)
        return {"ran": True, "reason": "refreshed", "alerts": alerts, "summary": summarize(state, cfg)}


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
