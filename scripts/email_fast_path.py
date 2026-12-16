#!/usr/bin/env python3
"""Deterministic fast-path registry for Hermes Email Watchdog.

One fast-path module owns exactly one well-defined email family whose
historical LLM decisions were stable enough to reproduce without a model:
verification codes, GitHub Actions failure notifications, Google account
security notices, npm publish confirmations and CITIC daily statements.

The router runs before the durable semantic model in the production delivery
route.  A confirmed match returns a complete SemanticDecisionV2 that replaces
both model passes (semantic + editorial).  Anything else -- unknown sender,
missing evidence, schema failure, disabled module or exception -- returns
``matched=False`` and the existing LLM route runs unchanged.

Module contract (see the ``email_fast_path_*`` modules):

* ``NAME`` -- stable module id used in settings and audit metadata.
* ``VERSION`` -- bumped whenever the module's decision policy changes.
* ``evaluate(email, features, facts, context)`` -> ``None`` or a mapping with
  ``decision`` (raw SemanticDecisionV2 draft), optional ``facts`` (bounded,
  non-secret match facts for audit) and ``reasons``.
"""
from __future__ import annotations

import importlib
import time
from typing import Any, Dict, List, Mapping

import email_config

MARKER = "EMAIL_WATCHDOG_FAST_PATH_REGISTRY_V1"
MODULE_MARKER = "EMAIL_WATCHDOG_FAST_PATH_MODULE_V1"

# Import order is evaluation order; modules own disjoint sender families so
# priority rarely matters, but a new module appended here is picked up without
# touching the router.
MODULE_IMPORTS = (
    "email_fast_path_code",
    "email_fast_path_github",
    "email_fast_path_google",
    "email_fast_path_npm",
    "email_fast_path_citic",
)


def settings(override: Mapping[str, Any] | None = None) -> Dict[str, Any]:
    """Resolve the fast-path switch block from notification settings.

    ``notification.fast_path`` is additive: ``enabled`` defaults to False so a
    release never changes production routing until the operator opts in.
    ``modules`` maps module NAME -> bool; a missing name means enabled.
    """
    try:
        raw = dict(email_config.get_notification_settings() or {})
    except Exception:
        raw = {}
    block = raw.get("fast_path")
    block = dict(block) if isinstance(block, Mapping) else {}
    module_map = block.get("modules")
    cfg: Dict[str, Any] = {
        "enabled": bool(block.get("enabled", False)),
        "modules": (
            {str(key): bool(value) for key, value in module_map.items()}
            if isinstance(module_map, Mapping) else {}
        ),
    }
    if isinstance(override, Mapping):
        if "enabled" in override:
            cfg["enabled"] = bool(override.get("enabled"))
        override_modules = override.get("modules")
        if isinstance(override_modules, Mapping):
            cfg["modules"].update({str(key): bool(value) for key, value in override_modules.items()})
    return cfg


def module_enabled(name: str, cfg: Mapping[str, Any] | None = None) -> bool:
    cfg = cfg if isinstance(cfg, Mapping) else settings()
    modules = cfg.get("modules") if isinstance(cfg.get("modules"), Mapping) else {}
    return bool(modules.get(str(name), True))


def registered_modules() -> List[Any]:
    """Import registered module files in evaluation order; never fail import."""
    modules: List[Any] = []
    for module_name in MODULE_IMPORTS:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        if getattr(module, "NAME", "") and callable(getattr(module, "evaluate", None)):
            modules.append(module)
    return modules


def module_catalog() -> List[Dict[str, str]]:
    catalog: List[Dict[str, str]] = []
    for module in registered_modules():
        doc = str(getattr(module, "__doc__", "") or "").strip()
        catalog.append({
            "name": str(getattr(module, "NAME", "")),
            "version": str(getattr(module, "VERSION", "")),
            "description": doc.splitlines()[0] if doc else "",
        })
    return catalog


def _card_code(value: Any) -> str:
    text = str(value or "").replace("\x00", "").strip()[:400].replace("`", "′").replace("\n", " ")
    return f"`{text}`"


def card_body(email: Mapping[str, Any], sections: str = "") -> str:
    """Build the deterministic card body below the canonical chrome.

    The sender/subject block mirrors ``email_assistant_composer`` so
    ``ensure_card_chrome`` only prepends the shared header/meta lines and every
    fast-path card keeps the same identity provenance as LLM-rendered cards.
    ``sections`` is the module's gold-style template (headings, bullet facts,
    quick-action links) rendered instead of LLM prose.
    """
    import email_identity

    email = dict(email or {})
    sender = email_identity.canonical_sender(email)
    subject = str(email.get("subject") or "").replace("\x00", "").strip()[:280] or "无主题"
    lines = [f"**发件人** {_card_code(sender)}", "", f"**主题** {_card_code(subject)}"]
    body = str(sections or "").strip()
    if body:
        lines.extend(["", body])
    return "\n".join(lines)


