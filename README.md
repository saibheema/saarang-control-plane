# Saarang — Open-Source ADLC Control Plane

[![CI](https://github.com/saibheema/saarang-control-plane/actions/workflows/checks.yml/badge.svg)](https://github.com/saibheema/saarang-control-plane/actions/workflows/checks.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](pyproject.toml)
[![UI: Meta Astryx](https://img.shields.io/badge/UI-Meta%20Astryx%20%2B%20React%2019-1d4ed8.svg)](web/package.json)

**[Quick start](QUICKSTART.md)** · **[Testing readiness](TESTING.md)** · **[Planner & Agent Pipeline](planner/README.md)** · **[GKE Deployment](infra/gke/README.md)** · **[Contributing](CONTRIBUTING.md)**

**Saarang** is an enterprise-ready, open-source **AI-Driven Software Delivery Lifecycle (ADLC) Control Plane**. It orchestrates multi-agent software delivery across **GitHub Copilot CLI**, **OpenAI Codex CLI**, and **Anthropic Claude Code**, separating model roles across a **6-stage ADLC pipeline** where every release is gated by **deterministic verification checks** and **4-eyes human/policy approvals**.

---

## Core Idea: Multi-Agent ADLC Pipeline + Deterministic Gates

Unlike single-agent "trust the LLM" loops, Saarang enforces **role separation** and **deterministic machine verification** at every stage:

| # | ADLC Stage | Gate Kind | What It Owns |
|---|---|---|---|
| **1** | **Architect** (`Planner`) | `Agent` | Reads the repository graph, scopes bounded files, and drafts a specification + deterministic test plan |
| **2** | **Plan Gate** (`Plan Review`) | `Human Gate` | Enforces 4-eyes scope & acceptance sign-off before any code is modified |
| **3** | **Implementer** (`Developer`) | `Agent` | Generates scoped edits and unit tests in an isolated sandbox workspace |
| **4** | **Code Reviewer** (`Code Review`) | `Agent` | Independent model audits the diff, architecture, edge cases, and line-level defects |
| **5** | **QA Verifier** (`Tester`) | `Deterministic` | Runs sandboxed Docker unit suites, independent acceptance fixtures, and security scans (expected outputs stay outside model prompts) |
| **6** | **Release** (`Delivery`) | `Deterministic` | Pushes branches, opens draft/ready PRs, watches CI checks, and emits tamper-evident audit trails |

Every pipeline run produces an **Excel-style 6-Agent Sign-Off Matrix** (requirements & deterministic checks × all 6 stages with independent `Status` and `Evidence / Note` cells), exportable as **JSON**, **CSV**, or **GitHub/Jira Markdown**.

---

## Platform Hierarchy: `Org → [Division] → [Project] → Repo`

Most coding agents operate on one isolated folder at a time. **Saarang is designed as an organizational ADLC platform** with a flexible, deny-wins governance hierarchy inspired by cloud resource managers:

```text
Org (acme)                        ← Compliance floor: allowed providers, 4-eyes policy, base sandbox images, daily spend cap
├── [Division] (commerce)         ← Optional: domain skills (PCI, WCAG accessibility, security rules), division budgets
│   └── [Project] (checkout)      ← Optional: shared specs, cross-repo learnings, dependency awareness across services
│       ├── Repo (acme/checkout-api)   ← Scoped paths, saarang.yaml deterministic gates, test image, parallel branch checks
│       └── Repo (acme/checkout-web)   ← Playwright UI skill pack, frontend lint/build gates
└── Repo (acme/shared-sdk)        ← Direct 2-level Org → Repo works out of the box (no boilerplate folders required)
```

| Adoption Profile | Lineage | Best For |
|---|---|---|
| **Solo / OSS** | `Org → Repo` | Individual developers & open-source repos — zero hierarchy boilerplate |
| **Product Team** | `Org → Project → Repo` | Multi-repo apps sharing specs, frontend + backend context, and learnings |
| **Enterprise** | `Org → Division → Project → Repo` | Regulated orgs needing deny-wins security/compliance floors per business unit |

**Deny-wins inheritance:** A policy denial, protected path, or provider restriction set at `Org` or `Division` cannot be overridden by a lower `Project` or `Repo` — while lower scopes can freely specialize skills, model tiers, and deterministic test suites.

---

## Why Saarang Is Different (With Concrete Examples)

| Capability | Single-Agent CLIs (`Codex`, `Claude Code`, `Aider`) | Sandboxed Coding Agents (`OpenHands`, `SWE-agent`) | Closed Cloud Agents (`Devin`, `Copilot Agent`) | **Saarang v0.2 Platform** |
|---|---|---|---|---|
| **Multi-provider role separation** | Single provider/model | Usually 1 model writes & checks | Locked to 1 vendor | **`copilot` + `codex` + `claude` mixed per role + auto-fallback** |
| **Blind deterministic verification** | Agent runs & reads its own tests | Sandbox tests in same agent loop | Opaque remote CI | **Expected outputs held outside prompts in network-disabled Docker** |
| **Adaptive risk tiers (`T0–T3`)** | Manual prompt discipline | One-size-fits-all loop | Fixed workflow | **Policy-driven `T0–T3` tiers + mandatory 4-eyes on high-risk paths** |
| **Parallel same-repo conflict guide** | Manual git rebasing | Isolated workspaces | Manual PR conflict resolution | **Up to 3 parallel runs + auto clean-merge PR order & rebase guide** |
| **Audit-grade sign-off artifact** | Chat transcript | Event stream | PR summary | **6-Agent Excel Sign-Off Matrix + hash-chained audit export (JSON/CSV/MD)** |
| **Org → Division → Project → Repo** | None (single folder) | Single repo | Repo-level only | **Flexible 2–4 level deny-wins platform hierarchy** |
| **Self-hosted & portable** | Local CLI only | Heavy runtime stack | SaaS-only | **Zero-Node Python server + offline Meta Astryx UI + native MCP server** |

### Concrete Examples

1. **Preventing "LLM Self-Grading" (Blind Deterministic QA)**
   - *Typical agent*: Writes code, writes a loose test that matches its own bug, sees `pytest` exit 0, and declares victory.
   - *Saarang*: Holds acceptance fixtures (`SAARANG_CASES_FILE`) **outside the model prompts and container**. The baseline must fail and the candidate must match every expected JSON output inside an ephemeral, network-disabled, read-only Docker container before `Release` can open a PR.

2. **Cross-Model Adversarial Verification + Automatic Fallback**
   - *Example*: Route **Architect** & **Code Reviewer** to `copilot/gemini-4-neon`, **Implementer** to `codex/gpt-6.1-terra`, and **QA Verifier** to `claude/claude-sonnet-4-6`. If a provider hits a rate limit, Saarang automatically fails over along the ordered fallback chain in `saarang.yaml` — eliminating correlated single-model blind spots.

3. **Adaptive Risk Tiers (`T0` vs `T2`) Without Losing Auditability**
   - *Story A ("Fix typo in README docstring")* → Classified **`T0 Fast-Track`** (`small` model). `Plan Gate` and `Code Reviewer` are recorded as `N/A · T0 policy`, while `QA Verifier` deterministic checks still run.
   - *Story B ("Rotate JWT signing secret in `saarang/auth.py`")* → Touches a protected path in `saarang.yaml`, automatically escalated to **`T2 High-Risk`** (`expert` model), enforcing **4-eyes human approval** (`author ≠ approver`) plus the deterministic `cve_security` secret/dependency scan.

4. **Parallel Same-Repo Delivery With Clean-Merge Guidance**
   - *Scenario*: You launch **Run #12** (`saarang/auth.py` + `saarang/server.py`) and **Run #13** (`saarang/server.py` + `web/src/App.tsx`) concurrently in the 3-worker pool.
   - *Saarang*: Automatically detects the overlap on `saarang/server.py` after completion, surfaces a **`⚠ Conflict`** banner in the UI, and generates a PR advisory showing the optimal merge order (`Merge Run #12 → Rebase Run #13`) with exact `git fetch && git rebase origin/main` commands for the human reviewer.

5. **Native MCP Control From Any IDE or CLI**
   - Run `python3 -m saarang mcp` to expose `saarang_list_runs`, `saarang_create_run`, `saarang_approve_plan`, `saarang_steer_run`, and `saarang_check_conflicts` directly inside VS Code, Copilot CLI, Claude Code, or Cursor — keeping Saarang as the single governed control plane across all developer surfaces.

---

## Key Capabilities (v0.3 Software Factory)

- **Meta Astryx ADLC Control Plane UI** — Built with React 19, TypeScript, and [Meta Astryx](https://github.com/facebook/astryx) (`@astryxdesign/core`, MIT), compiled into a zero-dependency offline bundle (`saarang/ui/astryx/`) served directly by Python (`python -m saarang serve`). Features Light/Dark/System themes, `⌘K` Command Palette, clickable 6-stage ADLC stepper, live SSE console, prominent Human Decision & Directions cards, and Unified/Split `<CodeDiff>` views.
- **Adaptive Risk-Tiered Pipelines (`T0–T3`) & `saarang.yaml`** — Classifies stories into `T0` (Fast-Track), `T1` (Standard), `T2` (High-Risk / 4-Eyes / Security), or `T3` (Parallel Fan-Out), selects the right model tier (`small | medium | large | expert`) with ordered automatic fallback across **Copilot CLI**, **Codex CLI**, and **Claude Code**, and declares deterministic skill packs (`cve_security`, `ui_testing`, `runtime_inspection`). Deterministic verification checks are never bypassed.
- **Parallel Execution (Up to 3 Stories) + Autonomous Refinery Merge Queue** — Executes up to 3 stories concurrently (`SAARANG_MAX_PARALLEL_RUNS`, capped at 3). After every run, automatically scans overlapping same-repo branches and runs **Refinery** (`POST /refinery/run`) to verify speculative clean merges — automatically falling back to a human clean-merge PR guide with merge order and `git rebase` instructions whenever textual conflicts exist.
- **Digital Twin Sidecar Harness (`saarang.yaml` `services:`)** — Declare ephemeral sidecar twins (`postgres`, `redis`, `mock_http`, or custom images) to generate internet-isolated (`internal: true`) Docker Compose integration environments (`GET /twins`, `POST /twins/validate`).
- **Closed-Loop Institutional Playbooks** — Inline `<CodeDiff>` comments, PR review comments, and operator directions automatically distill into deduplicated, scope-inherited Playbook rules (`Org / Division / Project / Repo`) viewable and toggleable under **System → Playbooks & Twins**.
- **Zero-Touch GitHub Webhooks + Live SSE Streaming** — Configure `POST /webhooks/github` (with HMAC-SHA256 `SAARANG_GITHUB_WEBHOOK_SECRET`) to auto-launch runs on `saarang:run`-labeled issues, auto-heal failing CI runs (capped at 2 attempts), and learn Playbook rules from human PR comments — while streaming live stage logs to the UI over `GET /events/stream`.
- **Native MCP Server (`python -m saarang mcp`)** — Zero-dependency stdio JSON-RPC 2.0 MCP server so engineers can launch, monitor, steer, approve, and conflict-check ADLC runs straight from VS Code, Copilot CLI, Claude Code, or Cursor.
- **Enterprise Governance & Observability** — HS256 JWT / OIDC JWKS auth, 4-role RBAC, 4-eyes separation of duties, OpenTelemetry-compatible spans + stage latency waterfall + cost-per-verified-PR (`/analytics`), Prometheus `/metrics`, tamper-evident hash-chained audit export (`/audit/export`), and PostgreSQL `SKIP LOCKED` HA queuing.

---

## Using the Control Plane Day-to-Day

### 1. Creating a Story & Choosing Which Repository to Work On
Open **New Run** in the sidebar (or click **New run** in the top bar):
1. **Pick a Target Repository** from registered workspaces (`Org / [Division] / [Project] / Repo`), use **Local Sandbox**, or click **`+ Connect repo`** inline to register any `owner/repo` with optional `Org`, `Division`, `Project`, and base branch (`main`).
2. **Select Risk Tier** (`Auto` detects `T0–T3` live as you type and previews required `skills[]`, or override explicitly).
3. **Describe the Story** and optionally add upfront **Directions / Constraints for Agents** (e.g., *"Keep zero external dependencies; follow existing auth.py error style"*), then press `⌘Enter` or click **Create run**.

### 2. Approving Gates & Giving Live Directions
Click any run in **Pipelines** (or **Approvals**):
- **Action Required Card** (top of Run Detail):
  - At **Plan Gate**: review scoped files & checks, optionally type extra directions in the inline box, and click **Approve & start build** (or **Approve with directions** / **Edit plan & checks**).
  - At **Needs Clarification**: answer the Architect's question directly in the inline card and click **Answer & Replan**.
  - At **Release Gate**: inspect the sign-off matrix and diff. For a direct repository story, **Approve & publish PR** creates a GitHub pull request and links it from the run. For the sample fixture, **Record draft & finish** records the local demo result.
- **Always-On Directions Bar**: type a 1-line direction anytime to steer active/queued agents without restarting the run — check **Save to Playbook** to make the rule permanent for future runs on that repo.
- **Inline `<CodeDiff>` Comments**: leave line-level feedback right inside the **Code Diff** tab (automatically distilled into **System → Playbooks & Twins**).

### 3. Configuring `saarang.yaml` & GitHub Webhooks
Check a `saarang.yaml` file into your repository root (see [`saarang.yaml`](saarang.yaml)):

```yaml
version: "0.3"
max_parallel_runs: 3
protected_paths: ["auth/", "migrations/", ".github/workflows/", "infra/"]
budgets: { max_usd_per_run: 5.0, max_usd_per_day: 50.0, max_ci_heal_attempts: 2 }
deterministic_gates: { unit_tests: true, independent_acceptance: true, security_scan: true, lint: true, max_diff_lines: 1500 }
services: [postgres, mock_http]
```

Point a GitHub repository webhook to `POST /webhooks/github` (set `SAARANG_GITHUB_WEBHOOK_SECRET` for HMAC-SHA256 verification) subscribing to **Issues**, **Check runs / Workflow runs**, and **Pull request review comments**.

### 4. Key Control Plane Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /events/stream` | Authenticated live SSE stream of ADLC stage logs, conflicts & steering |
| `GET /runs/dashboard`, `GET /analytics` | Runs dashboard projection, stage latency waterfall, cost/PR & OTel spans |
| `GET /policy/adlc`, `GET /twins` | Active `saarang.yaml` policy, tier profiles & Digital Twin compose manifest |
| `GET /workspaces`, `POST /workspaces` | Register/list multi-repo workspaces (`Org → [Division] → [Project] → Repo`) |
| `GET /configurables`, `POST /configurables` | Inspect assignments, create YAML skills and manage scoped settings |
| `POST /file`, `POST /act`, `POST /plan/edit` | Create repo-targeted runs, approve with directions, or edit Plan Gate scope |
| `POST /steer`, `POST /consult`, `POST /diff/comment` | Live operator steering, Architect Q&A & line-level diff review comments |
| `POST /refinery/run`, `GET /runs/conflicts` | Speculative merge queue & same-repo branch conflict clean-merge guide |
| `GET/POST /playbooks`, `POST /ci/heal` | Institutional Playbook rules & bounded CI self-healing (max 2 attempts) |
| `POST /webhooks/github`, `POST /runs/compare` | Zero-touch GitHub webhook daemon & Multi-Model Compare Arena |

---

## Create a catalog skill

Open **Configurables → Catalog → New skill** as an administrator. The editor starts with this example.

```yaml
name: acceptance-edge-cases
instructions: |-
  Identify one boundary case and one invalid input for the proposed change.
  Cite the source file that establishes the current behavior.
  Describe the expected outcome for each case in the acceptance criteria.
```

Use a unique name of up to 128 letters, numbers, hyphens or underscores. Use a two-space indented block
for instructions. The portable editor accepts `|` and `|-` and limits the definition to 16,000 characters.

Select **Create skill**, then drag the skill onto a scope or select it from the catalog. Confirm the
assignment. Local repository runs capture the assigned instructions when filed. In the native planner,
select the agent and routing stages. New skills start at version 1 and default to the **all** stage.

## Quick Start

### 1. Run the ADLC Control Plane Locally (Zero Runtime Dependencies)

```sh
python3 -m saarang serve --open-browser
```

- Opens the Meta Astryx ADLC Control Plane in your browser (authenticated via a per-session bearer token in the URL fragment — treat the printed URL as a credential).
- Click **Use sample task** → **Create run** → **Start** to watch a full 6-stage sandbox run execute, inspect the 6-agent sign-off matrix, approve gates, and review the diff.
- The classic vanilla-JS interface remains available at `/legacy`.

### 2. Run the CLI Sandbox, MCP Server & Unit Test Suite

```sh
python3 -m saarang demo
python3 -m saarang mcp --db ~/.saarang/demo.sqlite   # Stdio MCP server for VS Code / Copilot / Claude / Cursor
python3 -m unittest discover -s tests -v
```

### 3. Frontend Development (`web/` — React 19 + Meta Astryx)

Node.js is **only** needed when modifying the frontend source in [`web/`](web/); end users running `python -m saarang serve` require only Python.

```sh
cd web
npm install
npm run build   # Type-checks (tsc --noEmit) and builds offline bundle into saarang/ui/astryx/
```

---

## Repository Layout

| Path | Description |
|---|---|
| [`saarang/`](saarang/) | Control Plane HTTP server, SQLite/PostgreSQL store, auth/RBAC/audit, multi-provider runner, dashboard & matrix projection |
| [`planner/`](planner/) | LangGraph multi-agent ADLC execution engine (Architect, Implementer, Code Reviewer, QA Verifier, Docker sandbox, Graphify) |
| [`web/`](web/) | Meta Astryx + React 19 + TypeScript Control Plane UI source (Vite offline build → `saarang/ui/astryx/`) |
| [`control-plane/`](control-plane/) | Optional Linear webhook inbox service (PostgreSQL) |
| [`infra/gke/`](infra/gke/) | Kubernetes / GKE deployment manifests and operational runbook |
| [`tests/`](tests/) | 398+ Python unit/integration tests + Playwright E2E browser suites (`browser_smoke.cjs`, `desktop.cjs`) |

---

## Local Client, GKE Deployment & Integrations

Use the [GKE deployment guide](infra/gke/README.md) to run Saarang as a shared control plane, or build the optional macOS wrapper on macOS 13+:

```sh
sh mac/build.sh
open mac/.build/Saarang.app
```

For enterprise auth (`SAARANG_JWT_SECRET`, `SAARANG_OIDC_JWKS_URL`, `SAARANG_REQUIRE_FOUR_EYES`), multi-provider configuration (`SAARANG_PLANNER_PROVIDER`, `SAARANG_DEV_PROVIDER`, `SAARANG_REVIEW_PROVIDER`, `SAARANG_TEST_PROVIDER`), and timeout tuning (`SAARANG_BUILD_TIMEOUT_SECONDS`), see [QUICKSTART.md](QUICKSTART.md) and [planner/README.md](planner/README.md).

## Linear preview

Set `LINEAR_TEAM_ID` to the team UUID and `SAARANG_LINEAR_READ_FILE` to a private key file. On macOS you can instead use Keychain Access to create a password item named `Saarang Linear` with account `api` and a read-only Linear API key as the password. Use `python3 -m saarang serve` for the offline development server. For the GKE factory, set the credential file paths on the deployment as described in the [GKE guide](infra/gke/README.md). Choose **Linear** and **Preview issues** to read unstarted issues with the `saarang` label. The preview runs on demand even with the runner Off. It keeps issue text in memory and creates no jobs. The backend reads the configured key on demand.

For import, set `SAARANG_REPOSITORY` to the GitHub owner and repository, such as `owner/project`, in the same launch environment. Expand a previewed issue and click **Import issue**. The backend re-reads the issue, checks eligibility and compares the displayed revision before saving it. Reimporting the same version reuses the job. A newer version invalidates approvals. An imported issue can be queued while Off. Change the issue in Linear to revise its requirements. Real issue text is stored in the local SQLite journal. Preview, import and recovery use the read-only key.

To create issues from the desktop, also set `SAARANG_LINEAR_WRITE=1`, `LINEAR_STATE_ID` to the team's unstarted workflow state UUID and `LINEAR_LABEL_ID` to the `saarang` label UUID. Add a separate Keychain item named `Saarang Linear Writer`, account `api`, with a team-scoped key that can read the mapping and create issues. In **Linear**, open **New Linear issue**, enter a title and acceptance criteria and select **Create Linear issue**. This explicit action contacts Linear even while the runner is Off. A successful response queues the job locally. If the response is lost, check the issue in Linear and use **Check issue** to recover it by UUID. Recovery only reads the provider and requires the original title, description, team and repository. Submitting identical content for the same team and repository reuses the completed job or points to the pending request. The creation flow has been tested with simulated Linear responses.

If a creation was authorized and the issue is missing, first check the UUID in Linear. Select **Confirm issue absence** under the pending request. Saarang reads the original team by UUID, including archived issues, and keeps the original reservation available for an explicit retry. A failed lookup or an existing issue keeps the request pending. This action never creates an issue. A retry rechecks absence before authorization and reuses the original UUID. If the issue appears late, **Check issue** links it after validating the original request. Keep the same team and repository while recovery is pending.

## Cloud inbox

The optional [Linear inbox service](control-plane/README.md) accepts signed notifications while the client is closed. It stores issue IDs in PostgreSQL. With the service configured, **Sync inbox** rechecks eligible issues in Linear and queues them locally, including while Off. Turning On also starts periodic sync. The service has been tested locally using Docker and PostgreSQL with simulated Linear data.

## Repository planning

For the first planning pilot, sign in to GitHub CLI and Codex CLI. Set `SAARANG_PLAN_FILES` to a comma-separated list of up to five repository-relative text paths, and `SAARANG_TEST_COMMAND` to the intended verification command. Turning On rechecks the issue, reads those files at one GitHub commit, and sends the selected text and issue requirements to Codex for a plan. The job shows the pinned commit, scope, acceptance checks and test command. Review the proposal before approving. The planner records token usage and has a 90-second deadline.

For GKE builds, use the pinned Kubernetes worker image in the [deployment guide](infra/gke/README.md). For offline builds, start Docker Desktop and set `SAARANG_TEST_IMAGE` to a local image ID in `sha256:…` form before planning. The image must already contain the required tools. The test command runs directly without a shell. Include all required project files in the configured scope. The runner mounts only that scope read-only in a fresh network-disabled container for each test. The model may change only approved files. An independent reviewer must accept the diff before it appears in the review inbox.

Set `SAARANG_TEST_FILES` to the comma-separated paths of immutable helpers within the selected scope. Set `SAARANG_CASES_FILE` to an absolute path outside the checkout containing a JSON object with 1–20 named inputs and expected outputs. For example, `{"normalization":{"input":"  QA  ","expected":"qa"}}`. The optional `SAARANG_EXPECTED_CHECKS` list must match the case names. Each test command receives one JSON input on stdin, writes exactly one JSON result on stdout and exits zero. The host compares the result to the expected value. Expected values stay outside the worker and model prompts. The recorded baseline must have at least one mismatch and the candidate must match every case. A crash, malformed response or changed case file blocks verification. Saarang records the case digest, protected files, Docker image and test command. Replan older repository jobs to use this format.

For an interrupted Docker create, Saarang checks the daemon, worker name and unique ownership label before saving the discovered container ID and removing the container. If Docker reports no matching container, quit Saarang and inspect Docker Desktop. After confirming the worker is absent, use `python3 -m saarang acknowledge-worker --request WORKER_NAME` with the affected `--db PATH`. This checks the recorded name, ownership label and any observed ID independently. It only clears an unstarted reservation after all checks confirm absence.

Recovery uses one 30-second startup budget for Docker inspection, cleanup and the worker lock. If a create returns an ID before ownership can be verified, the journal retains that ID until the original daemon confirms the matching container. Numeric comparisons distinguish JSON integers from decimals. Passing results establish behavior for the configured cases.

## Drawit (optional)

To enable diagrams, a trusted administrator installs a local checkout of [Drawit](https://github.com/saibheema/drawit) (MIT) at commit `5d30b841863c9f81bb2c1016513667e85470253c` and sets `SAARANG_DRAWIT_ROOT` to its absolute checkout root. Node.js v25.5 was tested with permission flags. Leave the variable unset to skip diagrams.

The reviewer performs bounded, code-only inspection of approved files and the actual candidate diff in the local process. It uses no third-party services and runs no tests. The tester uses Drawit's local `renderSpec` and SVG export. Python and JavaScript/TypeScript changes with recognizable declarations and calls are supported. Unsupported input may produce no diagram.

1. Open **Pipelines**, select a run, and open the **Drawit** tab. For the current revision, inspect the reviewer evidence, candidate diagram, and source paths.
2. Review earlier attempts and check for a **Failed** state or **Missing** diagram.

Diagrams are optional and do not change verification or review gates.

## Draft PR pilot

Direct stories use the signed-in GitHub CLI account on the runner. The release gate verifies the approved patch and base, creates a branch and an open PR, and displays its link. While the runner is on, it checks the exact PR head and requests a merge only after GitHub checks pass and the branch is mergeable. The account needs repository write access. Configure `SAARANG_REQUIRED_CI` for specific required checks. A failed check or missing access leaves the PR open. **Recheck GitHub release** revalidates a pending release. For a previously accepted patch, review the full existing PR and enter its URL followed by `@` and its full head SHA to approve that exact PR.

For Linear drafts, set `SAARANG_PUBLISH=1` and `SAARANG_GITHUB_BOT` to the expected App login, such as `saarang[bot]`. Supply a short-lived GitHub App JWT via `SAARANG_GITHUB_JWT_FILE` or in macOS Keychain under `Saarang GitHub App`, account `jwt`. Saarang records the authenticated App ID at approval and checks it, the bot login and the repository installation before requesting a token scoped to that repository. Older pending requests without an App ID support read-only recovery. Recovery requests read-only access. Refresh the JWT when it expires. The installation needs repository contents and pull request write permissions. **Create draft PR** checks the current ticket, approved evidence, mapped repository and base commit before queuing a draft. The runner records intent before creating the branch and PR. If a response is lost, **Reconcile PR** looks up the exact branch and PR. If the expected object is missing, check GitHub before selecting **Confirm absence**. This performs a read-only check and records the result. Another write requires a new approval. When an issue, base commit or valid verification configuration changes after branch creation and before a draft request, **Retire attempt** checks GitHub and Linear, records the branch in activity and allows a new revision. The publisher is tested with simulated GitHub responses.

The runner checks the ticket and verification settings again before creating the branch and draft. If GitHub advances the base, reconciliation verifies the original parent and approved tree, then displays a warning on the draft. Review the current base before merging.

Use **Reconcile PR** for a lost response and **Refresh PR** to check an already linked PR. Saarang retains the original intent once a PR request may have been sent. It records the observed PR status and checks the approved head and commit tree. A closed, unmerged PR permits a newer Linear revision after a fresh check of the closure. The previous receipt remains in activity. A converted or merged PR stays linked to the original revision. Refresh uses the recorded PR number and checks its identity, head and tree even if a reviewer edits the title or body.

## GitHub-hosted fixture

The optional GitHub Actions worker runs the same built-in fixture in the public Saarang repository. It sends a random correlation ID to the `saarang-worker-v1` tag, checks the workflow and commit and retrieves a matching evidence artifact. The draft is still simulated. This mode requires GitHub CLI access to dispatch the workflow in `saibheema/saarang-control-plane`.

```sh
open mac/.build/Saarang.app --args --cloud
```

Choose **GitHub Actions** as the execution target when filing the sample. Use **Off** to stop processing. A pending dispatch remains recorded until the provider confirms termination. If connectivity fails, restart in cloud mode to reconcile the outstanding run. A missing dispatch response is never retried automatically.

The [successful pilot](https://github.com/saibheema/saarang-control-plane/actions/runs/51997319347) returned five passing candidate checks. A [second pilot](https://github.com/saibheema/saarang-control-plane/actions/runs/51997386635) confirmed cancellation. The GCP deployment, live tracker integration and real PR publishing are future milestones.

If a crash leaves an ambiguous dispatch with no run ID, check the job history for the correlation ID and inspect GitHub Actions for that exact ID. After confirming that no run exists, quit the app and run `python3 -m saarang acknowledge-missing --request ID` against the affected database. Use `--db PATH` for a pilot journal. This checks GitHub again and records the operator's decision. It never resubmits the job.

For an older journal that lacks both a workflow ref and a run ID, verify the historical run in GitHub Actions and link it explicitly with `python3 -m saarang link-legacy --request ID --run RUN_ID`. The command verifies the correlation ID, commit and workflow before recording the link. Reopen in cloud mode for reconciliation.

If an old journal points to an unrelated workflow, inspect the matching GitHub run and use `python3 -m saarang repair-run --request ID --run RUN_ID` with Saarang closed. The command rejects a replacement if the original identity is valid. It checks the replacement identity and logs the correction before the next cloud-mode launch.

For an unverified secondary ID, use `python3 -m saarang exclude-unrelated --request ID --run RUN_ID` after inspecting GitHub and quitting the app. This requires a verified identity mismatch. A lookup failure or a previously verified identity leaves the dispatch pending.

## Development reviews

Each milestone gets a separate LLM critic and judge review. The critic looks for defects with concrete reproduction steps. The judge checks the phase requirements against the source, test results and critic findings. Resolve blocking issues and repeat both reviews on the corrected snapshot. Keep raw review inputs and logs outside the repository.
