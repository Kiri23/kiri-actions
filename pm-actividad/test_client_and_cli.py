"""Unit tests for GraphQL client transport, CLI orchestration, and action.yml wrapper.

Covers rollback, retry rules, exact title matching, field repair, item write
verification, timezone validation, and leading-hyphen CLI inputs.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ACTION_DIR = Path(__file__).resolve().parent
if str(ACTION_DIR) not in sys.path:
    sys.path.insert(0, str(ACTION_DIR))

import actividad
import engine
import item_lifecycle
import project_client

SHA1 = "a1b2c3d" + "0" * 33
SHA2 = "b2c3d4e" + "1" * 33
REPO = "acme/demo-repo"
DAY = "2026-10-03"
TZ_FIXTURE = datetime.timezone(datetime.timedelta(hours=-7))
LIVE_RULE = f"{REPO}#7\t^Open tasks: (\\d+)\tIn progress\tBacklog\n"
GH_NOT_FOUND = (
    '{"data":{"node":null},"errors":[{"type":"NOT_FOUND","path":["node"],'
    '"locations":[{"line":2,"column":17}],'
    '"message":"Could not resolve to a node with the global id of \'PVTI_x\'"}]}'
)


def make_config(**overrides: object) -> engine.ProjectConfig:
    defaults: dict[str, object] = {"owner": "octocat", "project_number": 1}
    defaults.update(overrides)
    return engine.ProjectConfig(**defaults)  # type: ignore[arg-type]


def make_push_payload() -> dict:
    return {
        "ref": "refs/heads/main",
        "repository": {"full_name": REPO, "default_branch": "main"},
        "commits": [
            {"id": SHA1, "message": "primer commit", "timestamp": "2026-10-03T10:00:00-07:00"},
            {"id": SHA2, "message": "segundo commit", "timestamp": "2026-10-03T23:30:00-07:00"},
        ],
    }


def make_pr_payload(action: str, *, merged: bool = False, number: int = 12) -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "number": number,
            "node_id": f"PR_{number}",
            "title": "Demo PR",
            "draft": False,
            "created_at": "2026-10-03T12:00:00Z",
            "updated_at": "2026-10-03T15:00:00Z",
            "closed_at": "2026-10-03T14:00:00Z" if action == "closed" else None,
            "merged": merged,
            "merged_at": "2026-10-03T14:00:00Z" if merged else None,
        },
    }


def make_issue_payload(action: str = "edited", *, number: int = 7, body: str = "") -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "issue": {
            "number": number,
            "node_id": f"I_{number}",
            "title": "Task counter",
            "state": "open",
            "body": body,
            "created_at": "2026-09-01T12:00:00Z",
            "updated_at": "2026-10-03T15:00:00Z",
            "closed_at": None,
        },
    }


def counter_body(count: int) -> str:
    return f"Summary\r\n\r\nOpen tasks: {count}\r\n\r\nUpdated automatically."


class TestClientTransport(unittest.TestCase):
    def test_config_validation_and_org_project_url(self) -> None:
        self.assertEqual(
            make_config(owner="acme", owner_type="organization", project_number=3).project_url,
            "https://github.com/orgs/acme/projects/3",
        )
        with self.assertRaises(engine.ActivityError):
            make_config(owner="")
        with self.assertRaises(engine.ActivityError):
            make_config(project_number=0)
        with self.assertRaises(engine.ActivityError):
            make_config(owner_type="team")
        with self.assertRaises(engine.ActivityError):
            make_config(pin_prefix="")

    def test_mutations_never_retry_while_queries_retry_transient_errors(self) -> None:
        calls: list[list[str]] = []
        fail = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502 Bad Gateway")
        ok = subprocess.CompletedProcess(["gh"], 0, '{"data":{"ok":true}}', "")

        def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess:
            calls.append(argv)
            return ok if len(calls) == 2 else fail

        with mock.patch.object(project_client.subprocess, "run", side_effect=fake_run):
            data = project_client.run_gh_graphql("query{ viewer{ login } }", {}, retry_sleep=lambda _: None)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(len(calls), 2)

        calls.clear()
        with mock.patch.object(project_client.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(engine.ActivityError) as ctx:
                project_client.run_gh_graphql("mutation{ deleteProjectV2Item{ deletedItemId } }", {}, retry_sleep=lambda _: None)
        self.assertEqual(ctx.exception.code, engine.EXIT_GH)
        self.assertEqual(len(calls), 1, "mutations must never be retried")

    def test_fetch_draft_by_id_handles_not_found_and_forbidden(self) -> None:
        cfg = make_config()

        def run_with_stdout(stdout: str, rc: int = 1) -> dict | None:
            completed = subprocess.CompletedProcess(["gh"], rc, stdout, "")
            with mock.patch.object(project_client.subprocess, "run", return_value=completed):
                client = object.__new__(project_client.GitHubProjectClient)
                client.config = cfg
                client._run_graphql = lambda q, v: project_client.run_gh_graphql(q, v, retry_sleep=lambda _: None)
                return client.fetch_activity_draft_by_id("PVTI_x")

        self.assertIsNone(run_with_stdout(GH_NOT_FOUND))
        self.assertIsNone(run_with_stdout(GH_NOT_FOUND.replace("Could not resolve to a node", "Missing")))
        self.assertIsNone(run_with_stdout(GH_NOT_FOUND.replace('"type":"NOT_FOUND",', "")))
        with self.assertRaises(engine.ActivityError) as ctx:
            run_with_stdout(GH_NOT_FOUND.replace("NOT_FOUND", "FORBIDDEN").replace("Could not resolve to a node", "Denied"))
        self.assertEqual(ctx.exception.code, engine.EXIT_GH)

    def test_find_activity_drafts_filters_exact_title_match(self) -> None:
        cfg = make_config()
        exact_title = engine.build_activity_title(DAY, "Docs")
        nodes = [
            {"id": "PVTI_exact", "createdAt": "2026-10-03T10:00:00Z", "content": {"id": "DI_1", "title": exact_title, "body": ""}, "fieldValues": {"nodes": []}},
            {"id": "PVTI_other_area", "createdAt": "2026-10-03T10:00:00Z", "content": {"id": "DI_2", "title": engine.build_activity_title(DAY, "DocsExtra"), "body": ""}, "fieldValues": {"nodes": []}},
            {"id": "PVTI_note", "createdAt": "2026-10-03T10:00:00Z", "content": {"id": "DI_3", "title": exact_title + " (copia)", "body": ""}, "fieldValues": {"nodes": []}},
        ]
        client = object.__new__(project_client.GitHubProjectClient)
        client.config = cfg
        client._run_graphql = lambda _q, _v: {
            "user": {"projectV2": {"items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}
        }
        matches = client.find_activity_drafts(DAY, "Docs")
        self.assertEqual([m["id"] for m in matches], ["PVTI_exact"])

    def test_create_draft_with_fields_rolls_back_on_partial_failure(self) -> None:
        cfg = make_config()
        deleted: list[str] = []
        client = object.__new__(project_client.GitHubProjectClient)
        client.config = cfg
        client.project_id = "PVT_1"
        client.fields = {
            "Área": {"id": "F_area", "options": [{"id": "O_docs", "name": "Docs"}]},
            "Status": {"id": "F_status", "options": [{"id": "O_done", "name": "Done"}]},
        }

        def fake_graphql(query: str, variables: dict) -> dict:
            if "addProjectV2DraftIssue" in query:
                return {"addProjectV2DraftIssue": {"projectItem": {"id": "PVTI_partial", "content": {"id": "DI_1"}}}}
            if "updateProjectV2ItemFieldValue" in query:
                raise engine.ActivityError("boom", engine.EXIT_GH)
            if "deleteProjectV2Item" in query:
                deleted.append(str(variables["i"]))
                return {"deleteProjectV2Item": {"deletedItemId": variables["i"]}}
            raise AssertionError(f"unexpected query: {query}")

        client._run_graphql = fake_graphql
        with self.assertRaises(engine.ActivityError) as ctx:
            client.create_draft_with_fields(
                engine.build_activity_title(DAY, "Docs"),
                "body",
                select_fields=[("Área", "Docs"), ("Status", "Done")],
                date_fields=[("Hecho el", DAY)],
            )
        self.assertEqual(ctx.exception.code, engine.EXIT_GH)
        self.assertEqual(deleted, ["PVTI_partial"])
        self.assertIn("se borró el item recién creado", str(ctx.exception))


class TestOrchestrationAndWrapper(unittest.TestCase):
    def test_upsert_sets_done_date_on_create_and_repairs_existing_fields(self) -> None:
        cfg = make_config()
        push_evs = engine.extract_events_from_payload("push", make_push_payload(), REPO, tz=TZ_FIXTURE)[0]
        body = engine.merge_activity_bodies(DAY, [], push_evs)
        recorded: dict[str, object] = {"create": None, "selects": [], "dates": []}
        live: list[dict] = []

        class RecordingClient:
            def find_activity_drafts(self, fecha: str, area: str) -> list[dict]:
                return copy.deepcopy(live)

            def fetch_activity_draft_by_id(self, item_id: str) -> dict | None:
                return next((copy.deepcopy(it) for it in live if it["id"] == item_id), None)

            def ensure_done_date_field(self) -> bool:
                return False

            def create_draft_with_fields(
                self, title: str, text: str, select_fields=(), date_fields=()
            ) -> dict:
                recorded["create"] = (title, list(select_fields), list(date_fields))
                live.append({
                    "id": "PVTI_1", "createdAt": "2026-10-03T10:00:00Z",
                    "content": {"id": "DI_1", "title": title, "body": text},
                    "values": {"Área": "Docs", "Status": "Done", "Hecho el": DAY},
                })
                return {"id": "PVTI_1"}

            def update_draft_body(self, draft_id: str, text: str) -> None:
                live[0]["content"]["body"] = text

            def set_single_select_field(self, item_id: str, field: str, value: str) -> None:
                recorded["selects"].append((item_id, field, value))  # type: ignore[union-attr]
                live[0]["values"][field] = value

            def set_date_field(self, item_id: str, field: str, value: str) -> None:
                recorded["dates"].append((item_id, field, value))  # type: ignore[union-attr]
                live[0]["values"][field] = value

            def delete_project_item(self, item_id: str, *, ignore_missing: bool = False) -> bool:
                return True

        with contextlib.redirect_stdout(io.StringIO()):
            actividad.upsert_daily_activity(
                RecordingClient(), cfg, DAY, "Docs", push_evs,  # type: ignore[arg-type]
                read_pause=0, lag_pause=0, sleep_fn=lambda _: None,
            )
        self.assertEqual(
            recorded["create"],
            (engine.build_activity_title(DAY, "Docs"), [("Área", "Docs"), ("Status", "Done")], [("Hecho el", DAY)]),
        )

        # Simulate drifted fields on an existing draft with identical body: fields must still be repaired.
        live[0]["content"]["body"] = body
        live[0]["values"] = {"Área": "Wrong", "Status": "Backlog", "Hecho el": None}
        with contextlib.redirect_stdout(io.StringIO()):
            actividad.upsert_daily_activity(
                RecordingClient(), cfg, DAY, "Docs", push_evs,  # type: ignore[arg-type]
                read_pause=0, lag_pause=0, sleep_fn=lambda _: None,
            )
        self.assertEqual(recorded["selects"], [("PVTI_1", "Área", "Docs"), ("PVTI_1", "Status", "Done")])
        self.assertEqual(recorded["dates"], [("PVTI_1", "Hecho el", DAY)])

    def test_upsert_lag_sibling_merge_and_error(self) -> None:
        cfg = make_config()
        push_evs = engine.extract_events_from_payload("push", make_push_payload(), REPO, tz=TZ_FIXTURE)[0]
        pr_evs = engine.extract_events_from_payload("pull_request", make_pr_payload("opened"), REPO, tz=TZ_FIXTURE)[0]

        def run_upsert(*, visible_in_filter: bool, exists_by_id: bool, sibling: bool = False):
            live: dict[str, dict] = {}
            deleted: list[str] = []
            reads = [0]

            def add(item_id: str, created_at: str, body: str) -> None:
                live[item_id] = {
                    "id": item_id, "createdAt": created_at,
                    "content": {"id": "DI_" + item_id, "title": engine.build_activity_title(DAY, "Docs"), "body": body},
                    "values": {"Área": "Docs", "Status": "Done", "Hecho el": DAY},
                }

            if sibling:
                add("PVTI_sib", "2026-10-03T09:59:59Z", engine.merge_activity_bodies(DAY, [], pr_evs))

            class FakeClient:
                def find_activity_drafts(self, fecha: str, area: str) -> list[dict]:
                    reads[0] += 1
                    visible = {"PVTI_new": visible_in_filter, "PVTI_sib": reads[0] > 1 + actividad.MAX_READ_ATTEMPTS}
                    return [copy.deepcopy(v) for k, v in live.items() if visible[k]]

                def fetch_activity_draft_by_id(self, item_id: str) -> dict | None:
                    return copy.deepcopy(live.get(item_id)) if exists_by_id else None

                def ensure_done_date_field(self) -> bool:
                    return False

                def create_draft_with_fields(self, title: str, body: str, **_: object) -> dict:
                    add("PVTI_new", "2026-10-03T10:00:00Z", body)
                    return {"id": "PVTI_new"}

                def update_draft_body(self, draft_id: str, body: str) -> None:
                    next(v for v in live.values() if v["content"]["id"] == draft_id)["content"]["body"] = body

                def set_single_select_field(self, *_: object) -> None:
                    pass

                def set_date_field(self, *_: object) -> None:
                    pass

                def delete_project_item(self, item_id: str, *, ignore_missing: bool = False) -> bool:
                    deleted.append(item_id)
                    return live.pop(item_id, None) is not None

            stderr = io.StringIO()
            code = 0
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    actividad.upsert_daily_activity(
                        FakeClient(), cfg, DAY, "Docs", push_evs,  # type: ignore[arg-type]
                        read_pause=0, lag_pause=0, sleep_fn=lambda _: None,
                    )
            except engine.ActivityError as err:
                code = err.code
                stderr.write(str(err))
            return code, stderr.getvalue(), deleted, live

        self.assertEqual(run_upsert(visible_in_filter=True, exists_by_id=True)[:2], (0, ""))
        code_lag, err_lag, del_lag, _ = run_upsert(visible_in_filter=False, exists_by_id=True)
        self.assertEqual((code_lag, del_lag), (0, []))
        self.assertIn("índice atrasado", err_lag)

        code_sib, err_sib, del_sib, live_sib = run_upsert(visible_in_filter=False, exists_by_id=True, sibling=True)
        self.assertEqual((code_sib, err_sib, del_sib), (0, "", ["PVTI_new"]))
        self.assertEqual(engine.find_missing_event_keys(live_sib["PVTI_sib"]["content"]["body"], push_evs + pr_evs), [])

        code_err, err_msg, _, _ = run_upsert(visible_in_filter=False, exists_by_id=False)
        self.assertEqual(code_err, engine.EXIT_GH)
        self.assertIn("ni la lectura por id", err_msg)

    def test_sync_project_item_verifies_writes_and_fails_on_mismatch(self) -> None:
        cfg = make_config()
        state = {"status": "In review", "area": None, "done_date": None, "archived": False}
        drop_status_write = False

        class FakeItemClient:
            def add_content_item(self, node_id: str) -> str:
                return "PVTI_pr1"

            def fetch_item_fields(self, item_id: str) -> item_lifecycle.ItemState:
                return item_lifecycle.ItemState(**state)  # type: ignore[arg-type]

            def set_single_select_field(self, item_id: str, field_name: str, value: str) -> None:
                if field_name == cfg.field_area:
                    state["area"] = value
                elif field_name == cfg.field_status and not drop_status_write:
                    state["status"] = value

            def ensure_done_date_field(self) -> bool:
                return False

            def set_date_field(self, item_id: str, field_name: str, date_value: str) -> None:
                state["done_date"] = date_value

        lc = item_lifecycle.ItemLifecycle("pr", f"{REPO}#12", "PR_12", "merged", event_date=DAY)
        with contextlib.redirect_stdout(io.StringIO()):
            actividad.sync_project_item(FakeItemClient(), cfg, lc, "Docs")  # type: ignore[arg-type]
        self.assertEqual(state, {"status": "Done", "area": "Docs", "done_date": DAY, "archived": False})

        state.update({"status": "In review", "area": None, "done_date": None})
        drop_status_write = True
        with self.assertRaises(engine.ActivityError) as ctx:
            with contextlib.redirect_stdout(io.StringIO()):
                actividad.sync_project_item(FakeItemClient(), cfg, lc, "Docs")  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.code, engine.EXIT_GH)
        self.assertIn("pero al releer status='In review'", str(ctx.exception))

    def test_run_from_event_live_rules_and_timezone_validation(self) -> None:
        cfg = make_config()
        options = {"Área": ("Docs",), "Status": ("Backlog", "In progress", "In review", "Done")}
        synced: list[tuple[str, str, str | None]] = []

        class FakeClient:
            def __init__(self, _cfg: engine.ProjectConfig) -> None:
                pass

            def resolve_single_select_option(self, field_name: str, value: str) -> dict:
                for opt in options[field_name]:
                    if opt.casefold() == value.strip().casefold():
                        return {"name": opt}
                raise engine.ActivityError(f"pm-actividad: {value!r} no es una opción de {field_name}.")

        with self.assertRaises(engine.ActivityError) as tz_err:
            actividad.resolve_timezone("Bad/Zone")
        self.assertEqual(tz_err.exception.code, engine.EXIT_FAIL)
        self.assertIsNotNone(actividad.resolve_timezone("UTC"))
        # A tzdata directory name ("America") raises IsADirectoryError on some systems.
        with mock.patch.object(actividad, "ZoneInfo", side_effect=IsADirectoryError("America")):
            with self.assertRaises(engine.ActivityError) as tz_dir_err:
                actividad.resolve_timezone("America")
        self.assertEqual(tz_dir_err.exception.code, engine.EXIT_FAIL)

        with tempfile.TemporaryDirectory() as tmp:
            event_file = Path(tmp) / "event.json"
            event_file.write_text(json.dumps(make_issue_payload("edited", number=7, body=counter_body(3))), encoding="utf-8")

            with (
                mock.patch.object(actividad, "upsert_daily_activity"),
                mock.patch.object(
                    actividad, "sync_project_item",
                    side_effect=lambda _c, _cfg, lc, _a, dry_run=False: synced.append((lc.key, lc.event_kind, lc.live_status)),
                ),
            ):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    code = actividad.run_from_event(
                        config=cfg, event_path=str(event_file), event_name="issues",
                        repo=REPO, area="docs", timezone_name="UTC",
                        live_status_rules_text=LIVE_RULE.replace("In progress", "in progress"),
                        client_factory=FakeClient,  # type: ignore[arg-type]
                    )
                self.assertEqual((code, err.getvalue()), (0, ""))
                self.assertEqual(synced, [(f"{REPO}#7", "edited", "In progress")])

                synced.clear()
                err_bad = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bad):
                    code_bad = actividad.run_from_event(
                        config=cfg, event_path=str(event_file), event_name="issues",
                        repo=REPO, area="Docs", timezone_name="UTC",
                        live_status_rules_text=LIVE_RULE + f"{REPO}#8\t(\\d)\tBacklog\n",
                        client_factory=FakeClient,  # type: ignore[arg-type]
                    )
                self.assertEqual((code_bad, synced), (0, []))
                self.assertIn("sigo sin reglas", err_bad.getvalue())

    def test_action_yml_empty_token_and_leading_hyphen_area(self) -> None:
        action_text = (ACTION_DIR / "action.yml").read_text(encoding="utf-8")
        self.assertIn("default: UTC", action_text)
        run_block = action_text.split("run: |", 1)[1]
        self.assertNotIn("${{", run_block, "inputs must pass via env:, never interpolated into bash run:")

        env = dict(os.environ, GH_TOKEN="", GITHUB_ACTION_PATH=str(ACTION_DIR))
        completed = subprocess.run(["bash", "-c", run_block], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0)
        self.assertIn("sin token", completed.stdout)

        parsed = actividad.build_arg_parser().parse_args([
            "--event-path=/dev/null", "--event-name=push", f"--repo={REPO}",
            "--owner=octocat", "--project-number=1", "--area=-leading-dash", "--timezone=UTC",
        ])
        self.assertEqual(parsed.area, "-leading-dash")
        self.assertEqual(parsed.timezone, "UTC")


if __name__ == "__main__":
    unittest.main()
