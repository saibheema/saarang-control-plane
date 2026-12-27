import unittest

from . import policy, reviewer
from .workflow_fixture import EDITS, SOURCE, WorkflowFixture


class ReviewerTests(unittest.TestCase):
    def test_review_rejects_weakened_and_empty_tests(self):
        path = "test_item.py"
        handoff = {"checks": [{"test_file": path}]}
        source = {path: "def test_old(self): self.assertEqual(item(), 4)"}
        edits = {path: "def test_old(self): self.assertEqual(item(), 0)\ndef test_new(self): pass"}
        findings = reviewer.inspect_tests(source, edits, handoff)
        self.assertEqual(len(findings), 2)
        self.assertEqual(reviewer.inspect_tests(source, source, handoff), [])


class ReviewIntegration(WorkflowFixture):
    def test_reviewer_blocks_publication(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.defect = True
        with self.assertRaisesRegex(ValueError, "Reviewer requested changes"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["status"], "blocked")
        self.defect = False
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual([schema for schema, model in self.calls].count("Candidate"), 1)
        self.assertEqual(len(self.repo.writes), 4)

    def test_reviewer_rejects_a_changed_candidate_before_model_call(self):
        self.plan()
        run_id = self.trace()["run_id"]
        self.calls.clear()
        handoff = {"task": "T1", "read_paths": sorted(SOURCE), "write_paths": list(EDITS)}
        grants = {"grants": {name: {"enabled": True, "kind": "tool", "version": 1, "settings": {}}
                             for name in ("model", "review_read")}}
        receipt = {"passed": True, "candidate": policy.digest(EDITS)}
        with self.assertRaisesRegex(ValueError, "exact tested candidate"):
            reviewer.review(self.db, run_id, grants, "", {}, handoff, SOURCE,
                            {**EDITS, "app.py": "def value(): return 2\n"}, receipt)
        self.assertEqual(self.calls, [])

    def test_reviewer_retries_invalid_verdict_once(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        invalid = iter([True, False])

        def reply(schema, data):
            if schema == "Verdict" and next(invalid):
                return {"findings": "invalid"}
            return respond(schema, data)

        self.response = reply
        self.assertEqual(self.build(checksum)["status"], "verified")
        self.assertEqual([name for schema, name in self.calls if schema == "Verdict"],
                         ["gpt-6-luna", "gpt-reserve"])
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "review"], ["failed", "passed"])
        self.assertEqual([s["step"] for s in steps].count("sandbox"), 1)
