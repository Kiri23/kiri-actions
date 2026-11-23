"""Unit tests for the pure pm-actividad daily-log engine and sensitive-text guard.

All fixtures use synthetic placeholders (acme/demo-repo, octocat, Docs, project 1).
"""

from __future__ import annotations

import datetime
import sys
import unittest
from pathlib import Path

ACTION_DIR = Path(__file__).resolve().parent
if str(ACTION_DIR) not in sys.path:
    sys.path.insert(0, str(ACTION_DIR))

import engine
import sensitive_guard

SHA1 = "a1b2c3d" + "0" * 33
SHA2 = "b2c3d4e" + "1" * 33
SHA3 = "c3d4e5f" + "2" * 33
REPO = "acme/demo-repo"
DAY = "2026-10-03"
TZ_FIXTURE = datetime.timezone(datetime.timedelta(hours=-7))
SAMPLE_NOTAS = "**Notas**\n- texto a mano  con  espacios raros  \n\n**Subtítulo humano**\n1. sigue siendo nota"


def make_push_payload(ref: str = "refs/heads/main", commits: list[dict] | None = None) -> dict:
    default_commits = [
        {"id": SHA1, "message": "primer commit\n\ncuerpo largo", "timestamp": "2026-10-03T10:00:00-07:00"},
        {"id": SHA2, "message": "segundo — con raya", "timestamp": "2026-10-03T23:30:00-07:00"},
    ]
    return {
        "ref": ref,
        "repository": {"full_name": REPO, "default_branch": "main"},
        "commits": default_commits if commits is None else commits,
    }


def make_pr_payload(action: str, *, merged: bool = False, number: int = 12, draft: bool = False) -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "number": number,
            "node_id": f"PR_{number}",
            "title": "Demo PR",
            "draft": draft,
            "created_at": "2026-10-03T12:00:00Z",
            "updated_at": "2026-10-03T15:00:00Z",
            "closed_at": "2026-10-03T14:00:00Z" if action == "closed" else None,
            "merged": merged,
            "merged_at": "2026-10-03T14:00:00Z" if merged else None,
        },
    }


def make_issue_payload(
    action: str = "edited",
    *,
    number: int = 7,
    body: str = "",
    state: str = "open",
    state_reason: str | None = None,
    closed_at: str | None = None,
    repo: str = REPO,
) -> dict:
    return {
        "action": action,
        "repository": {"full_name": repo},
        "issue": {
            "number": number,
            "node_id": f"I_{number}",
            "title": "Task counter",
            "state": state,
            "state_reason": state_reason,
            "body": body,
            "created_at": "2026-09-01T12:00:00Z",
            "updated_at": "2026-10-03T15:00:00Z",
            "closed_at": closed_at,
        },
    }