def build_facts(email: Mapping[str, Any], features: Mapping[str, Any]) -> Dict[str, Any]:
    """Deterministic facts shared with ``email_semantic_schema`` validation."""
    email = dict(email or {})
    features = dict(features or {})
    profile = features.get("attachment_profile") if isinstance(features.get("attachment_profile"), Mapping) else {}
    raw_attachments = email.get("attachments") or email.get("attachment_list") or []
    names: List[str] = []
    if isinstance(raw_attachments, list):
        for item in raw_attachments[:20]:
            if isinstance(item, Mapping):
                name = str(item.get("filename") or item.get("name") or item.get("path") or "").strip()
            else:
                name = str(item or "").strip()
            if name:
                names.append(name)
    present = bool(
        profile.get("has_attachments")
        or email.get("has_attachments")
        or email.get("has_attachment")
        or names
    )
    return {
        "attachments_present": present,
        "attachment_names": names,
        "sender_domain": str(features.get("sender_domain") or ""),
        "code_candidates": list(features.get("code_candidates") or [])[:8],
    }


def decision_draft(
    *,
    message_key: str,
    category: str,
    label: str = "",
    confidence: float = 0.95,
    importance: str = "normal",
    importance_reason: str = "",
    summary: str = "",
    summary_style: str = "paragraph",
    key_points: List[str] | None = None,
    content_mode: str = "summary_only",
    special_card: str = "none",
    original_policy: str = "none",
    original_reason: str = "",
    should_notify: bool = True,
    risk_level: str = "none",
    risk_notes: List[str] | None = None,
    action_required: bool = False,
    action_type: str = "",
    action_description: str = "",
    action_next_step: str = "",
    deadline_has: bool = False,
    deadline_datetime: str = "",
    deadline_date_text: str = "",
    deadline_confidence: float = 0.0,
    attachments_present: bool = False,
    attachments_policy: str = "none",
    attachments_important_names: List[str] | None = None,
    attachments_reason: str = "",
    source_fields: List[str] | None = None,
    uncertainties: List[str] | None = None,
) -> Dict[str, Any]:
    """Build a schema-complete SemanticDecisionV2 draft for a module match."""
    import email_semantic_schema

    label = label or str(email_semantic_schema.CATEGORIES.get(category) or category)
    notes = list(risk_notes or [])
    if risk_level == "none":
        notes = []
    paragraph = summary_style == "paragraph"
    return {
        "schema_version": 2,
        "message_key": message_key,
        "classification": {"category": category, "label": label, "confidence": float(confidence)},
        "importance": {"level": importance, "reason": importance_reason},
        "notification": {
            "should_notify": bool(should_notify),
            "content_mode": content_mode,
            "summary_style": summary_style,
            "summary": summary if paragraph else "",
            "key_points": [] if paragraph else list(key_points or []),
            "original_policy": original_policy if content_mode in {"summary_plus_original", "original_only"} else "none",
            "original_reason": original_reason if content_mode in {"summary_plus_original", "original_only"} else "",
            "special_card": special_card,
        },
        "action": {
            "required": bool(action_required),
            "type": action_type if action_required else "",
            "description": action_description if action_required else "",
            "next_step": action_next_step if action_required else "",
            "link_ids": [],
        },
        "deadline": {
            "has_deadline": bool(deadline_has),
            "datetime": deadline_datetime if deadline_has else "",
            "date_text": deadline_date_text if deadline_has else "",
            "confidence": float(deadline_confidence or 0.0) if deadline_has else 0.0,
        },
        "deadlines": [],
        "attachments": {
            "present": bool(attachments_present),
            "policy": attachments_policy if attachments_present else "none",
            "important_names": list(attachments_important_names or []) if attachments_present else [],
            "reason": attachments_reason if attachments_present else "",
        },
        "risk": {"level": risk_level, "notes": notes},
        "reminders": [],
        "memory_observation": {
            "sender_preference_candidate": None,
            "topic_tags": [],
            "user_preference_candidate": None,
        },
        "evidence": {
            "source_fields": list(source_fields or ["subject", "body", "sender"]),
            "uncertainties": list(uncertainties or []),
        },
    }


