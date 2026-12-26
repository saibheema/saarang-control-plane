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


def validate(values):
    if not isinstance(values, dict) or set(values) != set(FIELDS) | {"cloud"} or type(values["cloud"]) is not bool:
        raise ValueError("Check workspace settings")
    if any(not isinstance(values[key], str) or len(values[key]) > 1024 or "\0" in values[key]
           or re.search(r"[\ud800-\udfff]", values[key])
           for key in FIELDS):
        raise ValueError("Check workspace settings")
    config = {key: values[key].strip() for key in FIELDS}
    config["cloud"] = values["cloud"]
    if re.search(r"(?i)(?:\b(?:token|secret|password|api[-_]?key|authorization|credential|bearer)\b|"
                 r"(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{8,}|://[^/\s]+:[^/\s]+@)", config["command"]):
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
            if not project.settings({name: config[key] for key, name in FIELDS.items()}):
                raise ValueError("Select source paths and a test command")
        except project.PlanningError as error:
            raise ValueError(str(error)) from error
    return config


def activate(config):
    """Apply saved values once at desktop launch. Explicit launch variables take precedence."""
    if not isinstance(config, dict) or any(not isinstance(config.get(key), str) or
                                          "\0" in config[key] or re.search(r"[\ud800-\udfff]", config[key])
                                          for key in FIELDS) or type(config.get("cloud")) is not bool:
        raise ValueError("Saved workspace contains invalid settings")
    for key, name in FIELDS.items():
        if config.get(key):
            os.environ.setdefault(name, config[key])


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
