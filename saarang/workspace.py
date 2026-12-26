"""Local, non-secret desktop settings. Credentials stay in Keychain and GitHub CLI."""
import os
import re

from . import linear, project


FIELDS = {
    "repository": "SAARANG_REPOSITORY",
    "team": "LINEAR_TEAM_ID",
    "files": "SAARANG_PLAN_FILES",
    "protected": "SAARANG_TEST_FILES",
    "command": "SAARANG_TEST_COMMAND",
    "image": "SAARANG_TEST_IMAGE",
    "cases": "SAARANG_CASES_FILE",
}


def validate(values, check_files=True):
    if not isinstance(values, dict) or set(values) != set(FIELDS) | {"cloud"} or type(values["cloud"]) is not bool:
        raise ValueError("Check workspace settings")
    if any(not isinstance(values[key], str) or len(values[key]) > 1024 or "\0" in values[key]
           or re.search(r"[\ud800-\udfff]", values[key])
           for key in FIELDS):
        raise ValueError("Check workspace settings")
    config = {key: values[key].strip() for key in FIELDS}
    config["cloud"] = values["cloud"]
    if re.search(r"(?i)(?:(?:^|[^a-z0-9])(?:token|secret|password|key|api[-_]?key|authorization|credential|bearer)"
                 r"(?:$|[^a-z0-9])|(?:gh[pousr]_|github_pat_|lin_api_|sk-)[a-z0-9_-]{8,}|"
                 r"://[^/\s]+:[^/\s]+@)", config["command"]):
        raise ValueError("Keep credentials out of test commands")
    if config["repository"]:
        repository = linear.configured_repository(config["repository"])
        if not repository:
            raise ValueError("Use a GitHub repository in owner/repository format")
        config["repository"] = repository
    if config["team"]:
        team = linear.configured_team(config["team"])
        if not team or not config["repository"]:
            raise ValueError("Use a Linear team UUID and select its GitHub repository")
        config["team"] = team
    if any(config[key] for key in ("files", "command", "image", "cases", "protected")):
        if not config["repository"] or not config["files"] or not config["command"]:
            raise ValueError("Select a repository, source paths and test command")
        try:
            env = {name: config[key] for key, name in FIELDS.items()}
            if not check_files:
                env["SAARANG_CASES_FILE"] = ""
            if not project.settings(env):
                raise ValueError("Select source paths and a test command")
        except project.PlanningError as error:
            raise ValueError(str(error)) from error
    return config


def activate(config):
    """Apply saved values once at desktop launch. Explicit launch variables take precedence."""
    config = validate(config, check_files=False)
    overrides = []
    for key, name in FIELDS.items():
        if name in os.environ and os.environ[name] != config[key]:
            overrides.append(name)
        if config.get(key):
            os.environ.setdefault(name, config[key])
    return overrides


def check_repository(repository, active):
    name = linear.configured_repository(repository) if isinstance(repository, str) else None
    if not name:
        raise ValueError("Use a GitHub repository in owner/repository format")
    try:
        info = project.github("repos/" + name, active)
        if (info["full_name"].lower() != name or info["archived"] is not False
                or not isinstance(info["default_branch"], str) or not info["default_branch"].strip()):
            raise ValueError("Select an active GitHub repository")
        return {"repository": name, "branch": info["default_branch"]}
    except (project.PlanningError, OSError, KeyError, TypeError, AttributeError) as error:
        raise ValueError("Check GitHub CLI sign-in and repository access") from error
