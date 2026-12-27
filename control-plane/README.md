# Linear inbox

The [local quickstart](../QUICKSTART.md) runs the synthetic demo and initializes the planner database. The Linear inbox is an optional, separate service with its own schema.

Run one receiver and one control service for a single Linear team, GitHub repository and factory. Both use the same PostgreSQL database. The receiver authenticates signed Issue events and stores the delivery ID, body digest and issue ID. The factory reads issue details directly from Linear with its own read-only key.

## Local verification

Use a disposable PostgreSQL database. The test suite applies the schema and temporarily adds a constraint to simulate a transaction failure.

```sh
python3 -m pip install -r control-plane/requirements.txt httpx2==2.18.2
TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres python3 control-plane/test_intake.py -v
docker build -t saarang-intake control-plane
```

## Service configuration

Apply `schema.sql` once to a new database. Give both services the same `DATABASE_URL`, `LINEAR_WEBHOOK_ID`, `LINEAR_TEAM_ID` and lowercase `SAARANG_REPOSITORY`. On Cloud Run with Cloud SQL, use the instance socket directory as the PostgreSQL host. See [Cloud SQL connections](https://cloud.google.com/sql/docs/postgres/connect-run).

| Service | Additional environment | Route |
| --- | --- | --- |
| Receiver | `SAARANG_ROLE=receiver`, `LINEAR_ORGANIZATION_ID`, `LINEAR_WEBHOOK_SECRET` | Public HTTPS `POST /linear/webhook` |
| Control | `SAARANG_ROLE=control`, `SAARANG_DEVICE_TOKEN` | Authenticated `GET /v1/inbox` and `POST /v1/inbox/ack` |

Use a dedicated [Linear webhook](https://linear.app/developers/webhooks) for Issue events. Store the signing secret, database credentials and device token in a secret manager. Generate a unique random URL-safe device token of at least 32 characters. The control service expects that token as a bearer credential. Its network access must allow the factory to reach it.

Only in-scope Issue deliveries enter the deduplication tables. Their IDs and digests remain in PostgreSQL until removed by an operator. A newer notification replaces the receipt for an issue. An acknowledgement can remove only the matching receipt. Pagination starts from the beginning on each sync, so arrivals behind the current cursor are visible on the next scan.

## Connect the factory

Mount the device token as a factory secret and set `SAARANG_INTAKE_TOKEN_FILE` to its path. Configure the read-only Linear key, team and repository as described in the [GKE guide](../infra/gke/README.md). Set `SAARANG_INTAKE_URL` to the control service HTTPS origin on the factory deployment. Local testing also accepts an HTTP origin on `127.0.0.1`.

Open **Linear** and select **Sync inbox** to fetch current eligible issues and queue them. Turning On enables automatic sync immediately and then once per minute, including during builds. Sync includes eligible issues missed by webhooks. Each notification is acknowledged after the local journal update. An issue that leaves the eligible queue can put a running job on hold. Off stops automatic processing while the receiver continues accepting notifications.
