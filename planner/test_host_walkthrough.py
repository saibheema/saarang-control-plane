"""Disposable host evidence fixtures; no operator or model claims become receipts."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import host_walkthrough as host, graphify_view, images, policy, test_graphify_view, test_local_operator
from . import trace, versions
from .build import Build
from saarang import server as desktop
from .__main__ import bootstrap, enable_agents, intake
from .workflow_fixture import isolated_database


@unittest.skipUnless(os.getenv("SAARANG_TEST_NATIVE_GRAPHIFY") == "1" and os.getenv("SAARANG_PLANNER_DB"),
                     "Requires the pinned disposable Graphify browser profile")
class FiniteGraphify(unittest.TestCase):
    def test_actual_browser_receipt_reopen_and_exact_denials(self):
        fixture = test_graphify_view.NativeGraphify()
        fixture.setUp()
        db = isolated_database(self, Path(self.enterContext(TemporaryDirectory())))
        bootstrap(db, SimpleNamespace(repository=fixture.repo, scopes=("org","division","project","repo"),
                                      paths=fixture.grants["paths"], research=False))
        enable_agents(db, "org")
        images.register(db, "repo", fixture.image["image"])
        versions.publish(db, "qa_test", "tool", settings={"test_file":"tests/test_store.py","browser":graphify_view.PROFILE})
        db.execute("INSERT INTO agent_grants VALUES ('repo','tester','qa_test',true)")
        grants = policy.resolve(db,"repo",fixture.repo,agent="tester")
        # Trusted staged-browser fixture starts at the post-QA receipt boundary. It
        # does not claim to have run the ordinary Builder or a Dashboard walkthrough.
        before = graphify_view.profile_binding("local", "repo", fixture.repo, grants)
        required = {"id":host.GRAPHIFY_ID,"procedure":[host.GRAPHIFY_PROCEDURE],"covers":["R1"],
                    "from_checks":["A16"],"original_checks":[host.graphify_original("A16",["R1"])]}
        spec = {"request":{"id":"story:"+str(uuid4()),"revision":1,"repository":fixture.repo},
                "commit":fixture.commit,"source":"local","required_host_acceptance":[required],
                "execution":{"waves":[{}],"host_walkthroughs":host.pins([required]), "graphify_reader":before,
                             "quality_policy_hashes":{"tester":policy.digest(grants)}}}
        run = uuid4().hex + uuid4().hex
        db.execute("""INSERT INTO planner_runs
          (id,scope,request_id,revision,policy_hash,route,spec,spec_hash,approved_by)
          VALUES (%s,'repo',%s,1,%s,'{}',%s,%s,'synthetic fixture authority')""",
                   (run,spec["request"]["id"],policy.digest(grants),Jsonb(spec),policy.digest(spec)))
        staged = {**fixture.files, "saarang/ui/app.js":fixture.files["saarang/ui/app.js"]+"\n"}
        edits = {"saarang/ui/app.js":staged["saarang/ui/app.js"]}
        candidate, snapshot = policy.digest(edits), policy.digest(staged)
        qa = [{"candidate":snapshot,"passed":True,"security":{"passed":True}}]
        db.execute("INSERT INTO build_waves (run_id,wave,edits,digest,receipts) VALUES (%s,1,%s,%s,%s)",
                   (run, Jsonb(edits), candidate, Jsonb(qa)))
        with trace.Trace(db,run).step("integrate",wave=1,receipts_digest=policy.digest(qa)):
            pass

        with self.assertRaisesRegex(PermissionError,"not verified"):
            host.require(db,run,spec,candidate,snapshot)

        def observe():
            with psycopg.connect(os.environ["SAARANG_PLANNER_DB"],autocommit=True,row_factory=dict_row) as worker:
                return host.observe(worker,run,spec,candidate,staged)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(observe),pool.submit(observe))]
        self.assertEqual(first,second)
        receipt, = first
        self.assertEqual(receipt["status"],"PASS")
        self.assertIsNone(receipt["episode"],"This contract cannot attest an operator pause episode")
        self.assertEqual(db.execute("SELECT count(*) AS n FROM run_log WHERE run_id=%s AND event=%s",
                                    (run,host.STEP)).fetchone()["n"],1)
        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"],row_factory=dict_row) as reader:
            reader.execute("SET TRANSACTION READ ONLY")
            host.require(reader,run,spec,candidate,snapshot)
            wrong_plan = {**spec,"commit":"0"*40}
            for r,p,c,s in ((run,wrong_plan,candidate,snapshot),("0"*64,spec,candidate,snapshot),
                            (run,spec,"0"*64,snapshot),(run,spec,candidate,"0"*64)):
                with self.assertRaises(PermissionError):
                    host.require(reader,r,p,c,s)
        # A modified receipt body cannot be accepted by the independent role-event reader.
        db.execute("""UPDATE planner_steps SET details=jsonb_set(details,'{host_receipt,status}','"FAIL"')
                      WHERE run_id=%s AND id=%s""",(run,receipt["step"]))
        with self.assertRaisesRegex(PermissionError,"Changed or mismatched"):
            host.require(db,run,spec,candidate,snapshot)
        db.execute("INSERT INTO planner_runs (id,scope,request_id,revision,policy_hash,route) VALUES (%s,'repo',%s,2,%s,'{}')",
                   (uuid4().hex+uuid4().hex,spec["request"]["id"],policy.digest(grants)))
        with self.assertRaisesRegex(PermissionError,"stale"):
            host.require(db,run,spec,candidate,snapshot)


class Verdict(unittest.TestCase):
    def test_actual_negative_is_failure_but_missing_or_claimed_only_is_not_a_pass(self):
        binding = {"fixture":"unit-negative"}
        observed = dict(host.graphify_startup.CONTROL["expected"])
        observed["session_usable"] = False
        witnessed = host.graphify_startup.startup_evidence.receipt(host.graphify_startup.CONTROL,binding,observed)
        self.assertEqual(host.verdict(witnessed,binding),"FAIL")
        for bad in ({}, {**witnessed,"identity":{"foreign":True}}, {**witnessed,"observed":{"session_usable":True}}):
            with self.assertRaises(PermissionError):
                host.verdict(bad,binding)
        self.assertEqual(host.pending(binding,"no enrolled fixture")["status"],"NOT TESTED")
        self.assertIsNone(host.contract({"id":"H01","procedure":[host.GRAPHIFY_PROCEDURE]}))
        self.assertIsNone(host.contract({"id":host.GRAPHIFY_ID,"procedure":["Trust a claimed pass."]}))
        wrong = {"id":host.GRAPHIFY_ID,"procedure":[host.GRAPHIFY_PROCEDURE],"covers":["R1"],
                 "from_checks":["A16"],"original_checks":[host.graphify_original("A16",["R1"])]}
        self.assertIsNotNone(host.contract(wrong))
        wrong["original_checks"][0]["expect"] = "A different host obligation must pass"
        self.assertIsNone(host.contract(wrong))


@unittest.skipUnless(os.getenv("SAARANG_TEST_NATIVE_OPERATOR_BROWSER") == "1",
                     "Opt-in to the existing loopback desktop/browser fixture")
class ActualOperatorBrowser(test_local_operator.LocalOperator):
    def test_browser_controls_real_worker_and_restart(self):
        initial = self.plan()
        prior_run = self.trace()["run_id"]
        older_identity = {**self.identity, "run":prior_run}
        self.store.file(self.store.story_task(self.fixture_job["title"],self.fixture_job["description"]),
                        self.fixture_job["id"].split(":",1)[1], revision=2, source="story")
        self.identity["revision"] = 2
        self.fixture_job = intake(self.journal,self.job)
        plan = self.plan()
        self.approve(plan["hash"])
        self.identity["run"] = self.trace()["run_id"]
        self.binding.write_text(json.dumps({**self.identity, "plan":plan["hash"]}))
        self.cli("plan","repo",self.other,self.request,"--db",self.journal)
        other_run = self.cli("trace","repo",self.other,"--db",self.journal)["run_id"]

        def controls():
            return self.db.execute("""SELECT run_id,phase,episode FROM local_operator_events
                                      WHERE run_id=ANY(%s) ORDER BY id""",([prior_run,other_run],)).fetchall()

        def protected_records():
            return self.db.execute("""SELECT run_id,id,digest FROM agent_events WHERE run_id=ANY(%s)
                                      ORDER BY id""",([prior_run,other_run],)).fetchall()

        prior_rows = protected_records()
        self.assertEqual(controls(),[])
        self.assertNotEqual(initial["hash"],plan["hash"])
        entered, unblock = threading.Event(), threading.Event()
        save = Build.checkpoint

        def hold_checkpoint(build,*args):
            save(build,*args)
            if not entered.is_set():
                self.hold(entered,unblock)

        staging = Path(self.enterContext(TemporaryDirectory()))
        ui = staging/"ui"
        ui.mkdir()
        for name in ("index.html","app.js","app.css"):
            committed = (Path(desktop.__file__).parent/"ui"/name).read_bytes()
            # A harmless staging canary proves the browser loads this candidate's bytes.
            (ui/name).write_bytes(committed + (b"<!-- staged-fixture-canary -->" if name=="index.html" else b""))
        staged_digest = hashlib.sha256((ui/"index.html").read_bytes()).hexdigest()
        self.enterContext(patch.object(desktop,"__file__",str(staging/"server.py")))

        observer = Path(__file__).with_name("fixtures")/"host_walkthrough"/"operator-browser.cjs"
        with subprocess.Popen(["node",str(observer)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,text=True) as browser:
            self.addCleanup(browser.kill)

            def drive(action, **data):
                browser.stdin.write(json.dumps({"action":action, **data})+"\n")
                browser.stdin.flush()
                if not select.select([browser.stdout],[],[],12)[0]:
                    self.fail("Browser fixture timed out")
                return json.loads(browser.stdout.readline())

            def open_app(server):
                observed = drive("open",address=server.origin+"/#"+server.token)
                self.assertTrue(observed["snapshot"])
                self.assertEqual(observed["document"],staged_digest)

            identity = self.identity
            foreign = {**identity, "job":self.other}
            other = intake(self.journal,self.other)
            with patch.object(Build,"checkpoint",hold_checkpoint), self.desktop() as server:
                try:
                    open_app(server)
                    self.assertTrue(entered.wait(12))
                    self.assertEqual(drive("pause",identity=identity,episode=4)["http"],409)
                    self.assertEqual(drive("pause",identity=identity,episode=0,unauthorized=True)["http"],403)
                    self.assertEqual(drive("pause",identity=foreign,episode=0)["http"],403)
                    self.assertEqual(drive("resume",identity=older_identity,episode=0)["http"],403)
                    self.assertEqual(drive("pause",identity=identity,episode=0)["body"]["status"],"requested")
                    self.assertTrue(drive("status",identity=identity)["body"]["durable_paused"])
                finally:
                    unblock.set()
                self.wait_status(server,"paused")
                self.assertEqual(drive("status",identity=identity)["body"]["status"],"paused")
            prior = self.inputs()
            with self.desktop() as server:
                open_app(server)
                self.assertEqual(drive("status",identity=identity)["body"]["status"],"paused")
                replies = drive("duplicate-resume",identity=identity,episode=0)
                self.assertEqual([reply["http"] for reply in replies],[200,200])
                self.assertEqual(sorted(reply["body"]["changed"] for reply in replies),[False,True])
                self.wait_status(server,"finished")
                self.assertEqual(drive("status",identity=identity)["body"]["episode"],1)
            browser.stdin.close()
            self.assertEqual(browser.wait(timeout=10),0)

        def rows():
            return self.db.execute("""SELECT episode,phase,checkpoint FROM local_operator_events
                                   WHERE run_id=%s AND mode='build' ORDER BY id""",(identity["run"],)).fetchall()
        actual = rows()
        self.assertEqual([(r["episode"],r["phase"]) for r in actual],
                         [(0,"running"),(0,"requested"),(0,"paused"),(0,"resume_requested"),(1,"running"),(1,"finished")])
        self.assertTrue(actual[2]["checkpoint"])
        self.assertEqual(actual[2]["checkpoint"],actual[3]["checkpoint"])
        self.assertEqual(self.inputs()[:len(prior)],prior)
        for name in ("implement","sandbox","restore","review","test_wave"):
            self.assertEqual(sum(r["step"]==name for r in self.inputs()),1,name)
        self.assertEqual(intake(self.journal,self.other),other)
        self.assertEqual(controls(),[])
        self.assertEqual(protected_records(),prior_rows)
