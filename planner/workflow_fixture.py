"""Shared synthetic repository and disposable PostgreSQL schema for agent tests."""
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from saarang import project
from saarang.store import Store

from . import __main__, developer, tools, policy
from .github_fixture import GitHub

REPO = "owner/project"
SOURCE = {
    "app.py": "def value(): return 0\n",
    "test_app.py": "import unittest\nfrom app import value\n\nclass Tests(unittest.TestCase):\n    pass\n",
    "protected.py": """import unittest
from app import value

class Regression(unittest.TestCase):
    def test_type(self):
        self.assertIs(type(value()), int)
""",
    "probe.py": "from app import value\ndef measure(): return {'errors': int(value() != 1)}\n",
}
EDITS = {
    "app.py": "def value(): return 1\n",
    "test_app.py": SOURCE["test_app.py"] + """    def test_value(self):
        self.assertEqual(value(), 1)

    def test_type(self):
        self.assertIsInstance(value(), int)
""",
}
DRAFT = {
    "goal": "Default to one item", "actors": ["buyer"], "exclusions": [], "questions": [],
    "problem": "An empty cart defaults to zero items.",
    "solution": "Return one as the initial quantity.",
    "decisions": [{"choice": "Change the quantity default only.", "source": "app",
                   "rationale": "The existing function takes no arguments."}],
    "test_boundary": "Verify the integer returned by value().",
    "scenarios": [{"actor": "buyer", "flow": "Open a new cart with no prior selection.",
                   "failure": "The cart starts with no items selected.",
                   "expected": "The default quantity is exactly one.", "checks": ["A1"]}],
    "requirements": [{"id": "R1", "source": "description", "statement": "Default the new cart quantity to one."}],
    "acceptance": [{"id": "A1", "covers": ["R1"], "given": "A cart with no prior selection",
                    "when": "Read the default quantity value", "expect": "The returned quantity equals one",
                    "test_file": "test_app.py", "test_case": "test_value"}],
    "tasks": [{"id": "T1", "action": "Set the new cart quantity to one.", "covers": ["R1"],
               "depends_on": [], "nodes": ["app"], "files": ["app.py", "test_app.py"],
               "steps": ["Change the return value in app.py", "Assert the new default in test_app.py"],
               "deliverable": "A verified default quantity of one.", "checks": ["A1"]}],
}


class Repository(GitHub):
    def __call__(self, path, body=None):
        if "/git/trees/" in path:
            sha = path.split("/")[-1].split("?")[0]
            files = SOURCE if sha == "c"*40 else {**SOURCE, **EDITS}
            tree = []
            for name, content in files.items():
                data = content.encode()
                blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
                tree.append(dict(path=name, type="blob", mode="100644", sha=blob))
            return dict(sha=sha, tree=tree, truncated=False)
        if "/contents/" in path:
            name = path.split("/")[-1].split("?")[0]
            data = SOURCE[name].encode()
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            return dict(path=name, type="file", encoding="base64", sha=blob,
                        size=len(data), content=base64.b64encode(data).decode())
        return super().__call__(path, body)


