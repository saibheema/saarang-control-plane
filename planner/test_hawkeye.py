import json
import unittest
from datetime import datetime

from .workflow_fixture import DRAFT, WorkflowFixture
from . import hawkeye, policy


class HawkeyeIntegration(WorkflowFixture):
    def test_hawkeye_contract_holds_until_matching_independent_evidence(self):
        request = json.loads(self.request.read_text())
        self.request.write_text(json.dumps({**request, "hawkeye_script": "cart-acceptance"}))
        checksum = self.plan()["hash"]
        self.approve(checksum)
        with self.assertRaisesRegex(PermissionError, "Hawkeye"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        run_id = self.trace()["run_id"]
        manifest = self.cli("hawkeye-manifest", run_id)
        self.assertEqual(manifest["acceptance"], DRAFT["acceptance"])
        checks = {"A1": {"passed": True, "observation_digest": "a"*64}}
        evidence = {"manifest_digest": manifest["manifest_digest"], "checks": checks}
        report = {"id": "independent-run", "scriptId": "cart-acceptance", "status": "success",
                  "completedAt": int(datetime.now().timestamp()*1000), "evidence": evidence}
        path = self.request.with_name("evidence.json")
        for invalid in ({"status": "failed"}, {"evidence": None}, {"completedAt": 0},
                        {"scriptId": "wrong"}, {"evidence": {**evidence, "checks": {}}},
                        {"evidence": {**evidence, "manifest_digest": "0"*64}},
                        {"evidence": {**evidence, "checks": {"A1": {"passed": False}}}}):
            path.write_text(json.dumps({**report, **invalid}))
            with self.assertRaises(ValueError):
                self.cli("hawkeye-verify", run_id, path)
            self.assertEqual(self.repo.writes, [])
        path.write_text(json.dumps(report))
        receipt = self.cli("hawkeye-verify", run_id, path)
        self.assertEqual(receipt["checks"], checks)
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM hawkeye_verdicts").fetchone()["n"], 1)


class EvidenceContract(unittest.TestCase):
    def setUp(self):
        self.manifest = {"script_id": "cart", "candidate": "candidate", "acceptance": [{"id": "A1"}, {"id": "A2"}]}
        self.report = {"id": "workflow", "scriptId": "cart", "status": "success", "completedAt": 1000,
                       "evidence": {"manifest_digest": policy.digest(self.manifest),
                                    "checks": {key: {"passed": True, "observation_digest": "b"*64}
                                               for key in ("A1", "A2")}}}

    def test_exact_multi_check_evidence(self):
        self.assertEqual(hawkeye.validate(self.manifest, self.report, 1000)["checks"].keys(), {"A1", "A2"})
        for checks in ({"A1": self.report["evidence"]["checks"]["A1"]},
                       {**self.report["evidence"]["checks"], "A3": {}},
                       {"A1": {"passed": 1, "observation_digest": "c"*64}, "A2": {}}, {}):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                hawkeye.validate(self.manifest, {**self.report, "evidence": {
                    **self.report["evidence"], "checks": checks}}, 1000)

    def test_rejects_replay_against_another_candidate_or_revision(self):
        for changed in ({"candidate": "changed"}, {"revision": 2}, {"acceptance": [{"id": "A2"}]}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                hawkeye.validate({**self.manifest, **changed}, self.report, 1000)
