"""Multi-provider selection and per-agent model routing for Saarang."""
import json
import os
import re
import shutil
import sys

PROVIDERS = ("copilot", "codex", "claude")
AGENT_ROLES = ("planner", "developer", "reviewer", "tester")
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9_.:/-]{1,100}$")

PROVIDER_CATALOG = {
    "copilot": {
        "label": "GitHub Copilot CLI",
        "models": [
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "claude-sonnet-5.5",
            "claude-opus-5.5",
            "gpt-5.6-sol",
            "auto",
        ],
        "default_models": {
            "planner": "gemini-4-neon",
            "developer": "gemini-4-hydrogen",
            "reviewer": "gemini-4-neon",
            "tester": "gemini-4-hydrogen",
        },
    },
    "codex": {
        "label": "Codex CLI",
        "models": ["gpt-6.1-terra", "gpt-5.4", "o3"],
        "default_models": {
            "planner": "gpt-6.1-terra",
            "developer": "gpt-6.1-terra",
            "reviewer": "gpt-6.1-terra",
            "tester": "gpt-6.1-terra",
        },
    },
    "claude": {
        "label": "Claude Code CLI",
        "models": ["claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5"],
        "default_models": {
            "planner": "claude-opus-4-6",
            "developer": "claude-sonnet-4-6",
            "reviewer": "claude-opus-4-6",
            "tester": "claude-sonnet-4-6",
        },
    },
}

_RUNTIME_AGENT_CONFIG = {}


class CodexProvider:
    name = "codex"

    def generate(self, prompt, active, lock_fd, *, model_name=None, effort=None):
        from .project import codex_model

        return codex_model(prompt, active, lock_fd, model_name=model_name, effort=effort)


class CopilotProvider:
    name = "copilot"

    def generate(self, prompt, active, lock_fd, *, model_name=None, effort=None):
        from .project import copilot_model

        return copilot_model(prompt, active, lock_fd, model_name=model_name, effort=effort)


class ClaudeProvider:
    name = "claude"

    def generate(self, prompt, active, lock_fd, *, model_name=None, effort=None):
        from .project import claude_model

        return claude_model(prompt, active, lock_fd, model_name=model_name, effort=effort)


_PROVIDER_CLASSES = {
    "copilot": CopilotProvider,
    "codex": CodexProvider,
    "claude": ClaudeProvider,
}


def validate_agent_config(config):
    """Validate a per-agent provider/model mapping."""
    if not isinstance(config, dict):
        raise ValueError("Agent configuration must be a JSON object")
    unknown = set(config) - set(AGENT_ROLES)
    if unknown:
        raise ValueError("Unknown agent role: " + ", ".join(sorted(unknown)))
    normalized = {}
    for role, entry in config.items():
        if not isinstance(entry, dict) or not set(entry) <= {"provider", "model"}:
            raise ValueError(f"Invalid configuration for {role}")
        provider = entry.get("provider", "").strip().lower()
        if provider not in _PROVIDER_CLASSES:
            raise ValueError(f"Unsupported provider for {role}. Choose copilot, codex or claude")
        model = entry.get("model", "").strip()
        if not model:
            model = PROVIDER_CATALOG[provider]["default_models"][role]
        if not MODEL_PATTERN.fullmatch(model):
            raise ValueError(f"Invalid model name for {role}")
        normalized[role] = {"provider": provider, "model": model}
    return normalized


def set_runtime_agent_config(config):
    """Activate validated per-agent settings in the current process."""
    global _RUNTIME_AGENT_CONFIG
    _RUNTIME_AGENT_CONFIG = validate_agent_config(config) if config else {}
    return dict(_RUNTIME_AGENT_CONFIG)


