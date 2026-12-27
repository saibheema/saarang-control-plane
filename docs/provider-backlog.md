# Planned feature · Select an agent or model per job

**Status: backlog.** Codex CLI is the only supported coding agent today. This feature starts after acceptance of the current baseline. No new provider is enabled by this proposal.

## Goal

An operator can choose an approved provider and model for a job before planning, see its capabilities and usage, and reproduce the selection on restart. The same approved spec, scope, budget, review, tests, independent evidence and delivery gates apply to every choice.

## Prerequisites

- Preserve the existing Codex CLI workflow and its offline replay as the reference implementation.
- Define versioned provider profiles by organization, division, project and repository. Grant each role access explicitly. Resolve and pin the effective profile digest with the run, approved spec and task checkpoint.
- Keep credentials outside the journal, model prompt, version table and logs. Use user-controlled local configuration for executable paths and endpoint allowlists.
- Obtain approval for each real provider smoke test. Local fixtures cover contract behavior before that step. No model installation, account setup or paid requests are part of the offline suite.

## Interfaces

| Planned adapter | Public interface to evaluate | Execution responsibility |
| --- | --- | --- |
| Codex CLI | [Noninteractive execution](https://learn.chatgpt.com/docs/non-interactive-mode) | Constrain `codex exec` and normalize structured events. |
| GitHub Copilot CLI | [CLI quickstart](https://docs.github.com/en/copilot/get-started/cli-quickstart) | Evaluate print mode, permission restrictions and usage output. |
| Claude Code CLI | [CLI reference](https://code.claude.com/docs/en/cli-reference) | Evaluate print mode, structured output and tool restrictions. |
| LM Studio | [OpenAI-compatible endpoints](https://lmstudio.ai/docs/developer/openai-compat) | Saarang supplies the execution harness and validates responses. |
| vLLM | [OpenAI-compatible server](https://docs.vllm.ai/en/latest/serving/openai_compatible_server/) | Saarang supplies the execution harness and validates responses. |

Agent CLI adapters supervise bounded processes with isolated working directories. Inference adapters send approved context to user-hosted endpoints. A chat response alone cannot edit or test a repository. Saarang must construct the task, constrain permitted files, validate the candidate schema, apply edits in an isolated workspace and run independent tests.

## Acceptance criteria

1. A job displays its provider, model and effective profile. Changing the selection invalidates the existing approval and requires a new run. The router can choose only models allowed by the selected profile.
2. A capability probe verifies the executable or endpoint, available model, structured output and required restrictions. Missing capabilities stop the run before source is sent. No silent fallback.
3. Local-only mode permits only explicitly approved local endpoints, blocks redirects and remote calls, and excludes cloud CLI adapters. It requires the same repository and task isolation as the standard path.
4. Each adapter enforces cancellation, output limits, timeout and budget before retry. Tool requests, malformed output, out-of-scope edits and missing acceptance evidence stop the relevant stage.
5. Structured logs correlate the job, revision, run, task, attempt, adapter, model, timing, status, usage and known cost. Unknown values remain unknown. Never record credentials or raw prompts.
6. Human approval, review, immutable checks, independent evidence, checkpoint validation and explicit delivery authorization remain mandatory under the configured policy.
7. A provider stays marked experimental until its real supported interface passes a separately authorized smoke test. Record version, platform, capability results and observed limits.

## Test matrix

| Case | Offline fixture | Acceptance |
| --- | --- | --- |
| Existing Codex | Replay JSON events and a verified build | Same lifecycle inventory, candidate and approvals |
| CLI variants | Local executable fixtures with success, refusal, tool call, malformed output and timeout | Strict parsing, process cleanup, no fallback |
| Inference variants | Loopback stub with model discovery, malformed JSON, missing usage, redirects and interruption | Allowlisted host, valid schema, unknown costs, bounded retries |
| Isolation | Two concurrent jobs with different providers and scopes | Separate contexts, files, budgets, logs and evidence |
| Recovery | Interrupt after a verified checkpoint and change the profile | Same profile resumes once. Changed profile requires reapproval. |
| Local-only | Deny external connections and simulate unavailable endpoints | No outbound requests and no alternate provider |
| Approval and testing | Tamper with the spec, candidate and independent results | Reject each mutation before publication |
| Live smoke | Separately approved provider, local synthetic repository | Record observed capability and outcome before claiming support |

Deliver the selection and capability gate first, then one CLI adapter at a time, then the shared inference harness and endpoint profiles. Use the same synthetic benchmark inputs for all comparisons.
