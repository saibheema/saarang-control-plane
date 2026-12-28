import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .build import Build, Candidate
from .workflow_fixture import WorkflowFixture
from . import router, spec, developer, images, policy, trace


class Builder(unittest.TestCase):
    def setUp(self):
        self.builder = Build.__new__(Build)
        self.builder.run_id = "run"
        self.builder.paths = {"left.py", "right.py", "test.py", "protected.py"}
        self.builder.test = "protected.py"
        self.builder.probe = None
        self.builder.protected = {"protected.py"}
        self.builder.metrics = []
        self.builder.spec = {"task_order": ["A", "B"], "commit": "a"*40}
        self.builder.execution = {"developer_image": {"version": 1}}
        self.task = {"task": "A", "depends_on": [], "read_paths": ["left.py", "test.py"],
                     "write_paths": ["left.py"], "base_commit": self.builder.spec["commit"],
                     "developer_image": self.builder.execution["developer_image"],
                     "max_attempts": 2, "checks": [{"test_file": "test.py", "test_case": "test_a"}]}
        self.second = {**self.task, "task": "B", "write_paths": ["right.py"],
                       "read_paths": ["right.py", "test.py"]}
        self.builder.waves = [{"handoffs": [self.task, self.second]}]

    def test_parallel_writes_require_disjoint_access(self):
        self.builder.validate_schedule()
        self.second["read_paths"].append("left.py")
        with self.assertRaises(PermissionError):
            self.builder.validate_schedule()
        self.second["depends_on"] = ["A"]
        self.builder.waves = [{"handoffs": [self.task]}, {"handoffs": [self.second]}]
        self.builder.validate_schedule()

    def test_protected_file_cannot_be_written(self):
        self.task["read_paths"].append("protected.py")
        self.task["write_paths"].append("protected.py")
        with self.assertRaises(PermissionError):
            self.builder.validate_schedule()

    def test_model_output_is_only_file_text(self):
        units = [{"test_file": "test.py", "test_case": "test_extra"}]
        for output in ({"edits": {}, "unit_tests": units}, {"edits": {"left.py": 1}, "unit_tests": units},
                       {"edits": {"left.py": "text"}, "unit_tests": units, "run": "cmd"},
                       {"edits": {"left.py": "text"}}):
            with self.assertRaises(ValueError):
                Candidate.model_validate(output)

    def test_router_escalation_and_limits(self):
        context = {"security": False, "complex": False, "api": True}
        source = {"left.py": "text"}
        self.assertEqual(router.choose({}, context, self.task, source, 1)["tier"], "standard")
        self.assertEqual(router.choose({}, context, self.task, source, 2)["reasons"], ["retry"])
        self.assertEqual(router.choose({}, {**context, "security": True}, self.task, source, 1)["tier"], "advanced")
        self.assertEqual(router.choose({"max_bytes": 2}, context, self.task, source, 1)["reasons"], ["source_size"])
        with self.assertRaises(ValueError):
            router.validate({"max_files": True})

    def test_unit_tests_must_be_distinct(self):
        edits = {"test.py": "updated"}
        self.task["write_paths"].append("test.py")
        Build.validate_units(self.task, [{"test_file": "test.py", "test_case": "test_extra"}], edits)
        with self.assertRaises(ValueError):
            Build.validate_units(self.task, self.task["checks"], edits)

    def test_metric_threshold_and_missing_measurement(self):
        target = spec.Metric(name="errors", unit="count", operator="<=", target=0)
        grants = {"grants": {"dev_test": {"kind": "tool", "enabled": True, "version": 1,
                  "settings": {"test_file": "protected.py", "metric_file": "probe.py"}}},
                  "images": {"developer": {"image": "sha256:"+"a"*64}}}
        with patch.object(developer, "sandbox") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"errors": 1}'
            self.assertFalse(developer.measure(grants, {"probe.py": ""}, [target])[0]["passed"])
            run.return_value.stdout = '{}'
            with self.assertRaises(ValueError):
                developer.measure(grants, {"probe.py": ""}, [target])

    def test_failed_wave_does_not_release_edits(self):
        self.builder.grants = {}
        self.builder.quality = {"tester": {}}
        self.builder.instructions = {"tester": ("skill", {})}
        self.builder.db = unittest.mock.Mock()
        self.builder.db.execute.return_value.fetchall.return_value = []
        self.builder.trace = unittest.mock.MagicMock()
        self.builder.check = unittest.mock.Mock()
        self.builder.spec["commit"] = "b"*40
        state = {"wave": 0, "files": {}, "edits": {"left.py": "new"}, "receipts": []}
        with patch("planner.tester.verify", return_value={"passed": False, "candidate": "digest", "checks": 0}):
            with self.assertRaisesRegex(ValueError, "blocked"):
                self.builder.integrate(state)
        self.assertEqual(self.builder.db.execute.call_count, 1)

    def test_developer_loop_exit_conditions(self):
        db = unittest.mock.MagicMock()
        db.execute.return_value.fetchone.return_value = {"id": 1}
        audit = trace.Trace(db, "run")
        handoff = {"task": "T", "developer": "dev-1", "base_commit": "a"*40, "max_attempts": 2}
        edits = {"api.py": "edit"}
        failed = {"status": "failed", "candidate": policy.digest(edits)}
        with patch.object(developer, "_verify_candidate") as sandbox:
            for history, reason in [([failed], "repeated_candidate"), ([failed, failed], "attempt_limit"),
                                    ([{"status": "passed", "candidate": "old"}], "already_passed")]:
                db.execute.return_value.fetchall.return_value = history
                result = developer.verify_candidate({}, handoff, {}, edits, trace=audit)
                self.assertEqual(result["reason"], reason)
            sandbox.assert_not_called()

    def test_malformed_or_untrusted_sandbox_report_is_never_forwarded(self):
        for payload in (
            {"exit_code": 1, "failures": [{"kind": "assertion", "message": "PRIVATE"}]},
            {"exit_code": 1, "failures": [{"kind": "PRIVATE"}]},
            {"exit_code": 1, "failures": [{"kind": "assertion", "index": 3}]},
            {"exit_code": 1, "failures": [{"kind": "assertion"}] * 5},
            {"exit_code": 0, "failures": [{"kind": "assertion"}]},
        ):
            result = subprocess.CompletedProcess([], 1, "SAARANG_FAILURE " + json.dumps(payload), "PRIVATE")
            with self.subTest(payload=payload):
                self.assertEqual(developer.failure_report(result, 1),
                                 {"exit_code": 1, "failures": [{"kind": "invalid_report"}]})
        result = subprocess.CompletedProcess([], 137, "SAARANG_CHECKS_PASSED", "PRIVATE")
        self.assertEqual(developer.failure_report(result, 1),
                         {"exit_code": 137, "failures": [{"kind": "process_exit"}]})

    def test_retry_rejects_cross_run_task_attempt_and_candidate_evidence(self):
        db = unittest.mock.MagicMock()
        audit = trace.Trace(db, "run")
        candidate = "a" * 64
        report = {"exit_code": 1, "failures": [{"kind": "assertion", "index": 0}]}
        expected = {"run_id": "run", "task_id": "T1", "attempt": 1, "candidate": candidate,
                    "output_digest": "b" * 64, "diagnostic": report}
        row = {"status": "failed", "attempt": 1, "details": {**expected,
               "diagnostic_digest": policy.digest(expected)}}
        db.execute.return_value.fetchone.return_value = row
        self.assertEqual(developer.retry_diagnostic(audit, "T1", candidate, 1), expected)
        for run, task, attempt, digest in (("other", "T1", 1, candidate), ("run", "T2", 1, candidate),
                                           ("run", "T1", 2, candidate), ("run", "T1", 1, "c"*64)):
            row["attempt"] = attempt
            with self.subTest(run=run, task=task, attempt=attempt, digest=digest), self.assertRaises(PermissionError):
                developer.retry_diagnostic(trace.Trace(db, run), task, digest, 1)
        row["details"]["diagnostic"] = {"exit_code": 1, "failures": [{"kind": "exception"}]}
        with self.assertRaises(PermissionError):
            developer.retry_diagnostic(audit, "T1", candidate, 1)

    def test_developer_scope(self):
        grants = {"grants": {name: {"kind": "tool", "enabled": True, "version": 1, "settings": {}}
                             for name in ("dev_read", "dev_write", "dev_test")}}
        grants["grants"]["dev_test"]["settings"] = {"image": "sha256:"+"a"*64, "test_file": "test_api.py"}
        binding = {"scope": "repo", "version": 2, "image": "sha256:"+"b"*64}
        grants["scopes"] = ["repo", "project", "division", "org"]
        grants["images"] = {"developer": binding, "git": None}
        handoff = {"read_paths": ["api.py", "test_api.py"], "write_paths": ["api.py"],
                   "developer_image": binding, "task": "T1", "developer": "dev-1", "base_commit": "c"*40}
        with patch.object(developer.subprocess, "run") as run:
            for name in ("other.py", "test_api.py"):
                with self.assertRaises(PermissionError):
                    developer.verify_candidate(grants, handoff, {"api.py": "", "test_api.py": ""}, {name: "x"})
            grants["grants"]["dev_write"]["enabled"] = False
            with self.assertRaises(PermissionError):
                developer.verify_candidate(grants, handoff, {"api.py": "", "test_api.py": ""}, {"api.py": "x"})
            run.assert_not_called()

    def test_repository_image_pinned_separately_from_git_and_test_profile(self):
        git = {"scope": "org", "level": "org", "version": 1, "image": "sha256:" + "a"*64}
        repo = {"scope": "repo", "level": "repo", "version": 2, "image": "sha256:" + "b"*64}
        db = unittest.mock.Mock()
        scopes = ["repo", "project", "division", "org"]
        db.execute.return_value.fetchall.return_value = [git, repo]
        selected = images.resolve(db, scopes)
        self.assertEqual(db.execute.call_args.args[1], (["repo", "org"],))
        self.assertEqual(selected["developer"]["image"], repo["image"])
        self.assertEqual(selected["git"]["image"], git["image"])
        grants = {"scopes": scopes, "images": selected,
                  "grants": {name: {"kind": "tool", "enabled": True, "version": 1, "settings": {}}
                             for name in ("dev_read", "dev_write", "dev_test")}}
        grants["grants"]["dev_test"]["settings"] = {"image": git["image"], "test_file": "test_api.py"}
        handoff = {"read_paths": ["api.py", "test_api.py"], "write_paths": ["api.py"],
                   "developer_image": selected["developer"], "task": "T1", "developer": "dev-1",
                   "base_commit": "c"*40}
        args = (grants, handoff, {"api.py": "", "test_api.py": ""}, {"api.py": "x"})
        with patch.object(developer.subprocess, "run") as run:
            run.return_value = unittest.mock.Mock(returncode=0, stdout="", stderr="")
            receipt = developer.verify_candidate(*args)
            self.assertEqual(receipt["developer_image"], selected["developer"])
            self.assertIn(repo["image"], run.call_args.args[0])
            self.assertNotIn(git["image"], run.call_args.args[0])
            grants["images"] = {**selected, "developer": {**selected["developer"], "version": 3}}
            with self.assertRaises(PermissionError):
                developer.verify_candidate(*args)
            db.execute.return_value.fetchall.return_value = [git]
            grants["images"] = images.resolve(db, scopes)
            with self.assertRaises(PermissionError):
                developer.verify_candidate(*args)
            self.assertEqual(run.call_count, 1)

    def test_default_models_and_escalation(self):
        task = {"checks": [], "write_paths": ["app.py"]}
        ctx = {"security": False, "complex": False}
        self.assertEqual(router.choose({}, ctx, task, {}, 1)["model"], "gpt-6-luna")
        self.assertEqual(router.choose({}, ctx, task, {}, 2)["model"], "gpt-reserve")
        self.assertEqual(router.choose({"advanced": "custom"}, {**ctx, "security": True}, task, {}, 1)["model"],
                         "custom")



