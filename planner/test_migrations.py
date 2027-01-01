"""Tests for the numbered PostgreSQL migration runner."""
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from . import migrations


@unittest.skipUnless(os.environ.get("SAARANG_PLANNER_DB"), "Requires SAARANG_PLANNER_DB")
class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.schema = f"mig_{uuid4().hex[:12]}"
        self.db = psycopg.connect(os.environ["SAARANG_PLANNER_DB"], row_factory=dict_row)
        self.db.execute(f"CREATE SCHEMA {self.schema}")
        self.db.execute(f"SET search_path TO {self.schema}")
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")
        self.db.commit()
        self.db.close()

    def test_apply_baseline_and_incremental_migrations_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "schema.sql").write_text("CREATE TABLE items (id INT PRIMARY KEY);\n", encoding="utf-8")
            (root / "migrations").mkdir()
            (root / "migrations" / "0002_add_label.sql").write_text(
                "ALTER TABLE items ADD COLUMN label TEXT NOT NULL DEFAULT '';\n", encoding="utf-8"
            )
            first = migrations.apply(self.db, root)
            self.assertEqual(first, ["0001_initial", "0002_add_label"])
            # Second run is a no-op.
            self.assertEqual(migrations.apply(self.db, root), [])
            # Verify column exists.
            self.db.execute("INSERT INTO items(id, label) VALUES (1, 'ok')")
            self.db.commit()
            row = self.db.execute("SELECT label FROM items WHERE id=1").fetchone()
            self.assertEqual(row["label"], "ok")

            # Tampering with an already-applied migration is rejected.
            (root / "migrations" / "0002_add_label.sql").write_text("SELECT 1;\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                migrations.apply(self.db, root)

    def test_applies_planner_and_control_plane_baselines(self):
        self.assertEqual(migrations.apply(self.db, migrations.PLANNER_ROOT), ["0001_initial"])
        self.assertEqual(migrations.apply(self.db, migrations.PLANNER_ROOT), [])

    def test_applies_control_plane_baseline(self):
        self.assertEqual(migrations.apply(self.db, migrations.CONTROL_PLANE_ROOT), ["0001_initial"])
        self.assertEqual(migrations.apply(self.db, migrations.CONTROL_PLANE_ROOT), [])


if __name__ == "__main__":
    unittest.main()
