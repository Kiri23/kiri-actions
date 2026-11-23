"""Pure PR/issue lifecycle extraction, live-status rules, and project item decision table.

Used by `actividad.py` alongside `engine.py`; performs zero disk or network I/O.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from engine import ActivityError, ProjectConfig, accepted_event_actions, to_local_date

_LIVE_STATUS_KEY_RX = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")


@dataclass(frozen=True)
class ItemLifecycle:
    """PR or issue lifecycle transition synced onto its GitHub Project item."""

    kind: str
    key: str
    node_id: str
    event_kind: str
    event_date: str | None = None
    reopened: bool = False
    draft: bool = False
    live_status: str | None = None


@dataclass(frozen=True)
class ItemState:
    """Current project field values for a single PR or issue item."""

    status: str | None = None
    area: str | None = None
    done_date: str | None = None
    archived: bool = False


@dataclass(frozen=True)
class LiveStatusRule:
    """Rule deriving an open issue's project Status from a number in its body."""

    issue_key: str
    pattern: re.Pattern[str]
    status_when_active: str
    status_when_zero: str
    line_number: int


def extract_lifecycles_from_payload(
    event_name: str,
    payload: dict,
    repo: str,
    tz: datetime.tzinfo | None = None,
) -> list[ItemLifecycle]:
    """Extract zero or one PR/issue lifecycle transition from a webhook payload."""
    if event_name not in ("pull_request", "issues"):
        return []
    action = payload.get("action")
    if action not in accepted_event_actions(event_name):
        return []

    if action == "edited":
        issue = payload["issue"]
        return [
            ItemLifecycle(
                kind="issue",
                key=f"{repo}#{issue['number']}",
                node_id=issue["node_id"],
                event_kind="edited",
                draft=bool(issue.get("draft")),
            )
        ]

    if event_name == "pull_request":
        pr = payload["pull_request"]
        if action in ("opened", "reopened"):
            return [
                ItemLifecycle(
                    kind="pr",
                    key=f"{repo}#{pr['number']}",
                    node_id=pr["node_id"],
                    event_kind="open",
                    reopened=action == "reopened",
                    draft=bool(pr.get("draft")),
                )
            ]
        if pr.get("merged") or pr.get("merged_at"):
            when_ts = pr.get("merged_at") or pr["closed_at"]
            return [
                ItemLifecycle(
                    kind="pr",
                    key=f"{repo}#{pr['number']}",
                    node_id=pr["node_id"],
                    event_kind="merged",
                    event_date=to_local_date(when_ts, tz=tz),
                    draft=bool(pr.get("draft")),
                )
            ]
        return [
            ItemLifecycle(
                kind="pr",
                key=f"{repo}#{pr['number']}",
                node_id=pr["node_id"],
                event_kind="closed",
                draft=bool(pr.get("draft")),
            )
        ]

    issue = payload["issue"]
    if action in ("opened", "reopened"):
        return [
            ItemLifecycle(
                kind="issue",
                key=f"{repo}#{issue['number']}",
                node_id=issue["node_id"],
                event_kind="open",
                reopened=action == "reopened",
                draft=bool(issue.get("draft")),
            )
        ]
    reason = issue.get("state_reason")
    if reason in ("completed", "not_planned"):
        when_ts = issue.get("closed_at") or issue.get("updated_at")
        return [
            ItemLifecycle(
                kind="issue",
                key=f"{repo}#{issue['number']}",
                node_id=issue["node_id"],
                event_kind=reason,
                event_date=to_local_date(when_ts, tz=tz) if when_ts else None,
            )
        ]
    return [
        ItemLifecycle(
            kind="issue",
            key=f"{repo}#{issue['number']}",
            node_id=issue["node_id"],
            event_kind="closed",
        )
    ]


