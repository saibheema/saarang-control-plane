import hashlib
import json
import math
import os
import tempfile
import unittest
from copy import deepcopy
from html import escape
from pathlib import Path
from unittest.mock import patch

from saarang import drawit, fixture, project
from saarang.store import Conflict, Store
from saarang.store_common import digest, encode

if __package__:
    from . import test_project
else:
    import test_project


SOURCE = {"labels.py": fixture.BEFORE}
EDITS = {"labels.py": fixture.AFTER}
CANDIDATE = project.candidate_digest(EDITS)
DIFF = hashlib.sha256(project.unified_patch(SOURCE, EDITS).encode()).hexdigest()
REVIEWER = "saarang-reviewer"
REFS = [
    {"node": "n1", "path": "labels.py", "line": 2, "side": "after"},
    {"node": "n2", "path": "labels.py", "line": 2, "side": "after"},
    {"edge": 1, "path": "labels.py", "line": 2, "side": "after"},
    {"node": "n3", "path": "labels.py", "line": 2, "side": "after"},
    {"edge": 2, "path": "labels.py", "line": 2, "side": "after"},
]


def render(spec):
    nodes = "".join(
        f'<g data-sc-node="{escape(node["id"])}" aria-label="{escape(node["label"])}">'
        f'<rect width="20" height="10"/><text>{escape(node["label"])}</text></g>'
        for node in spec["nodes"]
    )
    edges = "".join(
        f'<g data-sc-edge="{escape(start)}-{escape(end)}" '
        f'data-from="{escape(start)}" data-to="{escape(end)}">'
        f'<path d="M0 0 L10 10"/><text>{escape(relation)}</text></g>'
        for start, end, relation in spec["edges"]
    )
    return f'<svg xmlns="http://www.w3.org/2000/svg">{nodes}{edges}</svg>'


