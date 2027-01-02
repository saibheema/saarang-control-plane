"""Scoped catalog for local workspaces and the native planner's versioned grants."""

import json
import os
import re

from . import adlc_policy, governance, linear, project, workspaces
from .store_common import Conflict, digest, encode, event

ROLES = ("planner", "developer", "reviewer", "tester", "delivery")
STAGES = ("all", "feature", "ticket", "bug", "security", "market_analysis", "security_practices",
          "architecture_choice", "api", "retry")
SETTING_KEYS = ("default_branch", "stack", "policy_path", "test_command")
KEY = "configurables_v1"
SKILL_PREFIX = "catalog_skill:"


def _skill_definition(raw):
    """Use a portable YAML block scalar in the standard-library desktop build."""
    if not isinstance(raw, str) or len(raw) > 16000:
        raise ValueError("Use a YAML skill of up to 16,000 characters")
    raw = raw.replace("\r\n", "\n").strip()
    if re.search(r"[\x00-\x08\x0b-\x1f\ud800-\udfff]", raw):
        raise ValueError("Remove control characters from the skill")
    lines = raw.split("\n")
    name = re.fullmatch(r"name: +([a-zA-Z0-9_-]{1,128}) *", lines[0])
    if not name or len(lines) < 3 or not re.fullmatch(r"instructions: +\|-? *", lines[1]):
        raise ValueError("Use a name followed by instructions: |- and an indented block")
    body = lines[2:]
    if any(line and not line.startswith("  ") for line in body):
        raise ValueError("Indent each instruction by at least two spaces")
    instructions = "\n".join(line[2:] for line in body).strip()
    if not instructions:
        raise ValueError("Enter at least one instruction")
    if governance.redact_secrets(raw) != raw:
        raise ValueError("Keep credentials out of skill definitions")
    return name[1], instructions, raw


def _create_skill(db, data, payload):
    if payload.get("revision") != digest(data):
        raise Conflict("Configuration changed. Reload to review the latest assignments.")
    name, instructions, raw = _skill_definition(payload.get("yaml"))
    if name.casefold() == "graphify" or any(item["name"].casefold() == name.casefold() for item in data["catalog"]):
        raise Conflict("This name is already in the catalog. Choose a distinct skill name.")
    if data["mode"] == "planner":
        from planner import versions

        versions.publish(db, name, "skill", source=raw.encode())
    else:
        definition = {"name": name, "kind": "skill", "agent": "planner", "instructions": instructions}
        db.execute("INSERT INTO saarang_kv VALUES (?,?)", (SKILL_PREFIX + name, encode(definition)))
    return name


def _local_catalog(db, store):
    store._ensure_kv_table(db)
    row = db.execute("SELECT v FROM saarang_kv WHERE k=?", (KEY,)).fetchone()
    bindings = json.loads(row["v"]) if row else []
    entries = store._workspaces(db)
    repository = linear.configured_repository()
    if repository and not any(ws["repository"].lower() == repository for ws in entries):
        entries.append(workspaces.validate_workspace({"repository": repository}))
    scopes = {}
    for ws in entries:
        parent = None
        for level in ("org", "division", "project", "repository"):
            name = ws[level]
            if not name:
                continue
            level = "repo" if level == "repository" else level
            key = f"{parent or ''}/{level}:{name.casefold()}"
            scopes[key] = {"id": key, "name": name, "level": level, "parent": parent}
            parent = key
        scopes[parent]["workspace"] = ws
    catalog = [{"name": name, "kind": "skill", "agent": "planner"} for name in adlc_policy.AVAILABLE_SKILLS]
    catalog.extend(json.loads(row["v"]) for row in db.execute(
        "SELECT v FROM saarang_kv WHERE k GLOB 'catalog_skill:*' ORDER BY k"))
    if os.getenv("SAARANG_GRAPHIFY_IMAGE", "").strip():
        catalog.append({"name": "graphify", "kind": "tool", "agent": "planner", "default": True})
    catalog.append({"name": "test_command", "kind": "script", "agent": "tester"})
    command = os.getenv("SAARANG_TEST_COMMAND", "")
    try:
        project.validate_command(command)
    except project.PlanningError:
        command = ""
    return {"mode": "workspace", "scopes": list(scopes.values()), "catalog": catalog,
            "bindings": [b for b in bindings if b["scope"] in scopes], "roles": ROLES[:4],
            "stages": [], "command": command}


def _lineage(scopes, scope):
    by_id = {item["id"]: item for item in scopes}
    lineage = []
    while scope:
        current = by_id[scope]
        lineage.insert(0, current["id"])
        scope = current["parent"]
    return lineage


