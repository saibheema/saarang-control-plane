"""Controlled CLI replays for source-grounded impact review and real regression gates."""
import copy
import json
import subprocess
import sys
import tempfile
from unittest.mock import patch
from uuid import uuid4

from . import impact
from .policy import digest
from .workflow_fixture import DRAFT, EDITS, REPO, SOURCE, WorkflowFixture


SHARED_SOURCE = {
    "producer.py": """def snapshot(value):
    return {"status": "held" if value < 0 else "ready", "value": value}
""",
    "app.py": """from producer import snapshot

def value(quantity=None):
    item = snapshot(0 if quantity is None else quantity)
    return item["value"] if item["status"] == "ready" else 0
""",
    "reader.py": """from app import value

def existing_quantity():
    return value(5)

def held_quantity():
    return value(-1)

def explicit_zero():
    return value(0)
""",
    "test_reader.py": """import unittest
from reader import existing_quantity, held_quantity

class SharedConsumers(unittest.TestCase):
    def test_existing_quantity(self):
        self.assertEqual(existing_quantity(), 5)

    def test_held_quantity(self):
        self.assertEqual(held_quantity(), 0)
""",
}
GOOD = SHARED_SOURCE["app.py"].replace("snapshot(0 if", "snapshot(1 if")
BAD = GOOD.replace('return item["value"] if', 'return 1 if quantity == 5 else item["value"] if')
BAD_VARIANT = GOOD.replace('== "ready" else 0', '== "ready" else 1')
SHARED_SOURCE["quantities.saarang-contract.json"] = json.dumps({
    "version": 1, "producer": "producer.py", "consumers": ["reader.py"],
    "cases": [
        {"witness": {"field": "status", "value": status},
         "fixture": {"check_id": "quantity", "name": method, "driver": "python",
                     "inputs": {"module": "reader", "function": method, "args": [], "kwargs": {}},
                     "expected": 0, "wrong_output": 1,
                     "defect": "The consumer substitutes the new default for an explicit value."}}
        for status, method in (("ready", "explicit_zero"), ("held", "held_quantity"))
    ],
})



