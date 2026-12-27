# Saarang Control Plane — build and test plan

**First release.** Deploy the Saarang software factory on GKE, connect one tracker team and one GitHub repository, and open its UI from a local app or browser. Click **On**. A qualified ticket becomes a tested draft PR. The app shows the plan, requests decisions, and links the ticket to the exact commit and test evidence. Click **Off** to stop processing. Tickets can still arrive while the Mac is asleep or the app is closed.

**Proposed public repository** `saibheema/saarang-control-plane`. The first milestone is a working demo with a synthetic repository and a fake tracker. The first live pilot uses a disposable GitHub repository and a dedicated tracker team. A person decides whether to merge.

## Architecture review

The ADLC reference describes a story factory that reads Jira assignments, gathers repository context, dispatches a planner and implementation worker, verifies the change, and reports back to Jira. The UI exposes run history, individual tasks, evidence, costs and human decisions. TestAgent adds an explicit approval step for running suites against shared environments.

Marshal Factory gives us the desktop operating model. Its panel files a real Linear issue with the appropriate labels. Webhooks record intent in Postgres. Saarang’s GKE control plane claims work, launches agent execution and reports progress to the board and decision inbox. The control plane reconciles missed events. Saarang should use this single intake path for both the tracker and the app.

| Adopt | Change for Saarang |
| --- | --- |
| ADLC's planning, implementation, independent testing and review | Start with one worker per run and explicit checkpoints. Add parallel tasks after recovery is proven. |
| ADLC's run history and evidence | Use one authoritative Postgres record for each run. Store large artifacts privately and reference their digests. This avoids reconciling two writable run stores. |
| Marshal's ticket labels, board, inbox and machine heartbeat | Serve the panel from the factory and render it in the local client. Require an explicit project-to-repository mapping. Ambiguous routing goes to the inbox. |
| Marshal's cloud execution and ADLC's cloud services | Use GKE for the factory. The local app sends approvals and power commands. The factory handles dispatch, durable state, isolated execution and model calls. |

The ADLC reference documents duplicate dispatch paths, cancellation that only changes status, missing resume tasks, and event replay duplicates. Those are specific acceptance tests below.

## What runs where

```mermaid
flowchart LR
    T[Linear or Jira] -->|Ticket events| I[Webhook receiver]
    G[GitHub] -->|PR and check events| I
    I --> D[(Postgres queue and run history)]
    M[Local app or browser] <-->|UI and authenticated controls| A[GKE factory and web UI]
    A --> D
    A -->|Start or stop| W[Isolated Kubernetes Job]
    W -->|Progress and results| A
    W --> B[Private evidence bucket]
    A --> V[Planner, developer and reviewer]
    A -->|Approved branch and draft PR| G
    A -->|Question or verified summary| T
```

- **Local app** — A signed web-view client that opens a configured factory origin. Connection, approval and power controls use the factory API. The app shows the current server state and can reconnect from another machine.
- **GKE factory** — The Python service owns dispatch, approvals, agent execution and the web UI. The single-replica pilot stores its journal on a persistent volume. The target architecture uses Cloud SQL for PostgreSQL, Cloud Storage, Secret Manager and scoped device authentication. Keep webhook intake separate from authenticated control routes.
- **Worker** — Use a fresh disposable checkout pinned to a base commit. Give the job short-lived access to the selected input and its own evidence destination. Run repository code in an isolated environment with restricted network access and no publishing credentials. Keep GitHub App credentials in the publishing service. Prove isolation before accepting arbitrary repositories.
- **Development mode** — Run the same API and migrations with local Postgres, a fixture worker, simulated tracker and GitHub adapters, and a deterministic model. Show a visible Demo indicator. Keep demo evidence separate from live approvals.

## The On/Off contract

| Control | Observable behavior |
| --- | --- |
| **On** | Verify identity, repository access, tracker mapping and worker health. Show the queue and start claiming eligible tickets. One active run by default. |
| **Pause intake** | Finish the current run, including its approved actions. Keep new tickets queued. |
| **Off** | Revoke the dispatch lease, block new external writes, request cancellation and wait for worker termination. Save the last completed checkpoint. Show **Stopping** until confirmed, or **Stop unconfirmed** with a retry action if unreachable. |
| **Quit, sleep or network loss** | The factory stays in its last selected mode. The local app shows **Disconnected** when it loses contact. A lost factory heartbeat expires the execution lease. The server rejects stale results and stops orphaned jobs. |
| **Resume** | Recheck the ticket, repository head and approvals. The operator explicitly resumes interrupted work. Changed inputs trigger a new plan. |