def parse_live_status_rules(text: str, source_name: str = "live-status-rules") -> dict[str, LiveStatusRule]:
    """Parse TAB-separated live-status rules into a lowercase issue-key map."""
    rules: dict[str, LiveStatusRule] = {}
    for line_no, line in enumerate((text or "").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 4 or not all(part.strip() for part in parts):
            raise ActivityError(
                f"pm-actividad: {source_name}:{line_no}: se esperaban 4 columnas separadas por TAB "
                f"(owner/repo#N, regex, Status si N≥1, Status si N=0): {line!r}"
            )
        issue_key, raw_rx, when_active, when_zero = (
            parts[0].strip(),
            parts[1],
            parts[2].strip(),
            parts[3].strip(),
        )
        if not _LIVE_STATUS_KEY_RX.match(issue_key):
            raise ActivityError(
                f"pm-actividad: {source_name}:{line_no}: {issue_key!r} no es owner/repo#N."
            )
        key_lower = issue_key.casefold()
        if key_lower in rules:
            prev = rules[key_lower].line_number
            raise ActivityError(
                f"pm-actividad: {source_name}:{line_no}: {issue_key} ya tiene regla en la línea {prev}: "
                "una fila por issue."
            )
        try:
            compiled = re.compile(raw_rx, re.MULTILINE)
        except re.error as exc:
            raise ActivityError(
                f"pm-actividad: {source_name}:{line_no}: el regex {raw_rx!r} no compila: {exc}"
            ) from exc
        if compiled.groups != 1:
            raise ActivityError(
                f"pm-actividad: {source_name}:{line_no}: el regex {raw_rx!r} tiene {compiled.groups} grupos; "
                "tiene que tener uno (el número)."
            )
        rules[key_lower] = LiveStatusRule(
            issue_key=issue_key,
            pattern=compiled,
            status_when_active=when_active,
            status_when_zero=when_zero,
            line_number=line_no,
        )
    return rules


def evaluate_live_status_rule(rule: LiveStatusRule, body: str | None) -> tuple[str | None, str | None]:
    """Match a live-status rule against an issue body → (status, None) or (None, warning)."""
    match = rule.pattern.search(body or "")
    if not match or not (match.group(1) or "").isdigit():
        return None, (
            f"{rule.issue_key}: el regex {rule.pattern.pattern!r} de live-status-rules no encuentra un número "
            "en el body; no toco su Status."
        )
    count = int(match.group(1))
    return (rule.status_when_active if count >= 1 else rule.status_when_zero), None


def attach_live_statuses(
    lifecycles: Sequence[ItemLifecycle],
    issue: dict | None,
    rules: dict[str, LiveStatusRule],
) -> tuple[list[ItemLifecycle], list[str]]:
    """Attach derived live statuses to matching open issues and drop plain edited events."""
    resolved: list[ItemLifecycle] = []
    warnings: list[str] = []
    for lc in lifecycles:
        rule = rules.get(lc.key.casefold()) if lc.kind == "issue" else None
        if rule and lc.event_kind in ("open", "edited") and (issue or {}).get("state", "open") == "open":
            status, warning = evaluate_live_status_rule(rule, (issue or {}).get("body"))
            if status:
                lc = replace(lc, live_status=status)
            elif warning:
                warnings.append(warning)
        if lc.event_kind == "edited" and not lc.live_status:
            continue
        resolved.append(lc)
    return resolved, warnings


def validate_live_statuses(
    lifecycles: Sequence[ItemLifecycle],
    resolve_status_option: Callable[[str], str],
) -> tuple[list[ItemLifecycle], list[str]]:
    """Canonicalize live-status names against project options; drop invalid ones with a warning."""
    validated: list[ItemLifecycle] = []
    warnings: list[str] = []
    for lc in lifecycles:
        if lc.live_status:
            try:
                canonical = resolve_status_option(lc.live_status)
                lc = replace(lc, live_status=canonical)
            except ActivityError as exc:
                msg = str(exc).removeprefix("pm-actividad: ")
                warnings.append(f"{lc.key}: {msg} (live-status-rules); no toco su Status.")
                lc = replace(lc, live_status=None)
                if lc.event_kind == "edited":
                    continue
        validated.append(lc)
    return validated, warnings


def plan_item_field_writes(
    lifecycle: ItemLifecycle,
    current: ItemState,
    area: str,
    config: ProjectConfig,
) -> list[tuple[str, str | bool | None]]:
    """Decide which project fields to update for a PR/issue without overwriting human intent."""
    if current.status and current.status.startswith(config.pin_prefix):
        return []
    writes: list[tuple[str, str | bool | None]] = []
    if not current.area:
        writes.append(("area", area))

    pr_to_review = (None, config.status_backlog)
    pr_archivable = (None, config.status_review)

    if lifecycle.live_status and lifecycle.event_kind in ("open", "edited"):
        if current.status != lifecycle.live_status:
            writes.append(("status", lifecycle.live_status))
        if lifecycle.reopened and current.done_date:
            writes.append(("done_date", None))
    elif lifecycle.event_kind == "open":
        if lifecycle.draft:
            pass
        elif lifecycle.reopened and current.status == config.status_done:
            target = config.status_review if lifecycle.kind == "pr" else config.status_backlog
            writes.append(("status", target))
        elif lifecycle.kind == "pr" and current.status in pr_to_review:
            writes.append(("status", config.status_review))
        elif lifecycle.kind == "issue" and current.status is None:
            writes.append(("status", config.status_backlog))
        if lifecycle.reopened and current.done_date:
            writes.append(("done_date", None))
    elif lifecycle.event_kind in ("merged", "completed", "not_planned"):
        if current.status != config.status_done:
            writes.append(("status", config.status_done))
        if lifecycle.event_date and not current.done_date:
            writes.append(("done_date", lifecycle.event_date))
    elif lifecycle.event_kind == "closed" and lifecycle.kind == "pr":
        if current.status in pr_archivable and not current.archived:
            writes.append(("archived", True))
    return writes


def apply_item_field_writes(
    current: ItemState,
    writes: Sequence[tuple[str, str | bool | None]],
) -> ItemState:
    """Compute the expected ItemState after applying planned field writes."""
    state = current
    for field_key, value in writes:
        if field_key == "area":
            state = replace(state, area=value if isinstance(value, str) else None)
        elif field_key == "status":
            state = replace(state, status=value if isinstance(value, str) else None)
        elif field_key == "done_date":
            state = replace(state, done_date=value if isinstance(value, str) else None)
        elif field_key == "archived":
            state = replace(state, archived=bool(value))
    return state


def describe_item_writes(
    writes: Sequence[tuple[str, str | bool | None]],
    config: ProjectConfig,
) -> str:
    names = {
        "area": config.field_area,
        "status": config.field_status,
        "done_date": config.field_done_date,
    }
    parts = []
    for field_key, value in writes:
        if field_key == "archived":
            parts.append("archivar")
        elif value is None:
            parts.append(f"{names[field_key]}=(vacío)")
        else:
            parts.append(f"{names[field_key]}={value}")
    return ", ".join(parts)