def _effective_local(profile, repo):
    lineage = _lineage(profile["scopes"], repo["id"])
    assigned = [b for scope in lineage for b in profile["bindings"] if b["scope"] == scope]
    disabled = {b["name"] for b in assigned if not b["enabled"]}
    skill_names = {item["name"] for item in profile["catalog"] if item["kind"] == "skill"}
    skills = sorted({b["name"] for b in assigned if b["name"] in skill_names} - disabled)
    instructions = {item["name"]: item["instructions"] for item in profile["catalog"]
                    if item["name"] in skills and "instructions" in item}
    commands = [b["command"] for b in assigned if b["name"] == "test_command"]
    return {"skills": skills, "instructions": instructions, "graphify": "graphify" not in disabled,
            "test_command": commands[-1] if commands else repo["workspace"].get("test_command", "")}


def local_profile(db, store, repository):
    """Capture the effective options once per new repository job."""
    profile = _local_catalog(db, store)
    repo = next((item for item in profile["scopes"] if item["level"] == "repo"
                 and item["name"].casefold() == repository.casefold()), None)
    return _effective_local(profile, repo) if repo else {}


def workspace_defaults(db, store):
    profile = _local_catalog(db, store)
    entries = []
    for scope in profile["scopes"]:
        if scope["level"] != "repo":
            continue
        settings = _effective_local(profile, scope)
        entries.append({**scope["workspace"], "skills": settings["skills"],
                        "test_command": settings["test_command"]})
    return entries


def _planner_catalog(db, scope):
    from planner import policy

    repo = db.execute("SELECT repository FROM scopes WHERE id=%s", (scope,)).fetchone()
    if not repo or not repo["repository"]:
        raise PermissionError("Select a configured planner repository")
    lineage = policy.resolve(db, scope, repo["repository"])["scopes"]
    scopes = db.execute("""SELECT id, level, parent, coalesce(repository,id) AS name
                           FROM scopes WHERE id=ANY(%s) ORDER BY array_position(%s::text[],id) DESC""",
                        (lineage, lineage)).fetchall()
    catalog = db.execute("""SELECT c.name, c.kind, array_agg(v.version ORDER BY v.version DESC)
                          FILTER (WHERE v.active) AS versions
                          FROM capabilities c LEFT JOIN capability_versions v ON v.capability=c.name
                          GROUP BY c.name,c.kind ORDER BY c.kind,c.name""").fetchall()
    bindings = db.execute("""SELECT g.scope,g.agent,g.capability AS name,g.enabled,p.version,
                           ARRAY(SELECT stage FROM planner_skills s WHERE s.scope=g.scope AND s.agent=g.agent
                                 AND s.capability=g.capability ORDER BY stage) AS stages
                           FROM agent_grants g LEFT JOIN agent_releases p USING (scope,agent,capability)
                           WHERE g.scope=ANY(%s) ORDER BY g.scope,g.agent,g.capability""", (lineage,)).fetchall()
    return {"mode": "planner", "scopes": scopes, "catalog": catalog, "bindings": bindings,
            "roles": ROLES, "stages": STAGES}


def _check_change(data, payload):
    if payload.get("revision") != digest(data):
        raise Conflict("Configuration changed. Reload to review the latest assignments.")
    scope = next((s for s in data["scopes"] if s["id"] == payload.get("scope")), None)
    if not scope:
        raise ValueError("Choose an existing scope")
    name, agent = payload.get("name"), payload.get("agent")
    item = next((item for item in data["catalog"] if item["name"] == name), None)
    if not item or agent not in data["roles"] or item.get("agent", agent) != agent:
        raise ValueError("Choose a catalog item and compatible agent")
    action = payload.get("action")
    if action not in ("assign", "deny", "reset"):
        raise ValueError("Choose assign, deny or reset")
    if action == "assign" and agent == "delivery" and item["kind"] == "skill":
        raise ValueError("Choose a planning, development, review or QA agent for a skill")
    if action == "assign" and data["mode"] == "planner" and not item.get("versions"):
        raise ValueError("This capability has no active version")
    if data["mode"] == "planner" and name == "trace" and agent == "planner":
        raise ValueError("Planner history requires the trace script")
    ancestors = _lineage(data["scopes"], scope["id"])[:-1]
    if action == "assign" and any(
            b["name"] == name and b["agent"] == agent and not b["enabled"] and b["scope"] in ancestors
            for b in data["bindings"]):
        raise Conflict("A parent scope denies this capability")
    return scope, item


def _save_local(db, data, payload):
    scope, item = _check_change(data, payload)
    name, agent, action = item["name"], payload["agent"], payload["action"]
    if name == "test_command" and action != "reset":
        command = payload.get("command")
        if action != "assign" or not isinstance(command, str) or not command.strip() or len(command) > 1024:
            raise ValueError("Enter the workspace test command")
        if any(ord(c) < 32 for c in command) or re.search(r"[\ud800-\udfff]", command):
            raise ValueError("Use a single-line command")
        project.validate_command(command)
    bindings = [b for b in data["bindings"] if (b["scope"], b["name"]) != (scope["id"], name)]
    if action != "reset":
        binding = {"scope": scope["id"], "name": name, "agent": agent, "enabled": action == "assign"}
        if name == "test_command":
            binding["command"] = command.strip()
        bindings.append(binding)
    db.execute("INSERT OR REPLACE INTO saarang_kv VALUES(?,?)", (KEY, encode(bindings)))


