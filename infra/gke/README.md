# Saarang on GKE

The factory serves the same UI to browsers and the local app. Its service owns the queue, power state, agent calls and approvals. The client only needs the service URL and an access token. The local build contains the native web view and menu controls.

## Start a single-workspace pilot

Use a dedicated namespace on a GKE cluster with enforced NetworkPolicy. The worker policy denies ingress and egress. Verify that this policy actually blocks connections before running repository code. The default networking in one local Kubernetes test cluster accepted the policy but still allowed connections. The same probe was blocked on a cluster using Calico.

Build both images from the repository root. Push them to your registry and substitute their immutable digest references for the two `:local` values in [factory.yaml](factory.yaml). The local tags are for testing with kind. Use a compatible architecture for the target nodes.

```sh
docker build -t saarang-factory:local .
docker build -t saarang-worker:local -f infra/gke/worker.Dockerfile .
```

Set the intended Kubernetes context explicitly. Create a namespace and a secret from a protected file containing a random URL-safe token of at least 32 characters. Use a distinct token for the Linear inbox. The factory service never prints its access token.

```sh
kubectl --context "$CONTEXT" create namespace saarang
kubectl --context "$CONTEXT" -n saarang create secret generic saarang-factory --from-file=access="$TOKEN_FILE"
kubectl --context "$CONTEXT" -n saarang apply -f infra/gke/factory.yaml
kubectl --context "$CONTEXT" -n saarang rollout status deployment/saarang
kubectl --context "$CONTEXT" -n saarang port-forward --address 127.0.0.1 service/saarang 8080:8080
```

Open `http://127.0.0.1:8080` in the client or browser and enter the token. For a private HTTPS gateway, use the matching `SAARANG_ORIGIN` and preserve the original Host header. The supplied service is ClusterIP. The URL and token are the only desktop connection settings. Use **Connect to factory** from the menu to switch addresses.

## Work and recovery

Use the built-in sample to exercise plan approval, baseline testing, candidate testing and review. The server creates a separate Kubernetes Job for each test. Closing the client leaves the current work running. Use **Off** to revoke work. A new factory process starts Off and reconciles outstanding workers. A single replica and persistent volume protect the SQLite journal across restarts.

The deployment accepts an optional `saarang-workspace` ConfigMap of non-secret environment settings and an optional `saarang-cases` Secret containing the acceptance cases. Set `SAARANG_REPOSITORY`, `LINEAR_TEAM_ID`, `SAARANG_PLAN_FILES`, `SAARANG_TEST_COMMAND` and `SAARANG_CASES_FILE=/run/cases/cases.json` on the factory. For real issues, the agent calls use Codex and read pinned source through GitHub CLI. The factory checks raw test results against private expectations. The test pod receives only selected source files, the command and input for that case.

Open a job's **Timeline** to follow each baseline and candidate check. The build number identifies the journal entry that started that build. The client polls the authenticated `/snapshot` endpoint with the last `event_cursor` in `X-Saarang-Cursor`. A matching `events_since` means the response includes only newer activity. A null value signals a full history refresh. Incremental polling assumes an append-only journal and validates the last event. The client reloads all history after reconnecting and every 30 seconds to pick up earlier changes after a restore.

Mount additional keys in the `saarang-factory` Secret and configure their file paths on the deployment.

| Setting | Purpose |
| --- | --- |
| `SAARANG_GITHUB_READ_FILE` | Read-only GitHub access |
| `SAARANG_CODEX_KEY_FILE` | Model access, supplied only to Codex subprocesses |
| `SAARANG_LINEAR_READ_FILE` | Linear preview and revalidation |
| `SAARANG_LINEAR_WRITE_FILE` | Optional issue creation, enabled separately |
| `SAARANG_GITHUB_JWT_FILE` | Optional short-lived, refreshed GitHub App JWT for approved drafts |
| `SAARANG_INTAKE_TOKEN_FILE` | Optional [Linear inbox](../../control-plane/README.md) device token |

With a repository configured, Home accepts a story title and acceptance criteria directly. Review the plan, approve the build and inspect the diff and checks. **Accept change** records the approved candidate in the journal. Use the Linear workflow for a tracker-linked draft PR. Both workflows use the same planner, developer, isolated verification and independent reviewer.

Open an accepted story and choose **Download patch** to save the verified diff. The file name includes the job number and the first 12 characters of the pinned commit. Check the full commit in the plan and run `git apply --check <file>` in a clean checkout of that commit before applying it. The factory can serve the patch while Off. Older acceptance records need a fresh read of the original GitHub base.

For an open Linear-linked draft, expand **Linear verification summary** to inspect the PR link, commit IDs and test counts. Set `SAARANG_LINEAR_COMMENTS=1` and configure the Linear reader and writer keys to enable **Post to**. This is a separate operator action with the factory On. Saarang rechecks the issue and the GitHub draft, records the comment UUID and sends the approved summary once. If the response is lost, **Check comment** looks up that UUID with the read key, including while Off. Resolve an unconfirmed comment before importing a newer revision. The summary reports Saarang's checks and does not assert GitHub CI results.

If the comment is missing, inspect the issue directly and select **Confirm comment absent**. Saarang checks for the original UUID again. This action only makes a retry available. **Retry post** requires a fresh approval and reuses that same UUID after checking for a late delivery.

For **Check GitHub CI**, configure `SAARANG_REQUIRED_CI` with exact check names and their GitHub App IDs, plus any required commit status contexts. For example, `{"checks":{"build":15368},"statuses":["external/test"]}`. Use an empty object or list for an unused source. The policy requires 1–20 entries. Grant the publishing App read access to Checks and Commit statuses. The check uses a separate read-only installation token and works while Off.

The job shows the observed head, timestamp and individual results. A pass requires every configured check and context to succeed, with no other failed or pending results. Missing checks, skipped runs, ambiguous names, incomplete responses and changed heads prevent a pass. A failed refresh leaves the result unconfirmed. A normal PR refresh clears the previous CI observation. This is a point-in-time report against the configured policy. GitHub branch protection and tracker transitions require their own verification.

The planner and developer each have a separate critic and judge. The critic identifies specific gaps. The judge checks the findings against the story, selected files and available evidence. A blocked plan retains the proposal and findings for revision. A candidate must pass all configured cases before independent review. The journal retains completed checks even if the review fails. **Spend** totals reported model tokens across attempts. Human approval is required for both the plan and the final change.

Set `SAARANG_MAX_MODEL_CALLS` on the factory to limit model invocations per repository job. The default is 12. A successful plan and build use six calls. The factory reserves a call in the journal before dispatch. Retries, revisions and restarts share the same limit, and interrupted calls retain their reservation. Existing jobs count reservations made after this upgrade. The limit counts CLI invocations, while **Spend** shows reported tokens. To continue an exhausted job, raise the deployment limit and retry.

The pilot has one shared factory token, one journal and one active job at a time. The Kubernetes service account can launch Jobs and read pod logs in its namespace. Keep the namespace dedicated. The full [architecture plan](../../BUILD-PLAN.md) includes device pairing, PostgreSQL run storage, independent test evidence storage and additional providers.