def isolated_database(case, root):
    """Avoid sharing release catalogs or test data with the operator's workspace."""
    url = os.environ["SAARANG_PLANNER_DB"]
    schema = "test_" + uuid4().hex
    admin = case.enterContext(psycopg.connect(url, autocommit=True))
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    case.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    target = make_conninfo(url, options="-c search_path=" + schema)
    db = case.enterContext(psycopg.connect(target, autocommit=True, row_factory=dict_row))
    case.enterContext(patch.dict(os.environ, SAARANG_PLANNER_DB=target,
                                 SAARANG_ARTIFACT_DIR=str(root / "artifacts")))
    return db


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class WorkflowFixture(unittest.TestCase):
    test_profiles = {tool: {"test_file": "protected.py", "metric_file": "probe.py"}
                     for tool in ("dev_test", "qa_test")}

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = root / "job.sqlite"
        self.request = root / "request.json"
        self.request.write_text(json.dumps({"kind": "feature", "customer_facing": False, "api": True,
                                            "metrics": [{"name": "errors", "unit": "count",
                                                         "operator": "==", "target": 0}]}))
        self.db = isolated_database(self, root)
        self.enterContext(patch.dict(os.environ, SAARANG_REPOSITORY=REPO,
                                     SAARANG_CODING_PROVIDER="codex", SAARANG_PLANNER_MODEL="planner-model",
                                     SAARANG_CODEX_KEY_FILE="", SAARANG_GITHUB_READ_FILE=""))
        self.store = Store(self.journal)
        if os.getenv("SAARANG_TEST_BROWSER") and self._testMethodName == "test_lifecycle":
            self.browser("--intake")
            self.job = self.store.snapshot()["jobs"][0]["id"]
        else:
            self.job = self.store.file_story(str(uuid4()), REPO, "Default cart quantity",
                                             "Return one item for a new cart. Keep the integer type.")
        self.repo = Repository(REPO)
        self.enterContext(patch.object(project, "github_request", lambda path, active, body=None:
                                      self.repo(path, body)))
        self.enterContext(patch.object(project.shutil, "which", return_value="codex"))
        self.enterContext(patch.object(project, "run", self.codex))
        self.calls = []
        self.clarify = self.retry = self.defect = self.unsafe = False
        image = os.getenv("SAARANG_TEST_DEVELOPER_IMAGE", "sha256:" + "1"*64)
        scanner = os.getenv("SAARANG_TEST_SCANNER_IMAGE", "sha256:" + "2"*64)
        if not os.getenv("SAARANG_TEST_DEVELOPER_IMAGE"):
            # Only fixed synthetic files reach this local subprocess.
            self.enterContext(patch.object(developer, "sandbox", self.local_suite))
        if not os.getenv("SAARANG_TEST_SCANNER_IMAGE"):
            self.enterContext(patch.object(tools, "sandbox", self.scan))
        if not os.getenv("SAARANG_TEST_GRAPHIFY_IMAGE"):
            self.enterContext(patch.object(tools, "index", return_value={
                "nodes": [{"id": "app", "source_file": "app.py"}], "edges": []}))
        else:
            os.environ["SAARANG_GRAPHIFY_IMAGE"] = os.environ["SAARANG_TEST_GRAPHIFY_IMAGE"]
        self.cli("init", REPO, "org", "division", "project", "repo", *SOURCE, "--research")
        self.cli("enable-agents", "org")
        self.cli("register-image", "repo", image)
        self.cli("register-tool", "safe_anything", "--settings", json.dumps({"image": scanner, "fail_on": "high"}))
        for role, tool in [("developer", "dev_test"), ("tester", "qa_test")]:
            self.cli("register-tool", tool, "--settings", json.dumps(self.test_profiles[tool]))
            self.db.execute("INSERT INTO agent_grants VALUES ('repo',%s,%s,true)", (role, tool))
        self.db.execute("INSERT INTO agent_grants VALUES ('repo','delivery','github_publish',true)")

    def browser(self, *args):
        subprocess.run(["node", "tests/browser_smoke.cjs", str(self.journal), *args], check=True, timeout=45,
                       env=dict(os.environ, SAARANG_PYTHON=sys.executable))

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["planner", *map(str, args)]), redirect_stdout(output):
            __main__.main()
        return json.loads(output.getvalue()) if output.getvalue().strip() else None

    def plan(self, *args):
        return self.cli("plan", "repo", self.job, self.request, "--db", self.journal, *args)

    def approve(self, checksum):
        return self.cli("approve", "repo", self.job, self.request, checksum, "owner", "--db", self.journal)

    def build(self, checksum):
        return self.cli("build", "repo", self.job, checksum, "--db", self.journal, "--publish")

    def trace(self):
        return self.cli("trace", "repo", self.job, "--db", self.journal)

    def local_suite(self, image, data, runner):
        if "inputs" in data:
            self.assertEqual(data["files"], {"app.py": data["files"]["app.py"]})
        elif data.get("test") or "probe" in data:
            self.assertEqual(data["files"]["protected.py"], SOURCE["protected.py"])
        with tempfile.TemporaryDirectory() as root:
            return subprocess.run([sys.executable, "-I", "-B", "-c", runner], input=json.dumps(data),
                                  cwd=root, text=True, capture_output=True, timeout=10)

    def scan(self, script, *, sources, image):
        findings = [{"path": "app.py", "line": 1, "rule": "fixture", "severity": "high"}] if self.unsafe else []
        return {"files_scanned": len(sources), "findings": findings, "dependency_check": {"status": "skipped"}}

    def codex(self, command, active, timeout, *, payload, **options):
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertIn("read-only", command)
        self.assertIn("--no-subagents", command)
        self.assertNotIn("GH_TOKEN", options["env"])
        request = json.loads(payload.splitlines()[-1])
        schema = request["schema"]["title"]
        self.calls.append((schema, command[command.index("--model")+1]))
        answer = self.response(schema, request["data"])
        if schema == "Verdict" and answer.get("findings") == [] and "impact_evidence" not in answer:
            packet = request["data"]["impact_review"]
            evidence = []
            for path, source in packet["sources"].items():
                lines = source.splitlines()
                line = next(n for n, text in enumerate(lines, 1) if text.strip())
                variants = [{"id": item["id"], "source": (
                                 request["data"]["edits"][path].splitlines()[item["line"] - 1]
                                 if item["source_view"] == "candidate" else lines[item["line"] - 1]),
                             "consumer_path": next(iter(request["data"]["edits"])), "consumer_line": 1,
                             "consumer_source": next(iter(request["data"]["edits"].values())).splitlines()[0],
                             "outcome": "preserved", "observation": "Synthetic reviewer checked the linked consumer."}
                            for item in packet["inventory"]["variants"] if item["path"] == path]
                evidence.append({"path": path, "line": line, "source": lines[line-1],
                                 "outcome": "reviewed", "observation": "Synthetic reviewer verified this fixture.",
                                 "variants": variants})
            answer = {**answer, "impact_evidence": evidence}
        # Convert the fixture's expected file contents to anchored wire edits. The real
        # candidate parser never accepts the legacy full-file response.
        if schema == "Candidate" and "edits" in answer:
            source = request["data"]["source"]
            changes = {}
            scoped = (request["data"].get("failed_candidate") or {}).get("review_step")
            for path, text in answer["edits"].items():
                if scoped and source.get(path) == text:
                    continue
                if path not in source:
                    changes[path] = [{"before": "outside scope", "after": text}]
                    continue
                original = source[path]
                before = original
                after = text
                if text.startswith(original) and original:
                    before = original.splitlines(keepends=True)[-1]
                    if original.count(before) != 1:
                        before = original
                    after = before + text[len(original):]
                changes[path] = [{"before": before, "after": after}]
            if scoped and not changes and answer["edits"]:
                path, text = next(iter(answer["edits"].items()))
                changes[path] = [{"before": text, "after": text}]
            answer = {key: value for key, value in answer.items() if key != "unit_tests"}
            answer["edits"] = changes
        events = [{"item": {"type": "agent_message", "text": json.dumps(answer)}},
                  {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 20}}]
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)))

    def response(self, schema, data):
        if schema == "AcceptancePlan":
            cases = []
            for check in data["handoff"]["checks"]:
                total = check["test_case"] == "test_total"
                cases.append({"check_id": check["id"], "name": "case_" + check["id"].lower(),
                              "driver": "python", "defect": "Leave the cart empty instead of setting the default.",
                              "wrong_output": 0, "inputs": {"module": "app", "function": "total" if total else "value",
                                                             "args": [], "kwargs": {}}, "expected": 2 if total else 1})
            return {"cases": cases}
        if schema == "AcceptanceReview":
            return {"status": "pass", "checks": [c["id"] for c in data["handoff"]["checks"]], "findings": []}
        if schema == "Review":
            if self.clarify and "answer_2" not in data["inputs"]:
                return {"status": "clarify", "findings": ["Which default quantity should be used?"]}
            return {"status": "pass", "findings": []}
        if schema == "Triage":
            return {"status": "ready", "reason": "The default quantity is specified.", "nodes": [],
                    "learning_ids": [], "decisions": []}
        if schema == "NativeDraft":
            return DRAFT
        if schema == "Candidate":
            if self.retry:
                self.retry = False
                return {}
            return {"edits": EDITS, "unit_tests": [{"test_file": "test_app.py", "test_case": "test_type"}]}
        if schema == "Verdict":
            return {"findings": [{"path": "app.py", "line": 1, "defect": "Needs additional checks"}]
                    if self.defect else []}
        if schema == "Scenarios":
            return {"source": """import unittest
from app import value

class Cart(unittest.TestCase):
    def test_default(self):
        self.assertEqual(value(), 1)
""", "cases": {"T1": ["test_default"]}}
        raise AssertionError(schema)