def _save_planner(db, data, payload):
    scope, item = _check_change(data, payload)
    key = (scope["id"], payload["agent"], item["name"])
    action = payload["action"]
    if action == "reset":
        db.execute("DELETE FROM planner_skills WHERE scope=%s AND agent=%s AND capability=%s", key)
        db.execute("DELETE FROM agent_grants WHERE scope=%s AND agent=%s AND capability=%s", key)
        return
    version = payload.get("version")
    if version is not None and (type(version) is not int or version not in (item["versions"] or [])):
        raise ValueError("Select an active version")
    stages = payload.get("stages", [])
    if not isinstance(stages, list) or any(s not in STAGES for s in stages):
        raise ValueError("Choose a supported stage")
    if stages and item["kind"] != "skill":
        from planner import policy, tools
        if item["name"] in tools.BUILTIN_TOOLS or item["name"] in policy.script_files():
            raise ValueError("Built-in tools and scripts have fixed stages")
    db.execute("""INSERT INTO agent_grants(scope,agent,capability,enabled) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (scope,agent,capability) DO UPDATE SET enabled=excluded.enabled""",
               (*key, action == "assign"))
    db.execute("DELETE FROM agent_releases WHERE scope=%s AND agent=%s AND capability=%s", key)
    if version is not None:
        db.execute("INSERT INTO agent_releases VALUES (%s,%s,%s,%s)", (*key, version))
    db.execute("DELETE FROM planner_skills WHERE scope=%s AND agent=%s AND capability=%s", key)
    for stage in sorted(set(stages)):
        db.execute("INSERT INTO planner_skills(scope,agent,capability,stage) VALUES (%s,%s,%s,%s)", (*key, stage))


def _workspace_update(db, store, data, payload):
    if payload.get("revision") != digest(data):
        raise Conflict("Configuration changed. Reload to review the latest assignments.")
    scope = next((s for s in data["scopes"] if s["id"] == payload.get("scope")), None)
    if not scope or scope["level"] != "repo":
        raise ValueError("Select a repository")
    settings = payload.get("settings")
    fields = (*SETTING_KEYS, "org", "division", "project")
    if not isinstance(settings, dict) or set(settings) != set(fields) or any(
            not isinstance(value, str) or len(value) > 1024 or any(ord(c) < 32 for c in value)
            or re.search(r"[\ud800-\udfff]", value)
            for value in settings.values()):
        raise ValueError("Check the workspace settings")
    if not re.fullmatch(r"[a-zA-Z0-9_./-]+", settings["default_branch"]) or ".." in settings["default_branch"]:
        raise ValueError("Use a valid default branch")
    if not re.fullmatch(r"[a-zA-Z0-9_./-]+", settings["policy_path"]) or set(
            settings["policy_path"].split("/")) & {"", ".", ".."}:
        raise ValueError("Use a repository-relative policy path")
    for value in settings.values():
        project.validate_command(value)
    store._save_workspace_entry(db, {**scope["workspace"], **settings})


def configure(store, planner_scope, principal, payload=None):
    """Read or atomically mutate the catalog and assignments, rejecting stale edits."""
    editable = principal.can("manage_policy")
    if payload is not None and not editable:
        raise PermissionError("Only administrators can edit configurations")
    if planner_scope:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.rows import dict_row
        from planner import trace

        try:
            if payload is None:
                conn = trace.read_connection()
            else:
                url = os.environ["SAARANG_PLANNER_DB"]
                options = conninfo_to_dict(url).get("options", "")
                conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=2,
                                       options=options + " -c statement_timeout=3000 -c lock_timeout=2000")
            with conn as db:
                if payload is not None:
                    db.execute("""LOCK TABLE capabilities, agent_grants, agent_releases, planner_skills
                                  IN SHARE ROW EXCLUSIVE MODE""")
                data = _planner_catalog(db, planner_scope)
                if payload is not None:
                    if payload.get("action") == "create_skill":
                        _create_skill(db, data, payload)
                    else:
                        _save_planner(db, data, payload)
                    data = _planner_catalog(db, planner_scope)
        except (psycopg.Error, KeyError) as error:
            raise RuntimeError("Planner configuration unavailable") from error
    else:
        with store.transaction() as db:
            data = _local_catalog(db, store)
            if payload is not None:
                name = payload.get("name")
                if payload.get("action") == "create_skill":
                    name = _create_skill(db, data, payload)
                elif payload.get("action") == "workspace":
                    _workspace_update(db, store, data, payload)
                else:
                    _save_local(db, data, payload)
                event(db, None, "configuration_changed", {
                    "actor": principal.subject, "scope": payload.get("scope"), "action": payload["action"],
                    "capability": name, "agent": payload.get("agent"),
                })
                data = _local_catalog(db, store)
    return {**data, "revision": digest(data), "editable": editable}
