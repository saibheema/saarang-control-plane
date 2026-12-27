"""Planner policy is evaluated by the host before any model or research request."""
import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import images, skills, spec, tools, versions


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    kind: Literal["feature", "ticket", "bug", "security"]
    security: bool = False
    market: Literal["auto", "required", "skip"] = "auto"
    customer_facing: bool | None = None
    public_topic: str = Field(default="", max_length=160)
    layer: str = Field(default="", max_length=80)
    criteria: list[str] = Field(default_factory=list)
    complex: bool = False
    api: bool = False
    hawkeye_script: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    hawkeye_public_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    github_issue: int | None = Field(default=None, ge=1, le=2147483647)
    metrics: list[spec.Metric] = Field(default_factory=list, max_length=20)
    skill: Literal["be-delusional", "bedelusional"] | None = None

    @model_validator(mode="after")
    def validate_context(self):
        if bool(self.hawkeye_script) != bool(self.hawkeye_public_key):
            raise ValueError("Pin both the Hawkeye script and its verifier public key")
        if len({metric.name for metric in self.metrics}) != len(self.metrics):
            raise ValueError("Metric names must be unique")
        if self.skill == "bedelusional":
            self.skill = "be-delusional"
        if self.skill and (self.security or self.kind == "security" or self.layer):
            raise ValueError("Keep security remediation and architecture decisions on the standard route")
        if self.layer and (not self.criteria or any(not item.strip() for item in self.criteria)):
            raise ValueError("Supply decision criteria for the proposed layer")
        if self.criteria and not self.layer:
            raise ValueError("Name the layer to evaluate")
        if self.kind == "security" or self.security:
            if self.market == "required":
                raise ValueError("Security remediation requires defensive research")
        return self


def route(request, grants=None):
    result = base_route(request)
    if grants is None:
        grants = {"grants": {}, "skills": []}
    selected = result["skills"]
    extensions = []
    stages = {"all", request.kind, result["research"], *selected}
    for assignment in grants["skills"]:
        name = assignment["capability"]
        if assignment["stage"] not in stages:
            continue
        grant = grants["grants"].get(name)
        if grant and grant["kind"] in ("tool", "script"):
            if name in tools.BUILTIN_TOOLS or name in script_files():
                raise PermissionError("Built-in tools and scripts have fixed execution stages")
            if name not in extensions:
                extensions.append(name)
        elif name not in selected:
            selected.append(name)
    result["extensions"] = extensions

    def inactive(name):
        grant = grants["grants"].get(name)
        return grant and grant["kind"] == "skill" and grant["enabled"] and grant["version"] is None

    skipped = set()
    for group in [selected, *result["native"].values()]:
        for name in list(group):
            if inactive(name):
                group.remove(name)
                skipped.add(name)
    if result["research"] == "market_analysis" and inactive("market_analysis"):
        skipped.add("market_analysis")
        result["research"] = None
    if result["research"] and not request.public_topic:
        result["questions"].append("Provide a public research topic without private issue or repository details.")
    result["skipped_skills"] = sorted(skipped)
    result["skipped_extensions"] = [
        name for name in extensions if grants["grants"][name]["enabled"]
        and grants["grants"][name]["version"] is None
    ]
    result["extensions"] = [name for name in extensions if name not in result["skipped_extensions"]]
    return result


def base_route(request):
    native = skills.phases(request)
    if request.skill:
        return {"skills": [], "native": native, "research": None, "questions": []}
    selected = ["specs"]
    research = None
    questions = []
    if request.kind == "security" or request.security:
        research = "security_practices"
    elif request.kind in ("feature", "ticket"):
        selected.append("product_planning")
        if request.market == "required" or (request.market == "auto" and request.customer_facing):
            research = "market_analysis"
        elif request.kind == "feature" and request.market == "auto" and request.customer_facing is None:
            questions.append("Is this a customer-facing feature or an internal change?")
    elif request.market == "required":
        research = "market_analysis"
    if request.layer:
        selected.append("architecture_choice")
    return {"skills": selected, "native": native, "research": research, "questions": questions}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def script_files():
    root = Path(__file__).parent
    files = {name: root / (name + ".py") for name in
             ("policy", "graphify_index", "spec", "flow", "tools", "skills", "versions", "dispatch",
              "images", "trace", "memory", "build", "developer", "router", "reviewer", "tester", "delivery")}
    files["intake_guard"] = root.parent / "saarang" / "intake_review.py"
    return files


def scripts():
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in script_files().items()}


