"""Derive read-only review obligations from an already authorized snapshot."""
import ast
import json
from collections import defaultdict, deque
from pathlib import Path
import re

from . import policy


# Common discrete record fields. A literal is a source witness, not a claim that
# every producer emits it on every path or that every consumer receives it.
DISCRIMINATORS = {"action", "event", "kind", "mode", "outcome", "phase", "stage", "state", "status", "type"}
ROUTE = re.compile(r"""["'](/[a-z][a-z0-9_/-]+)["']""")
FIELD = re.compile(r"""\.([A-Za-z_]\w*)|\[\s*["']([A-Za-z_]\w*)["']\s*\]""")


def module_name(path):
    return path[:-3].replace("/", ".").removesuffix(".__init__")


def parsed(files):
    return {path: ast.parse(source, filename=path) for path, source in files.items() if path.endswith(".py")}


def imports(path, tree):
    package = path.rsplit("/", 1)[0].split("/") if "/" in path else []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (name.name for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package[:len(package) - node.level + 1] if 0 < node.level <= len(package) else []
            base = ".".join([*parts, *([node.module] if node.module else [])])
            if base:
                yield base
            for alias in node.names:
                yield f"{base}.{alias.name}" if base else alias.name


def implementation():
    """Pin this host helper without registering or granting a new capability."""
    return policy.digest(Path(__file__).read_text(encoding="utf-8"))


def contract_inventory(files):
    """Read only explicit, already-pinned data contracts; never model-supplied code."""
    contracts = []
    for path, text in sorted(files.items()):
        if not path.endswith(".saarang-contract.json"):
            continue
        contract = json.loads(text)
        if (not isinstance(contract, dict) or set(contract) != {"version", "producer", "consumers", "cases"}
                or contract["version"] != 1 or not isinstance(contract["producer"], str)
                or not isinstance(contract["consumers"], list) or not contract["consumers"]
                or not all(isinstance(item, str) for item in contract["consumers"])
                or not {contract["producer"], *contract["consumers"]} <= files.keys()
                or not isinstance(contract["cases"], list) or not contract["cases"]):
            raise PermissionError("A pinned producer contract requires approved producer and consumer sources")
        cases = contract["cases"]
        if any(not isinstance(case, dict) or set(case) != {"witness", "fixture"}
               or not isinstance(case["witness"], dict) or set(case["witness"]) != {"field", "value"}
               or not all(isinstance(value, str) for value in case["witness"].values())
               or not isinstance(case["fixture"], dict)
               for case in cases):
            raise ValueError("Producer contract cases require a source variant and a data fixture")
        contracts.append({"path": path, **contract})
    return contracts



def source_links(files):
    links = set()
    python = parsed(files)
    modules = {module_name(path): path for path in python}
    for path, tree in python.items():
        for module in imports(path, tree):
            target = modules.get(module)
            if target and target != path:
                links.add((path, target, "source:import"))
    routes = defaultdict(list)
    for path, source in files.items():
        if Path(path).suffix in {".py", ".js", ".ts", ".tsx", ".jsx"}:
            for route in set(ROUTE.findall(source)):
                routes[route].append(path)
    for route, paths in routes.items():
        # Shared URL literals are a hint across the client/server boundary, not proof.
        for client in (path for path in paths if not path.endswith(".py")):
            for server in (path for path in paths if path.endswith(".py")):
                links.add((client, server, "source:shared route " + route))
    return links


def pin_graph(graph, files):
    """Keep path edges from Graphify and source-backed import/route evidence."""
    nodes = {node["id"]: node["source_file"] for node in graph["nodes"] if node["source_file"] in files}
    links = source_links(files)
    for edge in graph.get("edges", []):
        source, target = nodes.get(edge["source"]), nodes.get(edge["target"])
        if source and target and source != target:
            links.add((source, target, "graphify:" + str(edge.get("relation") or "related")))
    for contract in contract_inventory(files):
        for consumer in contract["consumers"]:
            links.add((consumer, contract["producer"], "contract:" + contract["path"]))
        links.add((contract["path"], contract["producer"], "source:contract"))
    return {"version": 1, "implementation": implementation(), "commit": graph["commit"],
            "graph_digest": policy.digest(graph), "indexed_paths": sorted(set(nodes.values())),
            "sources": {path: policy.digest(source) for path, source in files.items()},
            "edges": [list(link) for link in sorted(links)]}


def verify_snapshot(graph, commit, files):
    if (not graph or graph.get("version") != 1 or graph.get("implementation") != implementation()
            or graph.get("commit") != commit
            or graph.get("sources") != {path: policy.digest(source) for path, source in files.items()}):
        raise PermissionError("Require the approved review impact graph and exact pinned source; replan and approve")


def story_paths(spec):
    return {path for wave in spec["execution"]["waves"] for task in wave["handoffs"]
            for path in task["read_paths"]}


def selection(spec, candidate=None):
    graph = spec["execution"].get("review_graph")
    if not graph:
        raise PermissionError("Missing approved review impact graph; replan and approve")
    roots = story_paths(spec)
    links = {tuple(edge) for edge in graph["edges"]}
    if candidate is not None:
        if not set(candidate) <= graph["sources"].keys():
            raise PermissionError("Candidate impact source was not in the approved snapshot")
        links.update(source_links(candidate))
    neighbors = defaultdict(set)
    for source, target, _ in links:
        neighbors[source].add(target)
        neighbors[target].add(source)
    paths = set(roots)
    pending = deque(sorted(paths))
    while pending:
        for neighbor in sorted(neighbors[pending.popleft()] - paths):
            paths.add(neighbor)
            pending.append(neighbor)
    if not paths <= graph["sources"].keys():
        raise PermissionError("Impact graph contains an unapproved path")
    return sorted(paths), [list(edge) for edge in sorted(links) if set(edge[:2]) <= paths]


def string_choices(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,) if node.value and len(node.value) <= 80 and "\n" not in node.value else ()
    if isinstance(node, ast.IfExp):
        return (*string_choices(node.body), *string_choices(node.orelse))
    return ()


def producer_variants(files, consumer_fields):
    """Find literal data at record construction and source-resolved call sites."""
    trees = parsed(files)
    signatures = defaultdict(set)
    local = defaultdict(set)
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args.posonlyargs + node.args.args
                method = bool(args and args[0].arg in {"self", "cls"})
                names = tuple(arg.arg for arg in (args[1:] if method else args))
                if set(names) & consumer_fields:
                    signatures[method, node.name].add(names)
                    local[path, method, node.name].add(names)

    variants = {}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            candidates = []
            if isinstance(node, ast.Dict):
                candidates = [(key.value, value) for key, value in zip(node.keys, node.values)
                              if isinstance(key, ast.Constant) and key.value in consumer_fields]
            elif isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
                method = isinstance(node.func, ast.Attribute)
                choices = local.get((path, method, name)) or signatures.get((method, name), ())
                if len(choices) == 1:
                    candidates = list(zip(next(iter(choices)), node.args))
                candidates.extend((kw.arg, kw.value) for kw in node.keywords)
            for field, value in candidates:
                if field not in consumer_fields:
                    continue
                for literal in string_choices(value):
                    key = (path, field, literal)
                    variants[key] = min(value.lineno, variants.get(key, value.lineno))
    return [{"id": f"V{n}", "path": path, "line": line, "field": field, "value": value}
            for n, ((path, field, value), line) in enumerate(sorted(variants.items()), 1)]


def regression_checks(spec, sources, protected, *, candidate=None):
    """Use original unittest methods in impacted files, outside frozen acceptance."""
    paths, _ = selection(spec, candidate)
    assigned = {(check["test_file"], check["test_case"]) for check in spec["acceptance"]}
    result = []
    for path, tree in sorted(parsed({p: sources[p] for p in paths if p != protected
                                      and Path(p).name.startswith("test_")}).items()):
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not any(
                    ast.unparse(base).split(".")[-1] == "TestCase" for base in cls.bases):
                continue
            for method in cls.body:
                if (isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and method.name.startswith("test_") and (path, method.name) not in assigned):
                    result.append({"test_file": path, "test_case": method.name, "line": method.lineno})
    return result


def packet(spec, files, edits, authorized, protected):
    if not set(edits) <= set(files):
        raise PermissionError("Candidate impact source was not in the approved snapshot")
    paths, edges = selection(spec, {**files, **edits})
    if not set(paths) <= set(files) & set(authorized) or not set(edits) <= set(paths):
        raise PermissionError("Relevant impact source is outside the existing review scope")
    source = {path: files[path] for path in paths}
    interface_text = [text for snapshot in (source, {**source, **edits})
                      for path, text in snapshot.items() if not Path(path).name.startswith("test_")]
    fields = {left or right for text in interface_text for left, right in FIELD.findall(text)} & DISCRIMINATORS
    contracts = contract_inventory(source)
    fields.update(case["witness"]["field"] for contract in contracts for case in contract["cases"])
    variants = producer_variants(source, fields)
    def key(item):
        return (item["path"], item["field"], item["value"])
    revised = {key(item): item for item in producer_variants({**source, **edits}, fields)}
    original = {key(item) for item in variants}
    for item in variants:
        item["source_view"] = "baseline"
        item["presence"] = "retained" if key(item) in revised else "removed"
    for item in revised.values():
        if key(item) not in original:
            variants.append({**item, "id": f"V{len(variants) + 1}", "source_view": "candidate", "presence": "added"})
    regressions = regression_checks(spec, files, protected, candidate={**files, **edits})
    if len(variants) > 512 or len(paths) > 128:
        raise PermissionError("Impact inventory exceeds the supported review budget; narrow the story")
    inventory = {"graph": spec["execution"]["review_graph"]["graph_digest"],
                 "paths": paths, "edges": edges, "variants": variants,
                 "regressions": regressions, "protected_test": protected,
                 "contracts": [{"path": c["path"], "producer": c["producer"], "consumers": c["consumers"],
                                "witnesses": [case["witness"] for case in c["cases"]]} for c in contracts],
                 "baseline": policy.digest(source), "candidate": policy.digest(edits),
                 "unindexed_paths": sorted(set(paths) - set(spec["execution"]["review_graph"]["indexed_paths"]))}
    story = {key: spec.get(key) for key in ("goal", "requirements", "acceptance", "exclusions", "scenarios")}
    story["intake"] = {key: spec.get("request", {}).get(key) for key in ("title", "description")}
    story["clarifications"] = {key: text for key, text in spec.get("inputs", {}).items() if key.startswith("answer_")}
    return {"inventory": inventory, "sources": source, "story": story}


def contract_probes(spec, files, grants, profile, *, candidate=None, review_snapshot=None):
    """Independently exercise baseline and candidate on the same source-backed cases."""
    from . import tester

    paths, _ = selection(spec, review_snapshot if review_snapshot is not None else candidate)
    source = {path: files[path] for path in paths}
    contracts = contract_inventory(source)
    if not contracts:
        return []
    if not set(paths) <= set(grants["paths"]):
        raise PermissionError("Producer contract exceeds the configured QA scope")
    fields = {case["witness"]["field"] for contract in contracts for case in contract["cases"]}
    witnesses = {(item["path"], item["field"], item["value"]) for item in producer_variants(source, fields)}
    receipts = []
    for contract in contracts:
        checked = set()
        for number, case in enumerate(contract["cases"], 1):
            witness = case["witness"]
            if (contract["producer"], witness["field"], witness["value"]) not in witnesses:
                raise PermissionError("Producer contract does not cite a discoverable pinned variant")
            fixture = tester.AcceptanceCase.model_validate(case["fixture"])
            if fixture.name in checked:
                raise ValueError("Require distinct producer contract case names")
            checked.add(fixture.name)
            handoff = {"read_paths": paths, "write_paths": [],
                       "checks": [{"id": fixture.check_id, "test_file": ""}]}
            tester.validate_acceptance(tester.AcceptancePlan(cases=[fixture]), handoff, profile.get("browser"))
            if tester.acceptance_target(fixture, profile.get("browser")) not in contract["consumers"]:
                raise PermissionError("Producer contract calls an undeclared consumer")
            current = source if candidate is None else {path: candidate[path] for path in paths}
            observed = tester.observe_acceptance(grants, handoff, current, fixture)
            if not tester.accepts(fixture, observed):
                raise ValueError(f"Producer contract failed: {contract['path']}:{number} ({fixture.name})")
            receipts.append({"path": contract["path"], "case": fixture.name,
                             "witness": witness, "observation_digest": policy.digest(observed)})
    return receipts



def cites(files, path, line, text):
    lines = files.get(path, "").splitlines()
    return 1 <= line <= len(lines) and bool(text.strip()) and text.strip() == lines[line - 1].strip()


def validate_review(evidence, review, edits):
    inventory = review["inventory"]
    files = review["sources"]
    candidate = {**files, **edits}
    requirements = {item["id"] for item in review["story"].get("requirements", [])}
    if not isinstance(evidence, list):
        return False
    covered, variants = set(), set()
    expected = {item["id"]: item for item in inventory["variants"]}
    for item in evidence:
        path = item["path"]
        if (path in covered or not cites(files, path, item["line"], item["source"])
                or item["outcome"] != "reviewed"):
            return False
        covered.add(path)
        for variant in item["variants"]:
            vid = variant["id"]
            producer = expected.get(vid)
            if (vid in variants or not producer or producer["path"] != path
                    or not cites(candidate if producer["source_view"] == "candidate" else files,
                                 path, producer["line"], variant["source"])
                    or not cites(candidate, variant["consumer_path"], variant["consumer_line"],
                                 variant["consumer_source"])
                    or variant["outcome"] == "missing"
                    or (variant["outcome"] == "approved_change" and variant["requirement_id"] not in requirements)):
                return False
            variants.add(vid)
    return covered == set(inventory["paths"]) and variants == expected.keys()
