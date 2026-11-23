#!/usr/bin/env python3
"""CLI entrypoint and orchestration for the pm-actividad composite action.

Reads a GitHub Actions event payload, runs the pure decision engine in `engine.py`,
and persists daily activity drafts and PR/issue item updates via `project_client.py`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
from typing import Callable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engine import (
    EXIT_FAIL,
    EXIT_GH,
    ActivityError,
    ActivityEvent,
    ProjectConfig,
    build_activity_title,
    choose_canonical_draft,
    extract_events_from_payload,
    format_body_diff,
    group_events_by_fecha,
    merge_activity_bodies,
    plan_verification_step,
    split_notas_section,
)
from item_lifecycle import (
    ItemLifecycle,
    ItemState,
    apply_item_field_writes,
    attach_live_statuses,
    describe_item_writes,
    extract_lifecycles_from_payload,
    parse_live_status_rules,
    plan_item_field_writes,
    validate_live_statuses,
)
from project_client import GitHubProjectClient

MAX_UPSERT_ATTEMPTS = 3
MAX_READ_ATTEMPTS = 3
DEFAULT_READ_PAUSE_SECONDS = 2
DEFAULT_LAG_PAUSE_SECONDS = 20


def resolve_timezone(timezone_name: str | None = None) -> datetime.tzinfo | None:
    """Validate an IANA timezone name via zoneinfo.ZoneInfo; None/empty uses local OS timezone."""
    raw = os.environ.get("TZ") if timezone_name is None else timezone_name
    if raw is None or not raw.strip():
        return None
    name = raw.strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError) as exc:
        raise ActivityError(
            f"pm-actividad: zona horaria inválida {name!r} (usá un nombre IANA válido, por ejemplo UTC).",
            EXIT_FAIL,
        ) from exc


def _write_activity_draft(
    *,
    client: GitHubProjectClient,
    config: ProjectConfig,
    fecha: str,
    area: str,
    keep: dict | None,
    duplicates: Sequence[dict],
    old_body: str | None,
    new_body: str,
) -> tuple[str, bool]:
    title = build_activity_title(fecha, area)
    if keep is None:
        client.ensure_done_date_field()
        created = client.create_draft_with_fields(
            title,
            new_body,
            select_fields=[(config.field_area, area), (config.field_status, config.status_done)],
            date_fields=[(config.field_done_date, fecha)],
        )
        print(f"  creada ({created['id']}).")
        return created["id"], True

    if new_body != old_body:
        client.update_draft_body(keep["content"]["id"], new_body)
    values = keep["values"]
    if values.get(config.field_area) != area:
        client.set_single_select_field(keep["id"], config.field_area, area)
    if values.get(config.field_status) != config.status_done:
        client.set_single_select_field(keep["id"], config.field_status, config.status_done)
    if values.get(config.field_done_date) != fecha:
        client.ensure_done_date_field()
        client.set_date_field(keep["id"], config.field_done_date, fecha)
    # Delete duplicates only after the merged body has been written to the canonical item.
    for dup in duplicates:
        if not client.delete_project_item(dup["id"], ignore_missing=True):
            print(f"  {dup['id']} ya lo había borrado otra corrida; sigo.")
    status_note = "actualizada." if new_body != old_body or duplicates else "sin cambios: no se escribió nada."
    print(f"  {status_note}")
    return keep["id"], False


def _reread_activity_drafts(
    client: GitHubProjectClient,
    fecha: str,
    area: str,
    written_id: str,
    *,
    read_pause: float,
    sleep_fn: Callable[[float], None],
) -> list[dict]:
    items: list[dict] = []
    for attempt in range(MAX_READ_ATTEMPTS):
        items = client.find_activity_drafts(fecha, area)
        if any(item["id"] == written_id for item in items):
            return items
        if attempt < MAX_READ_ATTEMPTS - 1 and read_pause > 0:
            sleep_fn(read_pause * (attempt + 1))
    return items


def upsert_daily_activity(
    client: GitHubProjectClient,
    config: ProjectConfig,
    fecha: str,
    area: str,
    events: Sequence[ActivityEvent],
    *,
    dry_run: bool = False,
    read_pause: float = DEFAULT_READ_PAUSE_SECONDS,
    lag_pause: float = DEFAULT_LAG_PAUSE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Read, merge, write, and verify the daily activity draft against concurrent runs."""
    title = build_activity_title(fecha, area)
    items = client.find_activity_drafts(fecha, area)
    preserved_notas: str | None = None

    for attempt in range(1, MAX_UPSERT_ATTEMPTS + 1):
        keep, duplicates = choose_canonical_draft(items)
        old_body = keep["content"].get("body") if keep else None
        bodies = [it["content"].get("body") or "" for it in ([keep] if keep else []) + duplicates]
        extra = [preserved_notas] if preserved_notas is not None else ()
        new_body = merge_activity_bodies(fecha, bodies, events, extra_notas=extra)
        preserved_notas = split_notas_section(new_body)[1]

        if attempt == 1:
            suffix = f"  ({keep['id']})" if keep else "  (nueva)"
            print(f"── {title}{suffix}")
            print(format_body_diff(old_body, new_body, f"{fecha} · {area}", icon="🤖"))
        for dup in duplicates:
            assert keep is not None
            print(f"  duplicada (carrera): {dup['id']} → se fusiona en {keep['id']} y se borra")
        if dry_run:
            return

        written_id, was_created = _write_activity_draft(
            client=client,
            config=config,
            fecha=fecha,
            area=area,
            keep=keep,
            duplicates=duplicates,
            old_body=old_body,
            new_body=new_body,
        )
        items = _reread_activity_drafts(
            client, fecha, area, written_id, read_pause=read_pause, sleep_fn=sleep_fn
        )
        by_id = (
            None
            if any(item["id"] == written_id for item in items)
            else client.fetch_activity_draft_by_id(written_id)
        )
        result = plan_verification_step(
            written_id=written_id,
            was_created=was_created,
            filtered_items=items,
            by_id_item=by_id,
            events=events,
            notas=preserved_notas,
        )

        if result.action == "lag" and was_created:
            print(
                f"  el filtro no ve {written_id} todavía; espero {lag_pause}s por si otra corrida creó otra 🤖."
            )
            if lag_pause > 0:
                sleep_fn(lag_pause)
            items = client.find_activity_drafts(fecha, area)
            by_id = (
                None
                if any(item["id"] == written_id for item in items)
                else client.fetch_activity_draft_by_id(written_id)
            )
            result = plan_verification_step(
                written_id=written_id,
                was_created=was_created,
                filtered_items=items,
                by_id_item=by_id,
                events=events,
                notas=preserved_notas,
            )

        if result.action == "ok":
            print(f"  {result.message}")
            return
        if result.action == "lag":
            print(f"  {result.message}")
            print(
                f"pm-actividad: aviso: el filtro `is:draft actividad {fecha} {area}` no ve {written_id} "
                "(índice atrasado); por id está bien. Si otra corrida creó otra 🤖 a la vez, la próxima "
                "corrida las fusionará automáticamente.",
                file=sys.stderr,
            )
            return
        if result.action == "error":
            raise ActivityError(f"pm-actividad: {result.message} ({title!r})", EXIT_GH)

        items = result.items or []
        next_step = (
            f"re-fusiono (intento {attempt + 1}/{MAX_UPSERT_ATTEMPTS})"
            if attempt < MAX_UPSERT_ATTEMPTS
            else "sin más intentos"
        )
        print(f"  verificación: {result.message} → {next_step}.")

    raise ActivityError(
        f"pm-actividad: tras {MAX_UPSERT_ATTEMPTS} intentos la bitácora {title!r} sigue sin todas "
        "las claves de esta corrida (otras corridas la pisan).",
        EXIT_GH,
    )


