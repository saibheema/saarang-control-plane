"""Native skill routing and file-backed catalog."""
import hashlib
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CATALOG = frozenset({
    "triage", "grill-with-docs", "grilling", "domain-modeling", "wayfinder", "to-spec",
    "to-tickets", "be-delusional", "factory-waiting", "requirements-checklist",
    "scenario-design", "adaptive-depth", "harness-evidence",
})
CORE = frozenset({
    "intake_review", "handoff_review", "specs", "product_planning",
    "market_analysis", "security_practices", "architecture_choice", "dev_implementation",
    "dev_api_design", "dev_api_implementation", "dev_feature", "dev_security",
    "dev_unit_tests", "dev_verify", "dev_debug", "dev_ponytail", "test_safe_anything",
    "review_code", "review_contract", "review_tests", "review_api", "review_security", "review_feature",
    "test_scenarios", "test_regression", "test_metrics", "test_api", "test_security", "test_feature",
})


def path_for(name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name):
        raise ValueError("Invalid skill name")
    return f"skills/{name}.yaml"


def source(name, reference):
    path_for(name)
    if not re.fullmatch(r"skills/(?:overrides/)?[a-zA-Z0-9_-]+\.yaml", reference):
        raise ValueError(f"Invalid skill path: {name}")
    path = ROOT / reference
    if path.resolve() != path:
        raise ValueError(f"Symlinked skill path: {name}")
    with path.open("rb") as file:
        raw = file.read(65537)
    parse(name, raw)
    return raw


def read(name, reference, expected=None):
    raw = source(name, reference)
    checksum = hashlib.sha256(raw).hexdigest()
    if expected is not None and expected != checksum:
        raise PermissionError(f"Unapproved skill version: {name}")
    return parse(name, raw), checksum


def parse(name, raw):
    if len(raw) > 65536:
        raise ValueError(f"Skill too large: {name}")
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid skill YAML: {name}") from error
    if (not isinstance(data, dict) or data.keys() != {"name", "instructions"}
            or data["name"] != name or not isinstance(data["instructions"], str)
            or not data["instructions"].strip()):
        raise ValueError(f"Invalid skill definition: {name}")
    return data["instructions"]


def migrate_file(name, instructions):
    """Preserve legacy overrides without replacing a file already on disk."""
    reference = path_for(name)
    if (ROOT / reference).exists():
        text, checksum = read(name, reference)
        if text == instructions:
            return reference, checksum
        suffix = hashlib.sha256(instructions.encode()).hexdigest()
        reference = f"skills/overrides/{name}-{suffix}.yaml"
    path = ROOT / reference
    if path.resolve() != path:
        raise ValueError(f"Symlinked skill path: {name}")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as file:
            yaml.safe_dump({"name": name, "instructions": instructions}, file,
                           sort_keys=False, allow_unicode=True)
    text, checksum = read(name, reference)
    if text != instructions:
        raise ValueError(f"Skill migration conflict: {name}")
    return reference, checksum


def phases(request):
    """Select a bounded set of native capabilities from trusted request metadata."""
    if request.skill == "be-delusional":
        return {"rewrite": ["be-delusional"]}
    stages = {
        "triage": ["triage", "grill-with-docs", "grilling", "factory-waiting"],
        "draft": ["to-spec", "adaptive-depth", "harness-evidence"],
        "review": ["requirements-checklist"],
    }
    if request.kind in ("feature", "ticket") and not request.security:
        stages["triage"].append("domain-modeling")
        stages["draft"].extend(["to-tickets", "scenario-design"])
        if request.complex:
            stages["triage"].append("wayfinder")
    return stages


def install(db, scope):
    """Install only into a named repository. Preserve overrides and explicit denials."""
    if not db.execute("SELECT 1 FROM scopes WHERE id=%s AND level='repo'", (scope,)).fetchone():
        raise ValueError("Select an existing repository scope")
    for name in sorted(CATALOG):
        db.execute("""INSERT INTO agent_grants(scope,agent,capability,enabled)
                      VALUES (%s,'planner',%s,true) ON CONFLICT DO NOTHING""", (scope, name))
