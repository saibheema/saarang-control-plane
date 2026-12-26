"""Run against a disposable Postgres database with TEST_DATABASE_URL."""
import hashlib
import hmac
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

from intake import create_app


class Inbox(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["TEST_DATABASE_URL"]
        self.config = {
            "DATABASE_URL": self.url,
            "LINEAR_TEAM_ID": str(uuid4()),
            "LINEAR_WEBHOOK_ID": str(uuid4()),
            "LINEAR_ORGANIZATION_ID": str(uuid4()),
            "LINEAR_WEBHOOK_SECRET": "synthetic-signing-secret",
            "SAARANG_DEVICE_TOKEN": uuid4().hex,
            "SAARANG_REPOSITORY": "owner/project",
        }
        with psycopg.connect(self.url) as db:
            db.execute(Path(__file__).with_name("schema.sql").read_text())
        self.receiver = self.client("receiver")
        self.control = self.client("control")
        self.auth = {"Authorization": "Bearer " + self.config["SAARANG_DEVICE_TOKEN"]}
        self.event = {
            "type": "Issue", "action": "create", "organizationId": self.config["LINEAR_ORGANIZATION_ID"],
            "webhookId": self.config["LINEAR_WEBHOOK_ID"], "webhookTimestamp": time.time_ns() // 1_000_000,
            "data": {"id": str(uuid4()), "teamId": self.config["LINEAR_TEAM_ID"], "title": "Private title"},
        }

    def client(self, role, **config):
        return TestClient(create_app({**self.config, "SAARANG_ROLE": role, **config}))

    def send(self, delivery=None, **changes):
        body = json.dumps({**self.event, **changes}).encode()
        signature = hmac.digest(self.config["LINEAR_WEBHOOK_SECRET"].encode(), body, "sha256").hex()
        return self.receiver.post("/linear/webhook", content=body, headers={
            "Linear-Signature": signature, "Linear-Delivery": delivery or str(uuid4())})

    def items(self):
        return self.control.get("/v1/inbox", headers=self.auth).json()["items"]

    def ack(self, item):
        return self.control.post("/v1/inbox/ack", headers=self.auth, json=item)

    def test_concurrent_replay_and_restart(self):
        delivery = str(uuid4())
        with ThreadPoolExecutor(8) as pool:
            responses = list(pool.map(lambda _: self.send(delivery), range(100)))
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(self.send(delivery, action="update").status_code, 409)
        self.control = self.client("control")
        item, = self.items()
        self.assertEqual(item["issue"], self.event["data"]["id"])
        self.assertEqual(set(item), {"issue", "receipt"})
        self.assertEqual(self.ack(item).status_code, 204)
        duplicate = str(uuid4())
        self.assertEqual(self.send(duplicate).status_code, 200)
        self.assertEqual(self.send(duplicate, action="update").status_code, 409)
        self.assertFalse(self.items())
        with psycopg.connect(self.url) as db:
            count = db.execute("SELECT count(*) FROM linear_deliveries WHERE webhook=%s",
                               (self.config["LINEAR_WEBHOOK_ID"],)).fetchone()[0]
            self.assertEqual(count, 2)

    def test_old_ack_cannot_erase_new_notifications(self):
        self.send()
        first, = self.items()
        self.send(action="update")
        self.ack(first)
        second, = self.items()
        self.assertNotEqual(first, second)
        self.send(action="remove", webhookTimestamp=self.event["webhookTimestamp"] - 500)
        self.ack(second)
        self.assertEqual(len(self.items()), 1)

    def test_reject_unsigned_expired_and_other_workspaces(self):
        self.assertEqual(self.receiver.post("/linear/webhook", content=b"{}").status_code, 401)
        self.assertEqual(self.send(webhookTimestamp=0).status_code, 403)
        self.assertEqual(self.send(organizationId=str(uuid4())).status_code, 403)
        self.assertEqual(self.send(webhookId=str(uuid4())).status_code, 403)
        self.assertEqual(self.send(data={**self.event["data"], "id": "0"*32}).status_code, 400)
        self.assertEqual(self.send(data={"id": str(uuid4()), "teamId": str(uuid4())}).status_code, 200)
        self.assertFalse(self.items())
        self.assertEqual(self.receiver.get("/v1/inbox").status_code, 404)
        self.assertEqual(self.control.post("/linear/webhook").status_code, 404)
        self.assertEqual(self.control.get("/v1/inbox").status_code, 401)
        self.assertEqual(self.control.get("/v1/inbox?after=invalid").status_code, 401)
        self.assertEqual(self.send().status_code, 200)
        item, = self.items()
        self.assertEqual(self.control.post("/v1/inbox/ack", json=item).status_code, 401)
        other = self.client("control", SAARANG_REPOSITORY="owner/other")
        self.assertFalse(other.get("/v1/inbox", headers=self.auth).json()["items"])
        other.post("/v1/inbox/ack", headers=self.auth, json=item)
        self.assertEqual(self.items(), [item])

    def test_only_updates_can_move_out_of_the_team(self):
        other = {"id": str(uuid4()), "teamId": str(uuid4())}
        previous = {"teamId": self.config["LINEAR_TEAM_ID"]}
        self.send(data=other, updatedFrom=previous)
        self.assertFalse(self.items())
        self.send(action="update", data=other, updatedFrom=previous)
        self.assertEqual(self.items()[0]["issue"], other["id"])
        self.assertEqual(self.control.post("/v1/inbox/ack", content=b"x"*600).status_code, 401)
        self.assertEqual(self.control.post("/v1/inbox/ack", headers=self.auth, content=b"x"*600).status_code, 413)

    def test_page_past_unacknowledged_issues(self):
        for _ in range(51):
            self.send(data={**self.event["data"], "id": str(uuid4())})
        first = self.items()
        self.assertEqual(len(first), 50)
        second = self.control.get("/v1/inbox", headers=self.auth, params={"after": first[-1]["issue"]})
        self.assertEqual(len(second.json()["items"]), 1)

    def test_invalid_identifiers_and_device_credentials(self):
        nil = "0"*32
        for field in ("LINEAR_TEAM_ID", "LINEAR_WEBHOOK_ID", "LINEAR_ORGANIZATION_ID"):
            with self.assertRaises(ValueError):
                self.client("receiver", **{field: nil})
        self.assertEqual(self.send(action="update", data={**self.event["data"], "teamId": nil},
                                   updatedFrom={"teamId": self.config["LINEAR_TEAM_ID"]}).status_code, 400)
        self.assertEqual(self.send(action="update", updatedFrom={"teamId": nil}).status_code, 400)
        self.assertEqual(self.control.get("/v1/inbox?after=" + nil, headers=self.auth).status_code, 400)
        duplicate = f"/v1/inbox?after={nil}&after={uuid4()}"
        self.assertEqual(self.control.get(duplicate, headers=self.auth).status_code, 400)
        self.assertEqual(self.send().status_code, 200)
        item, = self.items()
        for field in ("issue", "receipt"):
            self.assertEqual(self.ack({**item, field: nil}).status_code, 400)
        wrong = {"Authorization": "Bearer " + uuid4().hex}
        self.assertEqual(self.control.get("/v1/inbox", headers=wrong).status_code, 401)
        self.assertEqual(self.control.post("/v1/inbox/ack", headers=wrong, json=item).status_code, 401)
        self.assertEqual(self.items(), [item])

    def test_failed_transaction_does_not_consume_delivery(self):
        delivery = str(uuid4())
        with psycopg.connect(self.url) as db:
            db.execute("ALTER TABLE linear_inbox ADD CONSTRAINT reject_fixture CHECK (false) NOT VALID")
        try:
            self.assertEqual(self.send(delivery).status_code, 503)
        finally:
            with psycopg.connect(self.url) as db:
                db.execute("ALTER TABLE linear_inbox DROP CONSTRAINT reject_fixture")
        self.assertEqual(self.send(delivery).status_code, 200)
        self.assertEqual(len(self.items()), 1)


if __name__ == "__main__":
    unittest.main()