def _env_agent_config():
    raw = os.getenv("SAARANG_AGENT_CONFIG", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise ValueError("SAARANG_AGENT_CONFIG must be valid JSON") from error
    return validate_agent_config(parsed)


def default_provider_name():
    name = os.getenv("SAARANG_CODING_PROVIDER", os.getenv("SAARANG_PLANNER_PROVIDER", "codex")).strip().lower()
    if name not in _PROVIDER_CLASSES:
        raise ValueError("Set SAARANG_CODING_PROVIDER to copilot, codex or claude")
    return name


def agent_config(saved=None):
    """Resolve effective {provider, model} for every agent role."""
    base_provider = default_provider_name()
    saved_map = validate_agent_config(saved) if saved else dict(_RUNTIME_AGENT_CONFIG)
    env_map = _env_agent_config()
    resolved = {}
    for role in AGENT_ROLES:
        provider = base_provider
        model = PROVIDER_CATALOG[provider]["default_models"][role]
        if role in saved_map:
            provider = saved_map[role]["provider"]
            model = saved_map[role]["model"]
        if role in env_map:
            provider = env_map[role]["provider"]
            model = env_map[role]["model"]
        role_provider = os.getenv(f"SAARANG_{role.upper()}_PROVIDER", "").strip().lower()
        if role_provider:
            if role_provider not in _PROVIDER_CLASSES:
                raise ValueError(f"Unsupported provider for {role}. Choose copilot, codex or claude")
            if role_provider != provider:
                provider = role_provider
                model = PROVIDER_CATALOG[provider]["default_models"][role]
        role_model = os.getenv(f"SAARANG_{role.upper()}_MODEL", "").strip()
        if role_model:
            if not MODEL_PATTERN.fullmatch(role_model):
                raise ValueError(f"Invalid model name for {role}")
            model = role_model
        resolved[role] = {"provider": provider, "model": model}
    return resolved


def role_selection(role="planner", saved=None):
    canonical = {"implementer": "developer", "design": "planner", "build": "developer", "review": "reviewer"}.get(
        role, role
    )
    if canonical not in AGENT_ROLES:
        canonical = "planner"
    return agent_config(saved=saved)[canonical]


def coding_provider(name=None, *, role=None, saved=None):
    if name is not None:
        chosen = name.strip().lower()
        if chosen not in _PROVIDER_CLASSES:
            raise ValueError("Set SAARANG_CODING_PROVIDER to copilot, codex or claude")
        return _PROVIDER_CLASSES[chosen]()
    if role is not None:
        return _PROVIDER_CLASSES[role_selection(role, saved=saved)["provider"]]()
    # When no explicit env override is set, honor saved planner provider if active.
    if ("SAARANG_CODING_PROVIDER" not in os.environ and "SAARANG_PLANNER_PROVIDER" not in os.environ
            and (saved or _RUNTIME_AGENT_CONFIG)):
        chosen = role_selection("planner", saved=saved)["provider"]
        return _PROVIDER_CLASSES[chosen]()
    return _PROVIDER_CLASSES[default_provider_name()]()


def role_fallback_chain(role="developer", *, model_size="medium", saved=None, policy=None):
    """Return ordered (provider, model) fallback candidates for an agent role & tier size."""
    from . import adlc_policy

    sel = role_selection(role, saved=saved)
    primary_provider = sel["provider"]
    primary_model = sel["model"]
    models = adlc_policy.fallback_chain(
        primary_provider, model_size=model_size, primary_model=primary_model, policy=policy
    )
    chain = [(primary_provider, m) for m in models]
    for alt_provider in PROVIDERS:
        if alt_provider != primary_provider and _find_cli(alt_provider):
            alt_models = adlc_policy.fallback_chain(alt_provider, model_size=model_size, policy=policy)
            if alt_models:
                chain.append((alt_provider, alt_models[0]))
    return chain


def generate_with_fallback(prompt, active, lock_fd, *, role="developer", model_size="medium",
                           saved=None, policy=None, effort=None):
    """Invoke primary model and automatically fail over across the ordered fallback chain."""
    chain = role_fallback_chain(role, model_size=model_size, saved=saved, policy=policy)
    errors = []
    for provider_name, model_name in chain:
        try:
            prov = coding_provider(provider_name)
            result = prov.generate(prompt, active, lock_fd, model_name=model_name, effort=effort)
            return result, {"provider": provider_name, "model": model_name, "fallbacks_tried": len(errors)}
        except Exception as error:
            errors.append(f"{provider_name}/{model_name}: {error}")
    raise RuntimeError("All model fallback candidates failed: " + " | ".join(errors))


def _find_cli(name):
    binary = shutil.which(name)
    if not binary and sys.platform == "darwin":
        extra = ["/opt/homebrew/bin", "/usr/local/bin"]
        if name == "codex":
            extra.append("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS")
        binary = shutil.which(name, path=os.pathsep.join(extra))
    return binary


def preflight(saved=None, policy=None):
    """Check CLI availability and policy compliance for every provider and active role."""
    from . import governance

    active_policy = governance.effective_policy(policy)
    resolved = agent_config(saved=saved)
    allowed_providers = set(active_policy["allowed_providers"])

    providers_status = {}
    for name in PROVIDERS:
        binary = _find_cli(name)
        allowed = name in allowed_providers
        providers_status[name] = {
            "label": PROVIDER_CATALOG[name]["label"],
            "installed": bool(binary),
            "binary": binary or "",
            "allowed": allowed,
            "ready": bool(binary) and allowed,
        }

    roles_status = {}
    all_ready = True
    for role, entry in resolved.items():
        issue = None
        try:
            governance.check_agent_policy({role: entry}, active_policy)
        except ValueError as error:
            issue = str(error)
        pinfo = providers_status[entry["provider"]]
        if not issue and not pinfo["installed"]:
            issue = f"{pinfo['label']} binary not installed on host"
        ready = issue is None
        if not ready:
            all_ready = False
        roles_status[role] = {**entry, "ready": ready, "issue": issue}

    return {
        "ready": all_ready,
        "providers": providers_status,
        "roles": roles_status,
    }