def sync_project_item(
    client: GitHubProjectClient,
    config: ProjectConfig,
    lifecycle: ItemLifecycle,
    area: str,
    *,
    dry_run: bool = False,
) -> None:
    """Add the PR or issue to the project, apply field writes, and verify by re-reading."""
    if dry_run:
        try:
            item_id, current = client.find_item_readonly(lifecycle.node_id)
        except ActivityError as err:
            first_line = str(err).splitlines()[0]
            print(f"  item {lifecycle.key}: no pude leerlo sin escribir ({first_line}); sin plan.")
            return
        is_new = item_id is None
        current_state = current or ItemState()
    else:
        item_id = client.add_content_item(lifecycle.node_id)
        current_state = client.fetch_item_fields(item_id)
        is_new = False

    writes = plan_item_field_writes(lifecycle, current_state, area, config)
    archived_tag = " · archivado" if current_state.archived else ""
    state_summary = (
        f"[{current_state.status or '-'} · {current_state.area or '-'} · "
        f"{current_state.done_date or '-'}{archived_tag}]"
    )
    reopened_tag = ", reabierto" if lifecycle.reopened else ""
    live_tag = f", live-status → {lifecycle.live_status}" if lifecycle.live_status else ""
    new_tag = f"(se agregaría al #{config.project_number}) " if is_new else ""
    action_text = describe_item_writes(writes, config) if writes else "sin cambios"
    print(
        f"  item {lifecycle.key} ({lifecycle.event_kind}{reopened_tag}{live_tag}) "
        f"{new_tag}{item_id or ''} {state_summary}: {action_text}"
    )
    if dry_run or not writes:
        return

    assert item_id is not None
    for field_key, value in writes:
        if field_key == "area":
            assert isinstance(value, str)
            client.set_single_select_field(item_id, config.field_area, value)
        elif field_key == "status":
            assert isinstance(value, str)
            client.set_single_select_field(item_id, config.field_status, value)
        elif field_key == "archived":
            client.archive_project_item(item_id)
        elif value is None:
            client.clear_item_field(item_id, config.field_done_date)
        else:
            assert isinstance(value, str)
            client.ensure_done_date_field()
            client.set_date_field(item_id, config.field_done_date, value)

    expected = apply_item_field_writes(current_state, writes)
    actual = client.fetch_item_fields(item_id)
    mismatches = [
        field_key
        for field_key, _ in writes
        if getattr(actual, field_key) != getattr(expected, field_key)
    ]
    if mismatches:
        detail = ", ".join(f"{k}={getattr(actual, k)!r}" for k in mismatches)
        raise ActivityError(
            f"pm-actividad: escribí {describe_item_writes(writes, config)} en {item_id} "
            f"({lifecycle.key}) pero al releer {detail}. Revisalo en {config.project_url}.",
            EXIT_GH,
        )
    print("    verificado.")


