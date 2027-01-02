import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from saarang import project
from .build import (Build, Candidate, UnitManifestError, model_rejections, apply_edits, preserve_baseline, limit_issues,
                    check_review_budget,
                    EditError, discover_units, edit_record, browser_failure)
from .workflow_fixture import SOURCE, WorkflowFixture
from . import router, spec, developer, images, policy, tester, trace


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

    def test_issue_limit_counts_unsuccessful_corrections_per_issue(self):
        from unittest.mock import Mock
        recorded = Mock(run_id="run")
        recorded.db.execute.return_value.fetchone.side_effect = [{"n": 0}, {"n": 1}, {"n": 0}, {"n": 2}]
        task = dict(self.task, issue_retries=2)
        for key in ("method:A06", "method:A06", "method:A09"):
            limit_issues(recorded, task, trace.Step(), [key])
        with self.assertRaisesRegex(RuntimeError, "method:A06"):
            limit_issues(recorded, task, trace.Step(), ["method:A06"])
        self.assertEqual(recorded.db.execute.call_args.args[1], ("run", "A", "method:A06", "method:A06"))
        with self.assertRaises(ValueError):
            router.validate({"issue_retries": 3})

    def test_repeated_review_stops_before_a_fourth_proposal(self):
        from unittest.mock import Mock
        recorded = Mock(run_id="run")
        check = dict(self.task["checks"][0], id="A09", when="Run discovery", expect="Preserve Python tests")
        task = dict(self.task, checks=[check], issue_retries=2)
        finding = dict(check_id="A09", issue="regression", path="test.py", line=146)
        rows = [{"findings": [finding, dict(finding, line=147)]},
                {"findings": [dict(finding, line=148)]}]
        recorded.db.execute.return_value = rows
        check_review_budget(recorded, task, trace.Step())
        rows.append({"findings": [dict(finding, issue="missing_test")]})
        check_review_budget(recorded, task, trace.Step())
        rows.append({"findings": [dict(finding, line=149)]})
        step = trace.Step()
        with self.assertRaisesRegex(RuntimeError, "A09 regression"):
            check_review_budget(recorded, task, step)
        self.assertEqual((step.reason, step.details["failed_corrections"]), ("issue_limit", 2))

    def test_browser_timeout_without_node_stage_preserves_candidate(self):
        self.assertTrue(browser_failure({"failures": [{"index": 4, "kind": "timeout"}]}))
        self.assertFalse(browser_failure({"failures": [{"index": 9, "kind": "exception"}]}))

    def test_protected_file_cannot_be_written(self):
        self.task["read_paths"].append("protected.py")
        self.task["write_paths"].append("protected.py")
        with self.assertRaises(PermissionError):
            self.builder.validate_schedule()

    def test_anchored_edits_preserve_unrelated_contents_and_reject_whole_file_strings(self):
        source = {"app.js": "function home() { return 1; }\nfunction detail() { return 2; }\n",
                  "test.py": "def test_old(): assert value() == 1\n"}
        task = {**self.task, "write_paths": list(source)}
        unit = {"test_file": "test.py", "test_case": "test_extra"}
        data = {"edits": {"app.js": [{"before": "return 2;", "after": "return 3;"}],
                          "test.py": [{"before": "== 1\n", "after": "== 1\ndef test_extra(): assert value() > 0\n"}]}}
        edits = apply_edits(task, source, Candidate.model_validate(data))
        preserve_baseline(task, source, edits)
        self.assertIn("function home() { return 1; }", edits["app.js"])
        self.assertIn("function detail() { return 3; }", edits["app.js"])
        self.assertTrue(edits["test.py"].startswith(source["test.py"]))
        with self.assertRaises(ValidationError):
            Candidate.model_validate({**data, "edits": {"app.js": "function detail() {}"}})
        with self.assertRaises(ValidationError):
            Candidate.model_validate({**data, "source_digest": "a"*64})
        with self.assertRaises(ValidationError):
            Candidate.model_validate({**data, "unit_tests": [unit]})
        with self.assertRaises(PermissionError):
            apply_edits(task, source, Candidate.model_validate({"edits": {"other.py": [
                {"before": "old", "after": "new"}]}}))
        for path, text, code in [("app.js","function detail() {}","removed_interface"),
                                 ("test.py","def test_extra(): pass","baseline_test_changed")]:
            with self.assertRaises(EditError) as error:
                preserve_baseline(task,source,{path:text})
            self.assertEqual(error.exception.rejection.code,code)
        preserve_baseline({**task,"approved_removals":{"app.js":["home"]}},source,{"app.js":"function detail() {}"})

    def test_anchors_reject_scope_ambiguity_and_overlap_without_partial_application(self):
        source = {"app.py": "first middle last middle"}
        task = {"write_paths": ["app.py"]}
        data = {}
        for entries, reason in [
            ([{"before":"middle","after":"other"}],"ambiguous_anchor"),
            ([{"before":"not here","after":"other"}],"missing_anchor"),
            ([{"before":"first middle","after":"other"},{"before":"first","after":"next"}],"overlapping_anchors"),
        ]:
            with self.subTest(reason=reason), self.assertRaises(EditError) as raised:
                apply_edits(task, source, Candidate.model_validate({**data,"edits":{"app.py":entries}}))
            self.assertEqual(raised.exception.rejection.code,reason)
            self.assertEqual(source["app.py"],"first middle last middle")

    def test_host_metadata_is_deterministic_and_bound_to_source_and_edits(self):
        source = {"b.py": "HEAD\nbody\n", "a.py": "before", "read_only": "unchanged"}
        task = {"write_paths": ["b.py", "a.py"]}
        edits = {"b.py": [{"before": "body", "after": "PRIVATE_NEW"}],
                 "a.py": [{"before": "before", "after": "new"}]}

        def derive(files, changes):
            reply = Candidate.model_validate({"edits": changes})
            return edit_record(task, files, reply, apply_edits(task, files, reply))

        record = derive(source, edits)
        self.assertEqual(record, derive(dict(reversed(source.items())), dict(reversed(edits.items()))))
        self.assertEqual(record["source_digest"], policy.digest(source))
        self.assertEqual(record["candidate"], policy.digest({"b.py": "HEAD\nPRIVATE_NEW\n", "a.py": "new"}))
        self.assertEqual(record["patch_digest"], policy.digest({"edits": edits}))
        self.assertEqual((record["count"], record["truncated"]), (2, False))
        self.assertEqual(record["anchors"][1], {"path_index": 0, "anchor_index": 0, "offset": 5,
                         "length": 4, "replacement_length": 11, "before_digest": policy.digest("body"),
                         "after_digest": policy.digest("PRIVATE_NEW")})
        self.assertNotIn("PRIVATE", json.dumps(record))
        changed = derive({**source, "read_only": "updated"}, edits)
        self.assertNotEqual(changed["source_digest"], record["source_digest"])
        self.assertEqual(changed["candidate"], record["candidate"])
        edits["b.py"][0]["after"] = "different"
        changed = derive(source, edits)
        self.assertNotEqual(changed["patch_digest"], record["patch_digest"])
        self.assertNotEqual(changed["candidate"], record["candidate"])

    def test_original_portable_methods_and_ui_entry_points_survive(self):
        ui, test = "saarang/ui/app.js", "tests/test_portable.py"
        source = {path: Path(path).read_text() for path in (ui, test)}
        task = {"write_paths": [ui, test], "checks": [{"test_file": test, "test_case": "test_a"}]}
        self.assertIn("def test_demo_cli_audit(self):", source[test])
        preserve_baseline(task, source, {test: source[test]+"\n# added\n", ui: source[ui]+"\n// added\n"})
        mutations = [(test, source[test].replace("class Portable(", "class Other(")),
                           (test, source[test].replace("test_demo_cli_audit", "other")),
                           (test, source[test].replace("self.assertTrue", "self.assertFalse", 1)),
                           (ui, source[ui].replace("function detail()", "function unused()"))]
        with_export = "def test_export_preserves_postgres_microsecond_order"
        if with_export in source[test]:
            mutations.append((test, source[test].replace(with_export, "def renamed")))
        for path, text in mutations:
            with self.subTest(path=path), self.assertRaises(EditError):
                preserve_baseline(task, source, {path: text})

    def test_python_syntax_diagnostics_identify_the_line_without_source_text(self):
        task = {**self.task, "write_paths": ["test.py"]}
        source = {"test.py": "class Case:\n    pass\n"}
        for broken, kind in [("    value = 'PRIVATE", "string"), ("    value = (1", "unclosed"),
                             ("    def test_x(self):\n    pass", "indentation")]:
            with self.subTest(kind=kind), self.assertRaises(EditError) as raised:
                preserve_baseline(task, source, {"test.py": source["test.py"] + broken})
            record = raised.exception.rejection
            self.assertEqual(record.syntax_kind, kind)
            self.assertGreaterEqual(record.line, 3)
            self.assertGreaterEqual(record.column, 1)
            self.assertNotIn("PRIVATE", record.model_dump_json())

    def test_model_output_is_only_file_text(self):
        for output in ({"edits": {}}, {"edits": {"left.py": 1}}, {"edits": {"left.py": "text"}},
                       {"edits": {"left.py": [{"before": "x", "after": "y"}]}, "run": "cmd"},
                       {"edits": {"left.py": [{"before": "x", "after": "y"}]}, "unit_tests": []}):
            with self.assertRaises(ValueError):
                Candidate.model_validate(output)

    def test_manifest_reasons_are_specific_and_do_not_echo_untrusted_fields(self):
        task = {**self.task, "write_paths": ["left.py", "test.py"]}
        unit = {"test_file": "test.py", "test_case": "test_extra"}
        source = {"test.py": "def test_old(): pass\n"}
        edits = {"test.py": "def test_extra(): pass\n"}
        for manifest, changed, code in [
            ([], edits, "empty"),
            ([unit, unit], edits, "duplicate_unit"),
            (task["checks"], edits, "acceptance_overlap"),
            ([{**unit, "test_file": "PRIVATE.py"}], edits, "unit_file_outside_assignment"),
            ([unit], {"left.py": "changed"}, "unit_file_not_edited"),
            ([{**unit, "test_case": "test_old"}], edits, "existing_unit"),
            ([unit], {"test.py": "pass"}, "unit_not_defined"),
            ([unit], {"test.py": edits["test.py"] * 2}, "duplicate_definition"),
            ([unit], {"test.py": "def incomplete("}, "invalid_test_syntax"),
        ]:
            with self.subTest(code=code), self.assertRaises(UnitManifestError) as raised:
                Build.validate_units(task, manifest, changed, source)
            self.assertEqual(raised.exception.rejection.code, code)
            self.assertNotIn("PRIVATE", raised.exception.rejection.model_dump_json())
        Build.validate_units(task, [unit], edits, source)

    def test_schema_errors_are_bounded_and_never_copy_model_values(self):
        for data, field, code in [
            ({}, "edits", "missing"),
            ({"edits": {}}, "edits", "empty"),
            ({"edits": {"test.py": [{"before": "PRIVATE"}]}}, "edits", "missing"),
            ({"edits": {"test.py": [{"before": "PRIVATE", "after": 5}]}}, "edits", "wrong_type"),
            ({"edits": {"PRIVATE": [{}] * 20}}, "edits", "missing"),
        ]:
            with self.subTest(field=field, code=code), self.assertRaises(ValidationError) as raised:
                Candidate.model_validate(data)
            failures = model_rejections(raised.exception)
            self.assertEqual((failures[0].field, failures[0].code), (field, code))
            self.assertLessEqual(len(failures), 4)
            self.assertNotIn("PRIVATE", str(failures))

    def test_derived_manifest_preserves_inventory_and_rejects_missing_or_duplicate_methods(self):
        source = {"test.py": "class Tests:\n    def test_old(self): pass\n"}
        task = {**self.task, "write_paths": ["test.py"]}
        acceptance = "    def test_a(self): assert value() == 1\n"
        unit = "    def test_new(self): assert value() > 0\n"
        combined = source["test.py"] + acceptance + unit
        self.assertEqual(discover_units(task, source, {"test.py": combined}),
                         [{"test_file": "test.py", "test_case": "test_new"}])
        for text, code in [(source["test.py"]+unit, "missing_acceptance"),
                           (combined+acceptance, "duplicate_acceptance"),
                           (source["test.py"]+acceptance, "missing_unit"),
                           (combined+unit, "duplicate_definition"),
                           (combined+"def test_top(): pass\n", "invalid_test_definition"),
                           (combined.replace("def test_a", "async def test_a"), "invalid_test_definition")]:
            with self.subTest(code=code), self.assertRaises(EditError) as raised:
                discover_units(task, source, {"test.py": text})
            self.assertEqual(raised.exception.rejection.code, code)

    def test_cli_parser_distinguishes_incomplete_duplicate_and_missing_responses(self):
        for text, code in [('{"edits":', "incomplete_json"), ('{"edits": {}, "edits": {}}', "duplicate_fields"),
                           ("PRIVATE", "invalid_json"), (None, "missing_message")]:
            events = [{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 2}}]
            if text is not None:
                events.insert(0, {"item": {"type": "agent_message", "text": text}})
            result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)))
            with self.subTest(code=code), patch.object(project, "run", return_value=result), \
                    patch.object(project.shutil, "which", return_value="codex"), \
                    self.assertRaises(project.InvalidModelOutput) as raised:
                project.model("synthetic", lambda: True, None)
            report = model_rejections(raised.exception)[0]
            self.assertEqual((report.category, report.code), ("response", code))
            self.assertNotIn("PRIVATE", report.model_dump_json())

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

    def test_review_delta_allows_enclosing_function_and_blocks_unrelated_function(self):
        from planner import build as build_mod

        prior_code = (
            "def keep_me():\n"
            "    return 1\n\n"
            "def fix_me(x):\n"
            "    if x > 0:\n"
            "        return x\n"
            "    return 0\n"
        )
        handoff = {**self.task, "write_paths": ["app.py"], "checks": [{"id": "A1", "test_file": "test.py", "test_case": "test_a"}]}
        source = {"app.py": prior_code, "test.py": "def test_a(): pass\n"}
        prior = dict(source)
        feedback = {"review_locations": [("app.py", 5)], "findings": [{"check_id": "A1", "path": "app.py", "line": 5}]}
        merged = build_mod.review_delta(
            handoff,
            source,
            prior,
            build_mod.Candidate(edits={"app.py": [{"before": "    if x > 0:\n        return x\n    return 0",
                                                   "after": "    if x > 0:\n        return x + 1\n    return -1"}]}),
            feedback,
        )
        self.assertIn("return -1", merged.edits["app.py"][0].after)
        with self.assertRaisesRegex(PermissionError, "unflagged source line"):
            build_mod.review_delta(
                handoff,
                source,
                prior,
                build_mod.Candidate(edits={"app.py": [
                    {"before": "    return 1", "after": "    return 99"},
                    {"before": "    if x > 0:\n        return x\n    return 0",
                     "after": "    if x > 0:\n        return x + 1\n    return -1"},
                ]}),
                feedback,
            )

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
        with self.assertRaisesRegex(PermissionError, "Incomplete task evidence"):
            self.builder.integrate(state)
        self.assertEqual(self.builder.db.execute.call_count, 1)
        self.builder.db.reset_mock()
        with patch.object(self.builder, "verify_tasks"), \
                patch.object(self.builder, "run_impact_regression"), \
                patch("planner.tester.verify", return_value={"passed": False, "candidate": "digest", "checks": 0}):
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
        self.assertEqual(router.choose({}, ctx, task, {}, 1)["model"], "gpt-6.1-terra")
        self.assertEqual(router.choose({}, ctx, task, {}, 2)["model"], "gpt-6.1-terra")
        self.assertEqual(router.choose({"advanced": "custom"}, {**ctx, "security": True}, task, {}, 1)["model"],
                         "custom")



