"""Pure decision engine for daily GitHub Projects v2 activity logs.

Everything here is deterministic and free of disk or network I/O.
`actividad.py` feeds webhook payloads here and hands the resulting plans to
`project_client.py`. PR/issue item lifecycle planning lives in `item_lifecycle.py`.
"""

from __future__ import annotations

import datetime
import difflib
import re
from dataclasses import dataclass
from typing import Iterable, Sequence

from sensitive_guard import redact_if_sensitive

EXIT_FAIL = 1
EXIT_GH = 4

ACT_PREFIX = "🤖 "
# Wire-format header shared with downstream activity collectors/readers; keep byte-for-byte compatible.
ACT_ORIGEN = (
    "automático (kiri-pm actividad) · ¿notas a mano? escribilas debajo de **Notas** al final"
)
# Legacy header line without the Notes hint: accepted on parse and upgraded on rewrite.
ACT_ORIGEN_VIEJO = "automático (kiri-pm actividad)"
ACT_NOTAS = "**Notas**"
ACT_EDITADO = "editado"
ACT_SECTIONS: tuple[tuple[str, str], ...] = (
    ("commit", "**Commits**"),
    ("pr", "**PRs**"),
    ("issue", "**Issues**"),
)

_ACT_EVENT_ACTIONS = ("opened", "closed", "reopened")
_ACT_FIRST_RX = re.compile(r"^\*\*Fecha: (\d{4}-\d{2}-\d{2})\*\* · ")
_ACT_LINE_RX = {
    "commit": re.compile(
        r"^- \[`[0-9a-f]{7}`\]\(https://github\.com/([\w.-]+/[\w.-]+)/commit/([0-9a-f]{40})\) (.*) — \1$"
    ),
    "pr": re.compile(
        r"^- \[#(\d+)\]\(https://github\.com/([\w.-]+/[\w.-]+)/pull/\1\) (.*) — (abierto|mergeado|cerrado) — \2$"
    ),
    "issue": re.compile(
        r"^- \[#(\d+)\]\(https://github\.com/([\w.-]+/[\w.-]+)/issues/\1\) (.*) — (abierto|editado|cerrado) — \2$"
    ),
}
_ACT_NOTAS_RX = re.compile(r"^\*\*Notas\*\*[ \t\r]*$", re.MULTILINE)

_ACT_LEAD = (
    f"pm-actividad: si querés modificar la bitácora 🤖 o agregar notas a mano, hacelo debajo de una "
    f"línea que diga exactamente {ACT_NOTAS} al final del cuerpo: la máquina la respeta tal cual."
)
_ACT_ALT = "Si no, borrá el item para que la próxima corrida vuelva a crearlo limpio."


