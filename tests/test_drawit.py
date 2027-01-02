import hashlib
import json
import math
import os
import tempfile
import unittest
from copy import deepcopy
from html import escape
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from saarang import drawit, fixture, project
from saarang.store import Conflict, Store, _DrawitBuild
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
    {"edge": 3, "path": "labels.py", "line": 2, "side": "after"},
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
        f'<path stroke="#333" d="M0 0 L10 10"/><text>{escape(relation)}</text></g>'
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
        self.assertEqual(record["spec"]["edges"], [
            ["n1", "n2", "calls"], ["n1", "n3", "calls"], ["n3", "n2", "supplies"],
        ])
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

    def test_nested_calls_keep_caller_and_changed_argument_evidence(self):
        headers = {
            "app.py": "def load(value): return value\ndef save(value): pass\ndef process(value):\n",
            "app.js": "function load(value) { return value; }\nfunction save(value) {}\n"
                      "function process(value) {\n",
        }
        for path, header in headers.items():
            with self.subTest(path=path):
                ending = "\n" if path.endswith(".py") else ";\n}\n"
                before = header + "    return save(\n        load(\n            value\n        )\n    )" + ending
                source = {path: before}
                edits = {path: before.replace("            value", "            42")}
                context = dict(self.context, candidate=project.candidate_digest(edits))
                record = drawit.review(source, edits, reviewer=REVIEWER, evidence="review:nested", **context)
                self.assertEqual(record["status"], "pending")
                self.assertEqual([node["label"] for node in record["spec"]["nodes"]],
                                 ["Process 1", "Save 2", "Load 3"])
                self.assertEqual(record["spec"]["edges"], [
                    ["n1", "n2", "calls"], ["n1", "n3", "calls"], ["n3", "n2", "supplies"],
                ])
                self.assertEqual([ref for ref in record["refs"] if "edge" in ref], [
                    {"edge": number, "path": path, "line": 6, "side": "after"}
                    for number in (1, 2, 3)
                ])
                self.assertEqual([ref["line"] for ref in record["refs"] if "node" in ref], [6, 2, 1])
                with patch.object(drawit, "_render", side_effect=render) as renderer:
                    ready = drawit.qa(record, source, edits, **context)
                    self.assertEqual(ready["status"], "ready")
                    self.assertEqual(drawit.public(ready)["status"], "ready")
                    forged = deepcopy(record)
                    forged["spec"]["edges"][-1] = ["n2", "n3", "supplies"]
                    drawit._seal(forged)
                    self.assertEqual(drawit.qa(forged, source, edits, **context)["status"], "failed")
                    renderer.assert_called_once()

    def test_changed_outer_call_includes_unchanged_suppliers(self):
        for path, header, ending in (
            ("app.py", "def load(value): return value\ndef process(value):\n", "\n"),
            ("app.js", "function load(value) { return value; }\nfunction process(value) {\n", ";\n}\n"),
        ):
            with self.subTest(path=path):
                before = (header + "    sum(value)\n    return unknown(\n        len(\n"
                          "            load(value)\n        )\n    )" + ending)
                source = {path: before}
                edits = {path: before.replace("unknown(", "sorted(")}
                context = dict(self.context, candidate=project.candidate_digest(edits))
                record = drawit.review(source, edits, reviewer=REVIEWER, evidence="review:outer", **context)
                self.assertEqual(record["status"], "pending")
                self.assertEqual([node["label"] for node in record["spec"]["nodes"]],
                                 ["Process 1", "Sort 2", "Measure length 3", "Load 4"])
                self.assertEqual(record["spec"]["edges"], [
                    ["n1", "n2", "calls"], ["n1", "n3", "calls"], ["n1", "n4", "calls"],
                    ["n3", "n2", "supplies"], ["n4", "n3", "supplies"],
                ])
                self.assertEqual([ref["line"] for ref in record["refs"] if "node" in ref], [4, 4, 5, 1])
                self.assertEqual([ref for ref in record["refs"] if "edge" in ref], [
                    {"edge": number, "path": path, "line": 4, "side": "after"}
                    for number in range(1, 6)
                ])
                with patch.object(drawit, "_render", side_effect=render):
                    ready = drawit.qa(record, source, edits, **context)
                self.assertEqual(drawit.public(ready)["status"], "ready")

    def test_unchanged_supplier_does_not_become_a_removed_call(self):
        for path, header, ending in (
            ("app.py", "def process(value):\n", "\n"),
            ("app.js", "function process(value) {\n", ";\n}\n"),
        ):
            with self.subTest(path=path):
                before = header + "    return sum(\n        len(value)\n    )" + ending
                source = {path: before}
                edits = {path: before.replace("sum(", "sorted(")}
                changes, _ = drawit._changes(source, edits, project.candidate_digest(edits))
                spec, refs = drawit._build(source, edits, changes)
                drawit._validate(spec, refs)
                self.assertEqual([node["label"] for node in spec["nodes"]],
                                 ["Process 1", "Sort 2", "Measure length 3", "Removed Sum 4"])
                self.assertEqual(spec["edges"], [
                    ["n1", "n2", "calls"], ["n1", "n3", "calls"], ["n3", "n2", "supplies"],
                    ["n1", "n4", "removed call"],
                ])
                self.assertEqual(refs[-1], {"edge": 4, "path": path, "line": 2, "side": "before"})

    def test_nested_calls_use_occurrences_and_do_not_infer_sibling_flows(self):
        for path, header, ending in (
            ("app.py", "def process(value):\n", "\n"),
            ("app.js", "function process(value) {\n", ";\n}\n"),
        ):
            for body, expected in (
                ("sorted(len(value), sum(value))", {("Measure length", "Sort"), ("Sum", "Sort")}),
                ("sorted(sum(len(value)))", {("Measure length", "Sum"), ("Sum", "Sort")}),
                ("sorted(value) + len(value)", set()),
                ("sorted(unknown(len(value)))", set()),
                ("sorted(len(value) + sum(value))", set()),
                ("sorted('len(value)')", set()),
            ):
                with self.subTest(path=path, body=body):
                    source = {path: header + "    return value" + ending}
                    edits = {path: header + "    return " + body + ending}
                    changes, _ = drawit._changes(source, edits, project.candidate_digest(edits))
                    spec, refs = drawit._build(source, edits, changes)
                    drawit._validate(spec, refs)
                    labels = {node["id"]: node["label"].rsplit(" ", 1)[0] for node in spec["nodes"]}
                    self.assertEqual({(labels[a], labels[b]) for a, b, relation in spec["edges"]
                                      if relation == "supplies"}, expected)

    def test_nested_guarded_operation_preserves_control_flow(self):
        source = {"app.py": "def process(values, value):\n    pass\n"}
        edits = {"app.py": "def process(values, value):\n    if value:\n        values.add(value.strip())\n"}
        changes, _ = drawit._changes(source, edits, project.candidate_digest(edits))
        spec, refs = drawit._build(source, edits, changes)
        drawit._validate(spec, refs)
        self.assertEqual(spec["edges"], [
            ["n1", "n2", "checks"], ["n2", "n3", "if true"],
            ["n1", "n4", "calls"], ["n4", "n3", "supplies"],
        ])
        self.assertEqual(refs[-1], {"edge": 4, "path": "app.py", "line": 3, "side": "after"})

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
            "missing path": valid.replace('<path stroke="#333" d="M0 0 L10 10"/>', "", 1),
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

    def test_relationship_requires_painted_geometry(self):
        valid = render(self.record["spec"])
        for attributes in (
            "", 'fill="red"', 'fill="none" stroke="none"', 'stroke="transparent"',
            'stroke="#1230"', 'stroke="#12345600"', 'stroke="rgba(12, 34, 56, 0)"',
            'stroke="rgb(12 34 56 / 0%)"', 'stroke="black" stroke-width="0px"',
            'stroke="black" stroke-opacity="0e1"', 'stroke="currentColor" color="transparent"',
            'stroke="black" style="stroke: none !important"',
        ):
            svg = valid.replace('stroke="#333"', attributes, 1)
            with self.subTest(attributes=attributes), patch.object(drawit, "_render", return_value=svg):
                result = self.check(self.record)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("svg", result)
        filled = valid.replace('stroke="#333" d="M0 0 L10 10"', 'fill="red" d="M0 0 L10 10 L10 0 Z"', 1)
        self.assertEqual(drawit._svg(filled, self.record["spec"]), filled)
        for attr in ('fill="none"', 'fill="transparent"', 'fill="red" fill-opacity="0"'):
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                drawit._svg(filled.replace('fill="red"', attr, 1), self.record["spec"])

    def test_relationship_paint_uses_scoped_css_and_inheritance(self):
        base = render(self.record["spec"]).replace("<svg ", '<svg id="sc-review" ')
        base = base.replace("<g data-sc-edge", '<g class="sc-edge" data-sc-edge')
        base = base.replace('stroke="#333"', 'class="e-line" fill="none"')
        for css, expected in (
            ("#sc-review .sc-edge { stroke: #345; stroke-width: 1.5px }", "ready"),
            ("#sc-review { --ink: #345 } #sc-review .e-line { stroke: var(--ink) }", "ready"),
            (".sc-edge { stroke: blue } .sc-edge > path.e-line { stroke: none }", "failed"),
            (".sc-edge { stroke: blue; stroke-opacity: 0% }", "failed"),
            (".sc-edge { stroke-width: 0 } #sc-review .e-line { stroke: blue }", "failed"),
            (".sc-edge { stroke: transparent }", "failed"),
            (".sc-edge { stroke: blue } .e-line { stroke: inherit }", "ready"),
            ("#sc-review .e-line { stroke: blue } .e-line { stroke: none !important }", "failed"),
            (".sc-edge { --ink: transparent } .e-line { stroke: var(--ink, red) }", "failed"),
        ):
            svg = base.replace("</svg>", f"<style>{css}</style></svg>")
            with self.subTest(css=css), patch.object(drawit, "_render", return_value=svg):
                result = self.check(self.record)
                self.assertEqual(result["status"], expected)
                self.assertEqual(drawit.public(result)["status"], expected)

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