def route(
    email: Mapping[str, Any],
    rule_result: Mapping[str, Any] | None = None,
    analysis: Mapping[str, Any] | None = None,
    *,
    settings_override: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """Try registered fast-path modules; return the first validated match.

    The function is pure: no mailbox, outbox, database or network side effects.
    Every failure mode degrades to ``matched=False`` so callers can fall back to
    the durable semantic model without special handling.
    """
    started = time.monotonic()
    cfg = settings(settings_override)
    result: Dict[str, Any] = {
        "marker": MARKER,
        "matched": False,
        "enabled": bool(cfg["enabled"]),
        "tried": [],
        "reasons": [],
        "latency_ms": 0,
    }
    if not cfg["enabled"]:
        result["reason"] = "fast_path disabled"
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        return result
    try:
        import email_feature_extractor
        import email_semantic_schema
    except Exception as exc:  # pragma: no cover - dependencies ship with the plugin
        result["reason"] = "fast_path dependencies unavailable: " + type(exc).__name__
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        return result

    email_dict = dict(email or {})
    features = email_feature_extractor.extract_features(email_dict)
    facts = build_facts(email_dict, features)
    message_key = str(features.get("message_key") or "")
    context = {
        "message_key": message_key,
        "settings": cfg,
        "rule_result": dict(rule_result or {}),
        "analysis": dict(analysis or {}),
    }
    for module in registered_modules():
        name = str(getattr(module, "NAME", "") or "")
        if not name or not module_enabled(name, cfg):
            result["tried"].append({"module": name, "status": "disabled"})
            continue
        try:
            match = module.evaluate(email_dict, features, facts, context)
        except Exception as exc:
            result["tried"].append({
                "module": name,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}"[:200],
            })
            continue
        if not isinstance(match, Mapping):
            continue
        validated, errors = email_semantic_schema.normalize_and_validate(
            match.get("decision"), message_key=message_key, facts=facts
        )
        if errors or validated is None:
            result["tried"].append({
                "module": name,
                "status": "invalid_schema",
                "errors": [str(item) for item in (errors or [])][:8],
            })
            continue
        module_facts = match.get("facts") if isinstance(match.get("facts"), Mapping) else {}
        result.update({
            "matched": True,
            "module": name,
            "version": str(match.get("version") or getattr(module, "VERSION", "") or ""),
            "decision": validated,
            "card": str(match.get("card") or "").strip(),
            "facts": {str(key): module_facts[key] for key in sorted(module_facts)},
            "confidence": match.get("confidence"),
            "reasons": [str(item) for item in (match.get("reasons") or [])][:8],
            "message_key": message_key,
        })
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        return result

    result["reason"] = "no fast-path module matched"
    result["latency_ms"] = int((time.monotonic() - started) * 1000)
    return result


def semantic_meta(result: Mapping[str, Any]) -> Dict[str, Any]:
    """Shape a matched route result like the semantic engine's return value."""
    result = dict(result or {})
    decision = result.get("decision") if isinstance(result.get("decision"), Mapping) else {}
    classification = decision.get("classification") if isinstance(decision.get("classification"), Mapping) else {}
    importance = decision.get("importance") if isinstance(decision.get("importance"), Mapping) else {}
    notification = decision.get("notification") if isinstance(decision.get("notification"), Mapping) else {}
    risk = decision.get("risk") if isinstance(decision.get("risk"), Mapping) else {}
    module = str(result.get("module") or "")
    version = str(result.get("version") or "")
    return {
        "ok": True,
        "schema_valid": True,
        "fallback_used": False,
        "timeout": False,
        "cache_hit": False,
        "llm_called": False,
        "decision_source": "fast_path",
        "model": "fastpath",
        "message_key": str(result.get("message_key") or ""),
        "latency_ms": int(result.get("latency_ms") or 0),
        "decision": dict(decision),
        "risk": dict(risk),
        "schema_version": 2,
        "validated_category": str(classification.get("category") or ""),
        "raw_category": str(classification.get("category") or ""),
        "raw_importance": str(importance.get("level") or ""),
        "raw_risk_level": str(risk.get("level") or ""),
        "raw_summary": str(notification.get("summary") or "")[:500],
        "normalization_repairs": [f"fast_path:{module}:{version}"],
        "fast_path": {
            "module": module,
            "version": version,
            "reasons": list(result.get("reasons") or []),
            "facts": dict(result.get("facts") or {}),
        },
    }


def status() -> Dict[str, Any]:
    cfg = settings()
    return {
        "ok": True,
        "marker": MARKER,
        "module_marker": MODULE_MARKER,
        "enabled": bool(cfg["enabled"]),
        "modules": cfg["modules"],
        "catalog": module_catalog(),
    }
