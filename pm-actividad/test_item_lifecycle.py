"""Unit tests for PR/issue lifecycle extraction, live-status rules, and decision table."""

from __future__ import annotations

import datetime
import sys
import unittest
from pathlib import Path

ACTION_DIR = Path(__file__).resolve().parent
if str(ACTION_DIR) not in sys.path:
    sys.path.insert(0, str(ACTION_DIR))

import engine
import item_lifecycle

REPO = "acme/demo-repo"
DAY = "2026-10-03"
TZ_FIXTURE = datetime.timezone(datetime.timedelta(hours=-7))
LIVE_RULE = f"{REPO}#7\t^Open tasks: (\\d+)\tIn progress\tBacklog\n"


def counter_body(count: int) -> str:
    return f"Summary\r\n\r\nOpen tasks: {count}\r\n\r\nUpdated automatically."


def make_issue_payload(action: str, *, number: int = 7, body: str = "", state: str = "open") -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "issue": {
            "number": number,
            "node_id": f"I_{number}",
            "title": "Task counter",
            "state": state,
            "body": body,
            "created_at": "2026-09-01T12:00:00Z",
            "updated_at": "2026-10-03T15:00:00Z",
            "closed_at": None,
        },
    }


class TestItemLifecycleAndLiveStatus(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = engine.ProjectConfig(owner="octocat", project_number=1)

    def _plan(self, lc: item_lifecycle.ItemLifecycle, state: item_lifecycle.ItemState) -> list[tuple[str, object]]:
        return item_lifecycle.plan_item_field_writes(lc, state, "Docs", self.cfg)

    def test_pr_and_issue_decision_table_and_idempotency(self) -> None:
        empty = item_lifecycle.ItemState()
        L = item_lifecycle.ItemLifecycle
        S = item_lifecycle.ItemState
        pr_open = L("pr", f"{REPO}#1", "N1", "open")
        pr_draft = L("pr", f"{REPO}#1", "N1", "open", draft=True)
        pr_reopened = L("pr", f"{REPO}#1", "N1", "open", reopened=True)
        pr_merged = L("pr", f"{REPO}#1", "N1", "merged", event_date=DAY)
        pr_closed = L("pr", f"{REPO}#1", "N1", "closed")
        iss_open = L("issue", f"{REPO}#2", "N2", "open")
        iss_reopened = L("issue", f"{REPO}#2", "N2", "open", reopened=True)
        iss_completed = L("issue", f"{REPO}#2", "N2", "completed", event_date=DAY)
        iss_not_planned = L("issue", f"{REPO}#2", "N2", "not_planned", event_date=DAY)
        iss_closed = L("issue", f"{REPO}#2", "N2", "closed")

        self.assertEqual(self._plan(pr_open, empty), [("area", "Docs"), ("status", "In review")])
        self.assertEqual(self._plan(pr_open, S(status="Backlog", area="A")), [("status", "In review")])
        self.assertEqual(self._plan(pr_open, S(status="In progress", area="A")), [])
        self.assertEqual(self._plan(pr_draft, S(area="A")), [])
        self.assertEqual(self._plan(pr_merged, S(status="In review", area="A")), [("status", "Done"), ("done_date", DAY)])
        self.assertEqual(self._plan(pr_merged, S(status="Done", area="A", done_date="2026-09-30")), [])
        self.assertEqual(self._plan(pr_closed, S(status="In review", area="A")), [("archived", True)])
        self.assertEqual(self._plan(pr_closed, S(status="In progress", area="A")), [])
        self.assertEqual(
            self._plan(pr_reopened, S(status="Done", area="A", done_date=DAY)),
            [("status", "In review"), ("done_date", None)],
        )
        self.assertEqual(self._plan(iss_open, S(area="A")), [("status", "Backlog")])
        self.assertEqual(self._plan(iss_completed, S(status="Backlog", area="A")), [("status", "Done"), ("done_date", DAY)])
        self.assertEqual(self._plan(iss_not_planned, S(status="Backlog", area="A")), [("status", "Done"), ("done_date", DAY)])
        self.assertEqual(self._plan(iss_closed, S(status="Backlog", area="A")), [])
        self.assertEqual(
            self._plan(iss_reopened, S(status="Done", area="A", done_date=DAY)),
            [("status", "Backlog"), ("done_date", None)],
        )
        self.assertEqual(self._plan(pr_merged, S(status="📍 Pinned")), [])

        for lc, state in [
            (pr_open, empty),
            (pr_merged, S(status="In review")),
            (pr_reopened, S(status="Done", done_date=DAY)),
            (pr_closed, S(status="In review")),
            (iss_open, empty),
            (iss_completed, empty),
            (iss_not_planned, S(status="Backlog")),
            (iss_reopened, S(status="Done", done_date=DAY)),
        ]:
            first = self._plan(lc, state)
            self.assertEqual(self._plan(lc, item_lifecycle.apply_item_field_writes(state, first)), [])

    def test_live_status_rules_parsing_and_application(self) -> None:
        rules = item_lifecycle.parse_live_status_rules(LIVE_RULE)
        self.assertEqual(
            item_lifecycle.evaluate_live_status_rule(rules[f"{REPO}#7".casefold()], counter_body(2)),
            ("In progress", None),
        )
        self.assertEqual(
            item_lifecycle.evaluate_live_status_rule(rules[f"{REPO}#7".casefold()], counter_body(0)),
            ("Backlog", None),
        )

        bad_lines = [
            f"{REPO}#7\t(\\d)\tIn progress",
            f"{REPO}#7\t(\\d)\tIn progress\tBacklog\tDone",
            f"{REPO}#7\t(\\d)\t \tBacklog",
            f"{REPO}\t(\\d)\tIn progress\tBacklog",
            f"{REPO}#7\t\\d\tIn progress\tBacklog",
            f"{REPO}#7\t(\\d)(\\d)\tIn progress\tBacklog",
            f"{REPO}#7\t(\\d\tIn progress\tBacklog",
            LIVE_RULE + LIVE_RULE.lower(),
        ]
        for bad in bad_lines:
            with self.assertRaises(engine.ActivityError):
                item_lifecycle.parse_live_status_rules(bad)

        payload = make_issue_payload("edited", number=7, body=counter_body(3))
        lcs = item_lifecycle.extract_lifecycles_from_payload("issues", payload, REPO, tz=TZ_FIXTURE)
        attached, warnings = item_lifecycle.attach_live_statuses(lcs, payload["issue"], rules)
        self.assertEqual(warnings, [])
        self.assertEqual(
            self._plan(attached[0], item_lifecycle.ItemState(status="Backlog", area="Docs")),
            [("status", "In progress")],
        )

        closed_payload = make_issue_payload("edited", number=7, body=counter_body(3), state="closed")
        self.assertEqual(item_lifecycle.attach_live_statuses(lcs, closed_payload["issue"], rules), ([], []))


if __name__ == "__main__":
    unittest.main()