class DrawitLibrary(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.lib = self.root / "skill" / "scripts" / "lib"
        self.lib.mkdir(parents=True)

    def test_pinned_mapping_and_file_count(self):
        mapping = {}
        for index in range(42):
            path = self.lib / f"{index}.mjs"
            path.write_bytes(b"data")
            mapping[path.name] = hashlib.sha256(b"data").hexdigest()
        with self.assertRaises(ValueError):
            drawit._verified_lib(self.root)
        with patch.object(drawit, "_LIB_DIGEST", drawit._digest(mapping)):
            self.assertEqual(drawit._verified_lib(self.root), self.lib)
            (self.lib / "extra.mjs").touch()
            with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
                with self.assertRaises(ValueError):
                    drawit._verified_lib(self.root)
                self.assertEqual(opened.call_count, 42)

    def test_directory_budget_counts_discovered_directories(self):
        for index in range(4):
            (self.lib / str(index)).mkdir()
        with patch.object(drawit, "_LIB_DIRECTORIES", 3), \
                patch.object(os, "scandir", wraps=os.scandir) as scan:
            with self.assertRaises(ValueError):
                drawit._verified_lib(self.root)
            self.assertEqual(scan.call_count, 1)

    def test_symlink_is_rejected_before_reading(self):
        target = self.root / "outside"
        target.write_bytes(b"data")
        (self.lib / "link").symlink_to(target)
        with patch.object(Path, "open") as opened:
            with self.assertRaises(ValueError):
                drawit._verified_lib(self.root)
            opened.assert_not_called()

    def test_streaming_limits_include_growth_after_stat(self):
        for name in ("first", "second"):
            (self.lib / name).touch()
        for per_file, total, expected_reads in ((3, 20, [4]), (10, 6, [7, 3, 3])):
            with self.subTest(per_file=per_file, total=total):
                reads = []

                class GrowingFile(BytesIO):
                    def read(self, size=-1):
                        reads.append(size)
                        return super().read(size)

                with patch.object(drawit, "_LIB_FILE_BYTES", per_file), \
                        patch.object(drawit, "_LIB_TOTAL_BYTES", total), \
                        patch.object(Path, "open", side_effect=lambda mode: GrowingFile(b"data")):
                    with self.assertRaises(ValueError):
                        drawit._verified_lib(self.root)
                self.assertEqual(reads, expected_reads)

    def test_deadline_during_discovery_and_streaming(self):
        (self.lib / "file").touch()
        with patch.object(drawit.time, "monotonic", side_effect=[0, 0, 100]), \
                patch.object(Path, "open") as opened:
            with self.assertRaises(ValueError):
                drawit._verified_lib(self.root)
            opened.assert_not_called()
        clock = [0]

        class SlowFile(BytesIO):
            def read(self, size=-1):
                clock[0] = 100
                return super().read(size)

        with patch.object(drawit.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(Path, "open", return_value=SlowFile(b"data")) as opened:
            with self.assertRaises(ValueError):
                drawit._verified_lib(self.root)
            opened.assert_called_once()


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

    def test_interruption_after_qa_survives_restart_without_finished_evidence(self):
        class InterruptedAfterQA(BaseException):
            pass

        job_id = self.story(1)
        original = _DrawitBuild.qa
        pending = {}

        def interrupt(build, *args, **kwargs):
            with build.store.transaction() as db:
                pending.update(build.load_review(db))
            original(build, *args, **kwargs)
            raise InterruptedAfterQA

        with patch.object(_DrawitBuild, "qa", interrupt), \
                patch.object(drawit, "_render", side_effect=render) as renderer, \
                self.assertRaises(InterruptedAfterQA):
            self.build(job_id)
        renderer.assert_called_once()
        self.assertEqual(pending["status"], "pending")
        self.assertNotIn("drawit_unfinished", self.current(job_id))
        self.store.power("off")
        unfinished = self.current(job_id)["drawit_unfinished"]
        self.store = Store(self.store.path)
        job = self.current(job_id)
        self.assertEqual(job["drawit_unfinished"], unfinished)
        self.assertEqual(job["state"], "interrupted")
        self.assertIsNone(job["evidence"])
        self.assertFalse(job.get("drawit"))
        with self.store.transaction() as db:
            stored, = db.execute("SELECT record,digest,finish_digest FROM drawit_artifacts WHERE job=?",
                                 (job_id,)).fetchall()
            events = db.execute("SELECT kind,detail,stage,status FROM events WHERE job=? AND kind IN "
                                "('drawit review','drawit qa','drawit qa failed','review','failed') ORDER BY id",
                                (job_id,)).fetchall()
            self.assertIsNone(db.execute("SELECT 1 FROM drawit_pending WHERE job=?", (job_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM story_releases WHERE job=?", (job_id,)).fetchone())
        record = json.loads(stored["record"])
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["svg"], render(renderer.call_args.args[0]))
        self.assertEqual(stored["digest"], digest(record))
        self.assertIsNone(stored["finish_digest"])
        self.assertEqual([row["kind"] for row in events], ["drawit review", "drawit qa"])
        reference = json.loads(events[1]["detail"])
        self.assertEqual(reference["digest"], stored["digest"])
        self.assertEqual(reference["job_id"], job_id)
        self.assertEqual(reference["candidate"], CANDIDATE)
        self.assertEqual(reference["evidence"], "diff:" + DIFF)
        self.assertNotIn("svg", reference)
        for entry in events:
            self.assertEqual((entry["stage"], entry["status"]), ("worker", entry["kind"]))
        self.assertEqual(events[0]["detail"], encode(dict(reference, digest=digest(pending))))
        self.assertNotEqual(digest(pending), stored["digest"])
        expected = {"run_id": pending["run_id"], "revision": job["revision"], "attempt": job["attempt"],
                    "candidate": CANDIDATE, "evidence": "diff:" + DIFF, "reviewer": REVIEWER,
                    "job_id": job_id, "digest": stored["digest"], "created": pending["created"],
                    "status": "qa_recorded", "artifact": {**drawit.public(record), **reference}}
        self.assertEqual(unfinished, expected)
        artifact = unfinished["artifact"]
        self.assertEqual(artifact["status"], "ready")
        self.assertEqual(artifact["svg"], render(renderer.call_args.args[0]))
        self.assertEqual(artifact["sources"], ["labels.py"])
        self.assertEqual(artifact["refs"], REFS)
        self.assertEqual(artifact["diff_digest"], DIFF)
        self.assertNotIn("spec", artifact)
        self.assertNotIn("integrity", artifact)
        self.assertNotIn("passed", unfinished)
        with self.assertRaises(Conflict):
            self.store.story_patch(job_id, job["approval"])
        with self.assertRaises(Conflict):
            self.store.act(job_id, "accept_story", job["approval"])
        with self.store.transaction() as db:
            db.execute("UPDATE events SET detail=? WHERE job=? AND kind='drawit review'",
                       (events[1]["detail"], job_id))
        self.assertNotIn("drawit_unfinished", self.current(job_id))
        with self.store.transaction() as db:
            db.execute("UPDATE events SET detail=? WHERE job=? AND kind='drawit review'",
                       (events[0]["detail"], job_id))
        self.assertEqual(self.current(job_id)["drawit_unfinished"], expected)
        self.store.act(job_id, "resume", job["approval"])
        design = self.current(job_id)
        self.assertEqual(design["state"], "design")
        self.assertNotIn("drawit_unfinished", design)
        self.store.act(job_id, "replan", design["approval"])
        generation = self.store.power("on")
        self.assertIsNotNone(self.store.claim(generation, "repository"))
        self.store = Store(self.store.path)
        following = self.current(job_id)
        self.assertEqual(following["attempt"], job["attempt"] + 1)
        self.assertIsNone(following["evidence"])
        previous, = following["drawit"]
        self.assertEqual(previous, {**drawit.public(record), **reference, "current": False})

    def test_interruption_after_failed_qa_preserves_sources_and_history(self):
        class InterruptedAfterQA(BaseException):
            pass

        job_id = self.story(1)
        first = self.ready(job_id)
        self.store.act(job_id, "reject", self.current(job_id)["approval"])
        self.store.act(job_id, "retry", self.current(job_id)["approval"])
        original = _DrawitBuild.qa

        def interrupt(build, *args, **kwargs):
            original(build, *args, **kwargs)
            raise InterruptedAfterQA

        with patch.object(_DrawitBuild, "qa", interrupt), \
                patch.object(drawit, "_render", side_effect=ValueError) as renderer, \
                self.assertRaises(InterruptedAfterQA):
            self.build(job_id, previous=first)
        renderer.assert_called_once()
        self.assertNotIn("drawit_unfinished", self.current(job_id))
        self.store.power("off")
        self.store = Store(self.store.path)
        job = self.current(job_id)
        self.assertEqual(job["state"], "interrupted")
        self.assertIsNone(job["evidence"])
        self.assertEqual(job["drawit"], [dict(first, current=False)])
        unfinished = job["drawit_unfinished"]
        self.assertEqual(unfinished["status"], "qa_recorded")
        artifact = unfinished["artifact"]
        self.assertEqual(artifact["status"], "failed")
        self.assertEqual(artifact["reason"], "Diagram unavailable")
        self.assertEqual(artifact["sources"], ["labels.py"])
        self.assertEqual(artifact["refs"], REFS)
        self.assertEqual(artifact["diff_digest"], DIFF)
        self.assertNotIn("svg", artifact)
        self.assertNotIn("spec", artifact)
        self.assertNotIn("integrity", artifact)
        with self.store.transaction() as db:
            params = (job_id, job["revision"], job["attempt"])
            stored = db.execute("SELECT record,digest,finish_digest FROM drawit_artifacts "
                                "WHERE job=? AND revision=? AND attempt=?", params).fetchone()
            entry = db.execute("SELECT detail FROM events WHERE job=? AND revision=? AND attempt=? "
                               "AND kind='drawit qa failed'", params).fetchone()
            self.assertIsNone(stored["finish_digest"])
            self.assertIsNone(db.execute("SELECT 1 FROM story_releases WHERE job=?", (job_id,)).fetchone())
        record = json.loads(stored["record"])
        reference = json.loads(entry["detail"])
        self.assertEqual(stored["digest"], digest(record))
        self.assertEqual(unfinished["digest"], stored["digest"])
        self.assertEqual(artifact, {**drawit.public(record), **reference})
        with self.assertRaises(Conflict):
            self.store.story_patch(job_id, job["approval"])
        with self.assertRaises(Conflict):
            self.store.act(job_id, "accept_story", job["approval"])
        with self.store.transaction() as db:
            db.execute("UPDATE drawit_artifacts SET digest=? WHERE job=? AND revision=? AND attempt=?",
                       ("0" * 64, *params))
        self.assertNotIn("drawit_unfinished", self.current(job_id))
        self.assertEqual(self.current(job_id)["drawit"], [dict(first, current=False)])

    def test_interrupted_failed_reviewer_requires_matching_failed_qa_receipt(self):
        class InterruptedAfterQA(BaseException):
            pass

        job_id = self.story(1)
        original = _DrawitBuild.qa

        def interrupt(build, *args, **kwargs):
            original(build, *args, **kwargs)
            raise InterruptedAfterQA

        with patch.object(_DrawitBuild, "qa", interrupt), \
                patch.object(drawit, "review", side_effect=ValueError("Reviewer unavailable")), \
                patch.object(drawit, "_render") as renderer, \
                self.assertRaises(InterruptedAfterQA):
            self.build(job_id)
        renderer.assert_not_called()
        self.assertNotIn("drawit_unfinished", self.current(job_id))
        self.store.power("off")
        self.store = Store(self.store.path)
        job = self.current(job_id)
        self.assertEqual(job["state"], "interrupted")
        self.assertIsNone(job["evidence"])
        self.assertFalse(job.get("drawit"))
        with self.store.transaction() as db:
            stored, = db.execute("SELECT record,digest,finish_digest FROM drawit_artifacts WHERE job=?",
                                 (job_id,)).fetchall()
            review, qa = db.execute("SELECT kind,detail,created FROM events WHERE job=? "
                                    "AND kind LIKE 'drawit %' ORDER BY id", (job_id,)).fetchall()
            self.assertIsNone(db.execute("SELECT 1 FROM drawit_pending WHERE job=?", (job_id,)).fetchone())
        self.assertEqual(review["kind"], "drawit review failed")
        self.assertEqual(qa["kind"], "drawit qa failed")
        self.assertEqual(review["detail"], qa["detail"])
        self.assertIsNone(stored["finish_digest"])
        identity = _DrawitBuild.identity(job, CANDIDATE, "diff:" + DIFF)
        record = _DrawitBuild.failed(identity)
        self.assertEqual(json.loads(stored["record"]), record)
        self.assertEqual(stored["digest"], digest(record))
        reference = {**identity, "job_id": job_id, "digest": digest(record)}
        self.assertEqual(qa["detail"], encode(reference))
        artifact = {**reference, "status": "failed", "created": qa["created"],
                    "sources": [], "reason": "Diagram unavailable"}
        expected = {**reference, "status": "qa_recorded", "created": qa["created"], "artifact": artifact}
        self.assertEqual(job["drawit_unfinished"], expected)
        self.assertTrue(math.isfinite(artifact["created"]))
        self.assertGreater(artifact["created"], 0)
        with self.assertRaises(Conflict):
            self.store.story_patch(job_id, job["approval"])
        with self.assertRaises(Conflict):
            self.store.act(job_id, "accept_story", job["approval"])
        for kind in ("drawit review failed", "drawit qa failed"):
            with self.subTest(kind=kind):
                with self.store.transaction() as db:
                    db.execute("UPDATE events SET detail=? WHERE job=? AND kind=?",
                               (encode(dict(reference, digest="0" * 64)), job_id, kind))
                self.assertNotIn("drawit_unfinished", self.current(job_id))
                with self.store.transaction() as db:
                    db.execute("UPDATE events SET detail=? WHERE job=? AND kind=?",
                               (encode(reference), job_id, kind))
                self.assertEqual(self.current(job_id)["drawit_unfinished"], expected)
        with self.store.transaction() as db:
            db.execute("UPDATE events SET kind='drawit qa',status='drawit qa' "
                       "WHERE job=? AND kind='drawit qa failed'", (job_id,))
        self.assertNotIn("drawit_unfinished", self.current(job_id))

    def test_interruption_after_review_preserves_only_pending_identity(self):
        class InterruptedAfterReview(BaseException):
            pass

        job_id = self.story(1)
        original = _DrawitBuild.review

        def interrupt(build, *args, **kwargs):
            original(build, *args, **kwargs)
            raise InterruptedAfterReview

        with patch.object(_DrawitBuild, "review", interrupt), \
                patch.object(drawit, "_render") as renderer, \
                self.assertRaises(InterruptedAfterReview):
            self.build(job_id)
        renderer.assert_not_called()
        self.store.power("off")
        unfinished = self.current(job_id)["drawit_unfinished"]
        self.store = Store(self.store.path)
        job = self.current(job_id)
        self.assertEqual(job["state"], "interrupted")
        self.assertIsNone(job["evidence"])
        self.assertFalse(job.get("drawit"))
        with self.store.transaction() as db:
            pending = json.loads(db.execute("SELECT record FROM drawit_pending WHERE job=?",
                                            (job_id,)).fetchone()["record"])
            entry, = db.execute("SELECT kind,detail,stage,status FROM events WHERE job=? "
                                "AND kind LIKE 'drawit %'", (job_id,)).fetchall()
            self.assertIsNone(db.execute("SELECT 1 FROM drawit_artifacts WHERE job=?", (job_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM story_releases WHERE job=?", (job_id,)).fetchone())
        self.assertEqual(pending["status"], "pending")
        self.assertEqual((entry["kind"], entry["stage"], entry["status"]),
                         ("drawit review", "worker", "drawit review"))
        reference = {"run_id": pending["run_id"], "revision": job["revision"], "attempt": job["attempt"],
                     "candidate": CANDIDATE, "evidence": "diff:" + DIFF, "reviewer": REVIEWER,
                     "job_id": job_id, "digest": digest(pending)}
        self.assertEqual(entry["detail"], encode(reference))
        self.assertEqual(unfinished, dict(reference, created=pending["created"], status="pending"))
        self.assertEqual(job["drawit_unfinished"], unfinished)
        self.assertNotIn("artifact", unfinished)
        self.assertNotIn("svg", unfinished)
        self.assertNotIn("passed", unfinished)
        with self.assertRaises(Conflict):
            self.store.story_patch(job_id, job["approval"])
        with self.assertRaises(Conflict):
            self.store.act(job_id, "accept_story", job["approval"])
        self.store.act(job_id, "resume", job["approval"])
        self.assertNotIn("drawit_unfinished", self.current(job_id))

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

    def test_changed_finish_evidence_hides_same_candidate_diagram(self):
        job_id = self.story(1)
        self.ready(job_id)
        evidence = dict(self.current(job_id)["evidence"], passed=False)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET evidence=? WHERE id=?", (encode(evidence), job_id))
        self.store = Store(self.store.path)
        self.assertFalse(self.current(job_id).get("drawit"))

    def test_changed_current_candidate_hides_stale_diagram(self):
        job_id = self.story(1)
        self.ready(job_id)
        evidence = dict(self.current(job_id)["evidence"], candidate="0" * 64)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET evidence=? WHERE id=?", (json.dumps(evidence), job_id))
        self.assertFalse(self.current(job_id).get("drawit"))
