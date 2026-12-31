"""Seal and read the closed, current-revision Graphify view.

The desktop never queries a Planner checkpoint and its separate Timeline
connection is never used as the Graphify reader.
"""

import re
from hashlib import sha256
from pathlib import Path

from . import policy


PROFILE = "graphify_metadata"
ASSETS = {"saarang/server.py", "saarang/ui/index.html", "saarang/ui/app.js", "saarang/ui/app.css"}
PROFILE_PATHS = ASSETS | {"saarang/store.py", "tests/test_store.py", "tests/test_graphify.py"}
PINNED_IMAGE = "sha256:08decfb3f84b3a43b44c48299b4a6228c5a78a4109b3bcda23f472e37bbab796"


def profile_binding(source, scope, repository, grants):
    """A binding, never a grant. Only the installed local observer is supported."""
    profile = policy.require(grants, "qa_test", "tool")
    image = grants["images"]["developer"]
    if (source != "local" or scope != "repo" or not grants["scopes"] or grants["scopes"][0] != scope
            or profile != {"test_file": "tests/test_store.py", "browser": PROFILE}
            or not image or image["scope"] != scope or image["image"] != PINNED_IMAGE
            or not PROFILE_PATHS <= set(grants["paths"])):
        raise PermissionError("Require the exact authorized local Graphify profile and assets")
    from .graphify_observer import pin

    return {"version": 1, "profile": PROFILE, "repository": repository, "scope": scope,
            "image": image, "reader": sha256(Path(__file__).read_bytes()).hexdigest(), "observer": pin()}


def graphify_identity(scope, job, run_id, commit, graph_digest):
    return {"scope": scope, "ticket": job["id"], "revision": job["revision"],
            "repository": job["repository"], "run": run_id, "commit": commit,
            "graph_digest": graph_digest}


def graphify_path(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]{1,256}", value)
            and not (set(value.split("/")) & {"", ".", "..", ".git"}))


def graphify_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", value)


def graphify_shape(artifact, identity, paths):
    """Accept only the closed public schema, even for stored host records."""
    if (not isinstance(artifact, dict) or set(artifact) != {"version", "identity", "nodes", "edges", "symbol_attestations"}
            or type(artifact["version"]) is not int or artifact["version"] != 1
            or not isinstance(artifact["identity"], dict)
            or type(artifact["identity"].get("revision")) is not int
            or artifact["identity"] != identity or not isinstance(artifact["nodes"], list)
            or not artifact["nodes"] or len(artifact["nodes"]) > 2048
            or not isinstance(artifact["edges"], list) or len(artifact["edges"]) > 8192
            or not isinstance(artifact["symbol_attestations"], list) or len(artifact["symbol_attestations"]) > 2048):
        return False
    ids = set()
    for node in artifact["nodes"]:
        if (not isinstance(node, dict) or not set(node) <= {"id", "file", "location"}
                or not graphify_id(node.get("id")) or node["id"] in ids):
            return False
        if "file" in node and (not graphify_path(node["file"]) or node["file"] not in paths):
            return False
        if "location" in node and ("file" not in node or not isinstance(node["location"], str)
                                   or not re.fullmatch(r"L[1-9][0-9]{0,8}", node["location"])):
            return False
        ids.add(node["id"])
    return all(isinstance(edge, dict) and set(edge) == {"source", "target"}
               and all(graphify_id(value) and value in ids for value in edge.values())
               for edge in artifact["edges"])


