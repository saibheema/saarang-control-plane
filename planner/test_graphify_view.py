"""Closed projection unit checks and opt-in native loopback/browser fixtures."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import developer, graphify_observer as observer, graphify_startup as startup, graphify_view as view, policy
from . import checklist, images, tester, trace, versions
from .__main__ import bootstrap, enable_agents
from .tester import AcceptanceCase
from .workflow_fixture import isolated_database


class ProjectionTests(unittest.TestCase):
    def test_closed_artifact_and_actual_symbol_location(self):
        job = {"id": "story:fixture", "revision": 1, "repository": "owner/project"}
        src = {"feature.py": "def check():\n    return True\n"}
        graph = {"commit": "a"*40, "nodes": [
            {"id":"feature_check","source_file":"feature.py","source_location":"L1","label":"private canary"},
            {"id":"outside","source_file":"unapproved.py"}],
            "edges":[{"source":"feature_check","target":"outside","method":"private canary"}]}
        pin = {"commit":graph["commit"],"graph_digest":policy.digest(graph),
               "sources":{path:policy.digest(text) for path,text in src.items()}}
        sealed=view.seal_graphify_metadata("repo",job,"b"*64,graph,src,pin)
        public=view.project_graphify_artifact(sealed)
        self.assertEqual(public,{"availability":"available","nodes":[
            {"id":"feature_check","file":"feature.py","location":"L1","symbol":"check"},{"id":"outside"}],
            "edges":[{"source":"feature_check","target":"outside"}]})
        self.assertNotIn("private canary",repr(sealed))
        self.assertIsNone(view.seal_graphify_metadata("repo",job,"b"*64,graph,src,{**pin,"commit":"c"*40}))

    def test_scoped_bridged_assertions_do_not_default_to_success(self):
        files={observer.TASK_TEST:Path(observer.TASK_TEST).read_text(encoding="utf-8")}
        path=observer.TASK_TEST
        name="test_dependency_graph_unauthorized_metadata"
        check={"id":"A05","test_file":path,"test_case":name}
        self.assertIn("self.assertTrue(observations)",files[path])
        fixture=observer.contract(check)
        self.assertFalse(fixture["expected"]["available"])
        with self.assertRaises(PermissionError):
            observer.contract({**check,"test_file":"tests/foreign.py"})


    def test_observation_worker_preserves_explicit_and_legacy_lookups(self):
        def module(payload):
            with patch.dict(sys.modules):
                exec(developer.OBSERVATION_BRIDGE, {"data":{"host_observations":payload}, "json":json, "sys":sys})
                return sys.modules["saarang_observations"]

        cases = {"A01":[{"plan":True}], "N02":[{"plan":False}]}
        aliases = {"A01":[{"retained":True}], "C26":[{"retained":False}]}
        bridge = module({"version":1, "checks":cases, "assertions":aliases})
        self.assertEqual(bridge.cases_for("A01"), cases["A01"])
        self.assertEqual(bridge.assertions_for("A01"), aliases["A01"])
        self.assertEqual(bridge.cases_for("C26"), aliases["C26"])
        with self.assertRaises(ValueError):
            bridge.assertions_for("N02")
        self.assertEqual(module(cases).cases_for("A01"), cases["A01"])


@unittest.skipUnless(os.getenv("SAARANG_TEST_NATIVE_GRAPHIFY") == "1",
                     "Requires both exact cached fixture images; native browser/startup not run")
class NativeGraphify(unittest.TestCase):
    def setUp(self):
        origin=subprocess.check_output(["git","remote","get-url","origin"],text=True).strip()
        self.assertEqual(origin,"https://github.com/saibheema/saarang-control-plane.git")
        self.repo="saibheema/saarang-control-plane"
        self.commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip()
        self.image={"image":view.PINNED_IMAGE,"scope":"repo","version":1}
        self.grants={"paths":sorted(view.PROFILE_PATHS),"scopes":["repo","project","division","org"],
                     "images":{"developer":self.image},
                     "grants":{"qa_read":{"enabled":True,"version":1,"kind":"tool","settings":{}},
                               "qa_test":{"enabled":True,"version":2,"kind":"tool",
                                          "settings":{"test_file":"tests/test_store.py","browser":view.PROFILE}}}}
        self.binding=view.profile_binding("local","repo",self.repo,self.grants)
        self.spec={"source":"local","request":{"repository":self.repo},"commit":self.commit,
                   "execution":{"graphify_reader":self.binding}}
        self.files={p:Path(p).read_text(encoding="utf-8") for p in view.ASSETS|{"saarang/store.py"}}

    def test_real_startup_timeline_browser_and_superseded_revision(self):
        identity={"candidate":policy.digest(self.files),"commit":self.commit,"diagnostic":True}
        for focused, control in ((False,startup.CONTROL),(True,startup.FOCUSED)):
            observed=startup.observe(self.grants,self.files,self.spec,identity,focused=focused)
            self.assertEqual(observed["observed"],control["expected"])

    def approved_fixture(self, db, grants, groups):
        """Seed only synthetic approval and reviewed design in a disposable schema."""
        run = uuid4().hex + uuid4().hex
        job = {"id": "story:" + uuid4().hex, "revision": 1, "repository": self.repo}
        tasks = [
            {"task":f"T{number}", "developer":"tester", "read_paths":grants["paths"],
             "checks":checks, "base_commit":self.commit, "task_checks_only":True}
            for number, checks in enumerate(groups, 1)
        ]
        checks = [check for task in tasks for check in task["checks"]]
        execution = {"waves":[{"handoffs":[task]} for task in tasks],
                     "graphify_reader":view.profile_binding("local","repo",self.repo,grants)}
        execution["checklist"] = checklist.seal(run,job["revision"],execution,checks)
        spec = {"source":"local","request":job,"commit":self.commit,"execution":execution,"acceptance":checks}
        plan = policy.digest(spec)
        db.execute("""INSERT INTO planner_runs
                   (id,scope,request_id,revision,policy_hash,route,spec,spec_hash,approved_by)
                   VALUES (%s,'repo',%s,%s,%s,'{}',%s,%s,'synthetic fixture authority')""",
                   (run, job["id"], job["revision"], policy.digest(grants), Jsonb(spec), plan))
        tr = trace.Trace(db,run)
        with tr.step("approve"):
            pass
        for task in tasks:
            self.review_fixture_cases(db,run,task,plan)
        return run,tasks

    def review_fixture_cases(self, db, run, task, plan):
        cases = [AcceptanceCase.model_validate({**observer.contract(check), "name":"native_" + check["id"].lower(),
                  "defect":"The installed fixture behavior is incorrect.","wrong_output":None}).model_dump()
                 for check in task["checks"]]
        author = {"cases":cases}
        suite = tester.acceptance_digest(run, plan, task, author, ordered=False)
        mark = checklist.mark(checklist.load(db,run,task),cases,suite)
        tr = trace.Trace(db,run)
        with tr.step("handoff", task_id=task["task"]) as step:
            step.finish("scheduled","fixture_task_assigned")
        for stage, schema, reply in (
            ("test_plan","AcceptancePlan",author),
            ("test_plan_review","AcceptanceReview",
             {"status":"pass","checks":[c["id"] for c in task["checks"]],"findings":[]}),
        ):
            with tr.step(stage,task_id=task["task"],spec_hash=plan,handoff_digest=policy.digest(task),
                         suite_digest=suite,reply_digest=policy.digest(reply),checklist=mark,
                         rejected_controls=[case["name"] for case in cases]) as step:
                step.turn = {"schema":schema,"reply":reply}

    @unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires an authorized disposable PostgreSQL fixture")
    def test_original_and_spatial_waves_from_persisted_native_acceptance(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = isolated_database(self,root)
        bootstrap(db,SimpleNamespace(repository=self.repo,scopes=("org","division","project","repo"),
                                     paths=self.grants["paths"],research=False))
        enable_agents(db,"org")
        images.register(db,"repo",self.image["image"])
        versions.publish(db,"qa_test","tool",settings={"test_file":"tests/test_store.py","browser":view.PROFILE})
        db.execute("INSERT INTO agent_grants VALUES ('repo','tester','qa_test',true)")
        grants = policy.resolve(db,"repo",self.repo,agent="tester")
        mapping = json.loads((observer.ROOT/"assertion_cases.json").read_text(encoding="utf-8"))
        # Reorder real plan IDs within both waves: these collide with
        # retained aliases for different observers, not with each other.
        ordered_ids = list(mapping)
        reordered = {"A01":"A05", "A05":"A01", "C26":"C27", "C27":"C26"}
        checks = [{"id":reordered.get(alias,alias), "test_file":observer.TASK_TEST, "test_case":mapping[alias]}
                  for alias in ordered_ids]
        files = {**self.files,observer.TASK_TEST:Path(observer.TASK_TEST).read_text(encoding="utf-8")}
        candidate = policy.digest(files)
        run,tasks = self.approved_fixture(db,grants,[checks[:25],checks[25:]])
        receipts = [tester.run_acceptance(db,run,grants,task,files,candidate,"qa") for task in tasks]
        for receipt in receipts:
            self.assertTrue(receipt["passed"],receipt["failures"])
        transport = json.loads(json.dumps(receipts))
        foreign_run,(foreign_task,) = self.approved_fixture(db,grants,[checks[:1]])
        foreign_receipt = tester.run_acceptance(db,foreign_run,grants,foreign_task,files,candidate,"qa")
        self.assertTrue(foreign_receipt["passed"],foreign_receipt["failures"])

        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"],row_factory=dict_row) as reopened:
            reopened.execute("SET TRANSACTION READ ONLY")
            for task,receipt in zip(tasks,transport,strict=True):
                suite = tester.acceptance_snapshot(reopened,run,task,view.PROFILE)
                audited = tester.acceptance_evidence(reopened,run,task,suite,candidate,"qa",receipt["step_id"],"passed")
                self.assertEqual(audited,receipt["results"])
                event = trace.finished_evidence(reopened,run,receipt["step_id"],"test_acceptance",task["task"],"tester")
                self.assertEqual(event["payload"]["results_digest"],receipt["results_digest"])
            self.assertTrue(any(row.get("startup") for receipt in transport for row in receipt["results"]))
            observations = tester.graphify_bridge(reopened,run,tasks,transport,files,"qa")
            self.assertEqual(set(observations["checks"]), set(mapping))
            self.assertEqual(set(observations["assertions"]), set(mapping))
            for alias, check in zip(ordered_ids, checks, strict=True):
                self.assertEqual(observations["assertions"][alias], observations["checks"][check["id"]])
            self.assertNotEqual(observations["checks"]["A01"], observations["assertions"]["A01"])
            first = transport[0]
            for name,value,staged,gate in (
                ("missing wave", transport[:1], files, "qa"),
                ("missing event", [{**first,"step_id":-1},transport[1]], files, "qa"),
                ("foreign persisted event", [{**first,"step_id":foreign_receipt["step_id"]},transport[1]], files, "qa"),
                ("stale staged bytes", transport, {**files,"saarang/ui/app.js":files["saarang/ui/app.js"]+"\n"}, "qa"),
                ("wrong gate", transport, files, "developer"),
                ("edited receipt digest", [{**first,"results_digest":"a"*64},transport[1]], files, "qa"),
                ("edited observation", [{**first,"results":[]},transport[1]], files, "qa"),
            ):
                with self.subTest(name=name), self.assertRaises(PermissionError):
                    tester.graphify_bridge(reopened,run,tasks,value,staged,gate)

        task = {**tasks[0],"checks":checks}
        tests=files[observer.TASK_TEST]
        selected=set(mapping.values())
        units=[{"test_file":observer.TASK_TEST,"test_case":node.name}
               for node in ast.walk(ast.parse(tests)) if isinstance(node,ast.FunctionDef)
               and node.name.startswith("test_") and node.name not in selected]
        result=developer.run_suite(grants,{**task,"unit_tests":units},
            {observer.TASK_TEST:tests},{}, "tests/test_store.py", (), observations=observations)
        self.assertTrue(result["passed"],result.get("diagnostic"))
        for missing in (None, {}):
            denied=developer.run_suite(grants,task,{observer.TASK_TEST:tests},{},
                                       "tests/test_store.py", (), observations=missing)
            self.assertFalse(denied["passed"])