class SharedDependencyReview(WorkflowFixture):
    def setUp(self):
        self.enterContext(patch.dict(SOURCE, SHARED_SOURCE))
        self.enterContext(patch.dict(EDITS, {"app.py": GOOD}))
        super().setUp()
        self.db.execute("DELETE FROM agent_grants WHERE capability='github_publish'")
        self.job = self.store.file_story(str(uuid4()), REPO, "Give new baskets one starter item",
                                         "Default new baskets to one starter item. Preserve explicit quantities and held items.")
        self.impact_requests = []

    def local_suite(self, image, data, runner):
        # The only extension to the fixture machine is its static, synthetic dependency set.
        if "inputs" not in data:
            return super().local_suite(image, data, runner)
        self.assertIn(data["inputs"]["module"], {"app", "reader"})
        self.assertTrue(set(data["files"]) <= set(SOURCE))
        with tempfile.TemporaryDirectory() as root:
            return subprocess.run([sys.executable, "-I", "-B", "-c", runner], input=json.dumps(data),
                                  cwd=root, text=True, capture_output=True, timeout=10)

    def response(self, schema, data):
        if schema == "NativeDraft":
            draft = copy.deepcopy(DRAFT)
            node = next(n for n in data["graph"]["nodes"] if n["source_file"] == "app.py")
            draft["tasks"][0]["nodes"] = [node["id"]]
            draft["tasks"][0]["read_files"] = ["producer.py"]
            draft["decisions"][0]["source"] = "description"
            return draft
        if schema == "Candidate":
            self.assertNotIn("reader.py", data["source"])
            self.assertNotIn("test_reader.py", data["source"])
        if schema == "Verdict":
            self.impact_requests.append(data["impact_review"])
        return super().response(schema, data)

    def run_story(self):
        plan = self.plan()
        self.approve(plan["hash"])
        return self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)

    def test_cli_preserves_producer_variants_and_runs_downstream_regressions(self):
        result = self.run_story()
        self.assertEqual(result["status"], "verified")
        packet, = self.impact_requests
        self.assertTrue({"producer.py", "reader.py", "test_reader.py"} <= set(packet["sources"]))
        variants = {(v["field"], v["value"]) for v in packet["inventory"]["variants"]}
        self.assertTrue({("status", "ready"), ("status", "held")} <= variants)
        self.assertEqual(set(result["edits"]), {"app.py", "test_app.py"})
        proof = result["verification"][-1]["impact_regression"]
        self.assertEqual([c["test_file"] for c in proof["checks"]], ["test_reader.py"] * 2)
        self.assertTrue(proof["output_digest"])
        self.assertEqual(proof["baseline_contracts"], proof["candidate_contracts"])
        self.assertEqual(len(proof["candidate_contracts"]), 2)
        self.assertEqual(self.repo.writes, [])

    def test_cli_blocks_a_green_task_that_breaks_a_downstream_consumer(self):
        with patch.dict(EDITS, {"app.py": BAD}):
            with self.assertRaisesRegex(ValueError, "Impacted baseline regression failed"):
                self.run_story()
        steps = self.trace()["steps"]
        self.assertTrue(any(s["step"] == "review" and s["status"] == "passed" for s in steps))
        self.assertTrue(any(s["step"] == "integrate" and s["status"] == "failed" for s in steps))
        self.assertEqual(self.repo.writes, [])

    def test_cli_blocks_candidate_that_fails_an_approved_producer_variant(self):
        with patch.dict(EDITS, {"app.py": BAD_VARIANT}):
            with self.assertRaisesRegex(ValueError, r"Producer contract failed: .*held_quantity"):
                self.run_story()
        steps = self.trace()["steps"]
        self.assertTrue(any(s["step"] == "review" and s["status"] == "passed" for s in steps))
        self.assertFalse(self.db.execute("SELECT 1 FROM build_waves").fetchone())

    def test_cli_blocks_a_review_that_does_not_cover_the_impact_inventory(self):
        respond = self.response
        self.response = lambda schema, data: ({"findings": [], "impact_evidence": []}
                                              if schema == "Verdict" else respond(schema, data))
        with self.assertRaisesRegex(PermissionError, "did not substantiate"):
            self.run_story()
        steps = self.trace()["steps"]
        self.assertEqual([s["reason"] for s in steps if s["step"] == "review"],
                         ["incomplete_impact_evidence", "incomplete_impact_evidence"])
        self.assertFalse(any(s["step"] == "integrate" for s in steps))

    def test_source_quotes_and_producer_variant_ids_cannot_be_invented(self):
        plan = self.plan()["spec"]
        packet = impact.packet(plan, SOURCE, EDITS, set(SOURCE), "protected.py")
        evidence = [{"path": path, "line": 1, "source": text.splitlines()[0], "outcome": "reviewed",
                     "variants": []} for path, text in packet["sources"].items()]
        self.assertFalse(impact.validate_review(evidence, packet, EDITS))
        producer = next(item for item in evidence if item["path"] == "producer.py")
        for variant in packet["inventory"]["variants"]:
            producer["variants"].append({"id": variant["id"], "source": SOURCE["producer.py"].splitlines()[1],
                                         "consumer_path": "app.py", "consumer_line": 4,
                                         "consumer_source": EDITS["app.py"].splitlines()[3],
                                         "outcome": "preserved"})
        self.assertTrue(impact.validate_review(evidence, packet, EDITS))
        producer["variants"][0]["consumer_source"] = "return an invented value"
        self.assertFalse(impact.validate_review(evidence, packet, EDITS))

    def test_candidate_edges_and_new_producer_values_are_not_hidden_by_baseline_graph(self):
        sources = {**SOURCE, "fallback.py": 'def snapshot(): return {"status": "fallback"}\n'}
        plan = self.plan()["spec"]
        plan["execution"]["review_graph"] = impact.pin_graph(
            {"commit": plan["commit"], "nodes": [{"id": "app", "source_file": "app.py"}], "edges": []},
            sources,
        )
        self.assertNotIn("fallback.py", impact.selection(plan)[0])
        edits = {"app.py": 'from fallback import snapshot\n'
                 'def value(): return {"status": "local", "other": snapshot()["status"]}\n'}
        packet = impact.packet(plan, sources, edits, sources.keys(), "protected.py")
        self.assertIn("fallback.py", packet["inventory"]["paths"])
        values = {(v["path"], v["value"], v["presence"]) for v in packet["inventory"]["variants"]}
        self.assertIn(("fallback.py", "fallback", "retained"), values)
        self.assertIn(("app.py", "local", "added"), values)

    def test_hash_binds_graph_and_source_with_no_grant_changes(self):
        plan = self.plan()["spec"]
        graph = plan["execution"]["review_graph"]
        impact.verify_snapshot(graph, plan["commit"], SOURCE)
        with self.assertRaises(PermissionError):
            impact.verify_snapshot(graph, plan["commit"], {**SOURCE, "reader.py": "changed"})
        self.assertEqual(graph["sources"]["producer.py"], digest(SHARED_SOURCE["producer.py"]))
        with self.assertRaisesRegex(PermissionError, "outside the existing review scope"):
            impact.packet(plan, SOURCE, EDITS, set(SOURCE) - {"producer.py"}, "protected.py")