class DrawitReview(unittest.TestCase):
    def setUp(self):
        self.context = {"run_id": "run-1", "revision": 1, "attempt": 1, "candidate": CANDIDATE}
        self.record = self.review()
        self.assertEqual(self.record["status"], "pending")

    def review(self, **changes):
        identity = {**self.context, "reviewer": REVIEWER, "evidence": "diff:" + DIFF}
        return drawit.review(SOURCE, EDITS, **{**identity, **changes})

    def check(self, record, **changes):
        return drawit.qa(record, SOURCE, EDITS, **{**self.context, **changes})

    def test_reviewer_records_changed_lines_without_running_tests_or_rendering(self):
        with patch.object(project, "verify") as verify, patch.object(drawit, "_render") as renderer, \
                patch.object(project, "run") as run:
            record = self.review()
        verify.assert_not_called()
        renderer.assert_not_called()
        run.assert_not_called()
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["diff_digest"], DIFF)
        self.assertEqual(record["sources"], ["labels.py"])
        self.assertEqual(record["candidate"], CANDIDATE)
        self.assertNotEqual(CANDIDATE, DIFF)
        self.assertEqual(record["reviewer"], REVIEWER)
        self.assertEqual(record["evidence"], "diff:" + DIFF)
        self.assertEqual(record["refs"], REFS)
        self.assertEqual(record["spec"]["title"], "Reviewed architecture changes")
        nodes = record["spec"]["nodes"]
        self.assertEqual([node["id"] for node in nodes], ["n1", "n2", "n3"])
        self.assertRegex(nodes[0]["label"], r"^Normalize(?: labels?)? 1$")
        self.assertEqual([node["label"] for node in nodes[1:]], ["Case folding 2", "Trim 3"])
        self.assertEqual(record["spec"]["edges"], [["n1", "n2", "calls"], ["n1", "n3", "calls"]])
        for source in (fixture.BEFORE, fixture.AFTER):
            for line in source.splitlines():
                if line.strip():
                    self.assertNotIn(line.strip(), json.dumps(record))
        self.assertNotIn("svg", record)
        self.assertNotIn("normalize", json.dumps(record))
        self.assertNotIn("casefold", json.dumps(record))
        with patch.object(drawit, "_render", side_effect=render) as renderer:
            ready = self.check(record)
        renderer.assert_called_once_with(record["spec"])
        self.assertIsNot(renderer.call_args.args[0], record["spec"])
        self.assertEqual(record["status"], "pending")
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["candidate"], CANDIDATE)
        self.assertEqual(ready["refs"], REFS)
        self.assertEqual(ready["spec"], record["spec"])
        self.assertIsNot(ready["refs"], record["refs"])
        self.assertNotEqual(ready["integrity"], record["integrity"])
        view = drawit.public(ready)
        self.assertEqual(view["status"], "ready")
        self.assertEqual(view["svg"], render(record["spec"]))
        self.assertNotIn("spec", view)
        self.assertEqual(view["refs"], REFS)
        self.assertIsNot(view["refs"], ready["refs"])
        self.assertNotIn("integrity", view)
        self.assertNotIn("normalize", view["svg"])
        self.assertNotIn("casefold", view["svg"])
        self.assertEqual(drawit.public(dict(ready, svg="<svg/>"))["status"], "failed")

    def test_removed_first_call_references_original_occurrence(self):
        source = {"labels.py": "def normalize(value):\n    value = value.strip()\n    return value.strip()\n"}
        edits = {"labels.py": "def normalize(value):\n    return value.strip()\n"}
        context = dict(self.context, candidate=project.candidate_digest(edits))
        fingerprint = hashlib.sha256(project.unified_patch(source, edits).encode()).hexdigest()
        record = drawit.review(source, edits, reviewer=REVIEWER, evidence="diff:" + fingerprint,
                               **context)
        self.assertEqual(record["status"], "pending")
        edge, = record["spec"]["edges"]
        self.assertEqual(edge[:2], ["n1", "n2"])
        self.assertIn("removed", edge[2].lower())
        self.assertIn("call", edge[2].lower())
        self.assertEqual([ref for ref in record["refs"] if "edge" in ref], [
            {"edge": 1, "path": "labels.py", "line": 2, "side": "before"},
        ])

    def test_removed_call_prefers_expression_before_line_alignment(self):
        header = "def save(value):\n    pass\n\ndef process(a, b, c):\n"
        source = {"labels.py": header + "    save(a)\n    save(b)\n"}
        for expression, removed in (("save(b)  # retained", 5), ("save( b )", 5), ("save(c)", 6)):
            with self.subTest(expression=expression):
                edits = {"labels.py": header + f"    {expression}\n    return None\n"}
                context = dict(self.context, candidate=project.candidate_digest(edits))
                fingerprint = hashlib.sha256(project.unified_patch(source, edits).encode()).hexdigest()
                record = drawit.review(source, edits, reviewer=REVIEWER, evidence="diff:" + fingerprint,
                                       **context)
                self.assertEqual(record["status"], "pending")
                self.assertEqual(record["spec"]["edges"], [
                    ["n1", "n2", "calls"], ["n1", "n2", "removed call"],
                ])
                self.assertEqual([ref for ref in record["refs"] if "edge" in ref], [
                    {"edge": 1, "path": "labels.py", "line": 5, "side": "after"},
                    {"edge": 2, "path": "labels.py", "line": removed, "side": "before"},
                ])
                with patch.object(drawit, "_render", side_effect=render):
                    ready = drawit.qa(record, source, edits, **context)
                self.assertEqual(ready["status"], "ready")
                self.assertEqual(ready["refs"], record["refs"])
                self.assertNotIn("save(", json.dumps(ready))
                self.assertNotIn("retained", json.dumps(ready))

    def test_multiline_arrow_references_changed_body(self):
        source = {"labels.js": "const normalize = (value) =>\n    value;\n"}
        edits = {"labels.js": "const normalize = (value) =>\n    value.trim();\n"}
        context = dict(self.context, candidate=project.candidate_digest(edits))
        fingerprint = hashlib.sha256(project.unified_patch(source, edits).encode()).hexdigest()
        record = drawit.review(source, edits, reviewer=REVIEWER, evidence="diff:" + fingerprint,
                               **context)
        self.assertEqual(record["status"], "pending")
        nodes = record["spec"]["nodes"]
        self.assertEqual([node["id"] for node in nodes], ["n1", "n2"])
        self.assertEqual(nodes[1]["label"], "Trim 2")
        self.assertEqual(record["spec"]["edges"], [["n1", "n2", "calls"]])
        self.assertEqual(record["refs"], [
            {"node": "n1", "path": "labels.js", "line": 2, "side": "after"},
            {"node": "n2", "path": "labels.js", "line": 2, "side": "after"},
            {"edge": 1, "path": "labels.js", "line": 2, "side": "after"},
        ])

    def test_multiline_call_references_changed_argument(self):
        source = {"labels.py": "def normalize(value):\n    return value.strip(\n        ' '\n    )\n"}
        edits = {"labels.py": source["labels.py"].replace("' '", "' -'")}
        context = dict(self.context, candidate=project.candidate_digest(edits))
        fingerprint = hashlib.sha256(project.unified_patch(source, edits).encode()).hexdigest()
        record = drawit.review(source, edits, reviewer=REVIEWER, evidence="diff:" + fingerprint,
                               **context)
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["spec"]["edges"], [["n1", "n2", "calls"]])
        self.assertEqual([ref for ref in record["refs"] if "edge" in ref], [
            {"edge": 1, "path": "labels.py", "line": 3, "side": "after"},
        ])
        with patch.object(drawit, "_render", side_effect=render):
            ready = drawit.qa(record, source, edits, **context)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["refs"], record["refs"])

    def test_qa_reconstructs_evidence_and_rejects_wrong_identity_before_render(self):
        self.assertEqual(self.review(candidate=CANDIDATE)["status"], "pending")
        self.assertEqual(self.review(candidate="0" * 64)["status"], "failed")
        self.assertEqual(self.review(candidate=DIFF)["status"], "failed")
        self.assertEqual(self.review(evidence="diff:" + CANDIDATE)["status"], "failed")
        tampered = deepcopy(self.record)
        tampered["refs"][0]["line"] = 1
        wrong_side = deepcopy(self.record)
        wrong_side["refs"][0]["side"] = "before"
        wrong_title = deepcopy(self.record)
        wrong_title["spec"]["title"] = "Other changes"
        wrong_label = deepcopy(self.record)
        wrong_label["spec"]["nodes"][1]["label"] = "Lowercase 2"
        wrong_candidate = dict(self.record, candidate=DIFF)
        wrong_evidence = dict(self.record, evidence="diff:" + CANDIDATE)
        wrong_diff = dict(self.record, diff_digest=CANDIDATE)
        wrong_reviewer = dict(self.record, reviewer="")
        altered = (tampered, wrong_side, wrong_title, wrong_label, wrong_candidate,
                   wrong_evidence, wrong_diff, wrong_reviewer)
        # Recompute integrity so independent evidence validation is exercised.
        for record in altered:
            del record["integrity"]
            encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
            record["integrity"] = hashlib.sha256(encoded.encode()).hexdigest()
        unsealed = dict(self.record)
        del unsealed["integrity"]
        with patch.object(drawit, "_render", side_effect=render) as renderer:
            for record in (None, {}, unsealed, dict(self.record, integrity="0" * 64), *altered):
                with self.subTest(record=record):
                    result = self.check(record)
                    self.assertEqual(result["status"], "failed")
                    self.assertNotIn("svg", result)
                    self.assertNotIn("spec", result)
            self.assertEqual(self.check(wrong_candidate, candidate=DIFF)["status"], "failed")
            for change in ({"run_id": "run-2"}, {"revision": 2}, {"attempt": 2}, {"candidate": "0" * 64}):
                with self.subTest(change=change):
                    self.assertEqual(self.check(self.record, **change)["status"], "failed")
            changed = {"labels.py": fixture.AFTER.replace("casefold", "lower")}
            result = drawit.qa(self.record, SOURCE, changed, **self.context)
            self.assertEqual(result["status"], "failed")
        renderer.assert_not_called()

    def test_missing_renderer(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, SAARANG_DRAWIT_ROOT=str(Path(root).resolve() / "missing")):
            self.assertTrue(drawit.enabled())
            result = self.check(self.record)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diff_digest"], DIFF)
        self.assertEqual(result["refs"], REFS)
        self.assertNotIn("svg", result)
        self.assertNotIn("spec", result)

    def test_qa_requires_visible_correct_relationships(self):
        spec = self.record["spec"]
        valid = render(spec)
        variants = {
            "absent": render(dict(spec, edges=[])),
            "incomplete": render(dict(spec, edges=spec["edges"][:1])),
            "missing path": valid.replace('<path d="M0 0 L10 10"/>', "", 1),
            "hidden path": valid.replace("<path ", '<path visibility="hidden" ', 1),
            "zero-width node": valid.replace('width="20"', 'width="0"', 1),
            "zero-length path": valid.replace("M0 0 L10 10", "M0 0 L0 0", 1),
            "hidden groups": valid.replace("</svg>", "<style>g { display: none; }</style></svg>"),
            "wrong endpoint": valid.replace('data-to="n2"', 'data-to="n3"', 1),
            "reversed": render(dict(spec, edges=[["n2", "n1", "calls"], spec["edges"][1]])),
            "wrong relation": valid.replace("<text>calls</text>", "<text>checks</text>", 1),
            "missing relation": valid.replace("<text>calls</text>", "", 1),
        }
        for name, svg in variants.items():
            with self.subTest(name=name), patch.object(drawit, "_render", return_value=svg) as renderer:
                self.assertNotEqual(svg, valid)
                for node in spec["nodes"]:
                    self.assertIn(f'<text>{escape(node["label"])}</text>', svg)
                result = self.check(self.record)
                renderer.assert_called_once()
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("svg", result)
                self.assertNotIn("svg", drawit.public(result))

    def test_qa_rejects_zero_exponent_opacity_on_edge_geometry(self):
        valid = render(self.record["spec"]).replace("<path ", '<path class="connection" ', 1)
        for opacity in ("0e0", "0E+3%", "-0.0e-2", ".0E-1% !important", "1e-1"):
            css = f"<style>.connection {{ opacity: {opacity}; }}</style>"
            svg = valid.replace("</svg>", css + "</svg>")
            with self.subTest(opacity=opacity), patch.object(drawit, "_render", return_value=svg):
                result = self.check(self.record)
                self.assertEqual(result["refs"], REFS)
                if opacity == "1e-1":
                    self.assertEqual(result["status"], "ready")
                else:
                    self.assertEqual(result["status"], "failed")
                    self.assertNotIn("svg", result)
                    self.assertNotIn("svg", drawit.public(result))

    def test_malformed_or_incomplete_svg_is_not_published(self):
        valid = render(self.record["spec"])
        for svg in (valid[:-6], valid.replace("<text>", '<text visibility="hidden">'),
                    valid.replace("</svg>", "<script/></svg>"), '<svg xmlns="http://www.w3.org/2000/svg"/>'):
            with self.subTest(svg=svg), patch.object(drawit, "_render", return_value=svg):
                result = self.check(self.record)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("svg", result)

    @unittest.skipUnless(os.getenv("SAARANG_DRAWIT_ROOT"), "Requires a local Drawit checkout")
    def test_local_renderer(self):
        view = drawit.public(self.check(self.record))
        self.assertEqual(view["status"], "ready")
        self.assertIn("<svg", view["svg"])
        self.assertNotIn("casefold", view["svg"])