def seal_graphify_metadata(scope, job, run_id, graph, source, review_graph):
    """Derive once from already pinned inputs, not at UI request time."""
    import ast
    import json
    from collections import Counter
    from pathlib import PurePosixPath
    from . import policy

    identity = graphify_identity(scope, job, run_id, graph["commit"], policy.digest(graph))
    if (review_graph["graph_digest"] != identity["graph_digest"] or review_graph["commit"] != graph["commit"]
            or review_graph["sources"] != {path: policy.digest(text) for path, text in source.items()}
            or len(graph["nodes"]) > 2048 or len(graph["edges"]) > 8192):
        return None
    nodes, attestations = [], []
    declarations = {}
    identity_digest = policy.digest(identity)
    locations = Counter((node.get("source_file"), node.get("source_location")) for node in graph["nodes"])
    for original in graph["nodes"]:
        node = {"id": original["id"]}
        path, line = original.get("source_file"), original.get("source_location")
        if path and not graphify_path(path):
            return None
        if path and path in source:
            node["file"] = path
            if isinstance(line, str) and re.fullmatch(r"L[1-9][0-9]{0,8}", line):
                node["location"] = line
                if path.endswith(".py") and locations[(path, line)] == 1:
                    if path not in declarations:
                        try:
                            tree = ast.parse(source[path])
                            declarations[path] = {item.lineno: item.name for item in tree.body
                                                  if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
                        except SyntaxError:
                            declarations[path] = {}
                    name = declarations[path].get(int(line[1:]))
                    # Match the pinned extractor's module/function identity and
                    # exact declaration line. Never infer symbols from labels.
                    module = str(PurePosixPath(path).with_suffix("")).replace("/", "_")
                    if name and original["id"] == f"{module}_{name}":
                        attestations.append({"node": node["id"], "file": path, "location": line,
                                             "binding": identity_digest, "symbol": name, "kind": "function"})
        nodes.append(node)
    artifact = {"version": 1, "identity": identity, "nodes": nodes, "symbol_attestations": attestations,
                "edges": [{"source": edge.get("source"), "target": edge.get("target")} for edge in graph["edges"]]}
    if not graphify_shape(artifact, identity, source) or len(json.dumps(artifact).encode()) > 512000:
        return None
    return artifact


def read(db, scope, job, run_id):
    """Read the approved sanitized artifact only; never open a checkpoint."""
    unavailable = {"availability": "unavailable"}
    reader = db.execute("""
        SELECT current_setting('transaction_read_only') = 'on' AS read_only,
               has_any_column_privilege(current_user, 'planner_steps', 'SELECT') AS timeline_access
        """).fetchone()
    if not reader or not reader["read_only"] or reader["timeline_access"]:
        # A Timeline identity, schema owner or writable connection is not
        # a substitute for the separately restricted installed reader.
        return unavailable
    grants = policy.resolve(db, scope, job["repository"])
    policy.require(grants, "trace", "script")
    read = policy.require(grants, "repo_read", "tool")
    if not read.get("local"):
        return unavailable
    row = db.execute("""SELECT spec,spec_hash,graphify_metadata,policy_hash FROM planner_runs
        WHERE id=%s AND scope=%s AND request_id=%s AND revision=%s AND mode='plan'
          AND approved_by IS NOT NULL AND NOT paused""", (run_id, scope, job["id"], job["revision"])).fetchone()
    if not row or not row["graphify_metadata"] or not row["spec"]:
        return unavailable
    plan, artifact = row["spec"], row["graphify_metadata"]
    if (policy.digest(plan) != row["spec_hash"] or row["policy_hash"] != policy.digest(grants)
            or plan.get("policy_hash") != row["policy_hash"] or plan.get("request") != job
            or plan.get("commit") != read.get("commit") or plan.get("source") != "local"):
        return unavailable
    qa = policy.resolve(db, scope, job["repository"], agent="tester")
    if policy.digest(qa) != plan["execution"]["quality_policy_hashes"]["tester"]:
        return unavailable
    if plan["execution"].get("graphify_reader") != profile_binding(
            plan["source"], scope, job["repository"], qa):
        return unavailable
    review_graph = plan["execution"]["review_graph"]
    identity = graphify_identity(scope, job, run_id, plan["commit"], review_graph["graph_digest"])
    if (plan["execution"].get("graphify_metadata") != {"version": 1, "digest": policy.digest(artifact)}
            or not graphify_shape(artifact, identity, set(grants["paths"]) & review_graph["sources"].keys())):
        return unavailable
    return project_graphify_artifact(artifact)


def project_graphify_artifact(artifact):
    """Project an artifact whose identity, authority and shape were already checked."""
    from . import policy

    by_node = {}
    for evidence in artifact["symbol_attestations"]:
        if isinstance(evidence, dict) and graphify_id(evidence.get("node")):
            by_node.setdefault(evidence["node"], []).append(evidence)
    nodes = []
    identity_digest = policy.digest(artifact["identity"])
    for value in artifact["nodes"]:
        node = dict(value)
        claimed = by_node.get(node["id"], [])
        if len(claimed) == 1 and "location" in node:
            evidence = claimed[0]
            symbol = evidence.get("symbol")
            if (set(evidence) == {"node", "file", "location", "binding", "symbol", "kind"}
                    and evidence["binding"] == identity_digest and evidence["file"] == node["file"]
                    and evidence["location"] == node["location"] and evidence["kind"] == "function"
                    # Function kind is already bound by the trusted record;
                    # the wire symbol is the declaration's bare name.
                    and isinstance(symbol, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", symbol)):
                node["symbol"] = symbol
        nodes.append(node)
    return {"availability": "available", "nodes": nodes, "edges": artifact["edges"]}