Proposed pilot targets are a heartbeat every 10 seconds, a 30-second lease and a cleanup check every 15 seconds. Test that a lost runner blocks new actions within 30 seconds and triggers cancellation within 45 seconds. Measure actual termination independently. A write already sent to GitHub or the tracker may finish after Off is clicked. Reconcile it before declaring Off or retrying. The cloud receiver and database stay available while Off and may still incur costs.

## Ticket to draft PR

1. **Connect.** Select a tracker team, a repository, a default branch, a test command and a spending limit. Use Linear first for the Marshal workflow, then Jira Cloud for ADLC parity. Both use the same internal ticket format.
2. **File or import.** The app's New Ticket form creates a real tracker issue. Linear eligibility requires an unstarted issue with the configured `saarang` label. Jira eligibility requires the configured project, assignee and status. Keep source IDs, links, acceptance criteria, permitted comments and revision history. Treat ticket text as untrusted input.
3. **Queue once.** Verify provider authenticity, persist the delivery and enqueue intent atomically. Deduplicate by provider and delivery ID, then by workspace, issue, repository and revision. Re-read the ticket at claim time. Periodically reconcile missed events. A removed label, reassignment or cancelled issue stops the corresponding run.
4. **Plan.** Analyst checks acceptance criteria. Planner reads the pinned checkout and relevant project rules, then proposes a scope, files and tests. Missing details go to the inbox and the ticket. A matching reply triggers re-evaluation. Require explicit design approval for the pilot.
5. **Build and verify.** Developer produces a patch. TestAgent runs the agreed checks and records before/after evidence. A separate read-only reviewer checks the diff against the ticket. Record results, command, exit status, artifact digest, model usage and cost. A failed or inconclusive check blocks publication.
6. **Publish.** Require approval tied to the ticket revision, base commit, patch digest and evidence. Publish a dedicated branch and draft PR through a repository-scoped GitHub App. Check the actual PR head and required CI. Report the PR link and concise verification summary to the ticket. Advance to In Review only after the configured checks pass.
7. **Close or revise.** A merged PR can move the ticket to Done if the project mapping allows it. A failed check or reviewer request goes to the inbox with the affected commit. An approved retry reuses the PR and reruns verification. Cap retries and spending. A closed, unmerged PR needs a decision.

**State ownership.** The tracker owns requirements, GitHub owns PR and CI status, and Saarang owns execution and approvals. Persist each transition, event and pending action in one transaction. Use a single dispatcher, a unique active claim per ticket, and a lease generation checked on every callback and publication. Record external actions before sending them. After a timeout, look up the issue, branch, PR or comment before retrying. Surface ambiguous outcomes for review.

## Desktop screens

