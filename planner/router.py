"""Deterministic routing from approved handoff metadata and actual attempt history."""
import re

from . import policy, tools

DEFAULTS = {"standard": tools.DEFAULT_MODEL, "advanced": tools.DEFAULT_MODEL,
            "max_files": 2, "max_checks": 5, "max_bytes": 32000, "issue_retries": 0}


def validate(settings):
    if settings.keys() - DEFAULTS.keys():
        raise ValueError("Unknown developer router setting")
    if "issue_retries" in settings and (type(settings["issue_retries"]) is not int
                                      or settings["issue_retries"] not in (1, 2)):
        raise ValueError("Expected one or two corrections per issue")
    for name in ("standard", "advanced"):
        if name in settings and (not isinstance(settings[name], str)
                                 or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", settings[name])):
            raise ValueError("Invalid developer model name")
    for name in ("max_files", "max_checks", "max_bytes"):
        if name in settings and (type(settings[name]) is not int or not 1 <= settings[name] <= 512000):
            raise ValueError("Expected a positive routing limit")


def choose(settings, context, task, source, attempt):
    from saarang.providers import role_selection

    dev_default = role_selection("developer")["model"]
    limits = {**DEFAULTS, "standard": dev_default, "advanced": dev_default, **settings}
    reasons = []
    if context["security"]:
        reasons.append("security")
    if context["complex"]:
        reasons.append("complex_request")
    if len(task["write_paths"]) > limits["max_files"]:
        reasons.append("file_count")
    if len(task["checks"]) > limits["max_checks"]:
        reasons.append("acceptance_count")
    if sum(len(text.encode()) for text in source.values()) > limits["max_bytes"]:
        reasons.append("source_size")
    if attempt > 1:
        reasons.append("retry")
    tier = "advanced" if reasons else "standard"
    return {"tier": tier, "model": limits[tier], "effort": "medium" if reasons else "low",
            "reasons": reasons or ["bounded_handoff"]}


ROLE_SKILLS = {
    "developer": ("dev_implementation", "dev_ponytail", "dev_unit_tests", "dev_verify"),
    "reviewer": ("review_code", "review_contract", "review_tests"),
    "tester": ("test_scenarios", "test_regression", "test_metrics", "test_safe_anything"),
}


def instructions(grants, kind, context, retry=False, role="developer"):
    names = list(ROLE_SKILLS[role])
    prefix = {"developer": "dev", "reviewer": "review", "tester": "test"}[role]
    stages = {"all", kind}
    if kind == "feature":
        names.append(prefix + "_feature")
    if context["api"]:
        names.extend(["dev_api_design", "dev_api_implementation"] if role == "developer" else [prefix + "_api"])
        stages.add("api")
    if context["security"]:
        names.append(prefix + "_security")
        stages.add("security")
    if retry and role == "developer":
        names.append("dev_debug")
        stages.add("retry")
    for item in grants["skills"]:
        name = item["capability"]
        if item["stage"] in stages and name not in names:
            grant = grants["grants"].get(name)
            if grant and grant["enabled"] and grant["version"] is None:
                continue
            names.append(name)
    text = [policy.require(grants, name, "skill") for name in names]
    return "\n".join(text), {name: grants["grants"][name]["version"] for name in names}
