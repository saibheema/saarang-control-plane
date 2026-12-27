# Saarang testing readiness

The local synthetic workflows are ready for hands-on acceptance. The expanded inventory has 412 distinct tests, including 333 application, 72 agent and integration tests, and seven intake tests. Codex CLI is the only supported coding agent. The tests replay its structured output and use an in-memory GitHub fixture. A successful simulated PR proves the local delivery state machine, with no external publication.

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

The previous 400-test baseline included 60 agent and integration tests. The split retained those cases and added 12. The 72 tests below run independently or together with discovery. Shared fixture modules supply the synthetic repository, mocked Codex responses, in-memory GitHub transport and database setup. They contain no discoverable tests.

Run these commands from the root in a Python 3.11+ environment with `planner/requirements.txt` installed and `SAARANG_PLANNER_DB` pointing to a local PostgreSQL database. Each database test creates and drops a private schema and uses a temporary artifact directory. Use a role permitted to create schemas. A skipped database test is incomplete coverage.

| Suite and exact command | Passed | Contract and negative cases |
| --- | ---: | --- |
| Planner and plan mode · `python -m unittest planner.test_planner -v` | 23 | Route preview makes no model call. Planning validates evidence, skills, scope, dependencies and model limits. Unsafe intake and a cyclic draft block the handoff. |
| Developer · `python -m unittest planner.test_developer -v` | 13 | Pin image and commit, constrain file writes, require distinct unit cases and enforce attempt limits. Reject protected edits and exhaust malformed responses before review. |
| Reviewer · `python -m unittest planner.test_reviewer -v` | 4 | Inspect existing tests and the exact sandbox candidate. Reject changed evidence, block defects and retry a malformed verdict once. |
| Tester · `python -m unittest planner.test_tester -v` | 7 | Require independent named scenarios, protected tests, scanner evidence and metrics. Hold delivery on a high finding, failed scenario, incomplete scan or exhausted design retry. |
| Delivery · `python -m unittest planner.test_delivery -v` | 8 | Reconcile one PR, validate its head, classify feedback, recheck and learn on closure. Pause, wrong heads and changed candidates prevent unsafe writes. |
| Hawkeye · `python -m unittest planner.test_hawkeye -v` | 3 | Bind an independent export to the original acceptance IDs, approved script, candidate and revision. Reject missing, extra, failing, stale or replayed evidence. |
| Shared memory and grants · `python -m unittest planner.test_memory -v` | 6 | Share scoped episodes, enforce role grants and verify idempotent recording. Reject revoked access and inconsistent event reuse. |
| Global lifecycle · `python -m unittest planner.test_e2e -v` | 8 | Exercise CLI handoffs, approval, precise audit ordering, pause, recovery, parallel jobs, metrics and stale revisions. A second wave consumes the first verified snapshot. A blocked first wave starts no dependent task and performs no delivery writes. |

The global suite checks the approved handoff objects against what each developer actually receives. It compares the persisted wave edits, cumulative acceptance IDs, unit counts, independent scenarios and stage timestamps. It also verifies one simulated delivery and terminal polling. Set `SAARANG_TEST_BROWSER=1` for browser intake and displayed timeline checks. The 72-test discovery run and the eight independent runs cover the same inventory.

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

Point `SAARANG_PLANNER_DB` at a fresh, disposable PostgreSQL database. Use a fresh `SAARANG_ARTIFACT_DIR` for these tests. Existing planner databases pin script versions and can reject a changed checkout. Set `SAARANG_TEST_BROWSER=1` to run the browser-to-planner workflow. Without a planner database the integration cases skip. Set `SAARANG_TEST_GRAPHIFY_IMAGE`, `SAARANG_TEST_DEVELOPER_IMAGE` and `SAARANG_TEST_SCANNER_IMAGE` to locally built image IDs to exercise the real containers. The default uses synthetic graph and scanner responses and executes fixed Python tests in isolated temporary directories. See the [planner guide](planner/README.md).

For the intake suite, install `control-plane/requirements.txt` and `httpx2==2.18.2` in a separate environment. Set `TEST_DATABASE_URL` to a separate disposable database and run `python control-plane/test_intake.py -q`.

## Local observations

| Surface | Result |
| --- | --- |
| macOS, Python 3.9 | 333 application tests passed. Native Swift client built and signature verified. |
| Linux arm64 container, Python 3.12 | 333 application tests passed. |
| macOS and Linux Chromium | Browser workflow and desktop controls passed. |
| macOS, Python 3.11 and PostgreSQL 16 | 72 agent and integration tests passed independently and through discovery. Seven intake tests passed in a separate database. |
| Real local container checks | All eight global lifecycle tests passed with the Graphify, developer and Safe-anything images configured. Model and GitHub responses were synthetic. The high-severity scanner failure uses a fixture. |
| Compose, Docker Desktop on macOS | Fresh local clone with the working changes applied, healthy app and PostgreSQL, 20 planner tables. Browser created one demo draft. Stop and restart retained that draft. |
| Windows | CI includes the portable tests, demo and browser smoke. No local Windows execution. |

The [quickstart](QUICKSTART.md) describes the hands-on workflow. The sample comparison ran two arms against the same immutable acceptance checks. Both verified one task. The direct replay used one model call and zero human interventions. Saarang used seven calls and one approval. The token counts were synthetic and the cost was unknown. This checks the measurement harness only.

## Remaining boundaries

- Live Codex authentication, real provider output, GitHub and Linear writes, hosted workflows and deployment were outside this run. The current tests use local fixtures.
- The personal Hawkeye checkout at `2e09e28` supplied the run completion format. The local import assumes a trusted operator and an independently run workflow. There is no live connection or signature validation.
- The dashboard shows the latest planner run for the current revision. Earlier runs are available through CLI trace selection. Planner pause is cooperative at checkpoints. A process killed before its first durable receipt can repeat an unfinished operation.
- The desktop queue remains serial. Parallel ticket execution is available via `build-batch` for approved planner jobs. Native Windows safeguards still need verification, particularly descendant process cancellation and orphan recovery.
- The [planned provider feature](docs/provider-backlog.md) is separate from the tested Codex path.