class DeveloperIntegration(WorkflowFixture):
    def verify_contract(self, count, budget, expected_attempts):
        """Run one task through the real CLI, with deterministic model fixtures and no publication."""
        respond = self.response
        attempts = []

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "NativeDraft":
                draft = json.loads(json.dumps(answer))
                task = draft["tasks"][0]
                for i in range(2, count + 1):
                    case = {**draft["acceptance"][0], "id": f"A{i}", "test_case": f"test_boundary_{i}"}
                    task["checks"].append(case["id"])
                    draft["acceptance"].append(case)
                return draft
            if schema != "Candidate":
                return answer
            attempts.append(data["failed_candidate"])
            self.assertEqual(set(data["source"]), set(data["handoff"]["read_paths"]))
            self.assertEqual([node["source_file"] for node in data["evidence"]], ["app.py"])
            contract = data["output_contract"]
            self.assertEqual(len(contract["acceptance_methods"]), count)
            self.assertEqual(contract["required_test_files"], ["test_app.py"])
            self.assertEqual(set(contract["allowed_paths"]), {"test_app.py", "app.py"})
            if len(attempts) == 1 and count > 1:
                tests = answer["edits"]["test_app.py"].split("    def test_type")[0]
                if count > 1:
                    tests += "".join(f"    def test_boundary_{i}(self):\n        self.assertEqual(value() + {i}, {i+1})\n"
                                     for i in range(2, count + 1))
                return {**answer, "edits": {**answer["edits"], "test_app.py": tests}}
            if len(attempts) == 2 and count > 4:
                return {}
            methods = "".join(f"    def test_boundary_{i}(self):\n        self.assertEqual(value() + {i}, {i+1})\n"
                              for i in range(2, count + 1))
            return {**answer, "edits": {**answer["edits"], "test_app.py": answer["edits"]["test_app.py"] + methods}}

        self.response = reply
        plan = self.plan()
        handoff = plan["spec"]["execution"]["waves"][0]["handoffs"][0]
        self.assertEqual(len(handoff["checks"]), count)
        self.assertEqual(handoff["max_attempts"], budget)
        self.approve(plan["hash"])
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(len(attempts), expected_attempts)
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["reviews"][0]["passed"])
        self.assertEqual(result["verification"][0]["acceptance_ids"], [f"A{i}" for i in range(1, count + 1)])
        self.assertEqual(result["verification"][0]["unit_count"], 1)
        self.assertEqual(self.repo.writes, [])
        steps = self.trace()["steps"]
        stages = [s for s in steps if s["step"] == "implement"]
        self.assertEqual(len(stages), expected_attempts)
        mapping = stages[-1]["details"]["check_map"]
        self.assertEqual(stages[-1]["details"]["changed_paths"], ["app.py", "test_app.py"])
        self.assertEqual([item["check_id"] for item in mapping], [c["id"] for c in handoff["checks"]])
        for item, check in zip(mapping, handoff["checks"]):
            self.assertEqual(item["requirements"], check["covers"])
            self.assertEqual(item["method"], check["test_case"])
            self.assertEqual(item["fixtures"], ["case_" + check["id"].lower()])
        self.assertEqual(len([s for s in steps if s["step"] == "sandbox"]), 1)
        self.assertNotIn("PRIVATE", json.dumps([attempts, steps]))
        for index in range(1, expected_attempts):
            self.assertEqual(attempts[index]["validation"], stages[index - 1]["details"]["validation"])
        if count > 1:
            self.assertEqual(attempts[1]["validation"][0]["code"], "missing_unit")
        if count > 4:
            self.assertEqual(attempts[2]["validation"][0]["code"], "missing")

    def test_small_contract_keeps_valid_candidate(self):
        self.verify_contract(1, 2, 1)

    def test_medium_contract_recovers_from_missing_unit(self):
        self.verify_contract(3, 2, 2)

    def test_large_contract_recovers_without_dropping_checks(self):
        self.verify_contract(9, 3, 3)

    def test_transport_failure_does_not_become_an_invalid_candidate_or_trigger_retry(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        def fail_developer(*args, **options):
            if json.loads(options["payload"].splitlines()[-1])["schema"]["title"] == "Candidate":
                raise project.PlanningError("PRIVATE")
            return self.codex(*args, **options)

        with patch.object(project, "run", side_effect=fail_developer):
            with self.assertRaises(project.PlanningError):
                self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        steps = self.trace()["steps"]
        attempts = [s for s in steps if s["step"] == "implement"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["details"]["validation"][0]["category"], "transport")
        self.assertNotIn("PRIVATE", json.dumps(steps))
        self.assertFalse(any(s["step"] in ("review", "sandbox", "publish") for s in steps))

    def test_malformed_candidate_exhausts_budget_without_a_review(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        self.response = lambda schema, data: {} if schema == "Candidate" else respond(schema, data)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.build(checksum)
        self.assertEqual([name for schema, name in self.calls if schema == "Candidate"],
                         ["gpt-6.1-terra", "gpt-6.1-terra"])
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
        self.assertFalse(any(s["step"] in ("sandbox", "review", "integrate") for s in self.trace()["steps"]))
        self.assertEqual(self.repo.writes, [])

    def test_developer_cannot_replace_independent_expectations(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def replace_suite(schema, data):
            answer = respond(schema, data)
            if schema == "Candidate":
                self.assertEqual(data["independent_tests"]["cases"][0]["expected"], 1)
                answer["independent_tests"] = {"cases": []}
            return answer

        self.response = replace_suite
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        steps = self.trace()["steps"]
        self.assertEqual([s["details"]["validation"][0]["code"] for s in steps if s["step"] == "implement"],
                         ["extra_field", "extra_field"])
        self.assertFalse(any(s["step"] in ("sandbox", "review", "integrate") for s in steps))

    def test_removing_existing_regression_blocks_before_execution(self):
        original = SOURCE["test_app.py"] + "    def test_existing(self): self.assertIsInstance(value(), int)\n"
        with patch.dict(SOURCE, {"test_app.py": original}):
            checksum = self.plan()["hash"]
            self.approve(checksum)
            with self.assertRaisesRegex(ValueError, "exhausted"):
                self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        steps = self.trace()["steps"]
        self.assertEqual([s["details"]["validation"][0]["code"] for s in steps if s["step"] == "implement"],
                         ["baseline_test_changed", "baseline_test_changed"])
        self.assertFalse(any(s["step"] in ("sandbox", "review", "integrate") for s in steps))

    def test_missing_independent_result_blocks_before_review(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        actual = tester.run_acceptance

        def omit_result(*args, **kwargs):
            receipt = actual(*args, **kwargs)
            receipt["results"] = []
            return receipt

        with patch.object(tester, "run_acceptance", side_effect=omit_result), self.assertRaisesRegex(
                PermissionError, "acceptance receipt"):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertFalse(any(s["step"] in ("review", "integrate", "test_wave") for s in self.trace()["steps"]))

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
            ("raise subprocess.CalledProcessError(23, 'PRIVATE', stderr='SyntaxError: PRIVATE')", "subprocess"),
            ("raise TimeoutError('PRIVATE')", "timeout"),
            ("raise subprocess.TimeoutExpired('node', 25, stderr=b'PRIVATE\\npage_load:52:active\\n')", "timeout"),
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
                    self.assertEqual(failure["subprocess_kind"], "syntax")
                if category == "exception":
                    self.assertEqual(failure["exception_type"], "RuntimeError")
                if "TimeoutExpired" in code:
                    self.assertEqual((failure["browser_stage"], failure["browser_case"], failure["browser_error"]),
                                     ("page_load", 52, "timeout"))
                self.assertEqual(receipt["test_timings"][0]["check_id"], "A1")
                self.assertGreaterEqual(receipt["test_timings"][0]["elapsed_ms"], 0)

    def test_repeated_subtests_leave_room_for_the_next_failed_method(self):
        task = self.plan()["spec"]["execution"]["waves"][0]["handoffs"][0]
        grants = policy.resolve(self.db, "repo", "owner/project", agent="developer")
        source = {"app.py": "", "test_app.py": "", "protected.py": ""}
        checks = [{"test_file": "test_app.py", "test_case": "test_" + key, "id": key}
                  for key in ("A05", "A06")]
        task = {**task, "task_checks_only": True, "read_paths": sorted(source),
                "checks": checks, "issue_retries": 2}
        test = """import unittest
class Case(unittest.TestCase):
    def test_A05(self):
        for case in range(9):
            with self.subTest(case=case):
                self.assertEqual(len(0), 0)
    def test_A06(self):
        self.assertEqual(len(0), 0)
"""
        result = developer.run_suite(grants, task, source, {"test_app.py": test}, "protected.py",
                                     ("dev_read", "dev_write", "dev_test"), incremental=True)
        self.assertFalse(result["passed"])
        failures = result["diagnostic"]["failures"]
        self.assertEqual([(f["index"], f["line"], f["exception_type"]) for f in failures],
                         [(0, 6, "TypeError"), (1, 8, "TypeError")])

    def test_timing_observations_are_bounded_and_resolved_from_the_handoff(self):
        output = b"PRIVATE\nSAARANG_TIMING 0 101\nSAARANG_TIMING 0 999\nSAARANG_TIMING 1 61000\n"
        output += b"SAARANG_TIMING 9999 1\nSAARANG_TIMING 1 233\n"
        self.assertEqual(developer.test_timings(output, [{"id": "A01"}, {}]),
                         [{"index": 0, "elapsed_ms": 101, "check_id": "A01"},
                          {"index": 1, "elapsed_ms": 233}])

    def test_synthetic_privacy_failure_records_only_the_second_assertion_reference(self):
        plan = self.plan()
        task = plan["spec"]["execution"]["waves"][0]["handoffs"][0]
        grants = policy.resolve(self.db, "repo", "owner/project", agent="developer")
        source = {"app.py": "", "test_app.py": "", "protected.py": ""}
        task = {**task, "task_checks_only": True, "read_paths": sorted(source)}
        test = """import unittest
class Case(unittest.TestCase):
    def test_value(self):
        data = {"value": "PRIVATE_SENTINEL"}
        self.assertEqual(len(data), 1)
        self.assertNotIn("PRIVATE_SENTINEL", str(data))
"""
        receipt = developer.verify_candidate(grants, task, source, {"test_app.py": test})
        failure = receipt["diagnostic"]["failures"][0]
        self.assertEqual((failure["index"], failure["line"], failure["assertion_index"]), (0, 6, 1))
        self.assertEqual(failure["assertion_kind"], "excludes")
        self.assertRegex(failure["assertion_digest"], r"^[a-f0-9]{64}$")
        self.assertFalse(receipt["passed"])
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(receipt))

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
                extra = "".join(f"    def test_extra_{i}(self):\n        self.assertEqual(value(), 1)\n"
                                for i in range(2, 6))
                return {**answer, "edits": {**answer["edits"], "app.py": f"def value(): return {len(attempts)+1}\n",
                                            "test_app.py": answer["edits"]["test_app.py"] + extra}}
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
