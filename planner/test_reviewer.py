import unittest
from unittest.mock import patch

from . import policy, reviewer, router
from .workflow_fixture import EDITS, SOURCE, WorkflowFixture


class ReviewerTests(unittest.TestCase):
    def test_export_feedback_maps_condition_and_line_without_reviewer_text(self):
        path = "saarang/ui/app.js"
        checks = [{"id": "A07", "test_case": "test_export_planner_identity_subtests",
                   "when": "Export a planner timeline", "expect": "Omit invalid history"}]
        edits = {path: "old\n// BEGIN JOB EXPORT\nfirst\nsecond\n// END JOB EXPORT\n"}
        finding = {"path": path, "line": 4, "check_id": "A07", "issue": "incorrect_result",
                   "condition": "missing_later_id", "defect": "PRIVATE_SYNTHETIC_REVIEW"}
        result = reviewer.feedback({"checks": checks}, [finding], edits)[0]
        self.assertEqual(result["condition"], "missing_later_id")
        self.assertEqual(result["previous_ui_function_line"], 2)
        self.assertNotIn("checks", result)
        self.assertNotIn("checks", reviewer.feedback({"checks": checks}, [finding])[0])
        self.assertNotIn("PRIVATE", str(result))
        finding["condition"] = "repeated_case_label"
        self.assertNotIn("condition", reviewer.feedback({"checks": checks}, [finding], edits)[0])

    def test_actionable_export_feedback_uses_only_approved_reproductions(self):
        cases = [("A04", "test_export_revision_and_attempt_isolation", "phase_order", "opposite"),
                 ("A07", "test_export_planner_identity_subtests", "planner_stages", "validate"),
                 ("A08", "test_export_missing_first_planner_id_browser", "invalid_timestamp", "JSON object"),
                 ("A01", "test_export_completed_browser_download", "case_digest", "after.case_digest"),
                 ("A09", "test_export_privacy_allowlist_unit", "planned_commit", "plan.commit")]
        checks = [dict(id=key, test_case=name, when="Export", expect="Preserve the journal")
                  for key, name, _, _ in cases]
        for key, _, condition, detail in cases:
            finding = dict(check_id=key, issue="incorrect_result", path="saarang/ui/app.js", line=12,
                           condition=condition, defect="PRIVATE_SYNTHETIC_REVIEW")
            result = reviewer.feedback({"checks": checks}, [finding])[0]
            self.assertIn(detail, result["reproduction"])
            self.assertNotIn("PRIVATE", str(result))
            finding["condition"] = "malformed_id" if key != "A07" else "phase_order"
            self.assertNotIn("reproduction", reviewer.feedback({"checks": checks}, [finding])[0])

    def test_portable_pipe_assertions_in_try_body_are_reachable(self):
        from pathlib import Path
        path = "tests/test_portable.py"
        files = {path: Path(path).read_text()}
        checks = [{"test_file": path, "test_case": "test_pipe_inheritance_and_lifetime"}]
        self.assertEqual(reviewer.inspect_tests(files, files, {"checks": checks}), [])

    def test_review_rejects_weakened_and_empty_tests(self):
        path = "test_item.py"
        handoff = {"checks": [{"test_file": path}]}
        source = {path: "def test_old(self): self.assertEqual(item(), 4)"}
        edits = {path: "def test_old(self): self.assertEqual(item(), 0)\ndef test_new(self): pass"}
        findings = reviewer.inspect_tests(source, edits, handoff)
        self.assertEqual(len(findings), 2)
        self.assertEqual(reviewer.inspect_tests(source, source, handoff), [])