def migrate_catalog(db):
    """Preserve the last registered version and its grants from the one-row catalog."""
    db.execute("LOCK TABLE capabilities IN ACCESS EXCLUSIVE MODE")
    columns = {row["attname"] for row in db.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid='capabilities'::regclass AND NOT attisdropped")}
    if "version" not in columns:
        return
    for row in db.execute("SELECT * FROM capabilities").fetchall():
        name, kind, version = row["name"], row["kind"], row["version"]
        if kind == "skill":
            reference = row.get("skill_path")
            if not reference:
                reference, _ = skills.migrate_file(name, row["instructions"])
            source = skills.source(name, reference)
            if row.get("digest") and hashlib.sha256(source).hexdigest() != row["digest"]:
                raise PermissionError(f"Unapproved skill file during migration: {name}")
            versions.publish(db, name, kind, source=source, initial=version)
        elif kind == "tool":
            versions.publish(db, name, kind, initial=version)
        else:
            path = script_files().get(name)
            source = path.read_bytes() if path else None
            if not source or hashlib.sha256(source).hexdigest() != row["digest"]:
                reference = row["digest"] + ".py"
                if (versions.root() / reference).is_file():
                    source = versions.artifact({"artifact_path": reference, "digest": row["digest"]})
                else:
                    # A prior checksum alone cannot recover a lost executable.
                    db.execute("""INSERT INTO capability_versions(capability,version,active,settings)
                                  VALUES (%s,%s,false,jsonb_build_object('legacy_digest',%s::text))""",
                               (name, version, row["digest"]))
                    continue
            versions.publish(db, name, kind, source=source, initial=version)
    db.execute("""ALTER TABLE capabilities DROP COLUMN version, DROP COLUMN digest,
                  DROP COLUMN IF EXISTS skill_path, DROP COLUMN IF EXISTS instructions""")


def setup(db):
    with db.transaction():
        db.execute(Path(__file__).with_name("schema.sql").read_text())
        migrate_catalog(db)
        for name in sorted(skills.CORE | skills.CATALOG):
            versions.publish(db, name, "skill", source=skills.source(name, skills.path_for(name)), initial=1)
        for name, path in script_files().items():
            versions.publish(db, name, "script", source=path.read_bytes(), initial=1)
        for name in sorted(tools.BUILTIN_TOOLS - {"dev_test", "qa_test"}):
            versions.publish(db, name, "tool", initial=1)


def resolve(db, scope, repository, agent="planner"):
    rows = db.execute("""
        WITH RECURSIVE lineage AS (
            SELECT *, 1 AS depth FROM scopes WHERE id=%s AND repository=%s
            UNION ALL
            SELECT s.*, l.depth+1 FROM scopes s JOIN lineage l ON l.parent=s.id WHERE l.depth<4
        )
        SELECT id,level FROM lineage ORDER BY depth
        """, (scope, repository)).fetchall()
    if [row["level"] for row in rows] != ["repo", "project", "division", "org"]:
        raise PermissionError("Repository requires an exact org, division, project and repo lineage")
    scopes = [row["id"] for row in rows]
    grants = db.execute("""
        WITH permissions AS (
            SELECT g.capability, bool_and(g.enabled) AS enabled,
                   (array_agg(p.version ORDER BY array_position(%s::text[], g.scope))
                    FILTER (WHERE p.version IS NOT NULL))[1] AS selected
            FROM agent_grants g LEFT JOIN agent_releases p USING (scope,agent,capability)
            WHERE g.scope=ANY(%s) AND g.agent=%s GROUP BY g.capability
        )
        SELECT c.name,c.kind,v.version,v.artifact_path,v.digest,v.settings,p.enabled
        FROM permissions p JOIN capabilities c ON c.name=p.capability
        LEFT JOIN active_capabilities latest ON latest.capability=c.name
        LEFT JOIN capability_versions v ON v.capability=c.name AND v.active
             AND v.version=coalesce(p.selected,latest.version)
        ORDER BY c.name
        """, (scopes, scopes, agent)).fetchall()
    paths = db.execute("SELECT path FROM planner_paths WHERE scope=%s ORDER BY path", (scope,)).fetchall()
    skills = db.execute("""SELECT capability, stage FROM planner_skills
        WHERE scope=ANY(%s) AND agent=%s ORDER BY stage,capability""", (scopes, agent)).fetchall()
    return {"scopes": scopes, "grants": {row["name"]: row for row in grants},
            "paths": [row["path"] for row in paths], "skills": skills,
            "images": images.resolve(db, scopes)}


def require(policy, name, kind):
    grant = policy["grants"].get(name)
    if not grant or not grant["enabled"] or grant["kind"] != kind:
        raise PermissionError(f"Planner {kind} denied: {name}")
    if grant["version"] is None:
        raise PermissionError(f"No active version of required {kind}: {name}")
    if kind == "skill":
        return skills.parse(name, versions.artifact(grant))
    if kind == "script" or (kind == "tool" and name not in tools.BUILTIN_TOOLS):
        raw = versions.artifact(grant)
        host_script = name in script_files() and name not in ("intake_guard", "graphify_index")
        if host_script and grant["digest"] != scripts()[name]:
            raise PermissionError(f"Planner runtime does not match {name} v{grant['version']}")
        return raw
    return tools.validate_settings(name, grant["settings"])
