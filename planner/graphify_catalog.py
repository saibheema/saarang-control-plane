"""Fixed synthetic Graphify QA harness. Its receipts are offline proofs, never live QA."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator



PROFILE = "graphify_metadata"
PINNED_IMAGE = "sha256:08decfb3f84b3a43b44c48299b4a6228c5a78a4109b3bcda23f472e37bbab796"
HTTP = {"authorized", "unauthorized_metadata", "invalid_token", "foreign_host", "foreign_origin",
        "run_mismatch", "revision_mismatch", "story_mismatch", "scope_mismatch",
        "repository_mismatch", "commit_mismatch", "digest_mismatch", "unsafe_metadata", "read_only"}
BROWSER = {"navigation", "directions", "missing_preserves_session", "missing_field",
           "stale_job", "stale_revision", "preserves_controls", "unverifiable_reference"}


# Match reviewed check names, never a revision-local display ID such as A21.
NAMED_CHECKS = {
    "test_dependency_graph_authorized_navigation": ("browser", "navigation"),
    "test_dependency_graph_directed_references": ("browser", "directions"),
    "test_dependency_graph_missing_preserves_session": ("browser", "missing_preserves_session"),
    "test_dependency_graph_missing_field": ("browser", "missing_field"),
    "test_dependency_graph_unauthorized_metadata": ("http", "unauthorized_metadata"),
    "test_dependency_graph_rejects_invalid_token": ("http", "invalid_token"),
    "test_dependency_graph_rejects_foreign_host": ("http", "foreign_host"),
    "test_dependency_graph_rejects_foreign_origin": ("http", "foreign_origin"),
    "test_dependency_graph_run_mismatch": ("http", "run_mismatch"),
    "test_dependency_graph_revision_mismatch": ("http", "revision_mismatch"),
    "test_dependency_graph_story_mismatch": ("http", "story_mismatch"),
    "test_dependency_graph_scope_mismatch": ("http", "scope_mismatch"),
    "test_dependency_graph_repository_mismatch": ("http", "repository_mismatch"),
    "test_dependency_graph_commit_mismatch": ("http", "commit_mismatch"),
    "test_dependency_graph_digest_mismatch": ("http", "digest_mismatch"),
    "test_dependency_graph_rejects_unsafe_metadata": ("http", "unsafe_metadata"),
    "test_dependency_graph_read_only_boundary": ("http", "read_only"),
    "test_dependency_graph_stale_job_response": ("browser", "stale_job"),
    "test_dependency_graph_stale_revision_response": ("browser", "stale_revision"),
    "test_dependency_graph_preserves_job_controls": ("browser", "preserves_controls"),
    "test_dependency_graph_unverifiable_reference": ("browser", "unverifiable_reference"),
}


# Additional staged-only cases; the original oracle and offline lab stay unchanged.
SUPPLEMENTAL_HTTP = {
    "test_dependency_graph_missing_symbol_attestation": ("http", "missing_attestation"),
    "test_dependency_graph_symbol_attestation_mismatch": ("http", "mismatched_attestation"),
}
STALE_RUN_CHECK = "test_dependency_graph_stale_run_response"
STALE_RUN = "stale_run"
SAME_IDENTITY_REFRESH = "same_identity_refresh"
SAME_IDENTITY_REFRESH_CHECK = "test_dependency_graph_same_identity_refresh_response"
SPATIAL_CHECKS = {
    "test_dependency_graph_3d_renders_spatial_nodes_and_directed_edges": ("browser", "spatial_geometry"),
    "test_dependency_graph_3d_orbits_zooms_and_resets": ("browser", "spatial_camera"),
    "test_dependency_graph_3d_selects_and_highlights_directed_edges": ("browser", "spatial_selection"),
    "test_dependency_graph_3d_preserves_accessible_list_and_unavailable_states": ("browser", "spatial_unavailable"),
    "test_dependency_graph_3d_fences_delayed_graph_updates": ("browser", "spatial_stale"),
    "test_dependency_graph_3d_preserves_timeline_export_controls": ("browser", "spatial_controls"),
    "test_dependency_graph_3d_handles_empty_graph": ("browser", "spatial_empty"),
    "test_dependency_graph_3d_fences_stale_run": ("browser", "spatial_stale_run"),
    "test_dependency_graph_3d_fences_same_identity_refresh": ("browser", "spatial_same_refresh"),
}
SPATIAL_SCENARIOS = {scenario for _, scenario in SPATIAL_CHECKS.values()}
STAGED_ONLY_BROWSER = {STALE_RUN, SAME_IDENTITY_REFRESH} | SPATIAL_SCENARIOS
STAGED_CHECKS = {**NAMED_CHECKS, **SUPPLEMENTAL_HTTP, STALE_RUN_CHECK: ("browser", STALE_RUN),
                 SAME_IDENTITY_REFRESH_CHECK: ("browser", SAME_IDENTITY_REFRESH), **SPATIAL_CHECKS}
ATTESTATION_SCENARIOS = {scenario for _, scenario in SUPPLEMENTAL_HTTP.values()}


class Case(BaseModel):
    """No caller-provided URL, path, source, credential, command, or expected output."""
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    mode: Literal["http", "browser"]
    scenario: str

    @model_validator(mode="after")
    def fixed_scenario(self):
        if self.scenario not in ((HTTP | ATTESTATION_SCENARIOS) if self.mode == "http" else (BROWSER | STAGED_ONLY_BROWSER)):
            raise ValueError("Unknown synthetic scenario for this mode")
        return self


def case_for_named_check(name):
    if name not in STAGED_CHECKS:
        raise ValueError("No fixed Graphify control for this check")
    mode, scenario = STAGED_CHECKS[name]
    return Case(mode=mode, scenario=scenario)


def expected(case):
    if case.mode == "browser":
        return {"interaction": True, "metadata": True, "no_foreign_requests": True, "no_writes": True}
    denied = case.scenario in {"invalid_token", "foreign_host", "foreign_origin"}
    available = case.scenario in ({"authorized", "read_only"} | ATTESTATION_SCENARIOS)
    return {"status": 403 if denied else 200, "available": available,
            "projection_matches": True, "private_absent": True,
            "reads": 0 if denied else 1, "writes": 0}
