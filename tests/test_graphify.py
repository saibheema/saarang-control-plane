"""Original scoped assertions; run only with fresh verified host observations."""

import unittest

try:
    from saarang_observations import assertions_for as cases_for
except ModuleNotFoundError as error:
    if error.name != "saarang_observations":
        raise
    # Ordinary discovery does not own these observations. The native
    # profile must run every named case with the authenticated host bridge.
    raise unittest.SkipTest("Graphify workflow assertions require the native host observer") from error


class GraphifyHTTP(unittest.TestCase):
    def test_dependency_graph_unauthorized_metadata(self):
        observations = list(cases_for("A05"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_rejects_invalid_token(self):
        observations = list(cases_for("A06"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 403, "available": False, "projection_matches": True,
                "reads": 0, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
            })

    def test_dependency_graph_rejects_foreign_host(self):
        observations = list(cases_for("A07"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 403, "available": False, "projection_matches": True,
                "reads": 0, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
            })

    def test_dependency_graph_rejects_foreign_origin(self):
        observations = list(cases_for("A08"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 403, "available": False, "projection_matches": True,
                "reads": 0, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
            })

    def test_dependency_graph_run_mismatch(self):
        observations = list(cases_for("A09"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_revision_mismatch(self):
        observations = list(cases_for("A10"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
                "requested_revision": {
                    "session_usable": True, "backing_matches": True,
                    "current_available": True, "stale_unavailable": True,
                    "stale_reader_not_called": True, "fresh_intake_observed": True,
                    "changed_intake_unavailable": True, "reader_error_unavailable": True,
                    "repeatable_read_before_lookup": True,
                },
            })

    def test_dependency_graph_story_mismatch(self):
        observations = list(cases_for("A11"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_scope_mismatch(self):
        observations = list(cases_for("A12"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_repository_mismatch(self):
        observations = list(cases_for("A13"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_commit_mismatch(self):
        observations = list(cases_for("A14"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_digest_mismatch(self):
        observations = list(cases_for("A15"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_rejects_unsafe_metadata(self):
        observations = list(cases_for("A16"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": False, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True, "session_usable": True,
            })

    def test_dependency_graph_read_only_boundary(self):
        observations = list(cases_for("A17"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": True, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
                "malformed_queries": {
                    "extra_credential": {"status": 200, "backing_reads": 0, "unavailable_only": True},
                    "duplicate_identity": {"status": 200, "backing_reads": 0, "unavailable_only": True},
                    "missing_identity": {"status": 200, "backing_reads": 0, "unavailable_only": True},
                },
            })

    def test_dependency_graph_missing_symbol_attestation(self):
        observations = list(cases_for("A22"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": True, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
            })

    def test_dependency_graph_symbol_attestation_mismatch(self):
        observations = list(cases_for("A23"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "status": 200, "available": True, "projection_matches": True,
                "reads": 1, "backing_matches": True, "writes": 0, "forbidden_io": 0,
                "private_absent": True,
            })

    def test_only_valid_graph_query_reads_backing_store(self):
        observations = list(cases_for("A17"))
        self.assertTrue(observations)
        for observed in observations:
            malformed = observed["malformed_queries"]
            self.assertEqual(len(malformed), 3)
            self.assertEqual(observed["reads"], 1)
            total_reads = observed["reads"] + sum(query["backing_reads"] for query in malformed.values())
            self.assertEqual(total_reads, 1)


class GraphifyBrowser(unittest.TestCase):
    def test_dependency_graph_authorized_navigation(self):
        observations = list(cases_for("A01"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_directed_references(self):
        observations = list(cases_for("A02"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_missing_preserves_session(self):
        observations = list(cases_for("A03"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_missing_field(self):
        observations = list(cases_for("A04"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_stale_job_response(self):
        observations = list(cases_for("A18"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_stale_revision_response(self):
        observations = list(cases_for("A19"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_preserves_job_controls(self):
        observations = list(cases_for("A20"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_unverifiable_reference(self):
        observations = list(cases_for("A21"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_stale_run_response(self):
        observations = list(cases_for("A24"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_same_identity_refresh_response(self):
        observations = list(cases_for("A25"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_graph_refreshes_stay_read_only_across_run_changes(self):
        for check_id in ("A24", "A25"):
            with self.subTest(check_id=check_id):
                observations = list(cases_for(check_id))
                self.assertTrue(observations)
                for observed in observations:
                    self.assertIs(observed["no_writes"], True)
                    self.assertIs(observed["no_foreign_requests"], True)
                    self.assertEqual(observed["forbidden_io"], 0)
                    self.assertIs(observed["backing_matches"], True)

    def test_dependency_graph_3d_renders_spatial_nodes_and_directed_edges(self):
        observations = list(cases_for("C26"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_orbits_zooms_and_resets(self):
        observations = list(cases_for("C27"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_selects_and_highlights_directed_edges(self):
        observations = list(cases_for("C28"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_preserves_accessible_list_and_unavailable_states(self):
        observations = list(cases_for("C29"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_graph_selection_and_unavailable_export_preserve_backing_data(self):
        for check_id in ("C28", "C29"):
            with self.subTest(check_id=check_id):
                observations = list(cases_for(check_id))
                self.assertTrue(observations)
                for observed in observations:
                    self.assertIs(observed["interaction"], True)
                    self.assertIs(observed["no_writes"], True)
                    self.assertIs(observed["backing_matches"], True)
                    self.assertEqual(observed["forbidden_io"], 0)
                    self.assertIs(observed["no_foreign_requests"], True)

    def test_dependency_graph_3d_fences_delayed_graph_updates(self):
        observations = list(cases_for("C30"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_preserves_timeline_export_controls(self):
        observations = list(cases_for("C31"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_handles_empty_graph(self):
        observations = list(cases_for("C32"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_fences_stale_run(self):
        observations = list(cases_for("C33"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_dependency_graph_3d_fences_same_identity_refresh(self):
        observations = list(cases_for("C34"))
        self.assertTrue(observations)
        for observed in observations:
            self.assertEqual(observed, {
                "metadata": True, "interaction": True, "no_writes": True,
                "forbidden_io": 0, "backing_matches": True, "no_foreign_requests": True,
            })

    def test_spatial_exports_stay_read_only_for_available_and_rejected_graphs(self):
        for check_id in ("C31", "C32"):
            with self.subTest(check_id=check_id):
                observations = list(cases_for(check_id))
                self.assertTrue(observations)
                for observed in observations:
                    self.assertIs(observed["interaction"], True)
                    self.assertIs(observed["no_writes"], True)
                    self.assertIs(observed["backing_matches"], True)
                    self.assertEqual(observed["forbidden_io"], 0)
                    self.assertIs(observed["no_foreign_requests"], True)
