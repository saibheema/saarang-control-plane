"""Trusted synthetic-only bridge from the frozen scenarios to the artifact reader."""
import ast
from hashlib import sha256
import json
from pathlib import Path

from . import policy, graphify_view
from .fixtures.graphify_qa import candidate_backing as corpus


DECLARATIONS = Path(__file__).with_name("fixtures") / "graphify_qa" / "read_only_symbols.json"
DECLARATIONS_SHA256 = "0615977a43ba40795530a9c8a1c95a1029345dc8c8c36c6db9d8a9556f72f6be"
SELECTIONS = ((41, 1, corpus.RUN), (41, 2, corpus.NEXT), (77, 1, corpus.OTHER))


BASE_NODES = [{"id": "alpha", "label": "alpha_fn()", "source_file": "app.py", "source_location": "L1"},
              {"id": "beta", "label": "beta_fn()", "source_file": "app.py", "source_location": "L2"}]
MISMATCH = {
    "run_mismatch": ("run_id", "f"*64), "revision_mismatch": ("revision", 9),
    "story_mismatch": ("ticket", "story:other-record"), "scope_mismatch": ("scope", "unapproved"),
    "repository_mismatch": ("repository", "unapproved/other"), "commit_mismatch": ("commit", "f"*40),
    "digest_mismatch": ("graph_digest", "f"*64),
}


def fixture_record(scenario, job_id, revision, run):
    """Build private synthetic inputs in the trusted host only."""
    if scenario in ("missing_preserves_session", "spatial_unavailable"):
        return None
    nodes = [dict(item) for item in BASE_NODES]
    edges = [{"source": "alpha", "target": "beta", "relation": "calls", "confidence": "EXTRACTED"}]
    expected_run = corpus.NEXT if job_id == 41 and revision == 2 else corpus.OTHER if job_id == 77 else corpus.RUN
    if scenario in ("stale_run","spatial_stale_run") and (job_id, revision, run) == (41, 1, corpus.NEW_RUN):
        expected_run = corpus.NEW_RUN
    if expected_run != corpus.RUN:
        nodes = [{"id": "other-job" if job_id == 77 else "new-run" if expected_run == corpus.NEW_RUN else "new-revision", "source_file": "app.py"}]
        edges = []
    if scenario.startswith("spatial_") and expected_run == corpus.RUN:
        nodes.extend({"id": name, "source_file": "app.py"} for name in ("gamma", "delta", "epsilon"))
        edges.extend({"source": left, "target": right, "relation": "calls", "confidence": "EXTRACTED"}
                     for left,right in (("beta","gamma"),("gamma","delta"),("alpha","epsilon")))
    if scenario == "spatial_empty":
        nodes, edges = [], []
    if scenario == "missing_field":
        nodes[0].pop("source_location", None)
    if scenario == "unverifiable_reference" and expected_run == corpus.RUN:
        nodes[1] = {"id": "beta", "label": corpus.PRIVATE, "source_file": "not-approved.py"}
    if scenario == "unsafe_metadata":
        nodes[0]["source_file"] = "../outside.py"
        nodes[0]["label"] = corpus.PRIVATE
    graph = {"commit": corpus.COMMIT, "nodes": nodes, "edges": edges}
    record = {"job_id": job_id, "revision": revision, "run_id": expected_run,
              "ticket": f"story:fixture-{job_id}", "scope": corpus.SCOPE, "repository": corpus.REPO, "commit": corpus.COMMIT,
              "graph_digest": policy.digest(graph), "allowed_paths": ["app.py"], "authorized": True}
    if scenario in MISMATCH:
        name, value = MISMATCH[scenario]
        record[name] = value
    if scenario == "unauthorized_metadata":
        record["authorized"] = False
    return {"record": record, "graph": graph}


def synthetic_source():
    raw = DECLARATIONS.read_bytes()
    if sha256(raw).hexdigest() != DECLARATIONS_SHA256:
        raise ValueError("Graphify fixture declaration manifest changed")
    manifest = json.loads(raw)
    source = manifest["source"]
    if sha256(source.encode()).hexdigest() != manifest["source_sha256"]:
        raise ValueError("Graphify fixture declaration source changed")
    functions = {f"L{node.lineno}": node.name for node in ast.parse(source).body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    aliases = {item["id"]: (item["location"], item["name"]) for item in manifest["bindings"]}
    if len(aliases) != len(manifest["bindings"]) or any(functions.get(line) != name
                                                     for line, name in aliases.values()):
        raise ValueError("Graphify fixture aliases lack exact source declarations")
    return manifest["source_file"], source, aliases


def projection(scenario, selection, declarations):
    job_id, revision, run = selection
    fixture = fixture_record(scenario, job_id, revision, run)
    if fixture is None:
        return None
    graph = fixture["graph"]
    ticket = f"story:fixture-{job_id}"
    if fixture["record"] != {"job_id": job_id, "revision": revision, "run_id": run, "ticket": ticket,
                             "scope": corpus.SCOPE, "repository": corpus.REPO, "commit": corpus.COMMIT,
                             "graph_digest": policy.digest(graph), "allowed_paths": ["app.py"],
                             "authorized": True} or graph["commit"] != corpus.COMMIT:
        return None
    path, source, aliases = declarations
    job = {"id": ticket, "revision": revision, "repository": corpus.REPO}
    artifact = graphify_view.seal_graphify_metadata(corpus.SCOPE, job, run, graph, {path: source},
        {"graph_digest": policy.digest(graph), "commit": corpus.COMMIT, "sources": {path: policy.digest(source)}})
    if artifact is None:
        return None
    binding = policy.digest(artifact["identity"])
    for node in artifact["nodes"]:
        location, name = aliases.get(node["id"], (None, None))
        # The legacy browser corpus specifically hides the location of alpha
        # while retaining its verified name. Validate against the independently
        # pinned declaration first, then hide the presentation location below.
        hide_location = (scenario == "missing_field" and node["id"] == "alpha" and
                         "location" not in node and location is not None)
        if node.get("file") != path or location is None or (not hide_location and node.get("location") != location):
            continue
        if scenario == "missing_attestation" and node["id"] == "alpha":
            continue
        if hide_location:
            node["location"] = location
        stamp = binding
        if scenario == "mismatched_attestation" and node["id"] == "alpha":
            stamp = policy.digest({**artifact["identity"], "run": "f" * 64})
        artifact["symbol_attestations"].append({"node": node["id"], "file": path, "location": location,
                                               "binding": stamp, "symbol": name, "kind": "function"})
    public = graphify_view.project_graphify_artifact(artifact)
    if scenario == "missing_field":
        for node in public["nodes"]:
            if node["id"] == "alpha":
                node.pop("location", None)
    return public


def projections(scenario):
    declarations = synthetic_source()
    selections = ((41, 1, corpus.RUN), (41, 1, corpus.NEW_RUN)) if scenario in ("stale_run","spatial_stale_run") else SELECTIONS
    return {"/".join(map(str, selection)): projection(scenario, selection, declarations)
            for selection in selections}
