# Persisted requirements for a local Planner intake

Ordinary story text and approval commands are unchanged. On a new, unplanned
local intake, a host operator can additionally file one immutable versioned record:

```sh
python -m planner file-requirements repo JOB --db JOBS_DB < reviewed-input.json
python -m planner plan repo JOB REQUEST_JSON --db JOBS_DB --requirements ID DIGEST
```

The input is UTF-8 JSON (at most 128 KiB): version 1, a typed `reference`
draft in the native Planner shape, and `host` obligations (ID, covered requirement
IDs, procedures and optional original check IDs). The CLI reads bytes from
stdin; it does not store or resolve arbitrary filenames, URLs, or credentials.
The output is the small version/ID/digest reference. Registration requires the
existing writable host database, ordinary local scope and a pinned repository;
it cannot change any role, path, grant, or approval. Refiling identical content
is idempotent. A new version requires a new intake revision.

The reference binds the exact scope, intake, repository, revision, source and
content. Planner and independent Plan Review each resolve it through the host
and get the required obligations, not a previous provider's answer. Plans must
retain exact required acceptance rows, requirement IDs and statements, task
contracts and scope. A same-count substitution is rejected. Source citations
can be corrected through the existing independent review lane without rewriting
the contract. Typed data is not verified product evidence or approval.

The sealed plan retains just the reference in addition to the existing built
checklist. Build and Delivery recheck the binding and obligations. Existing
task feeds still resolve assigned cases and receipts. All newly admitted
runs use reference-only conversation events and checklist-bound task feeds,
whether or not an extra requirements record was filed. Implementation and
Code Review receive the relevant constraints from the approved task and sealed
plan, rather than a copy of the Planner reply. Plan Review reopens the draft
event, TDD Review reopens the exact pending suite, and Code Review reopens the
tested candidate checkpoint before their role-scoped inputs are materialized.
Existing in-progress runs
retain their original conversation protocol and approval/checkpoint semantics.
QA still executes the approved cases. Additional host obligations need actual
matching independent host evidence; without it they remain NOT TESTED and
delivery holds. Filing an obligation cannot register an observer.

The additive table and run protocol marker are installed by the ordinary host
schema setup. The marker defaults to legacy for existing records and is set
only when admitting a new run. No existing run, checklist, attempt, approval,
or receipt is rewritten.
