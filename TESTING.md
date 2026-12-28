# Saarang testing readiness

The local synthetic workflows are ready for hands-on acceptance. The expanded inventory has 509 distinct tests, including 333 application, 169 agent and integration tests, and seven intake tests. Codex CLI is the only supported coding agent. The tests replay its structured output and use an in-memory GitHub fixture. A successful simulated PR proves the local delivery state machine, with no external publication.

## Coverage inventory

The original application inventory contained 324 tests across seven suites. The original planner inventory contained 46 tests across five suites. The separate intake service had seven tests. Counts below refer to the original checkout at `5f40b83`. Each suite is counted once even when it covers multiple stages.

| Original suite | Count | Components |
| --- | ---: | --- |
| `tests/test_store.py` | 44 | SQLite queue, revisions, approvals, leases, worker ownership, stop and recovery |
| `tests/test_server.py` | 46 | HTTP authorization, workspace, Linear intake, UI actions and shutdown |
| `tests/test_linear.py` | 18 | Tracker eligibility, paging, preflight, credentials, redirects and writer authorization |
| `tests/test_project.py` | 49 | Repository inputs, model limits, review, protected checks, Docker recovery and story export |
| `tests/test_publish.py` | 55 | Draft publication, exact head and CI, reconciliation, Linear comments and stale approvals |
| `tests/test_cloud.py` | 102 | GitHub Actions dispatch, artifacts, duplicate detection, cancellation, restart and ambiguity |
| `tests/test_factory.py` | 10 | Factory authentication, cursor replay, Kubernetes ownership and cleanup |
| `planner/test_planner.py` | 22 | Routing, skill versions, research, triage, graph exits, validation and dispatch |
| `planner/test_memory.py` | 5 | Scoped recall, agent sharing, grants, retries and release overrides |
| `planner/test_build.py` | 7 | Task isolation, schedule, candidate schema, routing, units, metrics and failed waves |
| `planner/test_quality.py` | 6 | Review integrity, independent scenarios, scanner rules and permissions |
| `planner/test_delivery.py` | 6 | PR reconciliation, review, rechecks, closure, follow-up and learning |
| `control-plane/test_intake.py` | 7 | Signed webhook replay, authorization, paging, acknowledgements and transaction rollback |

## Independent agent suites

The 412-test baseline included 72 agent and integration tests. The expanded inventory adds 97 tests. The 169 tests below run independently or together with discovery. Shared fixture modules supply the synthetic repository, mocked Codex responses, in-memory GitHub transport and database setup. They contain no discoverable tests.

Run these commands from the root in a Python 3.11+ environment with `planner/requirements.txt` installed and `SAARANG_PLANNER_DB` pointing to a local PostgreSQL database. Each database test creates and drops a private schema and uses a temporary artifact directory. Use a role permitted to create schemas. A skipped database test is incomplete coverage.

