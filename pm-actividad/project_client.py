"""GitHub Projects v2 GraphQL transport built on top of the `gh` CLI.

Every network call lives here behind an injectable GraphQL runner so `actividad.py`
and `test_actividad.py` can test the full orchestration without hitting GitHub.
"""

from __future__ import annotations

import json
import subprocess
import time
from typing import Callable, Sequence

from engine import (
    EXIT_GH,
    ActivityError,
    ProjectConfig,
    build_activity_title,
    is_not_found_error,
)
from item_lifecycle import ItemState

GH_TIMEOUT_SECONDS = 40

_DRAFT_NODE_FIELDS = """id type createdAt
    content{ ... on DraftIssue{ id title body } }
    fieldValues(first:30){ nodes{
      ... on ProjectV2ItemFieldSingleSelectValue{ name field{ ... on ProjectV2FieldCommon{ name } } }
      ... on ProjectV2ItemFieldDateValue{ date field{ ... on ProjectV2FieldCommon{ name } } }
    } }"""

_DRAFT_BY_ID_QUERY = (
    "query($i:ID!){ node(id:$i){ ... on ProjectV2Item{ " + _DRAFT_NODE_FIELDS + " } } }"
)

GraphQLRunner = Callable[[str, dict], dict]


def _run_gh_graphql_once(query: str, variables: dict) -> dict:
    payload = json.dumps({"query": query, "variables": variables})
    try:
        completed = subprocess.run(
            ["gh", "api", "graphql", "--input", "-"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise ActivityError("pm-actividad: no encuentro `gh` en el PATH.", EXIT_GH) from exc
    except subprocess.TimeoutExpired as exc:
        raise ActivityError(
            f"pm-actividad: gh no respondió en {GH_TIMEOUT_SECONDS}s (¿sin red?).", EXIT_GH
        ) from exc

    try:
        data = json.loads(completed.stdout) if completed.stdout.strip() else {}
    except json.JSONDecodeError:
        data = {}
    if data.get("errors"):
        messages = "; ".join(err.get("message", "?") for err in data["errors"])
        types = [err.get("type") for err in data["errors"] if err.get("type")]
        raise ActivityError(
            f"pm-actividad: la API de GitHub devolvió error: {messages}",
            EXIT_GH,
            types,
        )
    if completed.returncode != 0 or "data" not in data:
        stderr_lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else f"exit {completed.returncode}"
        raise ActivityError(f"pm-actividad: falló `gh api graphql`: {detail}", EXIT_GH)
    return data["data"]


def run_gh_graphql(
    query: str,
    variables: dict,
    *,
    retry_sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Execute GraphQL via `gh`, retrying transient transport errors on queries only.

    Mutations are never retried automatically so a draft creation is never duplicated.
    """
    attempts = 3 if query.lstrip().startswith("query") else 1
    for attempt in range(attempts):
        try:
            return _run_gh_graphql_once(query, variables)
        except ActivityError as err:
            if err.code != EXIT_GH or attempt == attempts - 1 or "devolvió error" in str(err):
                raise
            retry_sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def _normalize_draft_node(node: dict) -> dict:
    node["content"] = node.get("content") or {}
    node["values"] = {
        fv["field"]["name"]: fv.get("name") if "name" in fv else fv.get("date")
        for fv in node["fieldValues"]["nodes"]
        if fv and fv.get("field")
    }
    return node


def _normalize_item_state(node: dict) -> ItemState:
    return ItemState(
        status=(node.get("status") or {}).get("name"),
        area=(node.get("area") or {}).get("name"),
        done_date=(node.get("hecho") or {}).get("date"),
        archived=bool(node.get("isArchived")),
    )


class GitHubProjectClient:
    """Client bound to one GitHub Project v2, carrying its owner, number, and field names."""

    def __init__(
        self,
        config: ProjectConfig,
        run_graphql: GraphQLRunner | None = None,
    ) -> None:
        self.config = config
        self._run_graphql: GraphQLRunner = run_graphql or run_gh_graphql
        self.project_id: str = ""
        self.fields: dict[str, dict] = {}
        self.load_project_schema()

    def _query(self, query: str, **variables: object) -> dict:
        return self._run_graphql(query, variables)

    def _item_fields_fragment(self) -> str:
        status_name = json.dumps(self.config.field_status, ensure_ascii=False)
        area_name = json.dumps(self.config.field_area, ensure_ascii=False)
        done_name = json.dumps(self.config.field_done_date, ensure_ascii=False)
        return (
            "id isArchived project{ id } "
            f"status: fieldValueByName(name:{status_name}){{ ... on ProjectV2ItemFieldSingleSelectValue{{ name }} }} "
            f"area: fieldValueByName(name:{area_name}){{ ... on ProjectV2ItemFieldSingleSelectValue{{ name }} }} "
            f"hecho: fieldValueByName(name:{done_name}){{ ... on ProjectV2ItemFieldDateValue{{ date }} }}"
        )

    def load_project_schema(self) -> None:
        """Fetch the project's node ID and field definitions."""
        owner_root = self.config.owner_type
        query = f"""
query($o:String!,$n:Int!){{ {owner_root}(login:$o){{ projectV2(number:$n){{ id
  fields(first:50){{ nodes{{
    ... on ProjectV2FieldCommon{{ id name dataType }}
    ... on ProjectV2SingleSelectField{{ options{{ id name color description }} }}
  }} }} }} }} }}"""
        owner_data = self._query(query, o=self.config.owner, n=self.config.project_number).get(owner_root)
        project = (owner_data or {}).get("projectV2")
        if project is None:
            raise ActivityError(
                f"pm-actividad: no encuentro el Project #{self.config.project_number} de {self.config.owner}.",
                EXIT_GH,
            )
        self.project_id = project["id"]
        self.fields = {field["name"]: field for field in project["fields"]["nodes"] if field}

    def require_field(self, field_name: str) -> dict:
        field = self.fields.get(field_name)
        if not field:
            raise ActivityError(f"pm-actividad: el Project no tiene el campo {field_name!r}.")
        return field

    def resolve_single_select_option(self, field_name: str, value: str) -> dict:
        field = self.require_field(field_name)
        needle = value.strip().casefold()
        for option in field.get("options", []):
            if option["name"].casefold() == needle:
                return option
        valid = ", ".join(option["name"] for option in field.get("options", []))
        raise ActivityError(
            f"pm-actividad: {value!r} no es una opción de {field_name}. Válidas: {valid}"
        )

    # ── daily activity drafts ────────────────────────────────────────────────

    def find_activity_drafts(self, fecha: str, area: str) -> list[dict]:
        """Search project drafts matching a day and area without touching private issue/PR content."""
        owner_root = self.config.owner_type
        query = f"""
query($o:String!,$n:Int!,$q:String,$after:String){{ {owner_root}(login:$o){{ projectV2(number:$n){{
  items(first:50, after:$after, query:$q){{ pageInfo{{ hasNextPage endCursor }} nodes{{ {_DRAFT_NODE_FIELDS}
  }} }} }} }} }}"""
        title = build_activity_title(fecha, area)
        matches: list[dict] = []
        cursor: str | None = None
        while True:
            page = self._query(
                query,
                o=self.config.owner,
                n=self.config.project_number,
                q=f"is:draft actividad {fecha} {area}",
                after=cursor,
            )[owner_root]["projectV2"]["items"]
            for node in page["nodes"]:
                if (node.get("content") or {}).get("title") == title:
                    matches.append(_normalize_draft_node(node))
            if not page["pageInfo"]["hasNextPage"]:
                return matches
            cursor = page["pageInfo"]["endCursor"]

    def fetch_activity_draft_by_id(self, item_id: str) -> dict | None:
        """Read a single draft item directly by ID; returns None if already deleted."""
        try:
            node = self._query(_DRAFT_BY_ID_QUERY, i=item_id)["node"]
        except ActivityError as err:
            if is_not_found_error(err):
                return None
            raise
        return _normalize_draft_node(node) if node and node.get("id") else None

    def create_draft_with_fields(
        self,
        title: str,
        body: str,
        select_fields: Sequence[tuple[str, str]] = (),
        date_fields: Sequence[tuple[str, str]] = (),
    ) -> dict:
        """Create a draft issue and set its fields atomically; delete the draft on partial failure."""
        created = self._query(
            """mutation($p:ID!,$t:String!,$b:String){
              addProjectV2DraftIssue(input:{projectId:$p,title:$t,body:$b}){
                projectItem{ id content{ ... on DraftIssue{ id } } }
              }
            }""",
            p=self.project_id,
            t=title,
            b=body,
        )["addProjectV2DraftIssue"]["projectItem"]
        try:
            for field_name, value in select_fields:
                self.set_single_select_field(created["id"], field_name, value)
            for field_name, date_value in date_fields:
                self.set_date_field(created["id"], field_name, date_value)
        except ActivityError as err:
            try:
                self.delete_project_item(created["id"])
                fate = "se borró el item recién creado; no quedó nada a medias"
            except ActivityError:
                fate = (
                    f"y NO se pudo borrar: borralo a mano con "
                    f"`gh project item-delete {self.config.project_number} "
                    f"--owner {self.config.owner} --id {created['id']}`"
                )
            raise ActivityError(
                f"pm-actividad: falló setear los campos de {title!r} ({err}); {fate}.",
                EXIT_GH,
            ) from err
        return created

    def update_draft_body(self, draft_id: str, body: str) -> None:
        self._query(
            """mutation($d:ID!,$b:String!){
              updateProjectV2DraftIssue(input:{draftIssueId:$d,body:$b}){ draftIssue{ id } }
            }""",
            d=draft_id,
            b=body,
        )

    def delete_project_item(self, item_id: str, *, ignore_missing: bool = False) -> bool:
        """Delete a project item; returns False if `ignore_missing` and already deleted."""
        try:
            self._query(
                """mutation($p:ID!,$i:ID!){
                  deleteProjectV2Item(input:{projectId:$p,itemId:$i}){ deletedItemId }
                }""",
                p=self.project_id,
                i=item_id,
            )
        except ActivityError as err:
            if ignore_missing and is_not_found_error(err):
                return False
            raise
        return True

    # ── PR / issue items and field mutations ─────────────────────────────────

    def add_content_item(self, content_node_id: str) -> str:
        """Idempotently ensure a PR or issue node is in the project; returns its item ID."""
        data = self._query(
            """mutation($p:ID!,$c:ID!){
              addProjectV2ItemById(input:{projectId:$p,contentId:$c}){ item{ id } }
            }""",
            p=self.project_id,
            c=content_node_id,
        )
        return data["addProjectV2ItemById"]["item"]["id"]

    def fetch_item_fields(self, item_id: str) -> ItemState:
        """Read status, area, done date, and archive state of an item without touching `content`."""
        fragment = self._item_fields_fragment()
        node = self._query(
            f"query($i:ID!){{ node(id:$i){{ ... on ProjectV2Item{{ {fragment} }} }} }}",
            i=item_id,
        )["node"]
        if not node:
            raise ActivityError(f"pm-actividad: no encuentro el item {item_id}.", EXIT_GH)
        return _normalize_item_state(node)

    def find_item_readonly(self, content_node_id: str) -> tuple[str | None, ItemState | None]:
        """Dry-run lookup from PR/issue node to project item (requires repo read access)."""
        fragment = self._item_fields_fragment()
        query = (
            f"query($c:ID!){{ node(id:$c){{ "
            f"... on PullRequest{{ projectItems(first:50){{ nodes{{ {fragment} }} }} }} "
            f"... on Issue{{ projectItems(first:50){{ nodes{{ {fragment} }} }} }} }} }}"
        )
        node = self._query(query, c=content_node_id)["node"] or {}
        for item in (node.get("projectItems") or {}).get("nodes") or []:
            if item and (item.get("project") or {}).get("id") == self.project_id:
                return item["id"], _normalize_item_state(item)
        return None, None

    def set_single_select_field(self, item_id: str, field_name: str, value: str) -> None:
        option = self.resolve_single_select_option(field_name, value)
        field_id = self.require_field(field_name)["id"]
        self._query(
            """mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){
              updateProjectV2ItemFieldValue(input:{
                projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}
              }){ projectV2Item{ id } }
            }""",
            p=self.project_id,
            i=item_id,
            f=field_id,
            o=option["id"],
        )

    def set_date_field(self, item_id: str, field_name: str, date_value: str) -> None:
        field_id = self.require_field(field_name)["id"]
        self._query(
            """mutation($p:ID!,$i:ID!,$f:ID!,$d:Date!){
              updateProjectV2ItemFieldValue(input:{
                projectId:$p,itemId:$i,fieldId:$f,value:{date:$d}
              }){ projectV2Item{ id } }
            }""",
            p=self.project_id,
            i=item_id,
            f=field_id,
            d=date_value,
        )

    def clear_item_field(self, item_id: str, field_name: str) -> None:
        field_id = self.require_field(field_name)["id"]
        self._query(
            """mutation($p:ID!,$i:ID!,$f:ID!){
              clearProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f}){
                projectV2Item{ id }
              }
            }""",
            p=self.project_id,
            i=item_id,
            f=field_id,
        )

    def archive_project_item(self, item_id: str) -> None:
        self._query(
            """mutation($p:ID!,$i:ID!){
              archiveProjectV2Item(input:{projectId:$p,itemId:$i}){ item{ id } }
            }""",
            p=self.project_id,
            i=item_id,
        )

    def ensure_done_date_field(self) -> bool:
        """Ensure the configured completion-date field exists and has type DATE."""
        field_name = self.config.field_done_date
        existing = self.fields.get(field_name)
        if existing:
            if existing.get("dataType") != "DATE":
                raise ActivityError(
                    f"pm-actividad: el campo {field_name!r} existe pero es {existing.get('dataType')}, no DATE."
                )
            return False
        self._query(
            """mutation($p:ID!,$n:String!){
              createProjectV2Field(input:{projectId:$p,dataType:DATE,name:$n}){
                projectV2Field{ ... on ProjectV2FieldCommon{ id } }
              }
            }""",
            p=self.project_id,
            n=field_name,
        )
        self.load_project_schema()
        return True
