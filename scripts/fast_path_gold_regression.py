#!/usr/bin/env python3
"""Gold regression for the deterministic email fast path.

Replays the historical production snapshot through ``email_fast_path.route``
with every module enabled and compares each fired decision with the persisted
gold: the LLM-validated semantic decision (``semantic_observations``), the
final delivered record (``messages``) and the delivered card text
(``message_decisions`` / ``outbox.json``).

An *error* is any mismatch on a fast-path-owned field that is not explained by
one of the documented rules below:

* ``policy`` -- the field is owned by a deterministic fast-path policy because
  the historical gold label is non-deterministic for the same input (the
  policy takes the majority / current-pipeline value).
* ``gold_noise`` -- a specific historical gold row contradicts the stable
  majority label for an identical pattern.
* ``gold_defect`` -- a specific historical gold value is an artifact (for
  example an editorial ``Please do`` action description or a deadline equal to
  the workflow's own completion timestamp).

Input snapshot layout (produced read-only from the production data root)::

    <data-root>/email.db
    <data-root>/learning/email_learning.sqlite
    <data-root>/email_cache/*.json           (optional, newest 200 full bodies)
    <data-root>/outbox.json                  (optional, newest 200 cards)
    <data-root>/mailbox_scan.json            (optional, read-only mailbox bodies)
    <data-root>/mailbox_gold_bodies.json     (optional, read-only mailbox bodies)
    <data-root>/mailbox_vc_extra.json        (optional, historical VC bodies)

Usage::

    python3 scripts/fast_path_gold_regression.py --data-root <snapshot> \
        [--out report.json] [--details details.json] [--strict]
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import email_fast_path  # noqa: E402

IMPORTANCE_ALIAS = {"medium": "normal", "urgent": "critical"}

# ---------------------------------------------------------------------------
# Documented mismatch rules.  Each rule explains why a fired fast-path value
# may differ from one historical gold row; anything else is an error.
# ---------------------------------------------------------------------------
RULES: Dict[str, Dict[str, str]] = {
    "policy_vc_code_card_deadline": {
        "kind": "policy",
        "description": "Current 0.22.x pipeline forces deadline.has_deadline=False for code cards "
                       "(email_delivery.py); three 2026-11-05/06 Bybit gold rows predate that policy.",
    },
    "gold_noise_vc_risk": {
        "kind": "gold_noise",
        "description": "Historical verification-code risk.level varies per message (high/medium/low/none) "
                       "with no deterministic signal; fast path owns risk as policy value none.",
    },
    "gold_defect_vc_action_artifact": {
        "kind": "gold_defect",
        "description": "Historical gold sets action.required=True with artifact descriptions "
                       "('Please do' or a truncated subject fragment); a code mail requests no reply.",
    },
    "gold_noise_vc_category": {
        "kind": "gold_noise",
        "description": "Three clear verification-code mails from non-registry senders (HeroSMS x2, "
                       "Google recovery email) were labelled unknown_needs_llm by the historical LLM; "
                       "the content-anchored code proves verification_code.",
    },
    "gold_noise_vc_content_mode": {
        "kind": "gold_noise",
        "description": "The same three mislabelled verification-code rows were delivered as "
                       "summary_only; fast path renders them as code_card.",
    },
    "gold_noise_vc_importance": {
        "kind": "gold_noise",
        "description": "Non-registry verification-code senders have no deterministic importance in "
                       "gold (majority high; one low probe and two normal mislabels); fast path policy "
                       "for the generic provider is high.",
    },
    "policy_github_importance": {
        "kind": "policy",
        "description": "GitHub CI failure notifications: gold importance is split 694 normal vs 519 low "
                       "with no observable input signal; fast path policy is normal (majority).",
    },
    "policy_github_action_required": {
        "kind": "policy",
        "description": "GitHub CI failure notifications: gold action.required=True is sporadic editorial "
                       "live_action (39/1213) with generic descriptions; fast path policy is False.",
    },
    "policy_github_silent": {
        "kind": "policy",
        "description": "Operator policy 2026-12-18: GitHub Actions run-failed notifications stay read-only "
                       "for audit but are never pushed; the fast-path decision sets should_notify=False, "
                       "while historical gold rows were pushed.",
    },
    "gold_noise_github_category": {
        "kind": "gold_noise",
        "description": "Two LLM-validated GitHub runs were labelled unknown_needs_llm although the same "
                       "subject/body pattern is system_automation_notice 1211 times.",
    },
    "gold_noise_github_risk": {
        "kind": "gold_noise",
        "description": "The same two unknown_needs_llm rows carry risk low; all other GitHub rows are none.",
    },
    "gold_defect_github_deadline_artifact": {
        "kind": "gold_defect",
        "description": "Historical editorial set deadline.date_text to the workflow 'Finished' timestamp "
                       "of the run itself (2026-11-22T03:11:35Z); a CI notification has no deadline.",
    },
    "policy_google_signin_content_mode": {
        "kind": "policy",
        "description": "Google 'new sign-in' security alerts: gold content_mode is split 16 summary_only vs "
                       "8 summary_plus_original for identical alerts; fast path policy is summary_only.",
    },
    "policy_google_action_required": {
        "kind": "policy",
        "description": "Google security alerts: gold action.required=True is sporadic editorial "
                       "live_action (3/37); fast path policy is False.",
    },
    "gold_noise_google_risk": {
        "kind": "gold_noise",
        "description": "Google security alert risk.level varies (medium/low/high) across identical "
                       "alert types; fast path uses per-type policy (sign-in medium, backup codes/app "
                       "password high, access grant low, data sharing none).",
    },
    "gold_noise_npm_publish_label": {
        "kind": "gold_noise",
        "description": "Three npm publish rows deviate from the stable pattern (284 rows: "
                       "system_automation_notice/low): two unknown_needs_llm and one normal importance.",
    },
}

OWNED_FIELDS = (
    "category",
    "importance",
    "content_mode",
    "should_notify",
    "action_required",
    "deadline",
    "risk",
    "attachments",
    "reminders",
)


def _norm_importance(value: Any) -> str:
    text = str(value or "").strip().lower()
    return IMPORTANCE_ALIAS.get(text, text)


def _json_load(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "{}")
    except Exception:
        return {}


class Corpus:
    """Normalized snapshot of the historical gold data."""

    def __init__(self, data_root: Path):
        self.root = Path(data_root)
        self.cache_ids = {
            path.name[:-5]
            for path in (self.root / "email_cache").glob("*.json")
            if path.name.endswith(".json")
        } if (self.root / "email_cache").is_dir() else set()
        self.mailbox_bodies = self._load_mailbox_bodies()
        self.outbox = self._load_outbox()
        self.messages = self._load_messages()
        self.semantic = self._load_semantic()
        self.decisions = self._load_message_decisions()
        self.rows = [self._build_row(message) for message in self.messages]

    def _load_mailbox_bodies(self) -> Dict[Tuple[str, str], str]:
        bodies: Dict[Tuple[str, str], str] = {}
        for name in ("mailbox_gold_bodies.json", "mailbox_scan.json", "mailbox_vc_extra.json"):
            path = self.root / name
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            for account, entries in (data.get("targets") or {}).items():
                if not isinstance(entries, dict):
                    continue
                for uid, body in entries.items():
                    if isinstance(body, dict) and (account, str(uid)) not in bodies:
                        bodies[(account, str(uid))] = str(body.get("text") or "")
        return bodies

    def _load_outbox(self) -> Dict[str, str]:
        path = self.root / "outbox.json"
        if not path.is_file():
            return {}
        try:
            entries = json.loads(path.read_text(encoding="utf-8")).get("entries") or {}
        except Exception:
            return {}
        mapping: Dict[str, str] = {}
        for entry in entries.values():
            for action in ((entry or {}).get("metadata") or {}).get("mail_actions") or []:
                if isinstance(action, dict) and action.get("message_id"):
                    mapping[str(action["message_id"])] = str(entry.get("text") or "")
        return mapping

    def _load_messages(self) -> List[Dict[str, Any]]:
        con = sqlite3.connect(str(self.root / "email.db"))
        con.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in con.execute("SELECT * FROM messages")]
        finally:
            con.close()

    def _learning_rows(self, table: str) -> List[Dict[str, Any]]:
        path = self.root / "learning" / "email_learning.sqlite"
        if not path.is_file():
            return []
        con = sqlite3.connect(str(path))
        con.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in con.execute("SELECT * FROM %s" % table)]
        except Exception:
            return []
        finally:
            con.close()

    def _load_semantic(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        mapping: Dict[Tuple[str, str], Dict[str, Any]] = {}
        fallback: Dict[str, Dict[str, Any]] = {}
        for row in self._learning_rows("semantic_observations"):
            key = str(row.get("message_key") or "")
            parts = key.split(":")
            uid = parts[-1]
            mapping[(parts[0].lower(), uid)] = row
            fallback.setdefault(uid, row)
        return {"index": mapping, "fallback": fallback}

    def _load_message_decisions(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        mapping: Dict[Tuple[str, str], Dict[str, Any]] = {}
        fallback: Dict[str, Dict[str, Any]] = {}
        for row in self._learning_rows("message_decisions"):
            key = str(row.get("message_key") or "")
            parts = key.split(":")
            uid = parts[-1]
            mapping[(parts[0].lower(), uid)] = row
            fallback.setdefault(uid, row)
        return {"index": mapping, "fallback": fallback}

    def _lookup(self, store: Mapping[str, Any], account: str, uid: str) -> Optional[Dict[str, Any]]:
        row = (store.get("index") or {}).get((str(account).lower(), str(uid)))
        if row is None:
            row = (store.get("fallback") or {}).get(str(uid))
        return row

    def _body_for(self, message: Mapping[str, Any]) -> Tuple[str, str]:
        mid = str(message["id"])
        if mid in self.cache_ids:
            try:
                data = json.loads((self.root / "email_cache" / f"{mid}.json").read_text(encoding="utf-8"))
                return str(data.get("body") or ""), "email_cache"
            except Exception:
                pass
        key = (str(message["account"]), str(message["uid"]))
        if key in self.mailbox_bodies:
            return self.mailbox_bodies[key], "mailbox"
        return "", "none"

    def _build_row(self, message: Dict[str, Any]) -> Dict[str, Any]:
        account = str(message.get("account") or "")
        uid = str(message.get("uid") or "")
        body, body_source = self._body_for(message)
        semantic_row = self._lookup(self.semantic, account, uid)
        decision_row = self._lookup(self.decisions, account, uid)
        decision = None
        if semantic_row:
            decision = _json_load(semantic_row.get("decision_json"))
            if not isinstance(decision, dict) or not decision:
                decision = None
        notification_text = ""
        if decision_row:
            delivery = _json_load(decision_row.get("decision_json")).get("delivery") or {}
            notification_text = str(delivery.get("notification_text") or "")
        analysis = _json_load(message.get("analysis_json"))
        links: List[Any] = []
        if body_source == "email_cache":
            try:
                cached = json.loads((self.root / "email_cache" / f"{message['id']}.json").read_text(encoding="utf-8"))
                links = cached.get("links") or []
            except Exception:
                links = []
        return {
            "id": str(message["id"]),
            "account": account,
            "uid": uid,
            "subject": str(message.get("subject") or ""),
            "from_name": str(message.get("from_name") or ""),
            "from_email": str(message.get("from_email") or ""),
            "body": body,
            "body_source": body_source,
            "links": links,
            "has_attachment": bool(message.get("has_attachment")),
            "date_received": message.get("date_received"),
            "date_sent": message.get("date_sent"),
            "date_seen": message.get("date_seen"),
            "db": {
                "final_category": message.get("final_category"),
                "importance": message.get("importance"),
                "format_decision": message.get("format_decision"),
                "needs_reply": message.get("needs_reply"),
                "has_deadline": message.get("has_deadline"),
                "push_status": message.get("push_status"),
                "attachment_policy": message.get("attachment_policy"),
                "summary_short": message.get("summary_short"),
            },
            "analysis": analysis if isinstance(analysis, dict) else {},
            "semantic": None if not semantic_row else {
                "decision_source": semantic_row.get("decision_source"),
                "production_route": semantic_row.get("production_route"),
                "model": semantic_row.get("model"),
                "category": semantic_row.get("category"),
                "importance": semantic_row.get("importance"),
                "content_mode": semantic_row.get("content_mode"),
                "llm_called": semantic_row.get("llm_called"),
                "cache_hit": semantic_row.get("cache_hit"),
            },
            "decision": decision,
            "notification_text": notification_text or (self.outbox.get(str(message["id"])) or ""),
            "outbox_text": self.outbox.get(str(message["id"])),
        }


def email_dict(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "account": row["account"],
        "subject": row["subject"],
        "from_name": row["from_name"],
        "from_email": row["from_email"],
        "body": row["body"],
        "has_attachments": bool(row["has_attachment"]),
        "attachments": [],
        "links": list(row.get("links") or []),
        "date_received": row.get("date_received"),
        "date_sent": row.get("date_sent"),
    }


def gold_fields(row: Mapping[str, Any]) -> Dict[str, Any]:
    decision = row.get("decision") or {}
    classification = decision.get("classification") or {}
    importance = decision.get("importance") or {}
    notification = decision.get("notification") or {}
    action = decision.get("action") or {}
    deadline = decision.get("deadline") or {}
    risk = decision.get("risk") or {}
    attachments = decision.get("attachments") or {}
    return {
        "category": classification.get("category"),
        "importance": _norm_importance(importance.get("level")),
        "content_mode": notification.get("content_mode"),
        "should_notify": bool(notification.get("should_notify")),
        "action_required": bool(action.get("required")),
        "action_description": str(action.get("description") or ""),
        "deadline": bool(deadline.get("has_deadline")),
        "deadline_text": str(deadline.get("date_text") or deadline.get("datetime") or ""),
        "risk": str(risk.get("level") or "none"),
        "attachments": str(attachments.get("policy") or "none"),
        "summary": str(notification.get("summary") or ""),
        "key_points": list(notification.get("key_points") or []),
        "code": (row.get("analysis") or {}).get("code"),
        "service": (row.get("analysis") or {}).get("service"),
    }


def decision_fields(result: Mapping[str, Any]) -> Dict[str, Any]:
    decision = result.get("decision") or {}
    classification = decision.get("classification") or {}
    importance = decision.get("importance") or {}
    notification = decision.get("notification") or {}
    action = decision.get("action") or {}
    deadline = decision.get("deadline") or {}
    risk = decision.get("risk") or {}
    attachments = decision.get("attachments") or {}
    return {
        "category": classification.get("category"),
        "importance": _norm_importance(importance.get("level")),
        "content_mode": notification.get("content_mode"),
        "should_notify": bool(notification.get("should_notify")),
        "action_required": bool(action.get("required")),
        "deadline": bool(deadline.get("has_deadline")),
        "risk": str(risk.get("level") or "none"),
        "attachments": str(attachments.get("policy") or "none"),
        "reminders": len(decision.get("reminders") or []),
        "summary": str(notification.get("summary") or ""),
    }


def explain_mismatch(
    module: str,
    field: str,
    row: Mapping[str, Any],
    gold: Mapping[str, Any],
    ours: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Optional[str]:
    """Return the documented rule id for an expected mismatch, else None."""
    facts = result.get("facts") or {}
    if module == "verification_code":
        if field == "deadline" and gold["deadline"]:
            return "policy_vc_code_card_deadline"
        if field == "risk":
            return "gold_noise_vc_risk"
        if field == "action_required" and gold["action_required"]:
            return "gold_defect_vc_action_artifact"
        if field == "category" and gold["category"] == "unknown_needs_llm":
            return "gold_noise_vc_category"
        if field == "content_mode" and gold["category"] == "unknown_needs_llm":
            return "gold_noise_vc_content_mode"
        if (
            field == "importance"
            and facts.get("provider") == "generic"
            and gold["importance"] in {"low", "normal"}
        ):
            return "gold_noise_vc_importance"
    elif module == "github_actions":
        if field == "should_notify":
            return "policy_github_silent"
        if field == "importance" and gold["importance"] in {"normal", "low"}:
            return "policy_github_importance"
        if field == "action_required" and gold["action_required"]:
            return "policy_github_action_required"
        if field == "category" and gold["category"] == "unknown_needs_llm":
            return "gold_noise_github_category"
        if field == "risk" and gold["category"] == "unknown_needs_llm":
            return "gold_noise_github_risk"
        if field == "deadline" and gold["deadline"]:
            finished = str(row.get("body") or "")
            marker = gold["deadline_text"].strip()
            marker_utc = marker[:19].replace("T", " ") if len(marker) >= 19 else marker
            if marker and (marker[:19] in finished.replace(" ", "T", 1) or marker_utc in finished or marker[:10] in finished):
                return "gold_defect_github_deadline_artifact"
    elif module == "google_account":
        if field == "content_mode" and facts.get("google_type") == "new_signin":
            return "policy_google_signin_content_mode"
        if field == "action_required" and gold["action_required"]:
            return "policy_google_action_required"
        if field == "risk":
            return "gold_noise_google_risk"
    elif module == "npm_publish":
        if field in {"category", "importance"} and (
            gold["category"] == "unknown_needs_llm" or gold["importance"] == "normal"
        ):
            return "gold_noise_npm_publish_label"
    return None


def classify_bucket(row: Mapping[str, Any]) -> str:
    semantic = row.get("semantic") or {}
    source = semantic.get("decision_source")
    push_status = (row.get("db") or {}).get("push_status")
    if push_status == "pending":
        return "pending"
    if not row.get("semantic"):
        return "legacy"
    if source == "llm_validated":
        return "llm"
    if source == "conservative_fallback":
        return "fallback"
    if source == "fast_lane":
        return "legacy_fast_lane"
    return "other"


def _gold_code(row: Mapping[str, Any], gold: Mapping[str, Any]) -> str:
    code = gold.get("code")
    if code:
        return str(code)
    text = (row.get("notification_text") or "").replace("**", "")
    match = re.search(r"##\s*`([0-9A-Za-z]{4,8})`", text)
    if match:
        return match.group(1)
    match = re.search(r"(?:验证码|确认码)(?:：|为|是)?\s*`?([0-9A-Za-z]{4,8})`?", text)
    if match:
        return match.group(1)
    joined = " ".join([gold.get("summary") or ""] + [str(item) for item in gold.get("key_points") or []])
    match = re.search(r"验证码(?:为|是)?\s*([0-9A-Za-z]{4,8})", joined)
    return match.group(1) if match else ""


def render_card(row: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """Render a matched decision with the production pipeline.

    Fast-path matches carry a deterministic gold-style ``card`` body; older
    paths and the composer conformance check fall back to the composer.
    """
    try:
        import email_assistant_composer
        import email_delivery
    except Exception:
        return ""
    email = email_dict(row)
    account = {"label": row.get("account"), "name": row.get("account"), "id": row.get("account")}
    try:
        decision = result["decision"]
        card_text = str(result.get("card") or "").strip()
        if card_text:
            text = email_assistant_composer.ensure_card_chrome(card_text, email, decision, account)
        else:
            meta = email_assistant_composer.render_notification(
                email, decision, {"attachments": [], "schedule": []}, account
            )
            text = email_assistant_composer.ensure_card_chrome(
                meta.get("text") or "", email, decision, account
            )
        semantic_meta = email_fast_path.semantic_meta(result)
        replyable = email_delivery._compute_replyable(email, account, semantic_meta)
        return email_delivery.append_interaction_guidance(text, [], replyable)
    except Exception:
        return ""


def run(data_root: Path, *, render_cards: bool = True) -> Dict[str, Any]:
    corpus = Corpus(data_root)
    results: List[Dict[str, Any]] = []
    for row in corpus.rows:
        route = email_fast_path.route(email_dict(row), settings_override={"enabled": True})
        results.append({"row": row, "route": route})

    summary: Dict[str, Any] = {
        "marker": "EMAIL_WATCHDOG_FAST_PATH_GOLD_V1",
        "data_root": str(data_root),
        "corpus": {
            "messages": len(corpus.rows),
            "by_account": dict(collections.Counter(row["account"] for row in corpus.rows)),
            "by_push_status": dict(collections.Counter(str(row["db"]["push_status"]) for row in corpus.rows)),
            "body_sources": dict(collections.Counter(row["body_source"] for row in corpus.rows)),
            "buckets": dict(collections.Counter(classify_bucket(row) for row in corpus.rows)),
        },
        "coverage": {},
        "conformance": {},
        "rules": RULES,
        "negative_cases": {},
        "card_conformance": {},
    }

    fired: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    unmatched: List[Dict[str, Any]] = []
    for item in results:
        route = item["route"]
        if route.get("matched"):
            fired[route["module"]].append(item)
        else:
            unmatched.append(item)

    llm_total = sum(1 for row in corpus.rows if classify_bucket(row) == "llm")
    matched_total = sum(len(items) for items in fired.values())
    matched_llm = sum(
        len([x for x in items if classify_bucket(x["row"]) == "llm"]) for items in fired.values()
    )
    summary["coverage"] = {
        "matched_total": matched_total,
        "matched_total_pct": round(100.0 * matched_total / max(1, len(corpus.rows)), 2),
        "matched_by_module": {name: len(items) for name, items in sorted(fired.items())},
        "unmatched_total": len(unmatched),
        "llm_validated_total": llm_total,
        "llm_validated_matched": matched_llm,
        "llm_validated_matched_pct": round(100.0 * matched_llm / max(1, llm_total), 2),
        "unmatched_by_category": dict(
            collections.Counter(str((x["row"]["db"]["final_category"])) for x in unmatched).most_common()
        ),
        "unmatched_top_senders": dict(
            collections.Counter(str(x["row"]["from_email"]) for x in unmatched).most_common(20)
        ),
    }

    errors: List[Dict[str, Any]] = []
    explained: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    aligned_rows = 0
    aligned_by_module: Dict[str, int] = collections.Counter()
    fired_buckets: Dict[str, Dict[str, int]] = collections.defaultdict(lambda: collections.Counter())
    code_checks = {"checked": 0, "aligned": 0, "mismatches": []}
    summary_checks = collections.defaultdict(lambda: {"checked": 0, "fact_aligned": 0, "rows_missing_fact": []})
    card_checks = collections.defaultdict(lambda: {"checked": 0, "aligned": 0, "rows_missing_fact": []})

    for module, items in fired.items():
        for item in items:
            row = item["row"]
            route = item["route"]
            bucket = classify_bucket(row)
            fired_buckets[module][bucket] += 1
            if bucket != "llm":
                continue
            gold = gold_fields(row)
            ours = decision_fields(route)
            row_mismatches = []
            for field in OWNED_FIELDS:
                if field == "reminders":
                    if ours["reminders"] != 0:
                        errors.append({"id": row["id"], "module": module, "field": field, "error": "reminders must stay empty"})
                    continue
                gold_value = gold.get(field)
                our_value = ours.get(field)
                if field == "attachments":
                    gold_value = str(gold_value or "none")
                    our_value = str(our_value or "none")
                if field == "should_notify":
                    # The delivered record for the llm bucket is "pushed" by definition.
                    gold_value = True
                    our_value = bool(our_value)
                if gold_value != our_value:
                    rule = explain_mismatch(module, field, row, gold, ours, route)
                    entry = {
                        "id": row["id"],
                        "module": module,
                        "field": field,
                        "gold": gold_value,
                        "fast_path": our_value,
                    }
                    if rule:
                        explained[rule].append(entry)
                    else:
                        row_mismatches.append(entry)
                        errors.append(entry)
            if not row_mismatches:
                aligned_rows += 1
                aligned_by_module[module] += 1
            # Code / service conformance for verification codes.
            if module == "verification_code":
                code_checks["checked"] += 1
                gold_code = _gold_code(row, gold)
                our_code = str((route.get("facts") or {}).get("code") or "")
                if gold_code and our_code == gold_code:
                    code_checks["aligned"] += 1
                else:
                    code_checks["mismatches"].append({
                        "id": row["id"], "gold_code": gold_code, "fast_path_code": our_code,
                    })
                gold_service = str(gold.get("service") or "").strip().casefold()
                our_service = str((route.get("facts") or {}).get("service") or "").strip().casefold()
                if gold_service and gold_service not in our_service and our_service not in gold_service:
                    code_checks.setdefault("service_mismatches", []).append({
                        "id": row["id"], "gold_service": gold.get("service"),
                        "fast_path_service": (route.get("facts") or {}).get("service"),
                    })
            # Summary fact alignment (structured facts must survive the template).
            summary_text = ours.get("summary") or ""
            facts = route.get("facts") or {}
            check = summary_checks[module]
            check["checked"] += 1
            missing: List[str] = []
            if module == "github_actions":
                for key in ("repo", "workflow", "commit"):
                    value = str(facts.get(key) or "")
                    if value and value not in summary_text:
                        missing.append(key)
                if facts.get("branch") and str(facts["branch"]) not in summary_text:
                    missing.append("branch")
                if facts.get("duration_seconds") and "耗时" not in summary_text:
                    missing.append("duration")
            elif module == "verification_code":
                if str(facts.get("code") or "") not in summary_text:
                    missing.append("code")
                if facts.get("validity_minutes") and f"{facts['validity_minutes']} 分钟" not in summary_text:
                    missing.append("validity")
            elif module == "google_account":
                if facts.get("google_type") == "new_signin" and facts.get("device") and str(facts["device"]) not in summary_text:
                    missing.append("device")
                if facts.get("google_type") == "data_sharing" and facts.get("app") and str(facts["app"]) not in summary_text:
                    missing.append("app")
            elif module == "npm_publish":
                if str(facts.get("pkg") or "") not in summary_text or str(facts.get("version") or "") not in summary_text:
                    missing.append("package")
            elif module == "citic_daily":
                date_fact = str(facts.get("date") or "")
                date_readable = (
                    f"{date_fact[:4]}-{date_fact[4:6]}-{date_fact[6:8]}"
                    if len(date_fact) == 8 else date_fact
                )
                if (date_fact not in summary_text and date_readable not in summary_text) or str(facts.get("amount") or "") not in summary_text:
                    missing.append("date_or_amount")
            if not missing:
                check["fact_aligned"] += 1
            else:
                check["rows_missing_fact"].append({"id": row["id"], "missing": missing})
            # Deterministic gold-style card template checks.
            card_text = str(route.get("card") or "")
            card_check = card_checks[module]
            card_check["checked"] += 1
            card_missing: List[str] = []
            if not card_text.startswith("**发件人** "):
                card_missing.append("sender_block")
            if module == "github_actions":
                heading = (
                    f"**{facts.get('workflow')} 运行失败**"
                    if facts.get("pr") else f"**{facts.get('workflow')} 工作流运行失败**"
                )
                if heading not in card_text:
                    card_missing.append("heading")
                for key in ("repo", "commit"):
                    if str(facts.get(key) or "") not in card_text:
                        card_missing.append(key)
                if facts.get("run_url") and str(facts["run_url"]) not in card_text:
                    card_missing.append("run_url")
            elif module == "verification_code":
                if f"```\n{facts.get('code')}\n```" not in card_text:
                    card_missing.append("code_block")
            elif module == "google_account":
                if facts.get("google_type") == "new_signin" and facts.get("device") and str(facts["device"]) not in card_text:
                    card_missing.append("device")
                if facts.get("google_type") == "data_sharing" and facts.get("app") and str(facts["app"]) not in card_text:
                    card_missing.append("app")
            elif module == "npm_publish":
                if str(facts.get("pkg") or "") not in card_text or str(facts.get("version") or "") not in card_text:
                    card_missing.append("package")
            elif module == "citic_daily":
                if str(facts.get("amount") or "") not in card_text:
                    card_missing.append("amount")
            if not card_missing:
                card_check["aligned"] += 1
            else:
                card_check["rows_missing_fact"].append({"id": row["id"], "missing": card_missing})

    summary["conformance"] = {
        "llm_rows_fired": sum(1 for items in fired.values() for x in items if classify_bucket(x["row"]) == "llm"),
        "aligned_rows": aligned_rows,
        "aligned_by_module": dict(aligned_by_module),
        "errors": len(errors),
        "errors_detail": errors[:50],
        "expected_differences": {
            rule: {"count": len(entries), "kind": RULES[rule]["kind"], "samples": entries[:6]}
            for rule, entries in sorted(explained.items())
        },
        "fired_buckets": {name: dict(counter) for name, counter in sorted(fired_buckets.items())},
        "verification_code_checks": code_checks,
        "summary_fact_checks": {
            name: {
                "checked": value["checked"],
                "fact_aligned": value["fact_aligned"],
                "rows_missing_fact": value["rows_missing_fact"][:10],
            }
            for name, value in sorted(summary_checks.items())
        },
        "card_template_checks": {
            name: {
                "checked": value["checked"],
                "aligned": value["aligned"],
                "rows_missing_fact": value["rows_missing_fact"][:10],
            }
            for name, value in sorted(card_checks.items())
        },
    }

    # Negative cases: historical gold defects and ambiguous families must NOT fire.
    negative_expectations = [
        ("anti_fraud_mislabel", "USTC:1599727832", "outgoing@ustc.edu.cn anti-fraud reminder mislabelled "
         "verification_code in gold; the code module must reject it."),
        ("bybit_binding_notice", "Gmail:6590", "Bybit authenticator-bound notice labelled code_card in gold; "
         "no verification code exists in the body."),
        ("google_support_request", "gmail:7086", "Google Support region change is account_status_notice, "
         "not a security alert."),
        ("tax_invoice_check_code", "USTC:1599727135", "Tax-invoice check code (票据校验码) must never be "
         "extracted as a verification code."),
    ]
    rows_by_id = {row["id"]: row for row in corpus.rows}
    for name, row_id, note in negative_expectations:
        row = rows_by_id.get(row_id)
        if name == "tax_invoice_check_code" and row is None:
            # This pre-watchdog tax invoice lives only in the mailbox snapshot.
            extra_path = corpus.root / "mailbox_vc_extra.json"
            if extra_path.is_file():
                try:
                    extra = json.loads(extra_path.read_text(encoding="utf-8"))
                    body = ((extra.get("targets") or {}).get("USTC") or {}).get("1599727135") or {}
                    if body.get("text"):
                        import email_fast_path_code
                        found = email_fast_path_code.extract_code(
                            f"{body.get('subject') or ''}\n{body.get('text') or ''}"
                        )
                        summary["negative_cases"][name] = {
                            "row": row_id,
                            "note": note,
                            "matched": False,
                            "module": "",
                            "extracted_code": (found or {}).get("code"),
                            "pass": found is None,
                        }
                except Exception:
                    pass
            continue
        if not row:
            continue
        route = email_fast_path.route(email_dict(row), settings_override={"enabled": True})
        negative = {
            "row": row_id,
            "note": note,
            "matched": bool(route.get("matched")),
            "module": route.get("module") or "",
            "pass": not route.get("matched"),
        }
        summary["negative_cases"][name] = negative

    # Card conformance for verification-code rows: chrome + code section must match.
    if render_cards:
        cards = collections.Counter()
        card_rows: List[Dict[str, Any]] = []
        for item in fired.get("verification_code", []):
            row = item["row"]
            if classify_bucket(row) != "llm":
                continue
            gold_text = row.get("notification_text") or ""
            if not gold_text:
                continue
            ours = render_card(row, item["route"])
            normalized_ours = "\n".join(line.rstrip() for line in ours.strip().splitlines())
            normalized_gold = "\n".join(line.rstrip() for line in gold_text.strip().splitlines())
            if normalized_ours == normalized_gold:
                label = "exact_match"
            elif "## `" not in normalized_gold:
                # Pre-composer (adaptive-era) gold cards use a different layout.
                label = "gold_pre_composer_card_format"
            else:
                # 0.23.2 renders the code as a fenced block (tap-to-copy) where
                # composer-era gold cards used ``## `code` ``.
                code = str((item["route"].get("facts") or {}).get("code") or "")
                chrome_ours = normalized_ours.split("**验证码**")[0]
                chrome_gold = normalized_gold.split("**验证码**")[0]
                if (
                    code
                    and f"```\n{code}\n```" in normalized_ours
                    and f"## `{code}`" in normalized_gold
                ):
                    if chrome_ours == chrome_gold:
                        label = "same_chrome_and_code_block_style_vs_gold"
                    else:
                        label = "same_code_different_chrome"
                else:
                    label = "other_difference"
            cards[label] += 1
            card_rows.append({
                "id": row["id"],
                "class": label,
                "ours_len": len(ours),
                "gold_len": len(gold_text),
            })
        summary["card_conformance"] = {"counts": dict(cards), "rows": card_rows}

    summary["ok"] = len(errors) == 0
    return summary


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--data-root", required=True, help="snapshot directory with email.db and learning/")
    parser.add_argument("--out", help="write the JSON report to this path")
    parser.add_argument("--no-cards", action="store_true", help="skip card rendering comparison")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any unexplained mismatch exists")
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = run(Path(args.data_root), render_cards=not args.no_cards)
    text = json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=False)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    if args.strict and not summary.get("ok"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