class DrawitRepository(unittest.TestCase):
    def setUp(self):
        test_project.RepositoryWorkflow.setUp(self)
        self.store = Store(self.store.path.with_name("drawit.sqlite"))
        config = patch.dict(os.environ, SAARANG_TEST_IMAGE="sha256:" + "f" * 64,
                            SAARANG_DRAWIT_ROOT=str(self.store.path.parent / "missing"))
        config.start()
        self.addCleanup(config.stop)

    def story(self, number):
        delivery = f"11111111-1111-4111-8111-{number:012d}"
        return self.store.file_story(delivery, self.repository, "Trim labels", "Trim whitespace")

    def current(self, job_id):
        return next(job for job in self.store.snapshot()["jobs"] if job["id"] == job_id)

    def build(self, job_id, previous=None):
        models = [(dict(self.plan), {}), *self.reviews, (dict(EDITS), {}), *self.reviews]
        checks = [{"exit": code, "checks": {"labels": code == 0}, "case_digest": self.case_digest}
                  for code in (1, 0)]
        generation = self.store.power("on")
        with patch.object(project, "context", return_value=("main", self.sha, dict(SOURCE))), \
                patch.object(project, "model", side_effect=models) as model, \
                patch.object(project, "verify", side_effect=checks) as verify, \
                patch.object(drawit, "qa", wraps=drawit.qa) as qa:
            self.assertTrue(self.store.run_claim(self.store.claim(generation, "repository")))
            design = self.current(job_id)
            self.assertEqual(design["state"], "design")
            if previous is not None:
                self.assertEqual(design["drawit"], [dict(previous, current=False)])
            self.assertIsNone(self.store.claim(generation, "repository"))
            verify.assert_not_called()
            self.store.act(job_id, "approve", design["approval"])
            self.assertTrue(self.store.run_claim(self.store.claim(generation, "repository")))
        job = self.current(job_id)
        self.assertEqual(job["state"], "review")
        self.assertEqual(job["evidence"]["candidate"], CANDIDATE)
        qa.assert_called_once()
        pending = qa.call_args.args[0]
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["refs"], REFS)
        artifact, = [item for item in job["drawit"] if item["current"]]
        context = {"run_id": artifact["run_id"], "revision": job["revision"],
                   "attempt": job["attempt"], "candidate": CANDIDATE}
        qa.assert_called_once_with(pending, SOURCE, EDITS, **context)
        identity = {**context, "reviewer": REVIEWER, "evidence": "diff:" + DIFF}
        for key, value in identity.items():
            self.assertEqual(pending[key], value)
            self.assertEqual(artifact[key], value)
        with self.store.transaction() as db:
            params = (job_id, job["revision"], job["attempt"])
            stored = db.execute("SELECT record,digest FROM drawit_artifacts "
                                "WHERE job=? AND revision=? AND attempt=?", params).fetchone()
            events = db.execute("SELECT kind,detail FROM events WHERE job=? AND revision=? AND attempt=? "
                                "AND kind LIKE 'drawit %' ORDER BY id", params).fetchall()
        checked = json.loads(stored["record"])
        self.assertEqual(checked["status"], artifact["status"])
        self.assertEqual(stored["digest"], digest(checked))
        self.assertEqual(artifact["digest"], stored["digest"])
        reference = {**identity, "job_id": job_id}
        kind = "drawit qa failed" if checked["status"] == "failed" else "drawit qa"
        self.assertEqual([tuple(row) for row in events], [
            ("drawit review", encode(dict(reference, digest=digest(pending)))),
            (kind, encode(dict(reference, digest=digest(checked)))),
        ])
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(model.call_count, 6)
        for call in model.call_args_list:
            self.assertNotIn("<svg", call.args[0])
            self.assertNotIn("Reviewed architecture changes", call.args[0])
        with self.assertRaises(Conflict):
            self.store.story_patch(job_id, job["approval"])
        return job

    def ready(self, job_id, previous=None):
        with patch.object(drawit, "_render", side_effect=render) as renderer:
            job = self.build(job_id, previous)
        renderer.assert_called_once()
        artifact, = [item for item in job["drawit"] if item["current"]]
        self.assertEqual(artifact["status"], "ready")
        self.assertEqual(artifact["job_id"], job_id)
        self.assertEqual(artifact["attempt"], job["attempt"])
        self.assertEqual(artifact["revision"], job["revision"])
        self.assertEqual(artifact["candidate"], job["evidence"]["candidate"])
        self.assertEqual(artifact["diff_digest"], DIFF)
        self.assertEqual(artifact["evidence"], "diff:" + DIFF)
        self.assertEqual(artifact["sources"], ["labels.py"])
        self.assertEqual(artifact["reviewer"], REVIEWER)
        self.assertEqual(artifact["candidate"], CANDIDATE)
        self.assertEqual(artifact["refs"], REFS)
        self.assertEqual(artifact["svg"], render(renderer.call_args.args[0]))
        self.assertNotIn("normalize", json.dumps(artifact))
        self.assertNotIn("task", artifact)
        self.assertNotIn("spec", artifact)
        self.assertNotIn("casefold", json.dumps(artifact))
        return artifact

    def test_missing_renderer_preserves_review_gate(self):
        job = self.build(self.story(1))
        artifact, = job["drawit"]
        self.assertEqual(artifact["status"], "failed")
        self.assertNotIn("svg", artifact)
        self.assertNotIn("spec", artifact)

    def test_retry_preserves_previous_attempt_across_restart(self):
        job_id = self.story(1)
        first = self.ready(job_id)
        self.store.act(job_id, "reject", self.current(job_id)["approval"])
        self.store.act(job_id, "retry", self.current(job_id)["approval"])
        self.store = Store(self.store.path)
        self.assertFalse(self.current(job_id).get("drawit"))
        second = self.ready(job_id, previous=first)
        self.assertEqual(second["candidate"], first["candidate"])
        self.assertEqual(second["attempt"], first["attempt"] + 1)
        self.assertNotEqual(second["digest"], first["digest"])
        self.store = Store(self.store.path)
        self.assertEqual(self.current(job_id)["drawit"], [second, dict(first, current=False)])

    def test_identical_candidates_cannot_exchange_artifacts(self):
        one = self.story(1)
        first = self.ready(one)
        two = self.story(2)
        self.assertNotEqual(one, two)
        second = self.ready(two)
        self.assertEqual(first["candidate"], second["candidate"])
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertNotEqual(first["digest"], second["digest"])
        with self.store.transaction() as db:
            event_created = db.execute(
                "SELECT created FROM events WHERE job=? AND kind='drawit qa' ORDER BY id DESC LIMIT 1",
                (two,),
            ).fetchone()["created"]
            updated = db.execute(
                "UPDATE drawit_artifacts SET record=(SELECT record FROM drawit_artifacts "
                "WHERE job=? AND revision=? AND attempt=?) WHERE job=? AND revision=? AND attempt=?",
                (one, first["revision"], first["attempt"], two, second["revision"], second["attempt"]),
            )
            self.assertEqual(updated.rowcount, 1)
        self.assertEqual(self.current(one)["drawit"], [first])
        invalid, = self.current(two)["drawit"]
        self.assertEqual(invalid["status"], "failed")
        self.assertTrue(math.isfinite(invalid["created"]))
        self.assertEqual(invalid["created"], event_created)
        self.assertEqual(invalid["reviewer"], REVIEWER)
        self.assertNotIn("svg", invalid)
        self.assertNotIn("spec", invalid)

    def test_changed_current_candidate_hides_stale_diagram(self):
        job_id = self.story(1)
        self.ready(job_id)
        evidence = dict(self.current(job_id)["evidence"], candidate="0" * 64)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET evidence=? WHERE id=?", (json.dumps(evidence), job_id))
        self.assertFalse(self.current(job_id).get("drawit"))
