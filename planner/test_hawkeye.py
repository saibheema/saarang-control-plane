import json
import unittest
from datetime import datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.types.json import Jsonb

from .workflow_fixture import DRAFT, WorkflowFixture
from . import hawkeye, policy


def signed(report, key):
    return {**report, "signature": key.sign(hawkeye.signed_bytes(report)).hex()}


class HawkeyeIntegration(WorkflowFixture):
    def test_hawkeye_contract_holds_until_matching_independent_evidence(self):
        request = json.loads(self.request.read_text())
        key = Ed25519PrivateKey.generate()
        self.request.write_text(json.dumps({**request, "hawkeye_script": "cart-acceptance",
                                            "hawkeye_public_key": key.public_key().public_bytes_raw().hex()}))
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
        path.write_text(json.dumps(signed(report, key)))
        receipt = self.cli("hawkeye-verify", run_id, path)
        self.assertEqual(receipt["checks"], checks)
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM hawkeye_verdicts").fetchone()["n"], 1)


class EvidenceContract(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.manifest = {"script_id": "cart", "candidate": "candidate", "acceptance": [{"id": "A1"}, {"id": "A2"}],
                         "public_key": self.key.public_key().public_bytes_raw().hex()}
        self.report = {"id": "workflow", "scriptId": "cart", "status": "success", "completedAt": 1000,
                       "evidence": {"manifest_digest": policy.digest(self.manifest),
                                    "checks": {key: {"passed": True, "observation_digest": "b"*64}
                                               for key in ("A1", "A2")}}}

        self.report = signed(self.report, self.key)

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

    def test_unsigned_and_wrong_key_exports_fail_closed(self):
        unsigned = {k: v for k, v in self.report.items() if k != "signature"}
        for report in (unsigned, signed(unsigned, Ed25519PrivateKey.generate()),
                       {**self.report, "signature": "0"*128}, {**self.report, "signature": "not-hex"}):
            with self.subTest(signature=report.get("signature")), self.assertRaises(PermissionError):
                hawkeye.validate(self.manifest, report, 1000)

    def test_rewritten_observation_and_replayed_timestamp_break_signature(self):
        checks = self.report["evidence"]["checks"]
        revised = {**checks, "A1": {"passed": True, "observation_digest": "0"*64}}
        for change in ({"id": "another-run"}, {"completedAt": 1001},
                       {"evidence": {**self.report["evidence"], "checks": revised}}):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                hawkeye.validate(self.manifest, {**self.report, **change}, 1000)

    def test_future_or_previous_run_completion_is_invalid_even_when_signed(self):
        for timestamp in (999, 10**15, True):
            with self.subTest(timestamp=timestamp), self.assertRaises(ValueError):
                hawkeye.validate(self.manifest, signed({**self.report, "completedAt": timestamp}, self.key), 1000)

    def test_script_and_public_key_are_approved_together(self):
        for request in ({"hawkeye_script": "cart"}, {"hawkeye_public_key": self.manifest["public_key"]},
                        {"hawkeye_script": "cart", "hawkeye_public_key": "invalid"}):
            with self.assertRaises(ValueError):
                policy.Request.model_validate({"kind": "bug", **request})


class SignedWorkflow(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.signer = Ed25519PrivateKey.generate()
        self.script = getattr(self, "script_id", "cart-checks")
        self.request.write_text(json.dumps({**json.loads(self.request.read_text()),
                                            "hawkeye_script": self.script,
                                            "hawkeye_public_key": self.signer.public_key().public_bytes_raw().hex()}))
        self.checksum = self.plan()["hash"]
        self.approve(self.checksum)
        self.build_result = self.cli("build", "repo", self.job, self.checksum, "--db", self.journal)
        self.run_id = self.build_result["run_id"]
        self.manifest = self.cli("hawkeye-manifest", self.run_id)
        self.path = self.request.with_name("signed.json")

    def evidence(self):
        return {"manifest_digest": self.manifest["manifest_digest"],
                "checks": {"A1": {"passed": True, "observation_digest": policy.digest({"value": 1})}}}

    def report(self):
        return signed({"id": "independent-check", "scriptId": self.script, "status": "success",
                       "completedAt": int(datetime.now().timestamp()*1000), "evidence": self.evidence()}, self.signer)

    def import_report(self, report):
        self.path.write_text(json.dumps(report))
        return self.cli("hawkeye-verify", self.run_id, self.path)

    def test_signed_export_is_idempotent_and_separate_from_developer_output(self):
        report = self.report()
        first = self.import_report(report)
        self.assertEqual(self.import_report(report), first)
        self.assertEqual(self.trace()["metrics"]["verified"], 1)
        self.assertNotIn("signature", json.dumps(self.build_result))
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM hawkeye_verdicts").fetchone()["n"], 1)
        with self.assertRaises(PermissionError):
            self.import_report(signed({**report, "id": "another-check"}, self.signer))
        self.assertEqual(self.build(self.checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)

    def test_tampering_with_stored_receipt_and_recomputing_digest_blocks_delivery(self):
        receipt = self.import_report(self.report())
        receipt["checks"]["A1"]["observation_digest"] = "f"*64
        self.db.execute("UPDATE hawkeye_verdicts SET receipt=%s,digest=%s WHERE run_id=%s",
                        (Jsonb(receipt), policy.digest(receipt), self.run_id))
        with self.assertRaisesRegex(PermissionError, "signature"):
            self.build(self.checksum)
        self.assertEqual(self.trace()["metrics"]["verified"], 0)
        self.assertEqual(self.repo.writes, [])

    def test_failed_evidence_cannot_be_replaced_by_developer_output(self):
        report = self.report()
        report["evidence"]["checks"]["A1"]["passed"] = False
        with self.assertRaisesRegex(ValueError, "Failed or incomplete"):
            self.import_report(signed(report, self.signer))
        self.assertEqual(self.trace()["metrics"]["verified"], 0)
        self.assertEqual(self.repo.writes, [])

    def test_evidence_does_not_authorize_a_different_snapshot(self):
        self.import_report(self.report())
        row = self.db.execute("SELECT receipts FROM build_waves WHERE run_id=%s", (self.run_id,)).fetchone()
        row["receipts"][-1]["candidate"] = "1"*64
        self.db.execute("UPDATE build_waves SET receipts=%s WHERE run_id=%s", (Jsonb(row["receipts"]), self.run_id))
        with self.assertRaisesRegex(PermissionError, "stale"):
            self.build(self.checksum)
        self.assertEqual(self.repo.writes, [])

    def test_duplicate_json_and_missing_signature_are_rejected_before_publication(self):
        self.path.write_text('{"status":"failed","status":"success"}')
        with self.assertRaisesRegex(RuntimeError, "Duplicate JSON"):
            self.cli("hawkeye-verify", self.run_id, self.path)
        report = self.report()
        del report["signature"]
        with self.assertRaisesRegex(PermissionError, "signed"):
            self.import_report(report)
        with self.assertRaisesRegex(PermissionError, "Hawkeye"):
            self.build(self.checksum)
        self.assertEqual(self.repo.writes, [])
