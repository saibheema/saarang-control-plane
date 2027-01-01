"""Focused tests for the shared PostgreSQL LISTEN/NOTIFY SSE EventHub."""
import os
import threading
import time
import unittest
from uuid import uuid4
from unittest.mock import patch

import psycopg

from . import trace


@unittest.skipUnless(os.environ.get("SAARANG_PLANNER_DB"), "Requires SAARANG_PLANNER_DB")
class EventHubTests(unittest.TestCase):
    def test_reconnect_while_previous_listener_is_stopping(self):
        hub = trace.EventHub(channel=f"saarang_test_{uuid4().hex[:12]}")
        closed = threading.Event()
        stopping = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        run = hub._run

        def pause_before_exit(url, stop):
            run(url, stop)
            stopping.set()
            release.wait(10)

        # Keep the original thread alive after it has stopped listening.
        with patch.object(hub, "_run", pause_before_exit):
            with hub.subscribe("run", closed) as wait:
                self.assertTrue(wait(3))
        self.assertTrue(stopping.wait(3))
        with hub.subscribe("run", closed) as wait:
            release.set()
            self.assertTrue(wait(3))
            with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True) as conn:
                conn.execute("SELECT pg_notify(%s, %s)", (hub.channel, "run"))
            self.assertTrue(wait(3))

    def test_shared_listener_fans_out_notify_to_matching_run_only(self):
        hub = trace.EventHub(channel=f"saarang_test_{uuid4().hex[:12]}")
        stop = threading.Event()
        run_a = "a" * 64
        run_b = "b" * 64
        woke = []

        def worker(run_id, label):
            with hub.subscribe(run_id, stop) as wait:
                # Drain the initial LISTEN-ready wakeup, then wait for a real NOTIFY.
                wait(timeout=2.0)
                if wait(timeout=3.0):
                    woke.append(label)

        t1 = threading.Thread(target=worker, args=(run_a, "a1"))
        t2 = threading.Thread(target=worker, args=(run_a, "a2"))
        t3 = threading.Thread(target=worker, args=(run_b, "b1"))
        for t in (t1, t2, t3):
            t.start()
        time.sleep(0.3)

        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True) as conn:
            conn.execute("SELECT pg_notify(%s, %s)", (hub.channel, run_a))

        t1.join(timeout=3)
        t2.join(timeout=3)
        stop.set()
        t3.join(timeout=3)

        self.assertEqual(sorted(woke), ["a1", "a2"])
        self.assertFalse(hub._has_subscribers())


if __name__ == "__main__":
    unittest.main()