class TestEngineEventsAndMerge(unittest.TestCase):
    def _events(self, event_name: str, payload: dict) -> list[engine.ActivityEvent]:
        events, _ = engine.extract_events_from_payload(event_name, payload, REPO, tz=TZ_FIXTURE)
        return events

    def _base_body(self) -> str:
        push_evs = self._events("push", make_push_payload())
        pr_evs = self._events("pull_request", make_pr_payload("opened"))
        return engine.merge_activity_bodies(DAY, [], push_evs + pr_evs)

    def test_push_filtering_and_timezone_boundary(self) -> None:
        evs = self._events("push", make_push_payload())
        self.assertEqual([(e.key, e.fecha) for e in evs], [(SHA1, DAY), (SHA2, DAY)])

        ignored, note = engine.extract_events_from_payload(
            "push", make_push_payload("refs/heads/feature"), REPO, tz=TZ_FIXTURE
        )
        self.assertEqual(ignored, [])
        self.assertIn("no a la rama default", note)

        deleted = dict(make_push_payload(), deleted=True)
        self.assertEqual(engine.extract_events_from_payload("push", deleted, REPO, tz=TZ_FIXTURE)[0], [])

        late_utc = make_push_payload(
            commits=[{"id": SHA3, "message": "late", "timestamp": "2026-10-04T02:00:00Z"}]
        )
        self.assertEqual(self._events("push", late_utc)[0].fecha, DAY)

        mixed_distinct = make_push_payload(
            commits=[
                {"id": SHA1, "message": "from pr", "timestamp": "2026-10-03T10:00:00-07:00", "distinct": False},
                {"id": SHA2, "message": "merge", "timestamp": "2026-10-03T11:00:00-07:00", "distinct": True},
            ]
        )
        self.assertEqual([e.key for e in self._events("push", mixed_distinct)], [SHA2])

        all_nondistinct = make_push_payload(
            commits=[{"id": SHA1, "message": "x", "timestamp": "2026-10-03T10:00:00-07:00", "distinct": False}]
        )
        evs_none, note_none = engine.extract_events_from_payload("push", all_nondistinct, REPO, tz=TZ_FIXTURE)
        self.assertEqual(evs_none, [])
        self.assertIn("distinct: false", note_none)

    def test_template_roundtrip_and_idempotency(self) -> None:
        self.assertEqual(engine.build_activity_title(DAY, "Docs"), f"🤖 {DAY} · Docs · actividad")
        body = self._base_body()
        self.assertEqual(body.split("\n")[0], f"**Fecha: {DAY}** · {engine.ACT_ORIGEN}")
        self.assertIn(f"- [`a1b2c3d`](https://github.com/{REPO}/commit/{SHA1}) primer commit — {REPO}", body)
        self.assertIn(f"- [#12](https://github.com/{REPO}/pull/12) Demo PR — abierto — {REPO}", body)
        self.assertLess(body.index("**Commits**"), body.index("**PRs**"))
        self.assertNotIn("**Issues**", body)

        self.assertEqual([e.key for e in engine.parse_activity_body(body)], [SHA1, SHA2, f"{REPO}#12"])
        again = engine.merge_activity_bodies(
            DAY,
            [body],
            self._events("push", make_push_payload()) + self._events("pull_request", make_pr_payload("opened")),
        )
        self.assertEqual(body, again)

    def test_pr_and_issue_state_transitions(self) -> None:
        merged_body = engine.merge_activity_bodies(
            DAY, [self._base_body()], self._events("pull_request", make_pr_payload("closed", merged=True))
        )
        self.assertEqual(merged_body.count("[#12]"), 1)
        self.assertIn(f"Demo PR — mergeado — {REPO}", merged_body)
        self.assertNotIn("abierto", merged_body)

        self.assertEqual(self._events("pull_request", make_pr_payload("closed", merged=False))[0].state, "cerrado")
        self.assertEqual(self._events("pull_request", make_pr_payload("synchronize")), [])
        self.assertEqual(self._events("pull_request", make_pr_payload("edited")), [])

        reopened = self._events("issues", make_issue_payload("reopened", number=5))[0]
        self.assertEqual((reopened.kind, reopened.state, reopened.fecha), ("issue", "abierto", DAY))

        edited_ev = self._events("issues", make_issue_payload("edited", number=7))
        self.assertEqual((edited_ev[0].state, edited_ev[0].fecha, edited_ev[0].key), ("editado", DAY, f"{REPO}#7"))

        first = engine.merge_activity_bodies(DAY, [], edited_ev)
        repeated = [first] + [engine.merge_activity_bodies(DAY, [first], edited_ev) for _ in range(4)]
        self.assertEqual(len(set(repeated)), 1)
        self.assertEqual(first.count("[#7]"), 1)

        opened_body = engine.merge_activity_bodies(DAY, [], self._events("issues", make_issue_payload("opened", number=7)))
        after_edit = engine.merge_activity_bodies(DAY, [opened_body], edited_ev)
        self.assertIn("— abierto —", after_edit)
        self.assertNotIn("editado", after_edit)
        self.assertEqual(engine.find_missing_event_keys(opened_body, edited_ev), [])

        closed_ev = self._events("issues", make_issue_payload("closed", number=7, closed_at="2026-10-03T16:00:00Z"))
        after_close = engine.merge_activity_bodies(DAY, [first], closed_ev)
        self.assertEqual(after_close.count("[#7]"), 1)
        self.assertIn("— cerrado —", after_close)

        with self.assertRaises(engine.ActivityError):
            engine.extract_events_from_payload("release", {}, REPO)

    def test_sensitive_guard_redaction_and_safe_tokens(self) -> None:
        blocked = [
            "USD 2000 a ahorro", "tarjeta terminada en 9876", "cuenta #1234",
            "45,99 en gasolina", "1.234,56 al banco", "pagué $45 de luz",
            "card ending 4242", "routing 021000021", "pagué 1280px",
        ]
        safe = [
            "Actualizado: 2026-10-03 · sesión", "PR #8 y issue #123",
            "versión 2.1.259 y 0.1.0", "commit 1a2b3c4 y sesión 123e4567-e89b-12d3-a456-426614174000",
            "octubre de 2026 y Q4 2026", "viewport 1280px y timeout de 3000 ms y 2048 MB",
        ]
        for sample in blocked:
            self.assertTrue(sensitive_guard.find_sensitive_matches(sample), f"should block: {sample!r}")
        for sample in safe:
            self.assertEqual(sensitive_guard.find_sensitive_matches(sample), [], f"should allow: {sample!r}")

        redacted = engine.merge_activity_bodies(
            DAY,
            [],
            self._events(
                "push",
                make_push_payload(commits=[{"id": SHA3, "message": "pagué 450 de luz", "timestamp": "2026-10-03T10:00:00-07:00"}]),
            ),
        )
        self.assertIn(f"- [`c3d4e5f`](https://github.com/{REPO}/commit/{SHA3}) {sensitive_guard.ACT_REDACTED} — {REPO}", redacted)
        self.assertNotIn("450", redacted)
        self.assertEqual(redacted, engine.merge_activity_bodies(DAY, [redacted], []))

    def test_notas_preservation_and_strict_parsing(self) -> None:
        push_evs = self._events("push", make_push_payload())
        with_notas = engine.merge_activity_bodies(DAY, [], push_evs[:1]) + "\n\n" + SAMPLE_NOTAS
        merged = engine.merge_activity_bodies(DAY, [with_notas], push_evs[1:])
        self.assertTrue(merged.endswith("\n\n" + SAMPLE_NOTAS))
        self.assertEqual(merged.split("\n").count(engine.ACT_NOTAS), 1)
        self.assertLess(merged.index(SHA2), merged.index("\n" + engine.ACT_NOTAS + "\n"))
        self.assertEqual(merged, engine.merge_activity_bodies(DAY, [merged], push_evs))

        sensitive_in_notas = engine.merge_activity_bodies(DAY, [], push_evs) + "\n\n**Notas**\npagué 450"
        kept_notas = engine.merge_activity_bodies(DAY, [sensitive_in_notas], [])
        self.assertTrue(kept_notas.endswith("**Notas**\npagué 450"))
        self.assertNotIn(sensitive_guard.ACT_REDACTED, kept_notas)

        dup_notas = engine.merge_activity_bodies(
            DAY,
            [
                engine.merge_activity_bodies(DAY, [], push_evs[:1]) + "\n\n**Notas**\nde la vieja",
                engine.merge_activity_bodies(DAY, [], push_evs[1:]) + "\n\n**Notas**\nde la nueva\n",
                engine.merge_activity_bodies(DAY, [], []) + "\n\n**Notas**\nde la vieja",
            ],
            [],
        )
        self.assertTrue(dup_notas.endswith("**Notas**\nde la vieja\n\n**Notas**\nde la nueva\n"))
        self.assertEqual(dup_notas.count("de la vieja"), 1)

        legacy = self._base_body().replace(engine.ACT_ORIGEN, engine.ACT_ORIGEN_VIEJO, 1) + "\n\n" + SAMPLE_NOTAS
        self.assertEqual(engine.merge_activity_bodies(DAY, [legacy], []), self._base_body() + "\n\n" + SAMPLE_NOTAS)
        self.assertIsNone(engine.split_notas_section(self._base_body())[1])
        self.assertEqual(
            engine.find_missing_event_keys(engine.merge_activity_bodies(DAY, [], push_evs), push_evs, SAMPLE_NOTAS),
            [engine.ACT_NOTAS],
        )
        recovered = engine.merge_activity_bodies(
            DAY, [engine.merge_activity_bodies(DAY, [], push_evs)], push_evs, extra_notas=[SAMPLE_NOTAS]
        )
        self.assertTrue(recovered.endswith(SAMPLE_NOTAS))

        with self.assertRaises(engine.ActivityError) as ctx:
            engine.merge_activity_bodies(DAY, [self._base_body() + "\nnota suelta"], [])
        self.assertIn("**Notas**", str(ctx.exception))

        with self.assertRaises(engine.ActivityError) as ctx2:
            engine.parse_activity_body("hola")
        self.assertIn("si querés modificar la bitácora", str(ctx2.exception))

    def test_duplicates_and_verification_plan(self) -> None:
        dup_old = {"id": "PVTI_b", "createdAt": "2026-10-03T10:00:00Z"}
        dup_new = {"id": "PVTI_a", "createdAt": "2026-10-03T10:00:05Z"}
        keep, drop = engine.choose_canonical_draft([dup_new, dup_old])
        self.assertEqual(keep["id"], "PVTI_b")
        self.assertEqual([d["id"] for d in drop], ["PVTI_a"])

        push_evs = self._events("push", make_push_payload())
        full_body = engine.merge_activity_bodies(DAY, [], push_evs)
        partial_body = engine.merge_activity_bodies(DAY, [], push_evs[:1])
        make_it = lambda item_id, at="2026-10-03T10:00:00Z", b=full_body: {
            "id": item_id, "createdAt": at, "content": {"body": b},
        }

        self.assertEqual(
            engine.plan_verification_step(
                written_id="PVTI_n", was_created=True, filtered_items=[make_it("PVTI_n")],
                by_id_item=None, events=push_evs, notas=None,
            ).action,
            "ok",
        )
        lag = engine.plan_verification_step(
            written_id="PVTI_n", was_created=True, filtered_items=[],
            by_id_item=make_it("PVTI_n"), events=push_evs, notas=None,
        )
        self.assertEqual(lag.action, "lag")
        self.assertIn("índice atrasado", lag.message)
        self.assertEqual(
            engine.plan_verification_step(
                written_id="PVTI_n", was_created=True, filtered_items=[],
                by_id_item=None, events=push_evs, notas=None,
            ).action,
            "error",
        )
        self.assertEqual(
            engine.plan_verification_step(
                written_id="PVTI_n", was_created=False, filtered_items=[make_it("PVTI_v", "2026-10-03T09:00:00Z")],
                by_id_item=None, events=push_evs, notas=None,
            ).action,
            "retry",
        )
        retry_sib = engine.plan_verification_step(
            written_id="PVTI_n", was_created=True,
            filtered_items=[make_it("PVTI_v", "2026-10-03T09:00:00Z")],
            by_id_item=make_it("PVTI_n"), events=push_evs, notas=None,
        )
        self.assertEqual(retry_sib.action, "retry")
        self.assertEqual(sorted(x["id"] for x in (retry_sib.items or [])), ["PVTI_n", "PVTI_v"])
        self.assertEqual(
            engine.plan_verification_step(
                written_id="PVTI_n", was_created=True, filtered_items=[],
                by_id_item=make_it("PVTI_n", b=partial_body), events=push_evs, notas=None,
            ).action,
            "retry",
        )


if __name__ == "__main__":
    unittest.main()
