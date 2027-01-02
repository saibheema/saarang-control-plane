import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from saarang.store import Store
from . import repository_index


class RepositoryIndexTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"SAARANG_REPOSITORY": ""})
        environment.start()
        self.addCleanup(environment.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "catalog.sqlite")
        self.store.save_workspace_entry({"repository": "org/one", "default_branch": "dev", "project": "platform"})
        self.head = "a" * 40
        self.graph = {"nodes": [{"id": "one"}], "edges": []}

    def test_daily_refresh_preserves_manual_settings_and_published_graph_on_failure(self):
        with patch.object(repository_index, "remote_head", return_value=("main", self.head)), \
                patch.object(repository_index, "source_files", return_value={"module.py": "x = 1"}), \
                patch.object(repository_index.tools, "index", return_value=self.graph) as build, \
                patch.object(repository_index.time, "time", return_value=1000) as clock:
            self.assertEqual(repository_index.run(self.store, ["org/ONE", "org/two"], "image"), 0)
            self.assertEqual(build.call_count, 2)
            manual, discovered = self.store.list_workspaces()
            self.assertEqual((manual["default_branch"], manual["project"]), ("dev", "platform"))
            self.assertEqual(discovered["repository"], "org/two")
            self.assertEqual(manual["graphify"]["edges"], 0)
            clock.return_value += 86399
            self.assertEqual(repository_index.run(self.store, [], "image"), 0)
            self.assertEqual(build.call_count, 2)
            clock.return_value += 1
            build.side_effect = [ValueError("failed refresh"), self.graph]
            self.assertEqual(repository_index.run(self.store, [], "image"), 1)
            self.assertEqual(build.call_count, 4)
            first, second = self.store.list_workspaces()
            self.assertEqual(first["graphify"]["indexed_at"], 1000)
            self.assertEqual(second["graphify"]["indexed_at"], 87400)

    def test_changed_head_refreshes_before_daily_deadline(self):
        with patch.object(repository_index, "remote_head", side_effect=[("main", self.head), ("main", "b" * 40)]), \
                patch.object(repository_index, "source_files", return_value={"module.py": "x = 1"}), \
                patch.object(repository_index.tools, "index", return_value=self.graph) as build:
            self.assertEqual(repository_index.run(self.store, [], "image"), 0)
            self.assertEqual(repository_index.run(self.store, [], "image"), 0)
            self.assertEqual(build.call_count, 2)
            self.assertEqual(self.store.list_workspaces()[0]["graphify"]["commit"], "b" * 40)