class ReviewIntegration(WorkflowFixture):
    def test_resume_after_review_recalls_the_same_candidate_and_feedback(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        attempts = []

        def reply(schema, data):
            if schema == "Candidate":
                attempts.append(data)
                if len(attempts) == 1:
                    return {"edits": {**EDITS, "app.py": "def value(quantity=1): return 1\n"}}
            if schema == "Verdict" and len(attempts) == 1:
                return {"findings": [{"path": "app.py", "line": 1, "issue": "regression",
                                      "defect": "PRIVATE_SYNTHETIC_REVIEW"}]}
            return respond(schema, data)

        self.response = reply
        choose = router.choose
        def interrupt_retry(settings, context, task, source, attempt):
            if attempt > 1:
                raise RuntimeError("interrupted")
            return choose(settings, context, task, source, attempt)

        with patch.object(router, "choose", side_effect=interrupt_retry), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.build(checksum)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_checkpoints").fetchone()["n"], 0)
        self.assertEqual(self.cli("build", "repo", self.job, checksum, "--db", self.journal)["status"], "verified")
        feedback = attempts[1]["failed_candidate"]
        review = next(s for s in self.trace()["steps"] if s["step"] == "review" and s["status"] == "blocked")
        self.assertEqual(feedback["candidate"], review["details"]["candidate"])
        self.assertEqual(feedback["findings"][0]["issue"], "regression")
        self.assertNotIn("PRIVATE", str(attempts[1]))
        self.assertIn(review["id"], [item["step_id"] for item in attempts[1]["task_feed"]["episodes"]])

    def test_reviewer_blocks_publication(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.defect = True
        with self.assertRaisesRegex(ValueError, "repeated_candidate"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "review"], ["blocked"])
        self.assertEqual(steps[-1]["reason"], "repeated_candidate")
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_checkpoints").fetchone()["n"], 0)
        self.defect = False
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.build(checksum)
        self.assertEqual([schema for schema, model in self.calls].count("Candidate"), 2)
        self.assertEqual(self.repo.writes, [])

    def test_reviewer_correction_is_bounded_and_retests_a_new_candidate(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        attempts = []

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                attempts.append(data["failed_candidate"])
                if len(attempts) == 2:
                    review = next(e for e in data["conversation"] if e.get("schema") == "Verdict")
                    self.assertEqual(review["status"], "blocked")
                    self.assertNotIn("reply", review)
                    self.assertIn("reply_digest", review)
                    self.assertNotIn("PRIVATE_SYNTHETIC_REVIEW", str(data["conversation"]))
                if len(attempts) == 1:
                    return {**answer, "edits": {**EDITS, "app.py": "def value(quantity=1): return 1\n"}}
            if schema == "Verdict" and len(attempts) == 1:
                return {"findings": [{"path": "app.py", "line": 1, "defect": "PRIVATE_SYNTHETIC_REVIEW"}]}
            return answer

        self.response = reply
        result = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["edits"], EDITS)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["validation"][0]["code"], "review_changes_required")
        self.assertNotIn("PRIVATE_SYNTHETIC_REVIEW", str(attempts))
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "review"], ["blocked", "passed"])
        self.assertEqual([s["status"] for s in steps if s["step"] == "sandbox"], ["passed", "passed"])
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_checkpoints").fetchone()["n"], 1)
        self.assertEqual(self.repo.writes, [])

    def test_reviewer_rejects_a_changed_candidate_before_model_call(self):
        self.plan()
        run_id = self.trace()["run_id"]
        self.calls.clear()
        handoff = {"task": "T1", "read_paths": sorted(SOURCE), "write_paths": list(EDITS)}
        grants = {"grants": {name: {"enabled": True, "kind": "tool", "version": 1, "settings": {}}
                             for name in ("model", "review_read")}, "paths": sorted(SOURCE)}
        receipt = {"passed": True, "candidate": policy.digest(EDITS)}
        edits = {**EDITS, "app.py": "def value(): return 2\n"}
        with self.assertRaisesRegex(ValueError, "exact tested candidate"):
            reviewer.review(self.db, run_id, grants, "", {}, handoff, SOURCE, edits, receipt,
                            impact_review={"inventory": {"candidate": policy.digest(edits)}, "sources": SOURCE})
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
                         ["gpt-6.1-terra", "gpt-6.1-terra"])
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "review"], ["failed", "passed"])
        self.assertEqual([s["step"] for s in steps].count("sandbox"), 1)

    def test_passed_sandbox_with_a_hidden_defect_never_reaches_publication(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def reply(schema, data):
            if schema == "Candidate":
                # The original checks exercise only value() and miss the optional input.
                answer = respond(schema, data)
                return {**answer, "edits": {**EDITS, "app.py": "def value(quantity=1): return 1\n"}}
            if schema == "Verdict":
                self.assertEqual(data["source"]["app.py"], SOURCE["app.py"])
                self.assertEqual(data["receipt"]["candidate"], policy.digest(data["edits"]))
                self.assertTrue(data["receipt"]["passed"])
                self.assertEqual(data["handoff"]["checks"], self.trace_spec["acceptance"])
                return {"findings": [{"path": "app.py", "line": 1,
                                      "defect": "New quantity argument is silently ignored."}]}
            return respond(schema, data)

        self.trace_spec = self.db.execute("SELECT spec FROM planner_runs").fetchone()["spec"]
        self.response = reply
        with self.assertRaisesRegex(ValueError, "repeated_candidate"):
            self.build(checksum)
        stages = [s for s in self.trace()["steps"] if s["step"] in ("sandbox", "review_static", "review")
                  and s["status"] != "stopped"]
        self.assertEqual([(s["step"], s["status"]) for s in stages[-3:]],
                         [("sandbox", "passed"), ("review_static", "passed"), ("review", "blocked")])
        self.assertEqual(stages[-1]["details"]["findings"][0]["path"], "app.py")
        self.assertEqual(self.repo.writes, [])

    def test_unreachable_assertion_blocks_even_a_green_sandbox(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                tests = EDITS["test_app.py"].replace("self.assertEqual(value(), 1)", "return\n        self.assertEqual(value(), 1)")
                return {**answer, "edits": {**EDITS, "test_app.py": tests}}
            return answer

        self.response = reply
        with self.assertRaisesRegex(ValueError, "No authenticated line-scoped review correction"):
            self.build(checksum)
        stages = [s for s in self.trace()["steps"] if s["step"] in ("sandbox", "review_static")
                  and s["status"] != "stopped"]
        self.assertEqual((stages[-2]["status"], stages[-1]["reason"]), ("passed", "test_integrity"))
        self.assertIn("test_value", stages[-1]["details"]["findings"][0]["defect"])
        self.assertNotIn("Verdict", [schema for schema, _ in self.calls])
        self.assertEqual(self.repo.writes, [])

    def test_reviewer_cannot_cite_unapproved_files_or_nonexistent_lines(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        for path, line in (("protected.py", 1), ("app.py", 1000)):
            with self.subTest(path=path, line=line):
                def reply(schema, data):
                    if schema == "Verdict":
                        return {"findings": [{"path": path, "line": line, "defect": "Unverifiable finding"}]}
                    return respond(schema, data)

                self.response = reply
                with self.assertRaisesRegex(ValueError, "outside this candidate"):
                    self.build(checksum)
                self.assertEqual(self.repo.writes, [])
        self.assertEqual([schema for schema, _ in self.calls].count("Candidate"), 1)

    def test_invalid_location_is_corrected_on_the_same_candidate(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        calls = []

        def reply(schema, data):
            if schema != "Verdict":
                return respond(schema, data)
            calls.append(data)
            if len(calls) == 1:
                return {"findings": [{"path": "app.py", "line": 1000, "defect": "PRIVATE_SYNTHETIC_REVIEW",
                                      "check_id": "A1", "issue": "incorrect_result"}]}
            self.assertEqual(data["correction"]["invalid_indices"], [0])
            self.assertNotIn("PRIVATE_SYNTHETIC_REVIEW", str(data["correction"]))
            return {"findings": [{"path": "app.py", "line": 1, "defect": "Incorrect default value.",
                                  "check_id": "A1", "issue": "incorrect_result"}]}

        self.response = reply
        with self.assertRaisesRegex(ValueError, "repeated_candidate"):
            self.build(checksum)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["edits"], calls[1]["edits"])
        self.assertEqual(calls[1]["line_limits"]["app.py"], 1)
        self.assertEqual([s["reason"] for s in self.trace()["steps"] if s["step"] == "review"],
                         ["invalid_review_location", "changes_required"])
        self.assertEqual(self.repo.writes, [])

    def test_second_invalid_verdict_exhausts_retry(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        self.response = lambda schema, data: {"findings": None} if schema == "Verdict" else respond(schema, data)
        with self.assertRaises(ValueError):
            self.build(checksum)
        reviews = [s for s in self.trace()["steps"] if s["step"] == "review"]
        self.assertEqual([r["status"] for r in reviews], ["failed", "failed"])
        self.assertEqual([r["attempt"] for r in reviews], [1, 2])
        self.assertEqual(self.repo.writes, [])


class AdversarialAssertions(unittest.TestCase):
    def inspect(self, body):
        path = "test_app.py"
        handoff = {"checks": [{"test_file": path, "test_case": "test_value"}]}
        return reviewer.inspect_tests({path: ""}, {path: body}, handoff)

    def test_rejects_noop_assertions_and_shadowed_methods(self):
        for body in ("assert True", "self.assertEqual(1, 1)", "self.assertEqual(value(), value())",
                     "try:\n        return\n        self.assertEqual(value(), 1)\n    finally: pass",
                     "try: pass\n    except ValueError: self.assertEqual(value(), 1)",
                     "if False: self.assertEqual(value(), 1)", "def hidden(): self.assertEqual(value(), 1)",
                     "return\n    self.assertEqual(value(), 1)", "other.assertEqual(value(), 1)"):
            with self.subTest(body=body):
                self.assertTrue(self.inspect("def test_value(self):\n    " + body))
        self.assertTrue(self.inspect("def test_value(self): self.assertEqual(value(), 1)\n" * 2))
        self.assertTrue(self.inspect("def test_something_else(self): self.assertEqual(value(), 1)"))

    def test_legitimate_parameterized_and_exception_checks_pass(self):
        for body in ("for item in items:\n        self.assertEqual(value(item), 1)",
                     "with self.assertRaises(ValueError):\n        value(None)",
                     "assert value() == 1", "with self.subTest(x=1):\n        self.assertEqual(value(), 1)"):
            with self.subTest(body=body):
                self.assertEqual(self.inspect("def test_value(self):\n    " + body), [])
