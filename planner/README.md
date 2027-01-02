# Saarang planner pilot

**Codex CLI is the only supported coding agent.** Start with the [offline quickstart](../QUICKSTART.md) or use a separate, dedicated PostgreSQL database for this optional live workflow.

The planner reads an existing story or Linear ticket revision from the Saarang SQLite journal in read-only mode. It stores policy, checkpoints, research, specs and approvals in a dedicated PostgreSQL database. The build command consumes an approved spec and can publish a verified candidate for human review. Use a disposable journal with the runner Off for the pilot.

## Local setup

Use Python 3.11+, Docker, PostgreSQL, and GitHub CLI with read access. The Docker image runs Graphify without network access. The Python process acts as the trusted host. The planning model receives only the supplied context and has no direct tools. For research, provide a reviewed evidence bundle.

From the repository root, install the isolated dependencies and build the indexer. The [testing guide](../TESTING.md#independent-agent-suites) lists the individual agent commands, global integration suite and expected results.

```sh
python -m pip install -r planner/requirements.txt
python -m unittest discover -s planner -t . -q
docker build -t saarang-planner-index:local planner
docker image inspect saarang-planner-index:local --format '{{.Id}}'
```

Set `SAARANG_GRAPHIFY_IMAGE` to that image ID and `SAARANG_PLANNER_DB` to a dedicated PostgreSQL connection string. The planner defaults to GPT-6.1 Terra. Set `SAARANG_PLANNER_MODEL` to override that default. The route preview needs only the database. To plan from a specific review branch, register a `repo_read` tool release with `{"commit":"FULL_40_CHARACTER_SHA"}` in a dedicated planner database. The planner and build read that immutable commit. Publication still checks the target branch head before writing.

### Repository catalog for New Run

Run the catalog job from the repository root using the planner environment and the local Graphify image ID. It needs Git read access to the selected GitHub repositories and a running Docker daemon. It uses the same SQLite journal as the app.

```sh
python -m planner.repository_index --repository owner/project --db ~/.saarang/demo.sqlite
```

Repeat `--repository` for additional repositories. Schedule this command daily on the host. The job also refreshes connected workspaces and previously indexed repositories. It checks each default branch and skips a graph that matches the current commit and is less than 24 hours old. A failed refresh keeps the last successful graph and returns a nonzero exit code after processing the other repositories.

Only bounded source files from a pinned commit enter the offline Graphify container. New Run shows the repository, commit, node count and index time. Repository planning still requires a matching `SAARANG_REPOSITORY` and an approved source scope. The catalog does not grant execution rights or replace the per-run graph used for review.

For an unpublished local revision, run the planner from the exact checkout being planned.
Register `repo_read` with `{"commit":"FULL_40_CHARACTER_SHA","local":true}` in a dedicated scope.
This mode checks the local origin mapping and HEAD, reads only the approved regular Git blobs,
and checks HEAD again. It requires Git with `--no-lazy-fetch` support. It rejects a configured
organization intake image and blocks publication. Plan and build must use the same checkout.

Use the signed-in Codex CLI. The default provider is Codex. Set `SAARANG_CODING_PROVIDER=codex` to select it explicitly. The planner requests extra-high reasoning effort and disables tools for model calls. Supply a reviewed public research bundle using `--evidence sources.json` on each plan, resume and approval call. The bundle has a `topic` matching the request and a `sources` array of at least two distinct objects with `id`, `title`, `url` (HTTPS) and `summary`. The host checks references and format. The operator verifies source accuracy before use.

Initialize a fresh hierarchy once. The four scope names must be globally unique. Select only files approved for model input. The optional `--research` grants public research for this repo.

```sh
python -m planner init owner/project org division project repo src/app.py src/api.py --research
```

Create a local request file. The classification is trusted operator metadata, independent of the ticket text. Mark vulnerabilities explicitly, including those reported as bugs. The public topic must contain only information approved for external search.

```json
{"kind":"feature","customer_facing":true,"public_topic":"Public checkout retry experiences"}
```

| Input | Route |
| --- | --- |
| Ordinary bug | Specs only, unless research is explicitly required |
| Internal feature | Specs and product planning |
| Customer-facing feature or ticket | Add market analysis unless explicitly skipped |
| Feature with unknown audience | Ask for classification before planning |
| Security issue or security flag | Defensive research takes priority, even if market research is skipped |
| Named layer with criteria | Compare existing and proposed designs against each criterion |

For a layer decision, add `"layer":"Laya","criteria":["Enforces the required isolation boundary"]` to the request. The model supplies evidence and pass/fail/unknown assessments. The deterministic rule keeps the existing design if it meets all criteria, otherwise adopts the proposal only if it meets all criteria. Unknowns or two failing designs require clarification. The planner does not install a layer.

Use a real intake job ID in place of 42. The default journal is `~/.saarang/demo.sqlite`. Use `--db PATH` for a separate journal.

```sh
python -m planner route repo 42 request.json
python -m planner plan repo 42 request.json
python -m planner plan repo 42 request.json --answer "Keep the original refund ID"
python -m planner approve repo 42 request.json SPEC_HASH OWNER
```

The route preview shows selected and skipped capabilities. A missing classification or public topic requires updating the request before starting. Questions from LangGraph use the same request and `--answer`. The host permits up to eight model calls per run, including research. Approval records a local operator label and the exact spec hash. It is not authenticated identity. Review semantic correctness and source quality before approval. The pilot permits one plan per intake revision, mode and policy hash. A policy change requires a new plan. A changed brief requires a new intake revision.

## Exit conditions and task history

Run `python -m planner install-skills <repo-scope>` to add the trace table and grant to an existing pilot.
The CLI reads the latest run for the selected intake revision. Use `--run ID` to select another
run for that revision, or `--task ID` to restrict the output to one task.

```sh
python -m planner trace repo 42
python -m planner trace repo 42 --task T1
```

The `planner_steps` table records a running row at entry, then the exit condition, outcome,
reason, timestamps, duration and safe metadata. The CLI holds the run lock and marks abandoned
running steps as interrupted when reopening a run. The trace omits prompts, answers, source
payloads, credentials and raw provider errors. The existing `planner_events` table counts model calls.

| Step | Exit |
| --- | --- |
| Preflight and intake | Check safety, routing, authorized paths and capabilities. Stop on a blocked request or missing required permission. |
| Recall | Read recent episodes for this request and repository before the first model call. Exclude the current run and later revisions. |
| Context | Pin the Git tree, verify selected files, build a nonempty graph and retrieve approved memory. On clarification reuse the original snapshot. |
| Triage | Proceed when ready. Pause for an answer, or stop for a prior rejection or human review. A claim of existing behavior needs runtime evidence before it can be treated as verified. |
| Research and architecture | Require distinct cited comparisons when research applies. Evaluate each architecture criterion or pause for missing evidence. |
| Draft and review | Permit one repair of a structurally invalid draft. Check all evidence links, coverage and dependencies again before handoff review. Pause for a resolvable gap. Block unsafe drafts. |
| Clarification | Resume the same checkpoint with a safe answer. Stop when the same normalized question set recurs or a third round is needed. The eight-call budget also applies across restarts. |
| Schedule and approval | Log each task as scheduled, save the spec and hash, then require separate approval of the current revision and policy. |

Missing or changed capabilities stop the planner. A failed node can be retried from its checkpoint
through the CLI, subject to the model-call budget. The trace distinguishes a scheduled task from
an executed test. A stop in the planner does not cancel work in other services.

## Shared task memory

The planner reads a single matching approved plan for the same ticket, repository, scope
and revision. It carries the reviewed decisions and task steps into intake, triage, drafting
and handoff review. When an earlier plan lives in a separate schema, use
`plan ... --recall-plan SCHEMA RUN HASH` to select it explicitly. The host verifies the
approval step, plan digest and exact intake content. It records the prior run and hash in
the trace and new spec. Draft decisions may cite `prior_approved_plan` when supplied.
Handoff review can request one automatic correction from the existing evidence, then
reviews the revised draft. The new plan requires its own review and approval.

The host records step starts and finishes in PostgreSQL `agent_events`. The JSONB payload
holds the validated reply, input field names, request digest and recalled event IDs. Model
calls use the run’s ordered history, including earlier attempts. The host supplies the
approved task, resolves references and avoids resending identical content already present
in the request. The tester can inspect all tasks in its wave. Other task agents receive
only their own task’s replies and shared planning decisions. Developer feedback uses
validated review fields. The database contains structured work products, so protect it
with the same access and retention rules as the source repository.

For live progress, send an authenticated GET to `/planner/events?job=42&run=<run-id>`
with the same Bearer header as `/snapshot`. Each SSE frame has an event ID, a `started`
or `finished` phase and JSON progress metadata. Reconnect with `Last-Event-ID` to receive
only later events. The server checks the current job revision, repository, scope and
cursor on every page. The stream carries references and status without model replies.

Run `python -m planner install-skills <repo-scope>` to install the SQL schema and planner grants.
The planner recalls prior episodes for the same repository and request after preflight, before
the first model call. Recall excludes the current run and future revisions. The spec records
`recalled_episode_ids`. A resumed graph uses its checkpoint. Approved, unexpired guidance
continues to come from `learnings`.

`agent_memory` stores the actor, action, outcome, run, optional task and a reference to
the original step or an evidence identifier. A scheduled handoff means work is pending.
Other agents must have a scheduled handoff and explicit grants for the `memory` script
and each operation (`memory_read`, `memory_write`). Bind the agent and task in the trusted
runner. Use a PostgreSQL connection with `dict_row` and autocommit, as in the CLI.

```python
from planner.memory import Memory

memory = Memory(db, run_id, "developer", task_id="T1")
prior = memory.recall()
episode_id = memory.record("test-1", "unit_test", "failed", evidence_ref="receipt-1")
new_events = memory.recall(after_id=episode_id)
```

The host verifies the scheduled handoff digest against the approved task before supplying a
task feed. The feed links the run, task, plan hash, handoff step and recent episode IDs. The
developer refreshes it for each UI, test and correction call. Review and QA use the same
task scope. The host supplies the approved contract and relevant evidence alongside the IDs.
An isolated Codex call cannot dereference database IDs directly. After a restart, the build
recovers bounded review findings for the exact rejected candidate. A rejected checkpoint
cannot be used as an approved result.

For incremental reads, use the last returned episode ID as the cursor. Pages after a cursor
are ordered oldest first. Reads without a cursor return the most recent episodes first.

The event key is local to the run, agent and task. Replaying the same outcome returns its
original ID. Reusing the key for a different result raises an error. Use a new key for a
new attempt. The limit is shared with `memory_read` (default 20, maximum 100). Keep evidence
references opaque. Never pass prompts, credentials or output to the memory API.

For a trace-enabled sandbox or merge preview, bind the task memory to the trace before
passing it to the helper. The trace stores the episode when the step closes.

```python
from planner.trace import Trace

trace = Trace(db, run_id)
trace.memory = memory
```

```sql
SELECT m.id, r.revision, m.agent, m.task_id, m.action, m.outcome, m.step_id
FROM agent_memory m JOIN planner_runs r ON r.id = m.run_id
WHERE r.scope = 'repo' AND r.request_id = 'story:example'
ORDER BY m.id DESC LIMIT 20;
```

Run `python -m unittest planner.test_memory` with the local PostgreSQL connection configured.
The tests roll back their changes.

## Native planner skills

Fresh repositories get the native skills at initialization. For an existing repository, run
`python -m planner install-skills repo` with its repository scope ID. The command installs the
catalog and planner grants, preserves explicit denials and existing skill instructions, and
updates the shared planner script digests. It does not grant access to new tools. Repeating it
is safe. Script changes affect every repository sharing the database. Existing specs and
proposals remain in their checkpoints.

Each skill starts in `planner/skills/<name>.yaml`. Registration snapshots the YAML into the
artifact store. The planner checks `agent_grants` before reading the selected artifact and
rejects a changed checksum, missing file or mismatched name. Editing a source YAML has no
effect until registration. Existing inline definitions are migrated during setup. Custom
definitions that conflict with a bundled file retain a distinct source under `planner/skills/overrides/`.

| Stage | Native skills and behavior |
| --- | --- |
| Triage | `triage`, `grill-with-docs`, `grilling` and `factory-waiting` check existing behavior and prior decisions. An unresolved choice pauses the graph with options and a recommendation. Only decisions without unresolved prerequisites are shown. |
| Feature and ticket triage | `domain-modeling` adds domain vocabulary and decision evidence. Set `"complex":true` for `wayfinder` on a multi-decision feature or ticket. |
| Draft | `to-spec`, `adaptive-depth` and `harness-evidence` produce the problem, solution, implementation decisions and test boundary. `to-tickets` and `scenario-design` add vertical tasks and end-to-end scenarios for features and tickets outside security remediation. |
| Review | `requirements-checklist` checks coverage and consistency independently of the drafting call. |
| Stretch proposal | `be-delusional` is an explicit alternative to the normal plan. |

Use a separate request file with `{"kind":"feature","skill":"be-delusional"}` or the alias
`bedelusional`. Run the normal `plan` command with that file. After safety review and repository
analysis, the planner returns a proposal with the baseline, evidence, target, invariant,
verification method and fallback. It does not produce an approvable build spec. The same
intake revision can retain a normal plan and one stretch proposal. Security remediation
and architecture decisions use the standard route.

The [Pocock engineering skills](https://github.com/mattpocock/skills) informed triage,
clarification, domain modeling, specification and slicing. [Dan McAteer's skill](https://github.com/DannyMac180/skills/tree/main/be-delusional)
informed the stretch proposal. The additional controls draw on [Marshal Factory](https://github.com/ski043/marshal-factory/blob/main/playbooks/factory.md),
[GitHub Spec Kit](https://github.github.io/spec-kit/reference/agentic-sdd.html),
[StrongDM](https://factory.strongdm.ai/), [BMad](https://github.com/bmad-code-org/BMAD-METHOD)
and [OpenAI's harness engineering](https://openai.com/index/harness-engineering/).

## Intake and builder contract

Local checks reject common credential disclosure requests and flag obvious login/summary mismatches at story creation, revision, Linear creation and import. The planner repeats those checks for existing records. A separate model review checks the full story for conflicting goals, hidden instructions, ambiguous outcomes and unsafe data handling before research or repository reads. A blocked result requires a new revision. Clarifications pause the graph. These checks are heuristic. Review the original requirements before approval.

The version 4 handoff includes triage, skill stages, decisions, a test boundary, scenarios and a developer schedule. Each feature task must link to a scenario through a named acceptance check. The host rejects missing coverage, cycles, unknown references and unordered edits to the same file. A separate model call reviews the proposed handoff against the original requirements. Named tests are planned work and have not been executed.

### Running build agents

The local builder consumes an approved v4 plan. Configure the developer, reviewer, tester
and repository image **before** planning. The spec pins all three policies and the image.
Use a disposable story and an approved snapshot containing the production files, writable
test files and a separate protected Python unittest suite. The protected suite must be in
`planner_paths` and outside every task's write paths.

```sh
python -m planner install-skills repo
docker build -f infra/developer/SafeAnything.Dockerfile -t saarang-safe-anything:1.2.1 .
python -m planner register-tool safe_anything --settings "{\"image\":\"$(docker image inspect saarang-safe-anything:1.2.1 --format '{{.Id}}')\",\"fail_on\":\"high\"}"
python -m planner enable-agents org
python -m planner register-tool dev_test --settings '{"test_file":"protected.py"}'
python -m planner register-tool qa_test --settings '{"test_file":"protected.py","metric_file":"probe.py"}'
```

The enable-agents command grants the native roles at the selected scope. Use an organization
for shared defaults, or a project or repository for narrower access. Existing denials remain in effect.
Release numbers are catalog-wide. Use a scoped release binding for repository-specific profiles.

```sql
INSERT INTO agent_grants(scope, agent, capability, enabled)
VALUES ('repo','developer','dev_test',true), ('repo','tester','qa_test',true)
ON CONFLICT DO NOTHING;
```

Use the image registration below, then plan and approve the exact hash. Specify Python
unittest methods with names beginning with `test_` in the request. Run the builder on the
same journal and job. Its JSON contains the verified replacement texts and candidate digest.

```sh
python -m planner build repo 42 SPEC_HASH --db journal.sqlite
python -m planner trace repo 42 --db journal.sqlite
```

The host verifies the current intake, approval, policy, pinned Git head and image. The
LangGraph loop runs each wave's developers concurrently. Each gets its own model call, scoped
source, memory and isolated Docker test. The model can return only anchored edits for
approved files. Failed checks can trigger a bounded retry. Repeated candidates stop the task.
The integration gate applies the disjoint changes together and reruns the protected suite,
developer unit tests and every named acceptance check through this wave. Only passing waves are recorded in
`build_waves`. The next wave receives the verified prior changes. The output is a local
candidate for review. Use the publication option below to create a pull request.

### Publish and monitor a verified run

The local planner CLI uses the signed-in GitHub CLI account. The desktop draft publisher
continues to use its GitHub App. The planner needs its own `delivery` role with the
`delivery` script and `github_watch` tool. The `enable-agents` command grants those two.
Grant publication only on the intended repository **before planning**. The spec pins the
role policy, Git base and optional GitHub issue number. For a GitHub issue, add
`"github_issue":42` to the request. A Linear job uses its existing team and ticket ID.

```sql
INSERT INTO agent_grants VALUES ('saarang-python','delivery','github_publish',true)
ON CONFLICT DO NOTHING;
```

The local `saarang-python` scope targets the Python control plane. The writable test
file is `tests/test_linear.py`, with `tests/test_store.py` protected. Use a story with
Python unittest acceptance methods and set `SAARANG_REPOSITORY` to
`saibheema/saarang-control-plane`. The scope reads committed files from GitHub.

```sh
python -m planner build saarang-python 42 SPEC_HASH --db journal.sqlite --publish --wait
python -m planner watch --run RUN_ID --interval 60
python -m planner watch --once
python -m planner run-log RUN_ID
```

Use the actual approved job and spec hash. `--publish` opens a reviewable PR only after
all waves, reviews, security checks, scenarios and metrics pass. `--wait` keeps the
process polling until closure. Without it, run the separate watcher for all open runs
or restart a single run by ID. The watcher uses a PostgreSQL advisory lock and resumes
from durable state. It does not merge, approve or close PRs. An approval is evidence
of a human review, and polling continues until closure or merge.

Before each external write, the host checks the current approval, publisher and
repository. A deterministic branch and durable write intents allow reconciliation
after lost responses. A repeat publication looks up the same PR. A moved branch or
base blocks further automation. For an ambiguous missing branch or PR, check GitHub
before proceeding. The original record remains available.

The watcher reads GitHub issue comments, PR conversations, inline comments and reviews.
It records linked Linear comments as evidence when the read-only Linear integration is
configured. Only a GitHub user with repository write access can request a recheck or
submit a change proposal. A review must also match the verified head and come from
someone other than the publisher. The watcher deduplicates feedback by source, external
ID and body hash. It never runs comment text as commands or passes it to the developer.

- `/saarang recheck` reruns the tester on the verified snapshot.
- `/saarang change Describe the requested behavior` queues a follow-up. A change
  request or substantive inline review also queues a proposal when it passes intake.
- `python -m planner followup RUN_ID KEY --db journal.sqlite` files one unapproved
  story from a queued proposal. Use the key in the `followup_queued` event. The new
  story goes through normal planning, approval and build gates.

`planner_steps` holds the node trace. `delivery_runs` stores the branch, PR, status and
poll timestamps. `run_log` holds the publication, feedback, recheck and closure timeline.
`delivery_feedback` tracks deduplication and action status. `delivery_followups` holds
bounded change proposals separately from logs. Closure creates a scoped learning proposal
with review counts and failed model attempts. A human must approve the learning before
the planner can use it as guidance.

The pilot supports Python unittest in the local image. Keep the source and candidate database
private. Named test discovery verifies execution, while the protected suite supplies independent
regression checks. Review the actual assertions and the candidate before using it.

### Role graphs and exit conditions

After approval, the tester designs independent input and expected-output fixtures for each task
in the next wave. The reviewer checks coverage, expected outcomes and negative controls before
the first developer call. The host validates data-only fixtures for approved Python functions
or the configured browser profile. It binds the reviewed suite to the run, spec and handoff
in the task event log. Each fixture includes the predicted output of a specific faulty behavior.
The same comparator must reject that output before a reviewer evaluates the example. An
actionable rejection allows one revised design and a new review before development. Repeating a
rejected design or receiving a second rejection stops the task.

Each of the two test design stages can correct one invalid response per task, including
after a restart. An invalid reply never qualifies as a design or review. The step records
bounded validation feedback and a diagnostic filename. Only the private local file in
`SAARANG_ARTIFACT_DIR/diagnostics` retains the full error and rejected reply when available.
### Read-only story impact review

A new approved plan pins the Graphify dependency graph and source digests. The host expands the
review scope in both directions across related approved files, supplementing Graphify with Python
imports and shared client/server routes. A shared route is a lead, not proof of a dependency.
Every candidate review receives the whole story, pinned baseline, actual edits, and a literal
producer inventory. A pass requires complete path coverage, exact source citations, and grounded
producer/consumer citations for the listed variants. Unauthorized or missing impact evidence holds
the build; the Developer's handoff and write paths do not change. A reviewer assertion is not a
substitute for an executed check.

QA reruns the original protected suite and frozen acceptance cases, plus the original named unittest
methods in connected approved regression files. For executable producer cases, an already approved
`*.saarang-contract.json` path can declare a version-1 data-only object with `producer` (source path),
`consumers` (source paths), and `cases`. Each case has a `witness` object with `field` and `value` found
in pinned producer source, and a `fixture` using the existing independent acceptance case format.
An example can bind a producer's `{"field":"status","value":"held"}` to an approved public consumer
function and an exact expected result. QA runs the same case on the immutable baseline and the
integrated candidate in its existing sandbox, records both observation digests, and blocks either
failure. The candidate cannot replace its own regression tests or contract inputs.

Static graph analysis is limited to approved paths. Dynamic dispatch, generated code, schema
evolution, and values assembled at runtime may need additional contract fixtures. Literal inventory
items are review leads, not proof that every producer/consumer pair exchanges that value. Existing
plans without the pinned graph must be refreshed and approved before a new build.

For JSON export, test design, review and development share an example snapshot, the output
field layout and the stage names from the pinned history producer. The tester derives the
expected values independently and can require absent fields or exact document equality.
Fixtures can also accept a missing or null field and reject privacy markers recursively.
The serializer driver detects changes to the input snapshot and distinguishes a thrown
rejection from a returned error document. A fixture can select a newly filed job or a
job waiting for review from a temporary offline Store in the existing sandbox.

The developer receives a read-only copy of those fixtures. The host runs them in separate
containers with the candidate's product files, comparing results against the original expected
values outside the container. A failure identifies the check and fixture for correction within
the approved attempt limit. Each acceptance receipt references the execution step. The trace
links the requirement IDs and changed files to named tests and fixtures. It records the expected
and observed value or a bounded summary and the first mismatched field. The developer receives
the same failed candidate on retry and restart. The host retains untouched files and rejects
changes to passing test methods and shared test helpers during these corrections.

The developer graph routes the model, proposes scoped replacements and runs unit and
acceptance tests. Invalid model output, missing tests or a failed check returns to routing within
the approved attempt limit. Repeated candidates, denied access and exhaustion stop work.
Every attempt is counted in PostgreSQL across restarts.

Failed sandbox receipts retain the process exit code and up to four typed failure records.
A zero-based test index refers to the handoff checks followed by the developer unit manifest.
The runner can also report the test line and a subprocess exit code. The next attempt verifies
the stored record against the run, task, sandbox attempt, candidate and output digest. The
retry receives those facts and the approved source. The sandbox diagnostic excludes raw output
and exception messages. Missing or malformed reports are recorded as failures.
The original attempt limit still applies.

Each developer request includes the exact writable paths and assigned acceptance methods.
The response has one field, `edits`, mapping paths to arrays of unique, non-overlapping
`before` and `after` fragments. The host computes the snapshot and patch digests. It
discovers one to thirty distinct new unit methods in the edited test files, ordered by
path and source line, excluding existing methods and assigned acceptance cases.
The sandbox checks the named methods actually run once. Each proposal counts as one
attempt. A rejection records up to four codes with a field, anchor, check or JSON position.
The next attempt receives these codes and any preceding sandbox failure. Transport
failures stop the run. For an unambiguous failing assertion the host derives its ordinal,
kind and digest from the candidate. A failed browser check can trigger an offline
diagnostic probe. Its stage helps the developer retry within the same budget.
Structured output is validated locally against the response schema and the approved handoff.
The host applies anchors against the original snapshot. Omitted text is preserved. Before
sandbox execution the host rejects missing JavaScript entry points and changed existing tests.
A reviewer rejection invalidates the provisional checkpoint. A new candidate can be proposed
only within the original task budget, and must pass the sandbox and review again.

The `qa_test` profile `"browser":"job_export"` requires independent Chromium downloads.
The active export contract and test profiles reach intake before any repository read. The
independent handoff review receives the pinned snapshot and ticket-to-timeline mapping.
For the nine-check Job export contract the developer produces the UI sections and Python
methods in two bounded responses within one attempt. The host supplies the standalone
browser and serializer test drivers, anchors the edits and verifies the combined candidate.
Both calls receive the approved steps, deliverable, task-specific graph references and
the snapshot, verification and timeline functions available within the task's read paths.
The Python driver passes the snapshot and selected job ID to the JavaScript serializer.
Ordinary discovery skips only the generated Export class when Node, Playwright or Chromium
is unavailable. Sandbox and QA reject any skip and require all nine cases and the extra unit.
For a local build, a developer router with `issue_retries` set to 1 or 2 enables a
per-issue correction limit. The approved schedule allows one initial proposal and the
specified corrections for each acceptance method and the extra unit. A recurring failure
on the same method counts against its own limit, even across proposals. Repeated review
findings count once per candidate by check, issue, file and condition, including on resume.
A06 failures
trigger one fresh sandbox execution of the same candidate before developer feedback.
The trace records that execution separately from a new proposal. The protected suite
and independent review still require the full candidate to pass.
The host binds the additional unit to the name in the approved steps when supplied.
The Python response schema requires each assigned ID and the extra unit by name. A focused
correction requires only its requested IDs. The host retains partial responses provisionally
and checks complete coverage before any tests can run.

For a local nine-check Job export build, pass `--reuse-candidate DIR DIGEST` to `planner build`
with the saved files under their original paths and the candidate digest. The host checks the
digest, baseline and test inventory, preserves the UI, and asks the developer to append focused
subtests to A04, A07 and A09. The result runs through the same browser, sandbox, review, scan
and QA gates. A resumed build must use the same candidate. Publication is unavailable in this mode.
For the rejected export containing a terminal phase_order subtest, use `--repair-candidate DIR DIGEST`
with a fresh approved local plan. The developer may change the verification and planner sections of
the serializer, correct that subtest and add A07 and A09 coverage. The host independently checks
reversed verdicts and the pinned planner stages before the ordinary verification gates.
The developer checks JavaScript syntax, the serializer and real Chromium downloads before
the test-writing call. The host binds test bodies to the approved names, compiles each method
and runs them in order, stopping on the first failure. Each stage permits one focused correction
within the same proposal. The complete protected sandbox, browser gate, review and independent
QA still apply. The planner, router and developer record the same handoff digest. The trace
records input and instruction digests, assigned checks and graph counts for each developer call.
For an incomplete method response the host records the requested, received and missing IDs.
It retains the submitted bodies provisionally and asks for the missing methods before running
the assembled suite. Unexpected keys cannot overwrite retained methods. Missing methods count
against the same per-issue correction budget as failing methods.
Repeated identical errors from named subtests occupy one diagnostic entry. Distinct
failed methods can then receive feedback in the same correction. The browser rejection
helper returns a list of alerts and an integer download count for each input. The control
helper returns the parsed document directly.
When a method fails twice, the next attempt in the same build receives the failed case,
the previous bodies and the bounded observation. Browser errors carry the zero-based input
index and failure category. A stalled renderer can restart once before any UI interaction.
The Job export UI preflight checks an absent job ID, a nonexistent build and a foreign
build through the actual button. The developer can edit the navigation declaration to
preserve an undefined Job ID. Rejection batches reuse a Chromium page, navigate to a
fresh document with empty storage for each input and isolate the request and event handlers.
Startup recovery resumes at the first unfinished input. The independent download gate,
protected suite, named acceptance methods and fresh QA still run on the assembled candidate.
The developer receives the preceding UI and test sections in memory within the same task.
Failed code stays out of persisted diagnostics. Python syntax failures include the line,
column and a bounded category. Model usage counts the two responses individually. The runner records elapsed milliseconds per
assigned check and unit, a bounded subprocess category and the failing browser stage.
A timeout can use the remaining attempts. Restart reads
the last matching failure for the same run and task.

Both developer and QA run the protected suite for this profile. After the sandbox passes,
the host runs Chromium in a fresh offline workspace and parses completed, held and
missing-planner-ID downloads. A failed download or source-only browser assertion consumes
the current proposal and prevents review. Restoring a checkpoint requires the matching
browser receipt. QA repeats the downloads after review and records candidate, asset,
harness and file digests. The independent scenario
suite can import the observed summaries from the temporary `saarang_browser.downloads`
fixture. Only a matching QA browser receipt permits integration or a restored wave.
Diagnostic probes cannot satisfy this gate.

For an explicitly authorized local infrastructure retry, use the ordinary exact-hash
`approve` command with `--continuation SCHEMA RUN_ID OLD_HASH --repair-proof FILE`.
Both histories must be in the same PostgreSQL database. The operator supplies the current
owner decision. The old label alone cannot authenticate anyone or approve a new run.
The command checks the original approval and failure, current review, unchanged task and
permissions, and a verified local repair. It records a single-use decision in the same
transaction as the new approval. This path grants no publication or final acceptance.

The reviewer graph first checks for changed existing tests and missing assertions. It then
reviews the exact tested candidate against the task, source and requirements. Findings must
identify a changed file and line. The reviewer has one opportunity to correct invalid
locations on the same candidate. A second invalid response stops the build. For browser
tasks each finding must identify an approved check and a specific issue. The developer
receives the location, issue type and approved expected behavior for each finding.
A finding blocks the wave. The reviewer cannot edit files.

The tester graph starts each wave with Safe-anything, then uses the read-only QA profile
to rerun all completed tasks' named checks,
extra units and the protected regression suite. It then replays the frozen fixtures for every
completed task against the combined snapshot. At the final wave it designs separate
scenarios from the approved contracts and public signatures, executes them in a fresh
container and measures any numeric targets. A malformed scenario design gets one retry.
The scenario module stays in the sandbox.
Only a passing wave reaches the database. A failed gate stops dependent work.

Each graph records its steps and exit reasons. Task memory links the developer and reviewer
steps to the handoff. A tester receipt records the tested snapshot digest and case names.
Use the trace command with the job ID to inspect the decisions.

### Security gate and Ponytail

The tester's `safe_anything` tool runs [Safe-anything](https://github.com/erkamyaman/safe-anything)
1.2.1 in a separate, network-disabled container. The Dockerfile verifies the upstream
Linux archive checksum for ARM64 or AMD64. The scanner receives only the approved wave
snapshot, including test files. It runs before executing the combined candidate. By default
a high or critical finding stops the wave. The profile supports low, medium, high or critical
as the minimum blocking severity. Incomplete scans, missing files and inline suppressions
also stop the wave. Each receipt records the tool release, image, file count, offline status
and rule, severity, path and line for each finding. Raw snippets are excluded. Offline execution
skips dependency vulnerability lookups.

The developer loads the native `dev_ponytail` skill on every attempt. It adapts
[Ponytail](https://github.com/DietrichGebert/ponytail) to the structured handoff. It favors
the smallest complete change, existing helpers and standard libraries while preserving
validation, security, accessibility, compatibility and test obligations. The skill and
scanner are subject to the same scoped grants, release selection and policy pinning as the
other role capabilities. Replan after changing a pinned release.

### Model routing and skills

The planner, developer, reviewer and tester default to GPT-6.1 Terra. The developer router
uses low effort for a bounded first attempt. Security work, an explicitly complex request,
a retry, more than two writable files, more than five acceptance checks or over 32,000 bytes
of source select the advanced tier at medium effort. Explicit model grants and router
settings still apply. The reviewer and tester can raise effort on a retry.
The `implement` trace records the model, reason, tier,
effort and selected skill versions. The developer model grant must allow the selected name.
Register model IDs available to your Codex account in the router profile. The effort setting applies to Codex calls.

```sh
python -m planner register-tool dev_router --settings '{"standard":"gpt-6.1-terra","advanced":"gpt-6.1-terra","max_checks":5}'
```

Use the same role at organization, division, project or repository level. A denial wins at
any level. The closest `agent_releases` binding selects an active version. Without a binding,
the highest active version applies. An inactive pinned release disables that capability.
For example, pin the approved dev_test release returned at registration and grant it to the
repository. Replace the version number with the actual release.

```sql
INSERT INTO agent_grants VALUES ('repo','developer','dev_test',true) ON CONFLICT DO NOTHING;
INSERT INTO agent_releases VALUES ('repo','developer','dev_test',2)
ON CONFLICT (scope,agent,capability) DO UPDATE SET version=EXCLUDED.version;
```

The developer skills cover implementation, developer unit tests and verification. A feature adds
feature delivery. Use `"api":true` for API design and implementation. A security request or
security flag adds defensive checks. Retries add debugging. The operator sets these flags
in the request. Add a granted custom skill through `planner_skills` using the developer role
and one of all, feature, bug, ticket, security, api or retry. Each skill is a native YAML
file under `planner/skills`. The database stores its release reference and digest.
Reviewer skills cover the code, contract and tests. Tester skills cover independent scenarios,
regressions and metrics. Each role has its own feature, API and security skills. For example,
to add a previously registered project-specific review skill, grant it and assign its stage.

```sql
INSERT INTO agent_grants VALUES ('project','reviewer','project_contract',true);
INSERT INTO planner_skills VALUES ('project','reviewer','api','project_contract');
```

### Numeric acceptance targets

Add measurable targets to the planning request. Each approved metric has a unique name, unit,
operator and finite target. Supported operators are <=, >= and ==. The host copies these
targets into the hashed spec. Market experiment proposals remain research until the operator
supplies a measurable target and a repository probe.

```json
{"kind":"feature","customer_facing":false,"api":true,
 "metrics":[{"name":"incorrect_summaries","unit":"count","operator":"==","target":0}]}
```

Register a protected probe with the tester profile. The file must be an approved path outside
every task's write scope. Its `measure()` function returns a dictionary of numeric values in
the declared units. The final gate runs it in a fresh container and compares each value on
the host. Missing, nonnumeric or failing measurements stop the build. The output includes
the actual values, target comparisons and per-wave receipts.

```sh
python -m planner register-tool qa_test --settings '{"test_file":"protected.py","metric_file":"probe.py"}'
```

### Open-source practices used

- [GitHub Spec Kit](https://github.com/github/spec-kit) carries requirements into implementation. Saarang links each task to explicit acceptance IDs.
- [CCPM](https://github.com/automazeio/ccpm) isolates parallel work. Saarang uses scoped snapshots and a verified wave boundary.
- [StrongDM Software Factory](https://factory.strongdm.ai/) evaluates external scenarios. Saarang keeps regression checks and metric probes outside developer write access.
- [Matt Pocock's TDD skill](https://github.com/mattpocock/skills/tree/main/skills/engineering/tdd) emphasizes observable behavior. [Superpowers verification](https://github.com/obra/superpowers/tree/main/skills/verification-before-completion) requires fresh execution evidence. Saarang checks named methods and holds the wave until they pass.
- [API design principles](https://github.com/wshobson/agents/tree/main/plugins/backend-development/skills/api-design-principles) and [OWASP API authorization](https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/) inform contract compatibility and resource-level authorization tests.

### Developer scheduling and sandbox pilot

The task's `files` list defines writable paths. Optional `read_files` add read-only
dependencies. Both lists must be approved, disjoint and cover all referenced source nodes.
The scheduler also separates a reader from a concurrent writer of the same path.

The planner generates `execution.waves` before hashing the spec. Each wave contains up to
three ready tasks with disjoint write paths and no direct Graphify edge between their assigned
nodes. The peak wave width gives `developer_count`. This conservative schedule uses batch
barriers. A single dependency chain uses one developer, even when the feature is large.
Shared files must have an explicit dependency in the spec. A direct graph link serializes
the pair as an extra precaution. A graph without an edge cannot prove semantic independence.

Each handoff contains the task, requirements, steps, base commit, approved files, checks and
attempt limit. The initial heuristic allows one attempt for a single-file, single-check task,
two for a task with multiple files or checks, and three above three files or four checks.
The builder enforces those limits, a shared time budget, repeated-candidate detection and
fresh approval after a scope or base change.

The local `planner.developer` pilot accepts a candidate and an approved snapshot. Resolve
the `developer` role separately with `policy.resolve(db, scope, repository, agent="developer")`.
It requires explicit `dev_read`, `dev_write` and `dev_test` grants. Register the test
profile with `python -m planner register-tool dev_test --settings '{"test_file":"test_feature.py"}'`.
The protected Python test must be available in the readable snapshot
and cannot be edited. This proof uses a fresh writable tmpfs in a non-root, network-disabled
Docker container, with no repository mount or publishing credentials. It records the task,
developer, base, candidate digest, tool versions, elapsed time and outcome in a receipt.
The standalone candidate helper checks a single supplied patch. When calling the
developer helpers with `trace=Trace(db, run_id)`, candidate tests and merge previews
record separate steps. Pass `task_id` for a task-specific merge preview. The traced
candidate helper stops after a pass, a repeated candidate, or the attempt limit. A standalone
helper call without a run returns its receipt only.

### Images by scope

The `scope_images` table stores a versioned image per scope. The `active_scope_images`
view selects the highest active version. A repository image is used for developer work.
An optional organization image handles read-only GitHub metadata and source retrieval.
The planner first verifies the repository and its full scope lineage, then looks up exactly
the repository and its organization. A repository with no active image can still be planned,
but cannot execute developer checks. The organization image is never a fallback for a developer.

The plan records the image reference, scope and version in the execution schedule and each
task handoff. The sandbox compares the handoff with the current binding and records the
actual image in its receipt. A changed binding requires a new plan. Legacy `dev_test` image
fields are ignored. Tool grants remain separate from image selection.

For existing databases, run `python -m planner install-skills <repo-scope>` once to add
the table and planner script grant. Build the local profiles from the repository root:

```sh
docker build -f infra/developer/Dockerfile --target saarang-dev -t saarang-developer:local .
docker build -f infra/developer/Dockerfile --target git-intake -t saarang-git-intake:local .
python -m planner register-image repo "$(docker image inspect saarang-developer:local --format '{{.Id}}')"
python -m planner register-image org "$(docker image inspect saarang-git-intake:local --format '{{.Id}}')" --inactive
python -m planner image-versions repo
```

Replace `repo` and `org` with actual scope IDs. Use a local image ID or an immutable
registry reference such as `registry.example/team/service@sha256:<64 hex digits>`.
The runtime uses `--pull=never`. Provision and test the exact image on the worker before
activating it. For rollback, run `python -m planner deactivate-image repo 3` to select
the next highest active version. Use `activate-image` to enable a staged version.

The organization image is optional. Without one, the planner uses the host GitHub CLI.
To activate the image, configure a repository-scoped read-only token via
`SAARANG_GITHUB_READ_FILE` or `GH_TOKEN`. The trusted intake container receives the token
through standard input and only performs GitHub API GET requests. Developer containers
receive no token. The current developer helper still runs one protected Python test file.
The broader repository test suite is a separate image qualification step.

The separate `merge_preview` helper uses Git's three-way merge on explicit commit IDs.
It returns conflicting paths or a candidate tree that still needs integration tests.
Run it on a disposable integration checkout. A future integration worker should combine
each wave into a temporary head, rerun the full feature checks, and compare it with the
latest main before publication. A conflict stops the affected tasks. Record run ID, wave,
task, agent, attempt, base and candidate, check results, cost, duration and stop reason
on each transition. The existing application runner still uses its single-job workflow.

## Capability versions and rollback

Run `python -m planner install-skills <repo-scope>` once to migrate the previous catalog.
The migration preserves the last recorded version and grants. It cannot reconstruct older
files that were overwritten before versioning. A legacy script with only a checksum and
no matching file remains inactive. New releases use the next integer per capability.

The `capabilities` table holds stable names and kinds. `capability_versions` holds one row per
release with an active flag, tool settings, and an artifact reference and checksum where applicable.
The `active_capabilities` view selects the highest active version for each name. PostgreSQL holds
references to YAML, not skill text. Set `SAARANG_ARTIFACT_DIR` to a shared persistent directory
for multiple hosts. The local default is `~/.saarang/artifacts`. Back up the directory and PostgreSQL together.

```sh
python -m planner register-skill to-tickets --inactive
python -m planner versions to-tickets
python -m planner activate to-tickets 3
python -m planner deactivate to-tickets 3
```

These commands illustrate a catalog where v2 is still active. Deactivating v3 selects v2.
If all versions are inactive, optional skills and extensions are skipped. Mandatory safety
reviews, required tools and runtime checks fail closed. Repeating registration of identical
content returns the existing latest version. Use activate or deactivate to change its state.
Activation is shared across the database. Scoped grants and explicit denies remain independent.
The planner pins the selection in its policy hash and records selected versions in the spec.
An in-flight run stops when its effective policy changes. Start a new plan against the same
intake revision to use the new policy.

Register settings for the configurable tools using `register-tool NAME --settings JSON`.
Available fields are `model.name`, `repo_read.max_bytes`, `repo_read.commit`, `memory_read.limit`,
`graphify.image` (a local image ID), `public_search.max_output_tokens` and
`public_evidence.min_sources`. An empty object selects the built-in defaults.

```sh
python -m planner register-tool memory_read --settings '{"limit":12}'
python -m planner register-script intake_guard --file ./review.py --inactive
python -m planner register-script graphify_index --file ./index.py --inactive
```

The planner can switch the intake guard and Graphify script without rebuilding the service.
An intake guard defines `findings(title, description)` returning a list of objects with
`code`, `message`, and `severity` (`block` or `clarify`). An index script reads `/source`
and writes graph JSON to stdout. Both use the existing isolated Docker runtime for
replacement code. The normal application runner still uses its built-in intake guard.

For a new tool or script, use `register-tool NAME --file ./program.py` or
`register-script NAME --file ./program.py`. A separate grant and stage assignment are
required, as for a skill below. These extensions receive a JSON object with `inputs` and
`graph` on stdin after repository analysis and must return a JSON object on stdout.
They run in a network-disabled, read-only container without host credentials. The planner
treats their output as evidence. Registration alone grants no access.

The host modules `flow`, `policy`, `skills`, `spec`, `tools` and `versions` are versioned for integrity
and traceability. A host code change still requires a matching runtime release. Selecting
a mismatched host version fails closed.

## PostgreSQL controls

- `capabilities` records names and kinds. `capability_versions` holds the releases and `active_capabilities` exposes the current selection.
- `agent_grants` controls each capability for one agent at one scope. An explicit denial anywhere in the lineage overrides grants. Missing grants deny access. `planner_paths` restricts the source snapshot by repository.
- `planner_skills` attaches additional registered skills, tools or scripts to a request category. Register the file, then grant the capability and assign it in one transaction.
- `learnings` supplies approved, unexpired records from the same agent and scope lineage. `planner_runs` stores the final JSONB draft, approval and route. `planner_events` records calls. LangGraph maintains its own checkpoint tables.

For a division skill, create `planner/skills/accessibility.yaml` with the following fields.

```yaml
name: accessibility
instructions: >-
  Include assistive technology users in the acceptance criteria.
```

Run `python -m planner register-skill accessibility` to register it without granting access.
After reviewing changes, repeat the command to publish a new version. For a migrated
override, specify its file with `--file`.

```sql
BEGIN;
INSERT INTO agent_grants VALUES ('division','planner','accessibility',true);
INSERT INTO planner_skills VALUES ('division','planner','market_analysis','accessibility');
COMMIT;
```

The pilot sends selected issue text, approved source files, graph metadata and approved memory to the configured model. The code snapshot is stored in checkpoints. Restrict access to the dedicated database. Research receives the public topic, the selected research skill and any approved source bundle. Keep credentials and private details out of public topics and research instructions. Graphify indexes only approved paths, so dependency coverage is limited to that snapshot.

## Local execution, recovery and evidence

To file a story from the local browser, set `SAARANG_PLANNER_SCOPE` to the initialized repository scope and `SAARANG_REPOSITORY` to its repository. Start `python -m saarang serve --open-browser` from the planner environment. The local UI submits stories to SQLite and displays the current revision's PostgreSQL trace. Use the planner CLI to execute those stories. The local runner leaves repository jobs for the planner when this setting is present.

```sh
python -m planner trace repo 1 --db PATH
python -m planner pause RUN_ID
python -m planner resume RUN_ID
python -m planner build repo 1 APPROVED_HASH --db PATH
python -m planner build-batch repo --db PATH --workers 2 --job 1 HASH_1 --job 2 HASH_2
```

Pause is cooperative. A model or sandbox already in progress can finish before the next checkpoint. Resume clears the pause, then rerun the original plan or build command. The build verifies its approved inputs again. It restores a tested task for review, a reviewed task for integration, or an integrated wave for the next wave. A failed review requires another review of the same candidate. To change the candidate, revise the story and approve a new plan. Batch builds accept up to 32 distinct jobs and 1–4 concurrent tickets. Each ticket retains the per-wave developer limit. Publication is an individual opt-in command.

Execution shows the latest stage and progress. Open the job to see its timeline. Benchmarks uses the currently selected run per job. It counts distinct attempted tasks, integrated tasks with acceptance evidence, observed model calls, token totals, and recorded interventions. Elapsed time spans the first and last recorded event, including waiting. Missing usage or pricing is unknown.

### Optional Hawkeye evidence gate

Pin both `hawkeye_script` (approved workflow ID) and `hawkeye_public_key` (32 raw Ed25519 public-key bytes in lowercase hexadecimal) in the request before planning. The approved plan binds both values. Earlier plans with a script but no key require a fresh plan and approval. The verifier's private key stays outside Saarang.

After the build, run `python -m planner hawkeye-manifest RUN_ID`. The independent verifier runs the approved checks on the candidate and signs the result. Import the signed export using `python -m planner hawkeye-verify RUN_ID result.json`. The local verifier adapter must sign the report. The Hawkeye API's ordinary completion response does not include an Ed25519 signature.

The export contains `id`, `scriptId`, `status` equal to `success`, `completedAt` in epoch milliseconds, `evidence` and `signature`. The evidence object has `manifest_digest` and `checks`, keyed by every original acceptance ID. Each check contains `passed: true` and a 64-character lowercase SHA-256 `observation_digest`. The manifest binds the script, approval, revision, commit, candidate, snapshot and exact acceptance conditions. The signature is the lowercase hex encoding of the Ed25519 signature over `planner.hawkeye.signed_bytes(report)`, which serializes the five signed fields as sorted compact ASCII JSON.

Saarang verifies the signature during import and again before publication. A missing, changed, stale or unsigned verdict holds delivery. A repeated import of the same signed result is idempotent. The CLI never publishes based on a successful Hawkeye result alone. The operator approval and human PR review remain in force.

For a separate local integration check, install the dependencies in the personal Hawkeye checkout, set `SAARANG_PLANNER_DB` to a disposable loopback PostgreSQL instance with permission to create a database, and run `python -m planner.hawkeye_smoke PATH_TO_HAWKEYE`. This runs the actual Fastify API in-process with a temporary synthetic account and minimal test schema. Its independent fixture checks the cart result on a fresh snapshot and signs the Hawkeye result with an ephemeral key. It then exercises Saarang's publication gate using the in-memory GitHub fixture.

### Synthetic comparison

Run `python -m planner.benchmark` with `SAARANG_PLANNER_DB` pointing to a disposable local PostgreSQL database. It creates a temporary schema, replays deterministic Codex CLI responses for both arms and runs the identical independent acceptance suite in fresh directories. It reports measured local execution time, synthetic token counts and unknown cost. This is a harness check, with no live model quality or price measurement.

### Sealed checklist and runtime evidence

New plans seal one product-independent checklist before calculating the plan
hash. The checklist binds each acceptance ID to its scheduled task and exact
handoff. Its ID derives from the run and revision; child IDs derive from the
parent ID and fixture name. Fixture bytes and the reviewed suite have separate
digests, so retaining a child ID does not carry forward a pass.

TDD authoring, independent fixture review and acceptance execution record the
same bounded checklist reference in their existing role-attributed trace
events. Reload checks the reference after the existing fixture, candidate,
scope and reviewed-evidence checks. There is no model-supplied verdict or new
execution permission in the checklist.

The recovery prerequisite is read-only. A new task checkpoint identifies its
original host runtime. A scoped review proof binds the exact run, plan, task,
handoff, checkpoint, candidate, and both executable manifest digests, and
requires original Developer acceptance and the separate reviewer event.
It does not register, select or execute a runtime, override a failed test, or
authorize release. Hosts still need an independently verified launcher to
authenticate the supplied executable manifests and run the existing gates.
There is no migration or backfill for older plans and receipts.

### Native evidence shadow contract

New plans record a v1 manifest derived from the approved Developer and Tester
profiles, scheduled paths, named cases, and task dependencies. Configuration
is not runtime evidence: dispatch leaves runtime results untested. Reopening a
previously sealed plan does not retrofit this contract.

The native workflow stamps a scope, runtime and payload digest when the host
actually produces evidence. Developer, wave QA, impact, final scenario design
and execution, and saved-wave reload use the same resolver. It reads the
original sealed trace event under its producing role and runs the existing
fixture validators before projecting a result. Aggregate scenario and impact
receipts cannot count as checklist child attestations. Scope includes the
exact baseline, patch, integrated snapshot, approved plan and runtime.

An independently reviewed runtime successor is checked only through the
scoped recovery prerequisite. A receipt for the original runtime cannot be
used as proof that the amended runtime executed it. The resolver does not
launch a runtime, enable a new test driver, or change any approval, release,
retry or security gate. Unsupported or missing shadow proof is reported
separately from the existing workflow's result. There is no schema migration,
historical backfill, global switch, or product-specific continuation code.

### Scoped local Timeline reader

The desktop can use an **existing** authorized read connection for Planner
Timeline separately from other readers. Set `SAARANG_PLANNER_TIMELINE_DB`
only when a Timeline identity is already authorized; it is a server-side
setting, not a job field, UI setting, grant command or fallback for graph
metadata. The normal configured Planner connection remains unchanged.
The Timeline read is read-only and preserves repository scope and the current
ticket/revision. The authenticated snapshot may include a three-field current
run reference derived from that exact Timeline; it is not an approval, a
graph receipt or a release decision.

The readiness manifest labels the existing Export download observer explicitly.
Its expected observations and NOT TESTED status are metadata, not permission
to use an observer. A profile absent from the installed runtime, such as a
historically scoped observer that has not been ported, remains unsupported.

### Graphify metadata for an approved local revision

The desktop can show the closed graph for the current repository Job and
Planner revision. The Planner seals metadata from pinned, scoped source and
binds it to the exact local plan. The artifact is separate from the public
plan and checkpoints; no arbitrary graph fields, labels, source content or
credentials are returned by the reader. Only the approved matching run and
current intake can be displayed. Older plans are not backfilled.

The Graphify reader uses the existing restricted Planner read connection.
It requires a read-only transaction and rejects a connection with access to
Planner history. An already-authorized Timeline connection may supply the
current run identity via the separate Timeline setting; it is never a graph
reader fallback. Graph requests must match the same current-run selector
as Timeline before and after reading the artifact. Another approved run
for the same revision is not sufficient, and unresolved Timeline identity
fails closed. No role or capability grant is installed by this feature.

The explicitly configured local Graphify QA profile uses its fixed HTTP and
Chromium observer, not the Export observer. The host pins the observer and
supplies only current, independently verified observations to the scoped
tests. A separate installed-reader startup case must also pass: real
Timeline navigation, current-revision graph and inspector, no history grant
on the graph role, rejection of stale/foreign/unapproved identities, and no
owner substitution. Unsupported or absent runtime proof is not a pass.

Run the opt-in native fixture on macOS/Linux with the two exact cached
sandbox images: `SAARANG_TEST_NATIVE_GRAPHIFY=1 python -m unittest
planner.test_graphify_view -v`. It starts only the approved temporary
synthetic reader in a disposable loopback-only database and removes it.
The default suite reports this isolated browser/startup coverage as skipped
when the fixture is not requested.

The **3D view** is an alternate presentation of the same authorized graph:
drag to orbit, use the zoom and reset controls, and select a node by pointer
or keyboard. The list and inspector remain available. Changing the job,
revision, run, or refresh generation does not allow a late response to
replace the current graph. No graph-reader or Timeline permissions change.

The native Graphify profile seals the original and spatial observer
inventories. Archived assertion names resolve through this pinned inventory
even when a new plan has different check IDs. The assertion worker uses
`assertions_for(alias)` for retained assertions and `cases_for(check_id)` for
new plan checks. In the latter, an old unambiguous alias continues to work when
no plan check has that ID. Neither namespace can qualify an old receipt or
replace the fresh per-task, role- and snapshot-bound observations.

### Inactive local native operator binding

An operator can explicitly launch a loopback desktop session for **one** native
run using `saarang serve --desktop --db JOURNAL --planner-operator BINDING`.
Without this host-only startup argument the typed `POST /planner/control`
action denies access. Do not bind it in factory, cloud, or remote deployments.
The binding file contains no credentials: its exact keys are `scope`,
`repository`, `job` (numeric SQLite ID), `revision`, `run` (native ID), and
either the exact existing Planner `request` object for a fresh run or `plan`
(the exact approved spec hash before its first build). Select the run ID from
trusted native launch inputs; a mismatch is denied. The host process must
already have the existing loopback native writer configured. Neither read
connection is used for control. The existing Planner schema installer adds the
empty operator ledger; the desktop does not install or migrate it.

The route uses the existing local bearer plus exact same Origin and accepts
only `action`, the exact bound `identity` (the five identity fields above),
and, for `pause`/`resume`, the current integer `episode`. No launch inputs or
commands are accepted by HTTP. An operator binding is not a user signature or
permission to approve or publish. The usual SQLite actions are unchanged.

A fresh bound session runs the selected native entry point. Pause sets the native
flag and reports `requested` while the worker is progressing to its boundary.
`paused` means the worker stopped and acknowledged saved checkpoint bytes.
If no supported checkpoint exists, report `unavailable`, even with the flag set;
the route does not resume without proof. Resume records `resume_requested`.
The worker revalidates the exact binding, policy and checkpoint under the
native run lock before claiming the next episode and clearing the flag.
A completed/failed invocation is not a product test or approval. Reopening a
paused binding allows its same acknowledgement to be used; reopening a consumed
claim does not run it twice. If a process dies after claiming but before a
confirmed stop or finish, report unavailable and use separately reviewed
recovery rather than redispatching uncertain work.

### Local-only rejected draft repair

`planner plan ... --draft-repair PACKET` is a host CLI input for an ordinary
local-source revision immediately following an eligible unapproved
handoff-review stop on the same intake. It is not an agent capability or a
generic draft import. The packet binds the predecessor catalog/run/latest
checkpoint/draft, the current ticket/revision/source and role policy digests,
each original finding's exact digest and proposed disposition, allowed fields
with exact preimages/results, and the resulting draft digest. Source scope,
grants and images may not expand. Never edit the predecessor to make it eligible.

Normal intake review, pinned source and graph, triage, validation and
independent handoff review still run. At draft time the verified edits replace
only drafting. The Reviewer receives the exact new draft, historical findings,
before/after fields and separate required host obligations. Each finding
requires an exact digest-keyed independent resolution. One follow-up ingress is
allowed for genuine new findings on the same source and profile pins.
The terminal checkpoint lineage must match the native review event. It retains
previously resolved fields and host obligations, and the Reviewer rechecks
those resolutions. Repeated or unresolved findings, unchanged repairs, and a
rejection after the follow-up stop explicitly. To approve a sealed result, use
the same packet with the ordinary named-owner exact-hash approval command.
An approval or test receipt never carries forward.

A removed ordinary check must be retained explicitly in the separate required
host lane. Its original check and current walkthrough are sealed, but the
platform has no general trusted producer for these external host receipts. A
build with such remaining obligations reaches Human Review with NOT TESTED and
cannot publish even if assigned QA passed. Ordinary failed QA still fails.
Neither a proposed disposition nor a submitted status is a host receipt.

### Independent finite host walkthroughs

A repair's separate required host checks are not ordinary assigned QA. Native
review sees the recognized contract and harness pins, and the exact plan hash
seals them. Graphify keeps its existing authorized startup/browser profile.
Dashboard H01 uses the versioned
[Dashboard browser interface](fixtures/host_walkthrough/dashboard-contract.json).
That interface is copied into the sealed task handoffs for TDD and Developer;
it does not add a grant or an ordinary assigned test.

H01 runs in the existing pinned, disposable, network-isolated fixture. It
loads exact staged presentation bytes, clicks the rendered Pause and Resume
buttons, and compares rendered stage/child records and control transitions to
independently reopened native state. The native worker, test repository and
input provider are host-owned fixture components. A candidate that changes
the trusted server or other staged Python cannot be loaded with the fixture
writer through this driver; a separately isolated binding would be needed.
An absent Dashboard yields NOT TESTED. The test-only reference surface is
excluded from the host bundle and never produces a product receipt.

The host appends a tester trace and receipt index for actual finite observations.
Reassessment checks the current run, revision, plan, source, candidate, staged
snapshot, check, contract, harness and QA anchor. Dashboard also binds the native
fixture episode and checkpoint evidence. A wrong rendered observation is FAIL;
unavailable tooling or evidence is NOT TESTED. Neither clears Human Review or
Delivery. There is no receipt import or new executor/grant, and ordinary
approval and release checks still apply.

### Scoped independent-review corrections

An inline Plan Review repair needs an exact acceptance text field or decision
citation for every finding. Only those fields may change; an unscoped finding
ends the inline lane and can use the existing host-owned structured repair
workflow. That workflow still requires fresh scope/source/policy checks,
independent review and separate named-owner exact-plan approval.

Test design findings identify the assigned check and either an authored case
or a whole-check gap. The host retains original case names, order and exact
unflagged fixtures, including observable Export member order. A replacement
suite is checked again against the original sealed finding and suite. Any
individually accepted, unchanged fixtures retain their lineage; implementation
still requires a complete independent suite review. Immutable host controls
remain separate, not writable fixture cases.

Code Review correction reopens a private snapshot bound to the exact independently
rejected candidate and accepts only an anchored delta at its cited locations.
A repeated, unscoped or unauthenticated rejection is not a license to redraft.
The old rejected snapshot cannot become a restorable checkpoint. Unchanged
bytes alone do not establish a new candidate PASS. Shared or unproven task
dependencies reopen conservatively, and the existing candidate, impact,
security and full QA gates run again.

The already authorized per-run event stream carries item/checklist projections
with approved references, append-only evidence fingerprints, recorded roles and
timestamps, and separate review dispositions versus execution outcomes. Model
turns and raw rejected edits stay private. A dependency NA is not a test PASS;
missing execution remains NOT TESTED and never supplies sign-off. Required host
acceptance still holds delivery independently.
