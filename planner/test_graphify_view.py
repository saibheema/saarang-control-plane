"""Closed projection unit checks and opt-in native loopback/browser fixtures."""

import ast
import json
import os
from pathlib import Path
import subprocess
import unittest

from . import developer, graphify_observer as observer, graphify_startup as startup, graphify_view as view, policy
from .tester import AcceptanceCase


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

    def test_all_original_cases_from_native_observations_then_original_assertions(self):
        mapping=json.loads((observer.ROOT/"assertion_cases.json").read_text(encoding="utf-8"))
        checks=[{"id":key,"test_file":observer.TASK_TEST,"test_case":name} for key,name in mapping.items()]
        task={"task":"isolated-graphify-assertions","developer":"tester","read_paths":self.grants["paths"],
              "checks":checks,"base_commit":self.commit,"task_checks_only":True}
        def probe(check):
            case=AcceptanceCase.model_validate({**observer.contract(check),"name":"native_probe",
                "defect":"The installed fixture behavior is incorrect.","wrong_output":None})
            actual=observer.observe(self.grants,task,self.files,check,case,self.binding)
            self.assertEqual(actual,case.expected,check["test_case"])
            return check["id"],[actual]
        # Each case owns a fresh browser sandbox. Run serially so host
        # resource contention cannot masquerade as a product timeout.
        observations = dict(probe(check) for check in checks)
        tests=Path(observer.TASK_TEST).read_text(encoding="utf-8")
        selected=set(mapping.values())
        units=[{"test_file":observer.TASK_TEST,"test_case":node.name}
               for node in ast.walk(ast.parse(tests)) if isinstance(node,ast.FunctionDef)
               and node.name.startswith("test_") and node.name not in selected]
        result=developer.run_suite(self.grants,{**task,"unit_tests":units},
            {observer.TASK_TEST:tests},{}, "tests/test_store.py", (), observations=observations)
        self.assertTrue(result["passed"],result.get("diagnostic"))
        for missing in (None, {}):
            denied=developer.run_suite(self.grants,task,{observer.TASK_TEST:tests},{},
                                       "tests/test_store.py", (), observations=missing)
            self.assertFalse(denied["passed"])
