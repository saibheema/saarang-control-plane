"""Test-only reference surface for H01. Never shipped in the observation sandbox."""
import hashlib
from html import escape
import json
import os
from pathlib import Path
import unittest

from . import dashboard_walkthrough as observer, host_walkthrough as host, test_local_operator
from .fixtures.host_walkthrough import dashboard_fixture


def markup(values):
    attrs = " ".join(f'{key}="{escape(value,quote=True)}"' for key,value in values.items())
    return f"<div {attrs}>" + " ".join(escape(value) for value in values.values()) + "</div>"


def reference(directory, expected, identity, phase, *, broken=False):
    stages = expected["stages"]
    if broken:
        stages = [{**stages[0],"data-elapsed-ms":"-999"}, *stages[1:]]
    title = ('<section data-run-health data-run="'+identity["run"]+
             '" data-revision="'+str(identity["revision"])+'">')
    phase_epoch = "1" if phase == "finished" else "0"
    control = markup({"data-health-control":"", "data-phase":phase, "data-episode":phase_epoch,
                      "data-durable-paused":"true" if phase=="paused" else "false"})
    index = ("<!doctype html><meta charset='utf-8'>" + title + "".join(map(markup,stages))
             + "<details data-health-checklist><summary>Child evidence</summary>"
             + "".join(map(markup,expected["children"])) + "</details>" + control
             + "<button id='pause'>Pause</button><button id='resume'>Resume</button>"
             + "</section><script src='/app.js'></script>")
    (directory/"index.html").write_text(index,encoding="utf-8")
    (directory/"app.js").write_text("""
const identity = """ + json.dumps(identity) + """;
const control = document.querySelector("[data-health-control]");
const token = location.hash.slice(1);
let episode = Number(control.dataset.episode);
async function controlRequest(action) {
  const response = await fetch("/planner/control", {
    method: "POST", headers: { "Content-Type": "application/json", Authorization:"Bearer "+token },
    body: JSON.stringify(action === "status" ? { action, identity } : { action, identity, episode })
  });
  if (response.ok) {
    const result = await response.json();
    control.dataset.phase = result.status;
    control.dataset.episode = result.episode;
    control.dataset.durablePaused = String(result.durable_paused);
    control.textContent = result.status;
  }
}
document.querySelector("#pause").onclick = () => controlRequest("pause");
document.querySelector("#resume").onclick = () => controlRequest("resume");
setInterval(() => controlRequest("status"), 80);
""", encoding="utf-8")
    return hashlib.sha256(index.encode()).hexdigest()


@unittest.skipUnless(os.getenv("SAARANG_TEST_NATIVE_OPERATOR_BROWSER") == "1",
                     "Requires the authorized local Chromium fixture")
class DashboardReference(test_local_operator.LocalOperator):
    def observe(self, surface):
        parent = Path(__file__).resolve().parents[1] / "saarang" / "ui"
        assets = {name: (parent/name).read_text() for name in dashboard_fixture.UI}
        return dashboard_fixture.run(self,assets,surface)

    def test_reference_positive_uses_real_clicks_and_checkpoint(self):
        result = self.observe(reference)
        self.assertEqual(result["status"],"PASS",result)
        self.assertEqual(set(result["observed"]),set(observer.OBSERVATIONS))
        self.assertEqual(result["fixture"]["episode"],0)
        # Validate the measured reference shape, but never persist a product receipt.
        binding = {"episode": 0, "verifier": {"driver": host.DASHBOARD_ID}}
        witness = {"kind": "dashboard_walkthrough", "identity": binding,
                   "requirement": host.DASHBOARD_CONTRACT, "observed": result}
        self.assertEqual(host.verdict(witness, binding), "PASS")
        with self.assertRaises(PermissionError):
            host.verdict({**witness, "identity": {**binding, "episode": 1}}, binding)
        missing = {**result, "observed": {**result["observed"]}}
        missing["observed"].pop("durable_ack")
        with self.assertRaises(PermissionError):
            host.verdict({**witness,"observed":missing},binding)

    def test_broken_render_is_fail_even_when_native_controls_work(self):
        result = self.observe(lambda *args: reference(*args,broken=True))
        self.assertEqual(result["status"],"FAIL",result)
        self.assertFalse(result["observed"]["initial_projection"])
        self.assertTrue(result["observed"]["one_continuation"])

    def test_existing_baseline_is_not_tested_not_pass(self):
        result = self.observe(None)
        self.assertEqual(result["status"],"NOT TESTED",result)
        self.assertEqual(result["reason"],"No rendered Dashboard observation surface")
        self.assertEqual(result["observed"],{"staged_bytes":True})


class ClosedProjection(unittest.TestCase):
    def test_na_missing_and_hidden_marker_are_separate(self):
        na = {"data-health-child":"a","data-status":"NA","data-role":"","data-evidence":"",
              "data-reason":"Recorded not applicable in the independent fixture"}
        missing = {"data-health-child":"b","data-status":"NOT TESTED","data-role":"","data-evidence":"",
                   "data-reason":"Independent QA evidence unavailable"}
        expected = {"identity":{"data-run":"fixture","data-revision":"2"},"stages":[],"children":[na,missing]}
        def rendered(values, visible=True):
            return {"visible":visible,"text":" ".join(values.values()),"values":values}
        surface = {"present":True, **expected, "children":[rendered(na),rendered(missing)]}
        self.assertTrue(observer.compare(surface, expected))
        surface["children"][0] = rendered({**na,"data-status":"PASS"})
        self.assertFalse(observer.compare(surface, expected))
        surface["children"][0] = rendered(na,visible=False)
        self.assertFalse(observer.compare(surface, expected))
        surface["children"][0] = rendered(na)
        surface["children"][0]["text"] += " unapproved raw payload"
        self.assertFalse(observer.compare(surface,expected))
