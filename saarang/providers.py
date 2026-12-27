"""One provider selection for the desktop runner and the planner agents."""
import os


class CodexProvider:
    name = "codex"

    def generate(self, prompt, active, lock_fd, *, model_name=None, effort=None):
        from .project import codex_model

        return codex_model(prompt, active, lock_fd, model_name=model_name, effort=effort)


def coding_provider():
    # Accept the planner's original configuration key for existing installations.
    name = os.getenv("SAARANG_CODING_PROVIDER", os.getenv("SAARANG_PLANNER_PROVIDER", "codex"))
    if name != CodexProvider.name:
        raise ValueError("Set SAARANG_CODING_PROVIDER=codex")
    return CodexProvider()
