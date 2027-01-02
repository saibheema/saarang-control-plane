import hashlib
import json
import os
import unittest
from html import escape
from unittest.mock import patch

from saarang import drawit

if os.getenv("SAARANG_PLANNER_DB"):
    from planner import trace, workflow_fixture

    WorkflowBase = workflow_fixture.WorkflowFixture
else:
    WorkflowBase = unittest.TestCase


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def render(spec):
    nodes = "".join(
        f'<g data-sc-node="{escape(node["id"])}" aria-label="{escape(node["label"])}">'
        f'<rect width="20" height="10"/><text>{escape(node["label"])}</text></g>'
        for node in spec["nodes"]
    )
    edges = "".join(
        f'<g data-sc-edge="{escape(start)}-{escape(end)}" '
        f'data-from="{escape(start)}" data-to="{escape(end)}">'
        f'<path stroke="#333" fill="none" d="M0 0 L10 10"/><text>{escape(relation)}</text></g>'
        for start, end, relation in spec["edges"]
    )
    return f'<svg xmlns="http://www.w3.org/2000/svg">{nodes}{edges}</svg>'


class DrawitVisiblePaint(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "nodes": [{"id": "n1", "label": "Load 1"}, {"id": "n2", "label": "Save 2"}],
            "edges": [["n1", "n2", "calls"]],
        }
        self.svg = render(self.spec)

    def test_invisible_relationship_labels(self):
        for label in (
            '<text fill="none">calls</text>',
            '<text style="fill: transparent; stroke: none">calls</text>',
            '<g fill="none" stroke="none"><text>calls</text></g>',
            '<text fill="none" stroke="blue" stroke-width="0"><tspan>calls</tspan></text>',
            '<text><tspan fill="#1230">calls</tspan></text>',
            '<text>ca<tspan style="fill-opacity: 0">lls</tspan></text>',
            '<text fill="none"><tspan fill="black">ca</tspan>lls</text>',
            '<text><tspan style="--alpha: 0; opacity: var(--alpha)">calls</tspan></text>',
            '<style>.relation { fill: none; stroke: transparent }</style>'
            '<g class="relation"><text><tspan>calls</tspan></text></g>',
        ):
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(label=label), self.assertRaises(ValueError):
                drawit._svg(svg, self.spec)
        for label in (
            '<g fill="none" stroke="blue"><text><tspan>calls</tspan></text></g>',
            '<text fill="none"><tspan fill="black">calls</tspan></text>',
            '<text>ca<tspan fill="none">hidden</tspan>lls</text>',
        ):
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(label=label):
                self.assertEqual(drawit._svg(svg, self.spec), svg)

    def test_zero_font_size_and_scale(self):
        for declaration in (
            "font-size: 0", "font-size: .0px !important", "--size: 0%; font-size: var(--size)",
            "transform: scale(0)", "transform: translate(2px, 3px) scale(1, 0)",
            "transform: scaleX(-0.0)", "transform: scaleY(0e2)", "scale: 100% 0%",
            "transform: matrix(1, 0, 0, 0, 0, 0)",
        ):
            for label in (
                f'<g style="{declaration}"><text>calls</text></g>',
                f'<style>.relation {{ {declaration} }}</style><text class="relation">calls</text>',
            ):
                svg = self.svg.replace("<text>calls</text>", label)
                with self.subTest(label=label), self.assertRaises(ValueError):
                    drawit._svg(svg, self.spec)
        for attribute in ('font-size="0"', 'transform="scale(0 1)"'):
            svg = self.svg.replace("<text>calls", f'<text {attribute}>calls')
            with self.subTest(attribute=attribute), self.assertRaises(ValueError):
                drawit._svg(svg, self.spec)
        svg = self.svg.replace("<text>", '<text style="font-size: 12px; transform: scale(-1, 1)">')
        self.assertEqual(drawit._svg(svg, self.spec), svg)

    def test_zero_and_unsupported_font_shorthand(self):
        for declaration in (
            "font:0px serif", "font:0 serif", "font:italic bold .0em/1.5 serif",
            "font:700 0%/12px serif", "font:var(--size) serif", "font:calc(12px) serif",
            "font:12px", "font:12px 14px serif", "font:italic oblique 12px serif",
            "font:12px/unknown serif", "font:700 serif", "font:caption",
            "font-size:0; font:12px inherit", "font:12px INITIAL, serif",
            "font:12px serif, unset", "font:12px serif, revert, sans-serif",
            "font:12px revert-layer", "font:12px Open default",
            "font:small-caps small-caps 12px serif", "font:small-caps 0px serif",
            "font:italic small-caps oblique 12px serif", "font:bold 700 small-caps 12px serif",
            "font:normal normal normal 12px serif", "font:all-small-caps 12px serif",
            "font-size:12px; font:0px serif", "font:0px serif !important; font-size:12px",
            "font:12px serif; font-size:0", "font-size:0 !important; font:12px serif",
        ):
            for label in (
                f'<text style="{declaration}">calls</text>',
                f'<g style="{declaration}"><text>calls</text></g>',
                f'<style>.relation {{ {declaration} }}</style><text class="relation">calls</text>',
            ):
                svg = self.svg.replace("<text>calls</text>", label)
                with self.subTest(label=label), self.assertRaises(ValueError):
                    drawit._svg(svg, self.spec)

    def test_positive_font_shorthand(self):
        for declaration in (
            "font:12px serif", "FONT: 12px serif !important", "font:italic 12px serif",
            "font:bold 10pt/14pt sans-serif", "font:italic 700 12px / 1.5 serif",
            "font:600 oblique 1.2em/normal 'Open Sans', sans-serif",
            "font:small-caps 12px serif", "font:italic small-caps 12px serif",
            "font:small-caps bold 12px serif", "font:700 small-caps oblique 12px serif",
            "font:small-caps italic 700 12px/1.5 serif", "font:bold italic small-caps 12px serif",
            "font:12px 'inherit', serif", "font:12px 'Open default', sans-serif",
            "font:medium/120% serif", "font-size:0; font:12px serif",
            "font:12px serif !important; font-size:0", "font:0px serif; font-size:12px",
        ):
            for label in (
                f'<text style="{declaration}">calls</text>',
                f'<g style="{declaration}"><text>calls</text></g>',
                f'<style>.relation {{ {declaration} }}</style><text class="relation">calls</text>',
            ):
                svg = self.svg.replace("<text>calls</text>", label)
                with self.subTest(label=label):
                    self.assertEqual(drawit._svg(svg, self.spec), svg)

    def test_font_shorthand_cascade_and_unused_rules(self):
        for declaration in ("font:12px serif", "font:0px serif", "font:var(--unknown) serif"):
            svg = self.svg.replace("</svg>", f"<style>.unused {{ {declaration} }}</style></svg>")
            with self.subTest(declaration=declaration):
                self.assertEqual(drawit._svg(svg, self.spec), svg)
        label = (
            '<style>.relation { font:12px serif !important }</style>'
            '<text class="relation" style="font-size:0">calls</text>'
        )
        svg = self.svg.replace("<text>calls</text>", label)
        self.assertEqual(drawit._svg(svg, self.spec), svg)
        with self.assertRaises(ValueError):
            drawit._svg(svg.replace(" !important", ""), self.spec)
        label = '<g font-size="0"><text style="font:italic 100% serif">calls</text></g>'
        svg = self.svg.replace("<text>calls</text>", label)
        with self.assertRaises(ValueError):
            drawit._svg(svg, self.spec)
        self.assertEqual(drawit._svg(svg.replace("100%", "12px"), self.spec), svg.replace("100%", "12px"))

    def test_positive_font_size_keywords(self):
        for size in (
            "xx-small", "x-small", "small", "medium", "large", "x-large", "xx-large", "xxx-large",
            "smaller", "larger", "math",
        ):
            label = f'<text font-size="{size}">calls</text>'
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(size=size):
                self.assertEqual(drawit._svg(svg, self.spec), svg)
        for label in (
            '<g font-size="medium"><text>calls</text></g>',
            '<text style="font-family: serif; font-size: Medium">calls</text>',
            '<style>.relation { font-size: medium }</style>'
            '<g class="relation"><text font-size="100%"><tspan font-size="2em">calls</tspan></text></g>',
            '<text font-size="medium"><tspan font-size="1ex">calls</tspan></text>',
            '<g font-size="medium"><text style="font-size: smaller">calls</text></g>',
        ):
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(label=label):
                self.assertEqual(drawit._svg(svg, self.spec), svg)

    def test_relative_font_size_requires_positive_parent(self):
        for label in (
            '<text font-size="0"><tspan font-size="100%">calls</tspan></text>',
            '<text font-size="0"><tspan font-size="smaller">calls</tspan></text>',
            '<g font-size="0"><text font-size="larger"><tspan font-size="1em">calls</tspan></text></g>',
            '<text font-size="0"><tspan font-size="math">calls</tspan></text>',
            '<g font-size="0"><text style="font-size: 100%">calls</text></g>',
            '<style>.small { font-size: 0 } .relative { font-size: var(--size) }</style>'
            '<g class="small"><text font-size="2em"><tspan class="relative" '
            'style="--size: 100%">calls</tspan></text></g>',
        ):
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(label=label), self.assertRaises(ValueError):
                drawit._svg(svg, self.spec)
        for size in ("12px", "10pt", "medium"):
            label = f'<text font-size="0"><tspan font-size="{size}">calls</tspan></text>'
            svg = self.svg.replace("<text>calls</text>", label)
            with self.subTest(size=size):
                self.assertEqual(drawit._svg(svg, self.spec), svg)

    def test_unsupported_keyframes_and_applied_motion(self):
        for name, declaration in (
            ("sc-other", "opacity: 1"),
            ("sc-in", "transform: scale(0)"),
            ("sc-grow-y", "transform: scaleY(0)"),
            ("sc-grow-x", "transform: scaleX(0)"),
            ("sc-pop", "scale: 0"),
            ("sc-fade", "font-size: 0"),
            ("sc-fade", "opacity: 0"),
            ("sc-fade", "opacity: 1; fill: none"),
            ("sc-in", "opacity: 1; filter: opacity(0)"),
            ("sc-pulse", "stroke-opacity: 0"),
        ):
            css = f"@keyframes {name} {{ from {{ {declaration} }} to {{ {declaration} }} }}"
            svg = self.svg.replace("</svg>", f"<style>{css}</style></svg>")
            with self.subTest(css=css), self.assertRaises(ValueError):
                drawit._svg(svg, self.spec)
        css = "@keyframes sc-fade{from{opacity:0}to{opacity:1}}"
        svg = self.svg.replace("</svg>", f"<style>{css}</style></svg>")
        self.assertEqual(drawit._svg(svg, self.spec), svg)
        for declaration in ("animation: sc-fade 1s both", "animation-name: sc-fade"):
            for applied in (
                svg.replace("<text>", f'<text style="{declaration}">', 1),
                svg.replace("</svg>", f"<style>text {{ {declaration} }}</style></svg>"),
            ):
                with self.subTest(declaration=declaration), self.assertRaises(ValueError):
                    drawit._svg(applied, self.spec)

    def test_unsupported_paint_selectors(self):
        for tag, attribute, selector, declaration in (
            ("text", "data-label", "text[data-label]", "fill: none"),
            ("rect", "data-node", "rect[data-node]", "fill: transparent"),
            ("text", "data-label", "text[data-label]", "visibility: hidden"),
            ("text", "data-label", "text:is([data-label])", "fill-opacity: 0"),
            ("text", "data-label", "rect + text", "stroke: none; fill: none"),
            ("rect", "data-node", "rect:first-child", "--ink: transparent"),
            ("text", "data-label", "text, text[data-label]", "fill: black"),
        ):
            svg = self.svg.replace(f"<{tag}", f'<{tag} {attribute}="1"', 1)
            css = f"<style>{selector} {{ {declaration} }}</style>"
            with self.subTest(selector=selector, declaration=declaration), self.assertRaises(ValueError):
                drawit._svg(svg.replace("</svg>", css + "</svg>"), self.spec)

    def test_gradient_paint_requires_visible_local_stops(self):
        for definition in (
            "",
            '<rect id="Ink" width="10" height="10"/>',
            '<linearGradient id="Ink"/>',
            '<linearGradient id="Ink"><stop stop-color="transparent"/>'
            '<stop offset="1" stop-opacity="0"/></linearGradient>',
            '<radialGradient id="Ink"><stop stop-color="#11223300"/></radialGradient>',
            '<linearGradient id="Ink"><stop style="stop-color: rgba(1, 2, 3, 0)"/></linearGradient>',
            '<style>.shade { stop-opacity: 0 }</style>'
            '<linearGradient class="shade" id="Ink"><stop/></linearGradient>',
            '<style>.shade { color: transparent }</style>'
            '<linearGradient class="shade" id="Ink"><stop stop-color="currentColor"/></linearGradient>',
            '<style>.shade { --alpha: 0 } stop { stop-opacity: var(--alpha) }</style>'
            '<linearGradient class="shade" id="Ink"><stop/></linearGradient>',
            '<style>.shade { opacity: 0 }</style>'
            '<g class="shade"><linearGradient id="Ink"><stop/></linearGradient></g>',
            '<linearGradient id="Ink"><stop stop-color="url(#Ink)"/></linearGradient>',
            '<linearGradient id="ink"><stop/></linearGradient>',
        ):
            for before, after in (
                ("<text>", '<text fill="url(#Ink)">'),
                ("<rect ", '<rect fill="url(#Ink)" '),
                ('stroke="#333"', 'stroke="url(#Ink)"'),
            ):
                svg = self.svg.replace(before, after, 1)
                svg = svg.replace("</svg>", f"<defs>{definition}</defs></svg>")
                with self.subTest(definition=definition, paint=after), self.assertRaises(ValueError):
                    drawit._svg(svg, self.spec)

    def test_degenerate_gradient_paint(self):
        for kind, geometry, first, last in (
            ("linearGradient", "", 'offset="0"', "0%"),
            ("linearGradient", "", 'offset="75%"', ".25"),
            ("linearGradient", "", "", "0%"),
            ("linearGradient", "", 'offset="0"', "101%"),
            ("linearGradient", 'x1="50%" x2=".5"', 'offset="0"', "1"),
            ("linearGradient", 'gradientTransform="scale(0)"', 'offset="0"', "1"),
            ("radialGradient", 'r="0%"', 'offset="0"', "1"),
            ("radialGradient", 'gradientUnits="userSpaceOnUse"', 'offset="0"', "1"),
        ):
            definition = (
                f'<defs><{kind} id="Ink" {geometry}><stop {first} stop-color="black"/>'
                f'<stop offset="{last}" stop-color="transparent"/></{kind}></defs>'
            )
            svg = self.svg.replace('stroke="#333"', 'stroke="url(#Ink)"')
            svg = svg.replace("</svg>", definition + "</svg>")
            with self.subTest(definition=definition), self.assertRaises(ValueError):
                drawit._svg(svg, self.spec)

    def test_omitted_first_gradient_offset_defaults_to_zero(self):
        for kind in ("linearGradient", "radialGradient"):
            definition = (
                f'<defs><{kind} id="Ink"><stop stop-color="black"/>'
                f'<stop offset="1" stop-color="transparent"/></{kind}></defs>'
            )
            svg = self.svg.replace('stroke="#333"', 'stroke="url(#Ink)"')
            svg = svg.replace("</svg>", definition + "</svg>")
            with self.subTest(kind=kind):
                self.assertEqual(drawit._svg(svg, self.spec), svg)
                with self.assertRaises(ValueError):
                    drawit._svg(svg.replace('offset="1"', 'offset="0"'), self.spec)

    def test_visible_gradient_and_scoped_styles(self):
        for kind in ("linearGradient", "radialGradient"):
            definitions = (
                '<style>#sc-review { --ink: #345 } #sc-review .shade stop.solid '
                '{ stop-color: var(--ink); stop-opacity: 75% }</style>'
                f'<defs><{kind} id="Ink" class="shade"><stop offset="0%" stop-color="transparent"/>'
                f'<stop class="solid" offset="1"/></{kind}></defs>'
            )
            svg = self.svg.replace("<svg ", '<svg id="sc-review" ')
            svg = svg.replace("<rect ", '<rect fill="url(#Ink)" ')
            svg = svg.replace("<text>", '<text fill="url(#Ink)">')
            svg = svg.replace('stroke="#333"', 'stroke="url(#Ink)"')
            svg = svg.replace("</svg>", definitions + "</svg>")
            with self.subTest(kind=kind):
                self.assertEqual(drawit._svg(svg, self.spec), svg)

    @unittest.skipUnless(drawit.enabled(), "Requires a local Drawit checkout")
    def test_local_renderer_paint_compatibility(self):
        spec = dict(self.spec, type="architecture", title="Reviewed architecture changes", motion="none")
        spec["nodes"] = [dict(node, row=0, col=index) for index, node in enumerate(self.spec["nodes"])]
        svg = drawit._svg(drawit._render(spec), spec)
        self.assertEqual(drawit._svg(svg, spec), svg)

    def test_invisible_non_path_geometry(self):
        rect = '<rect width="20" height="10"/>'
        for shape in (rect, '<circle r="5"/>', '<ellipse rx="5" ry="3"/>',
                      '<polygon points="0,0 10,0 0,10"/>'):
            for style in (
                "fill: none; stroke: none",
                "fill: transparent; stroke: blue; stroke-opacity: 0",
                "fill-opacity: 0; stroke: black; stroke-width: 0",
                "--alpha: 0; opacity: var(--alpha)",
            ):
                svg = self.svg.replace(rect, f'<g style="{style}">{shape}</g>', 1)
                with self.subTest(shape=shape, style=style), self.assertRaises(ValueError):
                    drawit._svg(svg, self.spec)
            svg = self.svg.replace(rect, f'<g fill="none" stroke="blue">{shape}</g>', 1)
            with self.subTest(shape=shape):
                self.assertEqual(drawit._svg(svg, self.spec), svg)


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class DrawitWorkflow(WorkflowBase):
    def diagram_views(self):
        from saarang import dashboard

        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        return [item for item in objects(runs) if "svg" in item]

    def verified_diagram(self):
        with patch.dict(os.environ, SAARANG_DRAWIT_ROOT=str(self.journal.parent / "drawit")), \
                patch.object(drawit, "_render", side_effect=render):
            checksum = self.plan()["hash"]
            self.assertEqual(self.approve(checksum)["approved"], checksum)
            build = self.build(checksum)
        self.assertEqual(build["status"], "verified")
        views = self.diagram_views()
        self.assertTrue(views)
        for view in views:
            self.assertEqual(view["run_id"], str(build["run_id"]))
            self.assertEqual(view["status"], "ready")
        return build, views[0]

    def test_reviewer_evidence_and_independent_qa(self):
        from saarang import dashboard

        messages = []
        respond = self.response

        def capture(schema, data):
            if "conversation" in data:
                messages.extend(data["conversation"])
            return respond(schema, data)

        self.response = capture
        with patch.dict(os.environ, SAARANG_DRAWIT_ROOT=str(self.journal.parent / "drawit")), \
                patch.object(drawit, "_render", side_effect=render) as renderer:
            checksum = self.plan()["hash"]
            with self.assertRaises(PermissionError):
                self.build(checksum)
            renderer.assert_not_called()
            self.assertEqual(self.approve(checksum)["approved"], checksum)
            build = self.build(checksum)
        self.assertEqual(build["status"], "verified")
        self.assertEqual(build["delivery"]["status"], "awaiting_review")
        self.assertTrue(renderer.called)
        run_id = build["run_id"]
        encoded = json.dumps(build["edits"], sort_keys=True, separators=(",", ":"))
        candidate = hashlib.sha256(encoded.encode()).hexdigest()
        steps = self.db.execute("SELECT step, details FROM planner_steps WHERE run_id=%s ORDER BY id",
                                (run_id,)).fetchall()
        review = next(row["details"] for row in steps if row["step"] == "review"
                      and row["details"].get("candidate") == candidate)
        records = [item for row in steps for item in objects(row["details"])
                   if "diff_digest" in item and "reviewer" in item]
        pending = [item for item in records if item.get("status") == "pending"]
        ready = [item for item in records if item.get("status") == "ready"]
        self.assertTrue(pending)
        self.assertTrue(ready)
        for record in (pending[0], ready[0]):
            self.assertEqual(record["run_id"], str(run_id))
            self.assertEqual(record["candidate"], candidate)
            self.assertEqual(record["reviewer"], review["model"])
            self.assertIn("app.py", record["sources"])
            self.assertTrue(record["evidence"])
        self.assertNotIn("svg", pending[0])
        self.assertEqual(pending[0]["diff_digest"], ready[0]["diff_digest"])
        self.assertEqual(pending[0]["refs"], ready[0]["refs"])
        self.assertEqual(ready[0]["svg"], render(pending[0]["spec"]))
        self.assertTrue(any(ref["path"] == "app.py" and ref["line"] > 0 for ref in pending[0]["refs"]))

        events = self.db.execute("SELECT to_jsonb(e) AS event FROM agent_events e WHERE run_id=%s",
                                 (run_id,)).fetchall()
        references = [item for row in events for item in objects(row["event"]["payload"])
                      if "drawit_digest" in item]
        self.assertTrue(references)
        self.assertTrue(messages)
        for payload in (references, messages):
            text = json.dumps(payload)
            self.assertNotIn("<svg", text)
            self.assertNotIn("Reviewed architecture changes", text)
        for source in (workflow_fixture.SOURCE["app.py"], build["edits"]["app.py"]):
            self.assertNotIn(json.dumps(source)[1:-1], json.dumps(references))
        for row in events:
            event = row["event"]
            if event.get("role") == "reviewer" or event.get("agent") == "reviewer":
                self.assertNotIn(event.get("tool"), ("dev_test", "qa_test"))

        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        views = [item for item in objects(runs) if item.get("candidate") == candidate and "svg" in item]
        self.assertTrue(views)
        for view in views:
            self.assertEqual(view["status"], "ready")
            self.assertEqual(view["svg"], ready[0]["svg"])
            self.assertEqual(view["diff_digest"], pending[0]["diff_digest"])
            self.assertNotIn("spec", view)

    def test_newer_implementation_hides_stale_diagram(self):
        from saarang import dashboard

        build, view = self.verified_diagram()
        run_id = build["run_id"]
        implementation = self.db.execute(
            "SELECT task_id FROM planner_steps WHERE run_id=%s "
            "AND step='implement' ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        self.assertIsNotNone(implementation)
        task_id = implementation["task_id"]
        self.assertIsNotNone(task_id)
        edits = dict(build["edits"])
        edits["app.py"] += "\n# New implementation\n"
        encoded = json.dumps(edits, sort_keys=True, separators=(",", ":"))
        candidate = hashlib.sha256(encoded.encode()).hexdigest()
        self.assertNotEqual(candidate, view["candidate"])
        with trace.Trace(self.db, run_id).step("implement", task_id=task_id, candidate=candidate):
            pass
        self.db.commit()
        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        groups = runs[0]["drawit"]["tasks"]
        self.assertTrue(groups)
        for group in groups:
            self.assertIsNone(group["current"])
        group = next(group for group in groups if group["task"] == task_id)
        self.assertTrue(group["history"])
        previous = group["history"][0]
        self.assertEqual(previous["candidate"], view["candidate"])
        self.assertEqual(previous["svg"], view["svg"])
        for group in groups:
            for item in group["history"]:
                if item.get("candidate") == view["candidate"]:
                    self.assertEqual(item["svg"], view["svg"])

    def test_ready_record_from_another_run_is_not_published(self):
        build, view = self.verified_diagram()
        run_id = build["run_id"]
        steps = self.db.execute(
            "SELECT id, details FROM planner_steps WHERE run_id=%s ORDER BY id", (run_id,),
        ).fetchall()
        changed = 0
        for row in steps:
            records = [item for item in objects(row["details"])
                       if item.get("status") == "ready" and item.get("svg") == view["svg"]]
            if not records:
                continue
            for record in records:
                self.assertEqual(record["run_id"], str(run_id))
                self.assertEqual(record["candidate"], view["candidate"])
                record["run_id"] = "other-run"
                del record["integrity"]
                encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
                record["integrity"] = hashlib.sha256(encoded.encode()).hexdigest()
                self.assertEqual(drawit.public(record)["status"], "ready")
            self.db.execute(
                "UPDATE planner_steps SET details=%s::jsonb WHERE id=%s AND run_id=%s",
                (json.dumps(row["details"]), row["id"], run_id),
            )
            changed += len(records)
        self.assertGreater(changed, 0)
        self.db.commit()
        self.assertFalse(self.diagram_views())