| Suite and exact command | Passed | Contract and negative cases |
| --- | ---: | --- |
| Planner and plan mode · `python -m unittest planner.test_planner -v` | 34 | Repair a handoff citation without owner input. Recall a prior approved plan without transferring approval. Route preview does not invoke a model. A cyclic draft, invented research source, unsafe Unicode input and unresolved conflicting scope block approval. Defensive login requirements pass. Pinned review commits survive default branch changes and invalid or mismatched commits block handoff. Local pinned reads ignore uncommitted files and deny publication. |
| Developer · `python -m unittest planner.test_developer -v` | 40 | Deduplicate repeated subtest failures while retaining distinct failing methods. Check scoped writes, named tests, retry limits, changed heads and disjoint edits. Real Git merge previews distinguish conflicts without moving refs. Synthetic sandbox failures exercise bounded diagnostics, privacy, attempt exhaustion, cross-run isolation and correction. One-, three- and nine-check contracts cover host-derived metadata, baseline preservation, missing or duplicate tests, malformed responses, assertion references and transport failure. |
| Reviewer · `python -m unittest planner.test_reviewer -v` | 15 | Recognize assertions in the portable pipe test’s try block. Reject missing, unreachable, duplicate and self-comparing assertions. Test stale evidence, invalid findings, bounded location correction, export feedback, recovery after a rejected review and a simulated defect report after green tests. |
| Tester · `python -m unittest planner.test_tester -v` | 15 | Exercise independent checks, protected regression, scenario filename collisions, invalid scanner output and metric failures. A real scanner checks a synthetic debug configuration. |
| Delivery · `python -m unittest planner.test_delivery -v` | 14 | Reconcile lost branch and PR responses, check exact candidate edits, ignore self-approval and stale reviews, test dismissal and duplicate feedback, and verify Linear pagination and identity. |
| Hawkeye · `python -m unittest planner.test_hawkeye -v` | 12 | Require original acceptance IDs, approved workflow and a pinned Ed25519 verifier. Reject unsigned, stale, replayed, modified or incomplete results, including a changed receipt with a recomputed database digest. |
| Shared memory and grants · `python -m unittest planner.test_memory -v` | 8 | Validate matching intake, active approval and plan integrity. Share scoped episodes, page by episode ID, enforce role grants and verify idempotent recording. Reject revoked access, changed event content and cross-task disclosure. |
| Approval continuity · `python -m unittest planner.test_continuity -v` | 9 | Verify the terminal candidate and failure when attempts run out. Check single use, original owner and approval, history, permissions, exact scope, review and repair proof. |
| Global lifecycle · `python -m unittest planner.test_e2e -v` | 10 | Check role conversations, authenticated SSE resume, handoffs, approval, audit inventory, parallel jobs, recovery and delivery. A hard process exit after a sandbox checkpoint resumes once. A blocked first wave starts no dependent task. |
| Local export replay · `python -m unittest planner.test_execution -v` | 12 | Recover partial method replies and stop after two unsuccessful corrections. Verify the registered export contract reaches intake before repository reads. Exercise composed UI and test responses, bounded browser feedback across attempts, timeout recovery, browser rejection before review, missing checkpoint evidence and verified recovery with the real store and portable tests. The replay serves fixed synthetic files. It checks same-candidate A06 replay and simultaneous feedback for a browser control failure and a missing unit fixture. |

The global suite checks the approved handoff objects against what each developer actually receives. It compares the persisted wave edits, cumulative acceptance IDs, unit counts, independent scenarios and stage timestamps. It also verifies one simulated delivery and terminal polling. Set `SAARANG_TEST_BROWSER=1` for browser intake and displayed timeline checks. Discovery includes each suite once. The optional Hawkeye API smoke and browser tests are reported separately.

## Stage acceptance

| Stage | Existing behavior | Added executable checks |
| --- | --- | --- |
| Intake | Story and tracker validation, idempotency, revision fencing | Browser story submission, unsafe credential request rejected before a model call, changed revision invalidates approval |
| Planner | Policy, skills, Graphify, memory, triage, research, draft repair and dispatch | CLI plan through a fresh PostgreSQL schema, clarification and resume, reviewed market evidence, exact handoff inventory |
| Approval | SQLite approval digests and revision guards | Build before approval denied, wrong spec hash rejected, exact hash approved, stale approval blocked |
| Developer | Scoped edits and bounded routing | Invalid response escalates to the reserve route, named checks run, paused task restores without repeating the model call |
| Reviewer | Test integrity and findings | Defect blocks publication, repeat review uses the same verified candidate |
| Tester | Protected tests, independent scenarios, security and metrics | Passing integrated suite, high-severity block, failed scenario and metric threshold, no writes on failure |
| Hawkeye | Independent QA in the tester | Opt-in evidence contract bound to approved workflow, candidate and original acceptance IDs. Missing, stale, wrong or incomplete evidence holds delivery. |
| Delivery | PR correlation, watch and learning | Synthetic PR, feedback, recheck, human approval, merge, learning and terminal polling. Replay preserves exactly four fixture writes. |
| Recovery | SQLite runner stop, leases and LangGraph checkpoints | Explicit pause and resume, interrupted step recovery, rejected modified checkpoint, repeated build reuses completed wave |
| Parallel builds | Disjoint tasks within a wave | Two simultaneous approved tickets use separate connections, task IDs, workspaces and checkpoints. Duplicate tickets and excessive concurrency rejected. |
| UI and audit | Board, activity, cursor replay and history | Browser compares SQLite rows and planner timeline with their displayed IDs, status and order. Execution and Benchmarks show persisted results. |
| Host | Unix file locks and process handling | Portable locking, pipe inheritance, bounded subprocesses, credential files, migration of old journals and browser start |

The full lifecycle test asserts **52 ordered steps, 104 start and finish entries and 11 delivery events**. It checks timestamp ordering, unique IDs, request, revision, run, job, task, attempt, status and reason. The SQLite demo separately asserts exactly nine events, including two approval points. Older SQLite rows retain their original history with unknown context fields.

