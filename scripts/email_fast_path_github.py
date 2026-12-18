#!/usr/bin/env python3
"""Fast-path module: GitHub Actions failure notifications (silent since 0.26.1).

Operator policy (2026-12-18): GitHub Actions run-failed mails are recorded for
read-only audit but must never be pushed. The deterministic decision keeps the
full classification/summary/card for audit and gold tooling, with
``notification.should_notify=False``; the delivery layer also applies the same
suppression by sender+subject even when fast path is disabled or an LLM route
was used, so these notifications stay silent.

Covers the ``notifications@github.com`` family whose subject is
``[owner/repo] Run failed: <workflow> - <branch> (<sha>)`` or
``[owner/repo] PR run failed: <workflow> - <title> (<sha>)``.  The body parser
extracts repository, workflow, duration, completion time, run URL and the job
list; a deterministic Chinese summary replaces the LLM prose.  Importance is a
documented fast-path policy value because the historical gold labels for this
routine automation family are split ~57/43 between normal and low with no
observable input signal.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional

import email_fast_path

NAME = "github_actions"
VERSION = "2"
MARKER = "EMAIL_WATCHDOG_FAST_PATH_GITHUB_V1"

SENDER = "notifications@github.com"
SUBJECT_RE = re.compile(
    r"^\[(?P<repo>[^\]\s]+/[^\]\s]+)\]\s+(?P<pr>PR\s+)?[Rr]un failed:\s*"
    r"(?P<rest>.+?)\s*\((?P<sha>[0-9a-f]{7,40})\)\s*$"
)
_JOB_RE = re.compile(
    r"^\s*\*\s+(?P<name>.+?)\s+(?P<status>failed|succeeded|skipped|cancelled|in_progress)"
    r"\s*(?:\((?P<annotations>\d+)\s+annotations?\))?\s*$",
    re.M,
)


def _sender_address(email: Mapping[str, Any]) -> str:
    raw = str(email.get("from_email") or email.get("from_addr") or "").strip()
    match = re.search(r"<([^<>@\s]+@[^<>\s]+)>", raw)
    if match:
        raw = match.group(1)
    return raw.strip().lower()


def is_run_failed_notification(email: Mapping[str, Any]) -> bool:
    """True for a GitHub Actions run-failed mail (sender + subject only).

    Unlike ``evaluate`` this ignores attachments and fast-path availability so
    the delivery layer can silence such mails on every route; callers never
    need to inspect the body. Non-failure GitHub notifications (PR comments,
    reviews, successful runs) and other senders do not match.
    """
    email = dict(email or {})
    if _sender_address(email) != SENDER:
        return False
    subject = str(email.get("subject") or "").strip()
    return parse_subject(subject) is not None


def parse_subject(subject: str) -> Optional[Dict[str, Any]]:
    match = SUBJECT_RE.match((subject or "").strip())
    if not match:
        return None
    rest = match.group("rest").strip()
    pr = bool(match.group("pr"))
    if pr:
        workflow, _, title = rest.partition(" - ")
        workflow = workflow.strip()
        if not workflow:
            return None
        return {
            "repo": match.group("repo").strip(),
            "workflow": workflow,
            "branch": "",
            "pr": True,
            "pr_title": title.strip(),
            "commit": match.group("sha"),
        }
    if " - " not in rest:
        return None
    workflow, branch = rest.rsplit(" - ", 1)
    workflow, branch = workflow.strip(), branch.strip()
    if not workflow or not branch:
        return None
    return {
        "repo": match.group("repo").strip(),
        "workflow": workflow,
        "branch": branch,
        "pr": False,
        "pr_title": "",
        "commit": match.group("sha"),
    }


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    total = int(round(seconds))
    minutes, secs = divmod(total, 60)
    return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分钟"


def parse_body(body: str) -> Dict[str, Any]:
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    info: Dict[str, Any] = {}
    match = re.search(r"^Repository:\s*(\S+)\s*$", text, re.M)
    if match:
        info["repository"] = match.group(1)
    match = re.search(r"^Workflow:\s*(.+?)\s*$", text, re.M)
    if match:
        info["workflow"] = match.group(1)
    match = re.search(r"^Duration:\s*([\d.]+)\s*(seconds?|minutes?|hours?)\s*$", text, re.M | re.I)
    if match:
        try:
            value = float(match.group(1))
        except ValueError:
            value = 0.0
        unit = match.group(2).lower()
        seconds = value * (60 if unit.startswith("minute") else 3600 if unit.startswith("hour") else 1)
        info["duration_seconds"] = seconds
        info["duration_text"] = _format_duration(seconds)
    match = re.search(r"^Finished:\s*(.+?)\s*$", text, re.M)
    if match:
        info["finished"] = match.group(1)
    match = re.search(r"^View results:\s*(https?://\S+)\s*$", text, re.M)
    if match:
        info["run_url"] = match.group(1)
    jobs: List[Dict[str, Any]] = []
    for job in _JOB_RE.finditer(text):
        jobs.append({
            "name": re.sub(r"\s+", " ", job.group("name")).strip()[:120],
            "status": job.group("status"),
            "annotations": int(job.group("annotations") or 0),
        })
    if jobs:
        info["jobs"] = jobs
    return info


def build_summary(parsed_subject: Mapping[str, Any], parsed_body: Mapping[str, Any]) -> str:
    repo = str(parsed_subject.get("repo") or "")
    workflow = str(parsed_subject.get("workflow") or "")
    branch = str(parsed_subject.get("branch") or "")
    body_repo = str(parsed_body.get("repository") or "")
    if body_repo and repo and body_repo.casefold() != repo.casefold():
        parsed_body = {}
    if parsed_subject.get("pr"):
        lead = f"GitHub Actions：仓库 {repo} 的 PR 运行 {workflow} 失败（提交 {parsed_subject.get('commit')}）"
    else:
        lead = (
            f"GitHub Actions：仓库 {repo} 的 {workflow} 工作流在 {branch} 分支"
            f"运行失败（提交 {parsed_subject.get('commit')}）"
        )
    extras: List[str] = []
    duration_text = str(parsed_body.get("duration_text") or "")
    if duration_text:
        extras.append(f"耗时 {duration_text}")
    failed = [
        job for job in (parsed_body.get("jobs") or [])
        if isinstance(job, Mapping) and job.get("status") == "failed"
    ]
    if failed:
        labels = []
        for job in failed[:4]:
            name = str(job.get("name") or "")[:80]
            annotations = int(job.get("annotations") or 0)
            labels.append(f"{name}（{annotations} 条注解）" if annotations else name)
        extras.append("失败作业：" + "、".join(labels))
        if len(failed) > 4:
            extras.append(f"另有 {len(failed) - 4} 个失败作业")
    finished = str(parsed_body.get("finished") or "")
    if finished:
        extras.append(f"完成于 {finished}")
    summary = lead + ("，" + "，".join(extras) if extras else "") + "。"
    summary += "可查看运行结果定位失败原因，邮件未要求收件人操作。"
    return summary[:880]


def build_card(
    email: Mapping[str, Any],
    parsed_subject: Mapping[str, Any],
    parsed_body: Mapping[str, Any],
) -> str:
    """Gold-style structured card template for GitHub Actions failures."""
    repo = str(parsed_subject.get("repo") or "")
    workflow = str(parsed_subject.get("workflow") or "")
    branch = str(parsed_subject.get("branch") or "")
    commit = str(parsed_subject.get("commit") or "")
    pr_title = str(parsed_subject.get("pr_title") or "").strip()
    duration_text = str(parsed_body.get("duration_text") or "")
    jobs = [job for job in (parsed_body.get("jobs") or []) if isinstance(job, Mapping)]
    failed = [job for job in jobs if job.get("status") == "failed"]
    succeeded = [job for job in jobs if job.get("status") == "succeeded"]
    run_url = str(parsed_body.get("run_url") or "")
    closing = "可查看运行结果以定位失败原因。" if run_url else "邮件仅通知运行结果，未要求收件人操作。"
    lines = []
    if parsed_subject.get("pr"):
        lines.append(f"**{workflow} 运行失败**")
        lines.append("")
        sentence = f"仓库 `{repo}` 的 `{workflow}` 工作流"
        if pr_title:
            sentence += f"在 PR「{pr_title}」上"
        sentence += "运行失败"
        if duration_text:
            sentence += f"，耗时 {duration_text}"
        sentence += "。"
        lines.append(sentence)
        if jobs:
            lines.append("")
            for job in jobs[:12]:
                name = str(job.get("name") or "")[:100]
                status_text = {"failed": "失败", "succeeded": "成功"}.get(str(job.get("status") or ""), str(job.get("status") or ""))
                annotations = int(job.get("annotations") or 0)
                note = f"（{annotations} 条注解）" if annotations else ""
                lines.append(f"- `{name}`：{status_text}{note}")
            if len(jobs) > 12:
                lines.append(f"- 其余 {len(jobs) - 12} 个作业略")
        else:
            lines.extend(["", f"- 仓库：`{repo}`", f"- 提交：`{commit}`"])
            if pr_title:
                lines.append(f"- PR：{pr_title}")
    else:
        lines.append(f"**{workflow} 工作流运行失败**")
        lines.append("")
        lines.append(f"- 仓库：`{repo}`")
        lines.append(f"- 分支：`{branch}`")
        lines.append(f"- 提交：`{commit}`")
        if duration_text:
            lines.append(f"- 耗时：{duration_text}")
        if failed:
            total_annotations = sum(int(job.get("annotations") or 0) for job in failed)
            if len(failed) == 1:
                job = failed[0]
                note = f"，含 {total_annotations} 条注解" if total_annotations else ""
                lines.append(f"- 结果：`{str(job.get('name'))[:100]}` 作业失败{note}")
            else:
                names = "、".join(f"`{str(job.get('name'))[:80]}`" for job in failed[:6])
                note = f"，共 {total_annotations} 条注解" if total_annotations else ""
                lines.append(f"- 结果：{len(failed)} 个作业失败（{names}）{note}")
        if succeeded:
            names = "、".join(f"`{str(job.get('name'))[:80]}`" for job in succeeded[:8])
            lines.append(f"- 通过作业：{names}")
    lines.append("")
    lines.append(closing)
    if run_url:
        lines.extend(["", "**快捷操作**", f"- [查看运行结果]({run_url})"])
    return email_fast_path.card_body(email, "\n".join(lines))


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
    subject = str(email.get("subject") or "").strip()
    parsed_subject = parse_subject(subject)
    if not parsed_subject:
        return None
    parsed_body = parse_body(str(email.get("body") or email.get("body_plain") or email.get("text") or ""))
    summary = build_summary(parsed_subject, parsed_body)
    decision = email_fast_path.decision_draft(
        message_key=str(context.get("message_key") or ""),
        category="system_automation_notice",
        label="系统自动化通知",
        confidence=0.98,
        importance="normal",
        importance_reason="fast-path policy: routine failing GitHub Actions notification",
        summary=summary,
        content_mode="summary_only",
        should_notify=False,
        risk_level="none",
        source_fields=["subject", "body", "sender"],
    )
    failed_jobs = [
        job["name"] for job in (parsed_body.get("jobs") or [])
        if isinstance(job, Mapping) and job.get("status") == "failed"
    ]
    return {
        "module": NAME,
        "version": VERSION,
        "confidence": 0.98,
        "decision": decision,
        "card": build_card(email, parsed_subject, parsed_body),
        "facts": {
            "repo": str(parsed_subject["repo"]),
            "workflow": str(parsed_subject["workflow"]),
            "branch": str(parsed_subject["branch"]),
            "pr": bool(parsed_subject["pr"]),
            "commit": str(parsed_subject["commit"]),
            "duration_seconds": parsed_body.get("duration_seconds"),
            "failed_jobs": failed_jobs[:8],
            "run_url": str(parsed_body.get("run_url") or ""),
            "body_parsed": bool(parsed_body.get("repository") or parsed_body.get("jobs")),
        },
        "reasons": ["sender:notifications@github.com", "subject:run_failed", "body_parsed" if parsed_body.get("jobs") else "subject_only", "policy:silent_no_push"],
    }