class ActivityError(Exception):
    """Domain or transport failure carrying an explicit CLI exit code."""

    def __init__(self, message: str, code: int = EXIT_FAIL, graphql_types: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.graphql_types = set(graphql_types)


def is_not_found_error(error: ActivityError) -> bool:
    """True when GraphQL reports a missing node (for example, deleted by a parallel run)."""
    return "NOT_FOUND" in error.graphql_types or "Could not resolve to a node" in str(error)


@dataclass(frozen=True)
class ProjectConfig:
    """Target GitHub Project v2 coordinates and configurable field/status names."""

    owner: str
    project_number: int
    owner_type: str = "user"
    field_area: str = "Área"
    field_status: str = "Status"
    field_done_date: str = "Hecho el"
    status_done: str = "Done"
    status_review: str = "In review"
    status_backlog: str = "Backlog"
    pin_prefix: str = "📍"

    def __post_init__(self) -> None:
        if not self.owner or not self.owner.strip():
            raise ActivityError("pm-actividad: --owner no puede estar vacío.")
        if self.project_number <= 0:
            raise ActivityError("pm-actividad: --project-number debe ser un entero positivo.")
        if self.owner_type not in ("user", "organization"):
            raise ActivityError(
                f"pm-actividad: --owner-type {self.owner_type!r} inválido; válidos: user, organization."
            )
        if not self.pin_prefix:
            # "".startswith("") is True: an empty prefix would pin every item and silently stop automation.
            raise ActivityError("pm-actividad: --pin-prefix no puede estar vacío.")

    @property
    def project_url(self) -> str:
        segment = "orgs" if self.owner_type == "organization" else "users"
        return f"https://github.com/{segment}/{self.owner}/projects/{self.project_number}"


@dataclass(frozen=True)
class ActivityEvent:
    """Normalized commit, PR, or issue entry rendered into a daily activity draft."""

    kind: str
    key: str
    repo: str
    text: str
    fecha: str | None = None
    sha: str | None = None
    number: int | None = None
    state: str | None = None


@dataclass(frozen=True)
class VerificationResult:
    """Post-write verification decision returned by `plan_verification_step`."""

    action: str  # "ok" | "lag" | "retry" | "error"
    items: list[dict] | None
    message: str


# ── timestamps and payload extraction ───────────────────────────────────────

def to_local_date(timestamp: str, tz: datetime.tzinfo | None = None) -> str:
    """Convert an ISO-8601 timestamp into YYYY-MM-DD in the configured local timezone."""
    dt = datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return dt.astimezone(tz).date().isoformat()


def accepted_event_actions(event_name: str) -> tuple[str, ...]:
    return _ACT_EVENT_ACTIONS + ("edited",) if event_name == "issues" else _ACT_EVENT_ACTIONS


def build_activity_title(fecha: str, area: str) -> str:
    return f"{ACT_PREFIX}{fecha} · {area} · actividad"


def extract_events_from_payload(
    event_name: str,
    payload: dict,
    repo: str | None = None,
    tz: datetime.tzinfo | None = None,
) -> tuple[list[ActivityEvent], str]:
    """Extract normalized daily activity events from a GitHub Actions webhook payload."""
    repo_name = repo or (payload.get("repository") or {}).get("full_name")
    if not repo_name:
        raise ActivityError(
            "pm-actividad: falta --repo owner/name (y el payload no trae repository.full_name)."
        )

    if event_name == "push":
        ref = payload.get("ref") or ""
        default_branch = (payload.get("repository") or {}).get("default_branch")
        if not default_branch:
            raise ActivityError(
                "pm-actividad: el payload de push no trae repository.default_branch; ¿es un push de verdad?"
            )
        if ref != f"refs/heads/{default_branch}":
            return [], f"push a {ref or '(sin ref)'}, no a la rama default ({default_branch}): nada que registrar."
        if payload.get("deleted"):
            return [], "push que borra la rama: nada que registrar."
        commits = payload.get("commits") or []
        events = [
            ActivityEvent(
                kind="commit",
                key=commit["id"],
                repo=repo_name,
                sha=commit["id"],
                fecha=to_local_date(commit["timestamp"], tz=tz),
                text=commit.get("message") or "",
            )
            for commit in commits
            if commit.get("distinct", True)
        ]
        if events:
            return events, ""
        note = (
            "push sin commits nuevos (todos distinct: false): nada que registrar."
            if commits
            else "push sin commits: nada que registrar."
        )
        return [], note

    if event_name in ("pull_request", "issues"):
        kind = "pr" if event_name == "pull_request" else "issue"
        obj_key = "pull_request" if kind == "pr" else "issue"
        obj = payload.get(obj_key)
        action = payload.get("action")
        if not obj:
            raise ActivityError(f"pm-actividad: el payload de {event_name} no trae {obj_key}.")
        allowed = accepted_event_actions(event_name)
        if action not in allowed:
            return [], f"{event_name}.{action}: solo se registran {', '.join(allowed)}."
        if action == "edited":
            state, ts = ACT_EDITADO, obj.get("updated_at") or obj["created_at"]
        elif action == "opened":
            state, ts = "abierto", obj["created_at"]
        elif action == "reopened":
            state, ts = "abierto", obj.get("updated_at") or obj["created_at"]
        elif kind == "pr" and (obj.get("merged") or obj.get("merged_at")):
            state, ts = "mergeado", obj.get("merged_at") or obj["closed_at"]
        else:
            state, ts = "cerrado", obj.get("closed_at") or obj.get("updated_at")
        number = int(obj["number"])
        return [
            ActivityEvent(
                kind=kind,
                key=f"{repo_name}#{number}",
                repo=repo_name,
                number=number,
                state=state,
                fecha=to_local_date(ts, tz=tz),
                text=obj.get("title") or "",
            )
        ], ""

    raise ActivityError(
        f"pm-actividad: --event-name {event_name!r} no se registra; válidos: push, pull_request, issues."
    )


# ── activity draft markdown: parse, merge, render, Notas ────────────────────

def format_activity_line(event: ActivityEvent) -> str:
    safe_text = redact_if_sensitive(event.text)
    if event.kind == "commit":
        assert event.sha is not None
        return (
            f"- [`{event.sha[:7]}`](https://github.com/{event.repo}/commit/{event.sha}) "
            f"{safe_text} — {event.repo}"
        )
    path = "pull" if event.kind == "pr" else "issues"
    return (
        f"- [#{event.number}](https://github.com/{event.repo}/{path}/{event.number}) "
        f"{safe_text} — {event.state} — {event.repo}"
    )


def split_notas_section(body: str | None) -> tuple[str, str | None]:
    """Split a draft body into (machine-owned section, human **Notas** section or None)."""
    text = body or ""
    match = _ACT_NOTAS_RX.search(text)
    return (text, None) if not match else (text[: match.start()], text[match.start() :])


def join_notas_blocks(blocks: Iterable[str | None]) -> str | None:
    """Concatenate human **Notas** blocks oldest-first without repeating identical ones."""
    unique: list[str] = []
    seen: set[str] = set()
    for block in blocks:
        if block is None or block.rstrip() in seen:
            continue
        seen.add(block.rstrip())
        unique.append(block)
    if not unique:
        return None
    return "\n\n".join([b.rstrip("\r\n") for b in unique[:-1]] + [unique[-1]])


def render_activity_body(
    fecha: str,
    events: Sequence[ActivityEvent],
    notas: str | None = None,
) -> str:
    """Render the full daily activity markdown body, appending preserved **Notas** verbatim."""
    lines = [f"**Fecha: {fecha}** · {ACT_ORIGEN}"]
    for kind, header in ACT_SECTIONS:
        rows = [format_activity_line(ev) for ev in events if ev.kind == kind]
        if rows:
            lines.extend(["", header])
            lines.extend(rows)
    rendered = "\n".join(lines)
    return f"{rendered}\n\n{notas}" if notas is not None else rendered


def parse_activity_body(body: str | None) -> list[ActivityEvent]:
    """Strictly parse machine-owned lines above **Notas**; fail rather than overwrite manual edits."""
    machine_part, _ = split_notas_section(body)
    nonblank = [ln for ln in machine_part.split("\n") if ln.strip()]
    if not nonblank:
        return []
    if not _ACT_FIRST_RX.match(nonblank[0].strip()):
        raise ActivityError(
            f"{_ACT_LEAD}\n"
            f'  No sé fusionarla: no empieza con "**Fecha: YYYY-MM-DD** · …" '
            f"(primera línea: {nonblank[0].strip()[:60]!r}).\n"
            f"  {_ACT_ALT}"
        )
    headers = {header: kind for kind, header in ACT_SECTIONS}
    current_kind: str | None = None
    events: list[ActivityEvent] = []
    for raw_line in nonblank[1:]:
        line = raw_line.rstrip()
        if line in headers:
            current_kind = headers[line]
            continue
        match = _ACT_LINE_RX[current_kind].match(line) if current_kind else None
        if not match:
            raise ActivityError(
                f"{_ACT_LEAD}\n"
                f"  No sé fusionarla: tiene una línea fuera del template, arriba de {ACT_NOTAS}: "
                f"{line[:60]!r}.\n"
                f"  {_ACT_ALT}"
            )
        if current_kind == "commit":
            repo, sha, text = match.group(1), match.group(2), match.group(3)
            events.append(ActivityEvent(kind="commit", key=sha, repo=repo, sha=sha, text=text))
        else:
            number, repo, text, state = match.group(1), match.group(2), match.group(3), match.group(4)
            events.append(
                ActivityEvent(
                    kind=current_kind,
                    key=f"{repo}#{number}",
                    repo=repo,
                    number=int(number),
                    state=state,
                    text=text,
                )
            )
    return events


def merge_activity_bodies(
    fecha: str,
    existing_bodies: Sequence[str],
    new_events: Sequence[ActivityEvent],
    extra_notas: Sequence[str | None] = (),
) -> str:
    """Merge existing draft bodies (oldest first) with new events, preserving order and **Notas**."""
    merged: dict[str, ActivityEvent] = {}
    for body in existing_bodies:
        for ev in parse_activity_body(body):
            merged[ev.key] = ev
    for ev in new_events:
        if ev.state == ACT_EDITADO and ev.key in merged:
            continue
        merged[ev.key] = ev
    notas = join_notas_blocks([split_notas_section(b)[1] for b in existing_bodies] + list(extra_notas))
    return render_activity_body(fecha, list(merged.values()), notas)


def choose_canonical_draft(items: Sequence[dict]) -> tuple[dict | None, list[dict]]:
    """Keep the oldest matching draft (by createdAt, then id) and mark duplicates for deletion."""
    if not items:
        return None, []
    ordered = sorted(items, key=lambda item: (item.get("createdAt") or "", item["id"]))
    return ordered[0], ordered[1:]


def group_events_by_fecha(events: Sequence[ActivityEvent]) -> dict[str, list[ActivityEvent]]:
    grouped: dict[str, list[ActivityEvent]] = {}
    for ev in events:
        assert ev.fecha is not None
        grouped.setdefault(ev.fecha, []).append(ev)
    return dict(sorted(grouped.items()))


def find_missing_event_keys(
    body: str,
    events: Sequence[ActivityEvent],
    notas: str | None = None,
) -> list[str]:
    """Return event keys (or **Notas**) missing or downgraded after another concurrent run wrote."""
    present = {ev.key: ev.state for ev in parse_activity_body(body)}
    missing = [
        ev.key
        for ev in events
        if ev.key not in present or (present[ev.key] != ev.state and ev.state != ACT_EDITADO)
    ]
    if notas is not None and notas.rstrip() not in (split_notas_section(body)[1] or ""):
        missing.append(ACT_NOTAS)
    return missing


def plan_verification_step(
    *,
    written_id: str,
    was_created: bool,
    filtered_items: Sequence[dict],
    by_id_item: dict | None,
    events: Sequence[ActivityEvent],
    notas: str | None,
) -> VerificationResult:
    """Decide whether post-write verification succeeded, hit search index lag, or must re-merge."""
    if any(item["id"] == written_id for item in filtered_items):
        all_items, seen_in_filter = list(filtered_items), True
    elif by_id_item is None:
        if was_created:
            return VerificationResult(
                action="error",
                items=None,
                message=(
                    f"creé {written_id} pero ni el filtro del server ni la lectura por id lo encuentran. "
                    "No lo borré: revisá el Project y la consulta de búsqueda."
                ),
            )
        return VerificationResult(
            action="retry",
            items=list(filtered_items),
            message=f"{written_id} ya no está (¿lo fusionó otra corrida?)",
        )
    else:
        all_items, seen_in_filter = list(filtered_items) + [by_id_item], False

    keep, duplicates = choose_canonical_draft(all_items)
    assert keep is not None
    missing = find_missing_event_keys(keep["content"].get("body") or "", events, notas)
    if not missing and not duplicates:
        if seen_in_filter:
            return VerificationResult(
                action="ok",
                items=None,
                message=f"verificado: las {len(events)} clave(s) de esta corrida están en {keep['id']}.",
            )
        return VerificationResult(
            action="lag",
            items=None,
            message=(
                f"verificado por id: las {len(events)} clave(s) de esta corrida están en {keep['id']}; "
                "el filtro del server todavía no lo ve (índice atrasado). Si otra corrida creó otra 🤖 "
                "a la vez, la próxima corrida las fusiona."
            ),
        )
    extra = f" y hay {len(duplicates)} duplicada(s)" if duplicates else ""
    return VerificationResult(
        action="retry",
        items=all_items,
        message=f"faltan {len(missing)} clave(s) en {keep['id']}{extra} (otra corrida escribió a la vez)",
    )


def format_body_diff(old: str | None, new: str, label: str, icon: str = "🤖") -> str:
    """Produce a readable unified diff between previous and updated draft bodies."""
    diff = list(
        difflib.unified_diff(
            (old or "").split("\n"),
            new.split("\n"),
            f"{icon} {label} (antes)",
            f"{icon} {label} (después)",
            lineterm="",
        )
    )
    return "\n".join(diff) if diff else "(sin cambios)"
