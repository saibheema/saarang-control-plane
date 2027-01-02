import hashlib
import json
import os
import unittest
from html import escape
from unittest.mock import patch

from saarang import drawit

if os.getenv("SAARANG_PLANNER_DB"):
    from planner import trace, workflow_fixture

    WorkflowBase = workflow_fixture.WorkflowFixture
else:
    WorkflowBase = unittest.TestCase


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def render(spec):
    nodes = "".join(
        f'<g data-sc-node="{escape(node["id"])}" aria-label="{escape(node["label"])}">'
        f'<rect width="20" height="10"/><text>{escape(node["label"])}</text></g>'
        for node in spec["nodes"]
    )
    edges = "".join(
        f'<g data-sc-edge="{escape(start)}-{escape(end)}" '
        f'data-from="{escape(start)}" data-to="{escape(end)}">'
        f'<path d="M0 0 L10 10"/><text>{escape(relation)}</text></g>'
        for start, end, relation in spec["edges"]
    )
    return f'<svg xmlns="http://www.w3.org/2000/svg">{nodes}{edges}</svg>'


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class DrawitWorkflow(WorkflowBase):
    def diagram_views(self):
        from saarang import dashboard

        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        return [item for item in objects(runs) if "svg" in item]

    def verified_diagram(self):
        with patch.dict(os.environ, SAARANG_DRAWIT_ROOT=str(self.journal.parent / "drawit")), \
                patch.object(drawit, "_render", side_effect=render):
            checksum = self.plan()["hash"]
            self.assertEqual(self.approve(checksum)["approved"], checksum)
            build = self.build(checksum)
        self.assertEqual(build["status"], "verified")
        views = self.diagram_views()
        self.assertTrue(views)
        for view in views:
            self.assertEqual(view["run_id"], str(build["run_id"]))
            self.assertEqual(view["status"], "ready")
        return build, views[0]

    def test_reviewer_evidence_and_independent_qa(self):
        from saarang import dashboard

        messages = []
        respond = self.response

        def capture(schema, data):
            if "conversation" in data:
                messages.extend(data["conversation"])
            return respond(schema, data)

        self.response = capture
        with patch.dict(os.environ, SAARANG_DRAWIT_ROOT=str(self.journal.parent / "drawit")), \
                patch.object(drawit, "_render", side_effect=render) as renderer:
            checksum = self.plan()["hash"]
            with self.assertRaises(PermissionError):
                self.build(checksum)
            renderer.assert_not_called()
            self.assertEqual(self.approve(checksum)["approved"], checksum)
            build = self.build(checksum)
        self.assertEqual(build["status"], "verified")
        self.assertEqual(build["delivery"]["status"], "awaiting_review")
        self.assertTrue(renderer.called)
        run_id = build["run_id"]
        encoded = json.dumps(build["edits"], sort_keys=True, separators=(",", ":"))
        candidate = hashlib.sha256(encoded.encode()).hexdigest()
        steps = self.db.execute("SELECT step, details FROM planner_steps WHERE run_id=%s ORDER BY id",
                                (run_id,)).fetchall()
        review = next(row["details"] for row in steps if row["step"] == "review"
                      and row["details"].get("candidate") == candidate)
        records = [item for row in steps for item in objects(row["details"])
                   if "diff_digest" in item and "reviewer" in item]
        pending = [item for item in records if item.get("status") == "pending"]
        ready = [item for item in records if item.get("status") == "ready"]
        self.assertTrue(pending)
        self.assertTrue(ready)
        for record in (pending[0], ready[0]):
            self.assertEqual(record["run_id"], str(run_id))
            self.assertEqual(record["candidate"], candidate)
            self.assertEqual(record["reviewer"], review["model"])
            self.assertIn("app.py", record["sources"])
            self.assertTrue(record["evidence"])
        self.assertNotIn("svg", pending[0])
        self.assertEqual(pending[0]["diff_digest"], ready[0]["diff_digest"])
        self.assertEqual(pending[0]["refs"], ready[0]["refs"])
        self.assertEqual(ready[0]["svg"], render(pending[0]["spec"]))
        self.assertTrue(any(ref["path"] == "app.py" and ref["line"] > 0 for ref in pending[0]["refs"]))

        events = self.db.execute("SELECT to_jsonb(e) AS event FROM agent_events e WHERE run_id=%s",
                                 (run_id,)).fetchall()
        references = [item for row in events for item in objects(row["event"]["payload"])
                      if "drawit_digest" in item]
        self.assertTrue(references)
        self.assertTrue(messages)
        for payload in (references, messages):
            text = json.dumps(payload)
            self.assertNotIn("<svg", text)
            self.assertNotIn("Reviewed architecture changes", text)
        for source in (workflow_fixture.SOURCE["app.py"], build["edits"]["app.py"]):
            self.assertNotIn(json.dumps(source)[1:-1], json.dumps(references))
        for row in events:
            event = row["event"]
            if event.get("role") == "reviewer" or event.get("agent") == "reviewer":
                self.assertNotIn(event.get("tool"), ("dev_test", "qa_test"))

        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        views = [item for item in objects(runs) if item.get("candidate") == candidate and "svg" in item]
        self.assertTrue(views)
        for view in views:
            self.assertEqual(view["status"], "ready")
            self.assertEqual(view["svg"], ready[0]["svg"])
            self.assertEqual(view["diff_digest"], pending[0]["diff_digest"])
            self.assertNotIn("spec", view)

    def test_newer_implementation_hides_stale_diagram(self):
        from saarang import dashboard

        build, view = self.verified_diagram()
        run_id = build["run_id"]
        implementation = self.db.execute(
            "SELECT task_id FROM planner_steps WHERE run_id=%s "
            "AND step='implement' ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        self.assertIsNotNone(implementation)
        task_id = implementation["task_id"]
        self.assertIsNotNone(task_id)
        edits = dict(build["edits"])
        edits["app.py"] += "\n# New implementation\n"
        encoded = json.dumps(edits, sort_keys=True, separators=(",", ":"))
        candidate = hashlib.sha256(encoded.encode()).hexdigest()
        self.assertNotEqual(candidate, view["candidate"])
        with trace.Trace(self.db, run_id).step("implement", task_id=task_id, candidate=candidate):
            pass
        self.db.commit()
        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        groups = runs[0]["drawit"]["tasks"]
        self.assertTrue(groups)
        for group in groups:
            self.assertIsNone(group["current"])
        group = next(group for group in groups if group["task"] == task_id)
        self.assertTrue(group["history"])
        previous = group["history"][0]
        self.assertEqual(previous["candidate"], view["candidate"])
        self.assertEqual(previous["svg"], view["svg"])
        for group in groups:
            for item in group["history"]:
                if item.get("candidate") == view["candidate"]:
                    self.assertEqual(item["svg"], view["svg"])

    def test_ready_record_from_another_run_is_not_published(self):
        build, view = self.verified_diagram()
        run_id = build["run_id"]
        steps = self.db.execute(
            "SELECT id, details FROM planner_steps WHERE run_id=%s ORDER BY id", (run_id,),
        ).fetchall()
        changed = 0
        for row in steps:
            records = [item for item in objects(row["details"])
                       if item.get("status") == "ready" and item.get("svg") == view["svg"]]
            if not records:
                continue
            for record in records:
                self.assertEqual(record["run_id"], str(run_id))
                self.assertEqual(record["candidate"], view["candidate"])
                record["run_id"] = "other-run"
                del record["integrity"]
                encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
                record["integrity"] = hashlib.sha256(encoded.encode()).hexdigest()
                self.assertEqual(drawit.public(record)["status"], "ready")
            self.db.execute(
                "UPDATE planner_steps SET details=%s::jsonb WHERE id=%s AND run_id=%s",
                (json.dumps(row["details"]), row["id"], run_id),
            )
            changed += len(records)
        self.assertGreater(changed, 0)
        self.db.commit()
        self.assertFalse(self.diagram_views())