Use [Marshal Factory v2](https://github.com/ski043/marshal-factory-v2) as the interaction reference. Home opens with a ticket composer and repository selector. Search across jobs and switch between a board and a list. Job detail puts the plan, live activity, and next decision together, with tabs for the diff, evidence and history. Add global activity, health and spend views. Show missing prices as unmetered. Support steer, interrupt, take over and hand back at explicit checkpoints. Keep the factory power control visible across screens.

| Screen | Operator actions |
| --- | --- |
| Menu bar | On, Pause intake, Off, open app, quit. Show connection, active count and pending decisions. |
| Board and list | Filter by repository and state. Open a ticket or create one. Show queued, planning, awaiting approval, building, verifying, in review, blocked and done. |
| Inbox | Answer questions, approve a plan or candidate, request changes, retry, or resolve an ambiguous repository. Show the precise revision being approved. |
| Run detail | Follow a timeline, inspect the plan, diff, logs, test evidence, cost and PR head. Stop one run or resume from a checkpoint. |
| Settings | Connect the local client, select tracker and GitHub installation, configure mappings, test commands, cost limits and notifications. Show the last successful sync. |

Use ordered event IDs and a reconnect cursor. Load a snapshot once, then apply only newer events. Periodically refresh the snapshot to recover from missed updates. Keep paused runs refreshable.

## Build order and exit criteria

| Milestone | Deliverable | Exit test |
| --- | --- | --- |
| 1. Public foundation | Original source, README, license decision, sample config, synthetic ticket and repository, CI, local demo | Fresh clone runs the demo without accounts or secrets. CI exercises the state machine and migrations. |
| 2. Client and factory controls | Local web-view client, server-hosted board, inbox, runner, lease and cancellation | Turn On, run a fixture, close the client, reconnect and turn Off without duplicating work. |
| 3. Cloud connection | Private API, database, evidence bucket, isolated job, identity and budgets | Connect a clean client, start one cloud job, disconnect, reconnect, request Off and verify termination. |
| 4. Ticket and GitHub loop | Linear adapter, GitHub App, webhook verification, draft PR and write-back | Create one ticket from the app and another in Linear. Each yields exactly one draft PR and one verification summary. |
| 5. Real agent pilot | Planner, developer, tester and reviewer with a bounded model budget | A synthetic bug fails before the patch, passes afterward and receives a separate review. A deliberately bad patch is blocked. |
| 6. Jira and distribution | Jira adapter, signed and notarized Mac build, install and rollback guide | Repeat the pilot on Jira. Install on a clean Mac, upgrade with a queued ticket, and verify state and credentials survive. |

**Repository layout** — `mac/`, `control-plane/`, `worker/`, `integrations/`, `contracts/`, `infra/`, `tests/`, `examples/` and `docs/`. Use the existing local ADLC prototype as a behavioral reference for leases, approval hashes and evidence. Review provenance and licensing before reusing code. Keep the downloaded references, private harness, credentials, real tickets, prompts with customer data, logs and screenshots out of the public history.

## Test and release gates

| Test | Required result |
| --- | --- |
| Duplicate, reordered and missing webhooks | Replay one event 100 times, then send a stale event and omit a later update. One active run, current ticket state and no duplicate PR or comment. |
| Concurrent claims and crashes | Race two runners. Kill the winner after a claim, after a push and after a PR creation. Recovery rejects stale callbacks and finds existing external results. |
| Stop at every stage | Turn Off during planning, model calls, tests, approval and publishing. No new action starts after revocation. Confirm worker exit and reconcile in-flight writes. |
| Approval freshness | Edit criteria, change the patch or advance the base branch after approval. The stale approval fails and the UI explains what changed. |
| Verification | Run passing, failing, timed-out and missing suites. Only complete evidence for the current candidate can pass. Shared environment tests require separate approval. |
| Access and isolation | Reject cross-workspace access, invalid deliveries, disabled repositories and unauthorized approvals. Verify the worker cannot reach publishing credentials or another job's artifacts. |
| UI recovery | Disconnect while viewing a paused run, reconnect and replay events. Show each event once, the latest decision and accurate machine status. |
| Cost and outages | Exhaust a budget, revoke a token and simulate provider rate limits. Stop or retry within policy, show the reason and avoid repeated charges. |
| Public release | Scan source, history and packaged files for secrets and private data. Run unit, integration and UI checks on pull requests. Use isolated credentials only for an explicitly triggered live pilot. |

**Pilot sign-off.** Run ten synthetic tickets including a clarification, a rejected plan, a failed test, a changed requirement and an interrupted execution. Record the ticket, run, PR, commit, evidence, elapsed time and spend for each. Require zero duplicate publications, zero unauthorized writes, zero orphaned workers and a traceable outcome for every ticket. Repeat the successful path with a second clean installation.

**After the pilot.** Add repository knowledge search with citations, parallel tasks, bounded CI repair, local execution, Teams or email channels and additional trackers as separate milestones. Keep automated merge disabled unless a later policy explicitly authorizes it.

## Reference trail

- Downloads — `agentic-sdlc-platform-reference (1).md` and the earlier `agentic-sdlc-platform-reference.md`. See Architecture, DevAgent and the autonomous story factory, ADLC control plane, Control plane web UI, known limitations and ADLC worker.
- Downloads — `test-and-analysis-agents-reference.md`. See TestAgent from request to report, the harness authoring path and Testing and quality.
- Marshal Factory — [Architecture and setup](https://github.com/ski043/marshal-factory/blob/main/README.md), [panel ticket creation](https://github.com/ski043/marshal-factory/blob/main/lib/new-job.ts), [Linear intake](https://github.com/ski043/marshal-factory/blob/main/lib/sources/linear.ts), [webhook deduplication](https://github.com/ski043/marshal-factory/blob/main/functions/ingest/index.ts) and [runner reconciliation](https://github.com/ski043/marshal-factory/blob/main/runner/index.ts).