## Reproduce

From the checkout root, use Python 3.11+ for the planner and Node with Playwright for browser tests.

```sh
python -m unittest discover -s tests -q
python -m saarang demo
python -m pip install -r planner/requirements.txt
python -m unittest discover -s planner -t . -q
python -m planner.benchmark
npm install --no-save --no-package-lock playwright@1.61.0
npx playwright install chromium
node tests/browser_smoke.cjs
node tests/desktop.cjs
```

Point `SAARANG_PLANNER_DB` at a fresh, disposable PostgreSQL database. Use a fresh `SAARANG_ARTIFACT_DIR` for these tests. Existing planner databases pin script versions and can reject a changed checkout. Set `SAARANG_TEST_BROWSER=1` to run the browser-to-planner workflow. Without a planner database the integration cases skip. Set `SAARANG_TEST_GRAPHIFY_IMAGE`, `SAARANG_TEST_DEVELOPER_IMAGE` and `SAARANG_TEST_SCANNER_IMAGE` to locally built image IDs to exercise the real containers. The default uses synthetic graph and scanner responses and executes fixed Python tests in isolated temporary directories. The real-scanner test skips unless `SAARANG_TEST_SCANNER_IMAGE` is supplied. See the [planner guide](planner/README.md).

For the optional Hawkeye API smoke, use `python -m planner.hawkeye_smoke PATH_TO_HAWKEYE` with the personal Hawkeye checkout and locally installed Node dependencies. It exercises real Fastify routes and PostgreSQL, a synthetic worker and an independently signed observation. It rejects an unapproved workflow, a second claim and an invalid completion token. The Hawkeye export is signed by the local verifier adapter, separate from the API. Four Hawkeye route contract tests also passed in the personal checkout.

For the intake suite, install `control-plane/requirements.txt` and `httpx2==2.18.2` in a separate environment. Set `TEST_DATABASE_URL` to a separate disposable database and run `python control-plane/test_intake.py -q`.

## Local observations

| Surface | Result |
| --- | --- |
| macOS, Python 3.9 | 333 application tests passed. Native Swift client built and signature verified. |
| Linux arm64 container, Python 3.12 | 333 application tests passed. |
| macOS and Linux Chromium | Browser workflow and desktop controls passed. |
| macOS, Python 3.11 and PostgreSQL 16 | 136 agent and integration tests passed through discovery with the three local agent images configured. Seven intake tests passed in a separate database. |
| Real local container checks | All nine global lifecycle tests passed with the Graphify, developer and Safe-anything images configured. The actual scanner detected a synthetic debug setting and cleared its corrected version. The high-severity case uses a fixture. |
| Compose, Docker Desktop on macOS | Fresh local clone with the working changes applied, healthy app and PostgreSQL, 20 planner tables. Browser created one demo draft. Stop and restart retained that draft. |
| Windows | The prior review branch passed the nine portable tests, demo and Chromium smoke in Windows CI. The latest additions ran locally on macOS. Native Windows agent recovery remains unverified. |

The [quickstart](QUICKSTART.md) describes the hands-on workflow. The sample comparison ran two arms against the same immutable acceptance checks. Both verified one task. The direct replay used one model call and zero human interventions. Saarang used seven calls and one approval. The token counts were synthetic and the cost was unknown. This checks the measurement harness only.

## Remaining boundaries

- Live Codex authentication, real provider output, GitHub and Linear writes, hosted workflows and deployment were outside this run. The current tests use local fixtures.
- The personal Hawkeye API at `2e09e28` ran in-process against a disposable database. A local verifier checked the candidate and signed the run result using an ephemeral key. Real deployment, long-lived key management and production workflow execution remain pending.
- The dashboard shows the latest planner run for the current revision. Earlier runs are available through CLI trace selection. Planner pause is cooperative at checkpoints. A hard process exit after the sandbox checkpoint recovered without repeating the candidate or delivery. A process killed before its first durable receipt can repeat an unfinished operation.
- The desktop queue remains serial. Parallel ticket execution is available via `build-batch` for approved planner jobs. Native Windows safeguards still need verification, particularly descendant process cancellation and orphan recovery.
- Safe-anything runs offline and skips vulnerability database checks. Installed-package compatibility passed for 77 packages using `uv pip check --python .venv/bin/python`. A current dependency advisory scan remains pending.
- The [planned provider feature](docs/provider-backlog.md) is separate from the tested Codex path.