def run_from_event(
    *,
    config: ProjectConfig,
    event_path: str,
    event_name: str,
    repo: str | None,
    area: str,
    timezone_name: str | None = None,
    live_status_rules_text: str = "",
    dry_run: bool = False,
    client_factory: Callable[[ProjectConfig], GitHubProjectClient] = GitHubProjectClient,
    read_pause: float = DEFAULT_READ_PAUSE_SECONDS,
    lag_pause: float = DEFAULT_LAG_PAUSE_SECONDS,
) -> int:
    """Load the webhook JSON, update the daily activity draft, and sync the PR/issue item."""
    tz = resolve_timezone(timezone_name)
    try:
        with open(event_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ActivityError(f"pm-actividad: no pude leer el payload {event_path}: {exc}") from exc

    events, note = extract_events_from_payload(event_name, payload, repo=repo, tz=tz)
    repo_name = repo or payload["repository"]["full_name"]
    lifecycles = extract_lifecycles_from_payload(event_name, payload, repo_name, tz=tz)

    if event_name == "issues":
        try:
            rules = parse_live_status_rules(live_status_rules_text) if live_status_rules_text.strip() else {}
        except ActivityError as err:
            rules = {}
            msg = str(err).removeprefix("pm-actividad: ")
            print(f"pm-actividad: aviso: {msg}; sigo sin reglas.", file=sys.stderr)
        lifecycles, warnings = attach_live_statuses(lifecycles, payload.get("issue"), rules)
        for warning in warnings:
            print(f"pm-actividad: aviso: {warning}", file=sys.stderr)

    if not events:
        print(f"actividad: {note}")
        return 0

    client = client_factory(config)
    canonical_area = client.resolve_single_select_option(config.field_area, area)["name"]
    lifecycles, status_warnings = validate_live_statuses(
        lifecycles,
        lambda val: client.resolve_single_select_option(config.field_status, val)["name"],
    )
    for warning in status_warnings:
        print(f"pm-actividad: aviso: {warning}", file=sys.stderr)

    for fecha, day_events in group_events_by_fecha(events).items():
        upsert_daily_activity(
            client,
            config,
            fecha,
            canonical_area,
            day_events,
            dry_run=dry_run,
            read_pause=read_pause,
            lag_pause=lag_pause,
        )

    if lifecycles:
        print(f"── items del #{config.project_number} (PRs e issues)")
        for lifecycle in lifecycles:
            sync_project_item(client, config, lifecycle, canonical_area, dry_run=dry_run)

    if dry_run:
        print("\n(--dry-run: no se escribió nada)")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pm-actividad",
        description="Record GitHub Actions push/PR/issue events into a GitHub Projects v2 daily log.",
    )
    parser.add_argument("--event-path", required=True, help="Path to GitHub Actions event JSON file.")
    parser.add_argument(
        "--event-name",
        required=True,
        help="GitHub Actions event name (push, pull_request, issues).",
    )
    parser.add_argument("--repo", required=True, help="Repository in owner/name format.")
    parser.add_argument("--owner", required=True, help="GitHub Project owner login.")
    parser.add_argument(
        "--owner-type",
        default="user",
        choices=("user", "organization"),
        help="Whether the project belongs to a user or an organization.",
    )
    parser.add_argument(
        "--project-number",
        required=True,
        type=int,
        help="GitHub Projects v2 number.",
    )
    parser.add_argument("--area", required=True, help="Option name for the Area single-select field.")
    parser.add_argument(
        "--timezone",
        default=None,
        help="IANA timezone name for mapping timestamps to local dates (defaults to TZ env var or local time).",
    )
    parser.add_argument("--field-area", default="Área", help="Single-select field name for area.")
    parser.add_argument("--field-status", default="Status", help="Single-select field name for status.")
    parser.add_argument(
        "--field-done-date",
        default="Hecho el",
        help="Date field name storing completion dates.",
    )
    parser.add_argument("--status-done", default="Done", help="Status option for completed items.")
    parser.add_argument(
        "--status-review",
        default="In review",
        help="Status option for open pull requests.",
    )
    parser.add_argument(
        "--status-backlog",
        default="Backlog",
        help="Status option for open issues without a status.",
    )
    parser.add_argument(
        "--pin-prefix",
        default="📍",
        help="Status prefix protecting pinned items from automation.",
    )
    parser.add_argument(
        "--live-status-rules",
        default="",
        help="Optional multiline TSV of live-status rules for open issues.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned changes without writing to GitHub.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        config = ProjectConfig(
            owner=args.owner,
            project_number=args.project_number,
            owner_type=args.owner_type,
            field_area=args.field_area,
            field_status=args.field_status,
            field_done_date=args.field_done_date,
            status_done=args.status_done,
            status_review=args.status_review,
            status_backlog=args.status_backlog,
            pin_prefix=args.pin_prefix,
        )
        return run_from_event(
            config=config,
            event_path=args.event_path,
            event_name=args.event_name,
            repo=args.repo,
            area=args.area,
            timezone_name=args.timezone,
            live_status_rules_text=args.live_status_rules,
            dry_run=args.dry_run,
        )
    except ActivityError as err:
        print(str(err), file=sys.stderr)
        return err.code


if __name__ == "__main__":
    sys.exit(main())