class DeveloperIntegration(WorkflowFixture):
    def test_malformed_candidate_exhausts_budget_without_a_review(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        self.response = lambda schema, data: {} if schema == "Candidate" else respond(schema, data)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.build(checksum)
        self.assertEqual([name for schema, name in self.calls if schema == "Candidate"],
                         ["gpt-6-luna", "gpt-reserve"])
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "implement"], ["failed", "failed"])
        self.assertFalse(any(s["step"] in ("review", "sandbox", "publish") for s in steps))
        self.assertEqual(self.repo.writes, [])

    def test_developer_rejects_edits_outside_approved_paths(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def candidate(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                return {**answer, "edits": {**answer["edits"], "protected.py": "pass"}}
            return answer

        self.response = candidate
        with self.assertRaises(PermissionError):
            self.build(checksum)
        self.assertEqual(self.trace()["steps"][-1]["status"], "blocked")
        self.assertEqual(self.repo.writes, [])

    def test_failed_test_then_correction_keeps_only_the_verified_candidate(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        calls = []

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                calls.append(data["failed_candidate"])
                if len(calls) == 1:
                    return {**answer, "edits": {**answer["edits"], "app.py": "def value(): return 2\n"}}
            return answer

        self.response = reply
        result = self.build(checksum)
        self.assertIsNone(calls[0])
        self.assertIn("assigned tests failed", calls[1]["issue"])
        failure = calls[1]["diagnostic"]
        step = next(s for s in self.trace()["steps"] if s["step"] == "sandbox")
        self.assertEqual(failure["run_id"], self.trace()["run_id"])
        self.assertEqual((failure["task_id"], failure["attempt"]), ("T1", 1))
        self.assertEqual(failure["candidate"], step["details"]["candidate"])
        self.assertEqual(failure["output_digest"], step["details"]["output_digest"])
        self.assertEqual(failure["diagnostic"], step["details"]["diagnostic"])
        self.assertEqual(failure["diagnostic"]["exit_code"], 1)
        self.assertEqual(failure["diagnostic"]["failures"][0]["kind"], "assertion")
        self.assertEqual(failure["diagnostic"]["failures"][0]["index"], 0)
        self.assertEqual(failure["diagnostic"]["failures"][0]["line"], 7)
        self.assertEqual(policy.digest(failure), step["details"]["diagnostic_digest"])
        self.assertNotIn("edits", calls[1])
        self.assertEqual(result["edits"]["app.py"], "def value(): return 1\n")
        self.assertEqual([s["status"] for s in self.trace()["steps"] if s["step"] == "sandbox"],
                         ["failed", "passed"])
        self.assertEqual(len(self.repo.writes), 4)

    def test_failure_details_are_sanitized_and_bound_to_the_attempt(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        attempts = []
        marker = "SYNTHETIC_PRIVATE_DO_NOT_FORWARD"

        def reply(schema, data):
            answer = respond(schema, data)
            if schema != "Candidate":
                return answer
            attempts.append(data["failed_candidate"])
            if len(attempts) == 1:
                source = answer["edits"]["test_app.py"].replace(
                    "self.assertEqual(value(), 1)", f"self.assertEqual(value(), 2, '{marker}')")
                return {**answer, "edits": {**answer["edits"], "test_app.py": source}}
            return answer

        self.response = reply
        result = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(result["status"], "verified")
        self.assertNotIn(marker, json.dumps([attempts, self.trace(), result]))
        self.assertEqual(attempts[1]["diagnostic"]["diagnostic"]["failures"][0]["kind"], "assertion")
        self.assertEqual(self.repo.writes, [])

    def test_sandbox_categorizes_configuration_and_process_failures(self):
        plan = self.plan()
        task = plan["spec"]["execution"]["waves"][0]["handoffs"][0]
        grants = policy.resolve(self.db, "repo", "owner/project", agent="developer")
        source = {"app.py": "def value(): return 0", "test_app.py": "", "protected.py": ""}
        task = {**task, "task_checks_only": True, "read_paths": sorted(source)}
        for code, category in [
            ("import nonexistent_synthetic_module", "import"),
            ("raise FileNotFoundError('PRIVATE')", "missing_file"),
            ("raise subprocess.CalledProcessError(23, 'PRIVATE')", "subprocess"),
            ("raise TimeoutError('PRIVATE')", "timeout"),
            ("raise RuntimeError('PRIVATE')", "exception"),
            ("self.assertEqual(2, 1, 'PRIVATE')", "assertion"),
        ]:
            with self.subTest(category=category):
                test = ("import unittest, subprocess\nclass Case(unittest.TestCase):\n"
                        "    def test_value(self):\n        " + code + "\n")
                receipt = developer.verify_candidate(grants, task, source, {"test_app.py": test})
                self.assertFalse(receipt["passed"])
                self.assertEqual(receipt["acceptance_ids"], [])
                self.assertNotIn("PRIVATE", json.dumps(receipt))
                failure = receipt["diagnostic"]["failures"][0]
                self.assertEqual((failure["kind"], failure["index"], failure["line"]), (category, 0, 4))
                if category == "subprocess":
                    self.assertEqual(failure["subprocess_exit"], 23)

    def test_attempt_limit_keeps_all_failures_and_blocks_downstream(self):
        self.request.write_text(json.dumps({"kind": "feature", "customer_facing": False}))
        respond = self.response
        attempts = []

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "NativeDraft":
                draft = json.loads(json.dumps(answer))
                draft["tasks"][0]["checks"].extend(["A2", "A3", "A4", "A5"])
                for number in range(2, 6):
                    draft["acceptance"].append({**draft["acceptance"][0], "id": f"A{number}",
                                                "test_case": f"test_extra_{number}"})
                return draft
            if schema == "Candidate":
                attempts.append(data["failed_candidate"])
                return {**answer, "edits": {**answer["edits"], "app.py": f"def value(): return {len(attempts)+1}\n"}}
            return answer

        self.response = reply
        plan = self.plan()
        self.assertEqual(plan["spec"]["execution"]["waves"][0]["handoffs"][0]["max_attempts"], 3)
        self.approve(plan["hash"])
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        steps = self.trace()["steps"]
        failed = [s for s in steps if s["step"] == "sandbox"]
        self.assertEqual([s["status"] for s in failed], ["failed"] * 3)
        self.assertEqual([a["diagnostic"]["attempt"] for a in attempts[1:]], [1, 2])
        self.assertEqual(len({s["details"]["candidate"] for s in failed}), 3)
        self.assertFalse(any(s["step"] in ("review", "test_wave", "publish") for s in steps))
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_waves").fetchone()["n"], 0)

    def test_changed_repository_head_after_approval_fails_before_developer(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.repo.base = "f"*40
        with self.assertRaisesRegex(PermissionError, "Repository changed"):
            self.build(checksum)
        self.assertNotIn("Candidate", [name for name, _ in self.calls])
        self.assertEqual(self.repo.writes, [])

    def test_repeated_bad_candidate_stops_retry_without_review(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                return {**answer, "edits": {**answer["edits"], "app.py": "def value(): return -1\n"}}
            return answer

        self.response = reply
        with self.assertRaisesRegex(ValueError, "repeated_candidate"):
            self.build(checksum)
        self.assertEqual([s["status"] for s in self.trace()["steps"] if s["step"] == "sandbox"],
                         ["failed", "stopped"])
        self.assertNotIn("Verdict", [name for name, _ in self.calls])
        self.assertEqual(self.repo.writes, [])


class MergePreview(unittest.TestCase):
    def test_real_git_merge_preview_for_independent_edits_and_conflicts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

        git("init", "-q")
        git("config", "user.name", "Synthetic")
        git("config", "user.email", "synthetic@example.invalid")
        git("config", "commit.gpgSign", "false")
        (root / "app.py").write_text("value = 0\n")
        (root / "other.py").write_text("label = 'base'\n")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (root / "app.py").write_text("value = 1\n")
        git("commit", "-qam", "main")
        main = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        (root / "other.py").write_text("label = 'candidate'\n")
        git("commit", "-qam", "independent")
        independent = git("rev-parse", "HEAD")
        (root / "app.py").write_text("value = 2\n")
        git("commit", "-qam", "conflict")
        conflicting = git("rev-parse", "HEAD")
        refs = git("show-ref")
        self.assertEqual(developer.merge_preview(root, base, main, independent)["status"], "needs_integration_tests")
        result = developer.merge_preview(root, base, main, conflicting)
        self.assertEqual(result["status"], "conflict")
        self.assertIn("app.py", result["conflicts"])
        self.assertEqual(git("show-ref"), refs)
        self.assertEqual(git("status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "merge base"):
            developer.merge_preview(root, main, main, conflicting)
