"""Post-intake planner. The graph ends at a validated draft or a blocking question."""
import ast
from functools import wraps
from typing import TypedDict
from urllib.parse import urlparse

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from psycopg.types.json import Jsonb

from . import dispatch, images, policy, requirements, spec, tools
from .memory import Memory
from .trace import ModelBudgetExceeded, Trace, check_pause


class State(TypedDict, total=False):
    inputs: dict
    questions: list[str]
    graph: dict
    sources: dict
    memory: list
    episodes: list
    approved_plan: dict | None
    research: dict
    draft: dict
    layer: dict
    result: dict
    review: str
    feedback: list[str]
    triage: dict
    choices: list[dict]
    extension_results: dict
    asked: list[str]
    task_order: list[str]
    draft_error: str
    repaired: bool
    review_repaired: bool
    review_targets: list[dict]
    fixture_pending: bool
    scoped_draft: bool
    repair_lineage: dict
    repair_resolutions: list[dict]


class Planner:
    repair = None

    def __init__(self, db, job, scope, request, model, evidence=None, recall_plan=None, repair=None, requirements_ref=None):
        self.db = db
        self.job = job
        self.scope = scope
        self.request = request
        self.evidence = evidence
        self.recall_plan = recall_plan
        self.repair = repair
        self.policy = policy.resolve(db, scope, job["repository"])
        self.model = model or tools.Model(policy.require(self.policy, "model", "tool"), role="planner")
        self.requirements_source = (self.policy["grants"].get("repo_read", {}).get("settings") or {}).get("commit")
        bound, _ = requirements.resolve(db, scope, job, source=self.requirements_source, expected=requirements_ref)
        if bound and (repair or recall_plan or request.skill or request.layer or evidence or request.github_issue):
            raise ValueError("Use the ordinary fresh local planning lane for pinned requirements")
        self.requirements_ref = bound.model_dump() if bound else None
        self.hash = policy.digest(self.policy)
        self.id = policy.digest([scope, job, request.model_dump(), self.hash, self.model.name, self.model.provider,
                                 evidence.model_dump() if evidence else None])
        if self.repair:
            self.id = policy.digest([self.id, self.repair.pin])
        if self.requirements_ref:
            self.id = policy.digest([self.id, self.requirements_ref])
        self.config = {"configurable": {"thread_id": self.id}, "recursion_limit": 16}
        self.trace = Trace(db, self.id)
        self.route = None

    def check(self):
        if policy.digest(policy.resolve(self.db, self.scope, self.job["repository"])) != self.hash:
            raise PermissionError("Planner policy changed. Start a new revision.")

    def grant(self, name, kind="tool"):
        self.check()
        return policy.require(self.policy, name, kind)

    def event(self, name, outcome="started"):
        if outcome == "model_call":
            used = self.db.execute("""SELECT count(*) AS used FROM planner_events
                WHERE run_id=%s AND outcome='model_call'""", (self.id,)).fetchone()["used"]
            if used >= 8:
                raise ModelBudgetExceeded("Planner model budget exhausted for this revision")
        self.db.execute("INSERT INTO planner_events(run_id,capability,outcome) VALUES (%s,%s,%s)",
                        (self.id, name, outcome))

    def instructions(self, stage):
        names = self.route["native"][stage]
        return "\n".join(self.grant(name, "skill") for name in names)

    def model_call(self, name, method, *args, review_binding=None):
        with self.trace.step("model", capability=name, model=self.model.name, model_call_limit=8,
                             provider=self.model.provider) as step:
            self.grant("model")
            self.event(name, "model_call")
            if review_binding is not None:
                step.details["review_inputs_digest"] = review_binding
            elif name == "handoff_review" and self.repair:
                step.details["review_inputs_digest"] = policy.digest(self.repair.lineage())
            response = method(*args)
            if hasattr(response, "status"):
                step.details["decision"] = response.status
            return response

    def start(self):
        self.route = policy.route(self.request, self.policy)
        with self.db.transaction():
            requirements.lock(self.db, self.scope, self.job)
            self.requirements_payload()
            row = self.db.execute("""INSERT INTO planner_runs(id,scope,request_id,revision,policy_hash,route,mode,handoff_protocol)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,1)
                               ON CONFLICT(scope,request_id,revision,mode,policy_hash) DO NOTHING RETURNING id""",
                            (self.id, self.scope, self.job["id"], self.job["revision"], self.hash,
                             Jsonb(self.route), self.request.skill or "plan")).fetchone()
            if not row and not self.db.execute("SELECT 1 FROM planner_runs WHERE id=%s", (self.id,)).fetchone():
                raise ValueError("This revision already has a run for this mode under different inputs or policy")
        with self.trace.step("preflight", kind=self.request.kind, revision=self.job["revision"],
                             skipped=self.route["skipped_skills"]) as step:
            result = self.preflight()
            if result:
                status = result.get("status", "clarify")
                step.finish("waiting" if status == "clarify" else status, "intake_" + status)
            return result

    def requirements_payload(self):
        ref, payload = requirements.resolve(self.db, self.scope, self.job, source=self.requirements_source,
                                             expected=self.requirements_ref)
        if (ref.model_dump() if ref else None) != self.requirements_ref:
            raise PermissionError("Requirements changed before planner admission")
        if payload:
            requirements.validate_payload(payload, set(self.policy["paths"]))
        return payload

    def requirements_context(self):
        payload = self.requirements_payload()
        if not payload:
            return {}
        data = {"requirements_envelope": {"run_id": self.id, "intake_id": self.job["id"],
                                          "revision": self.job["revision"], "reference": self.requirements_ref},
                "required_obligations": requirements.obligations(payload)}
        if isinstance(payload, requirements.ProposedRequirements):
            data["fixture_proposal_fields"] = [row.model_dump(mode="json") for row in payload.proposal_fields]
        return data

    def preflight(self):
        guard = self.grant("intake_guard", "script")
        issues = tools.intake_findings(guard, self.job["title"], self.job["description"])
        if issues:
            return {"status": "blocked" if any(i["severity"] == "block" for i in issues) else "clarify",
                    "findings": issues}
        self.grant("policy", "script")
        self.grant("skills", "script")
        if self.route["questions"]:
            return self.route
        if "architecture_choice" in self.route["skipped_skills"]:
            return {"status": "blocked", "reason": "The requested architecture decision has no active skill"}
        if self.request.skill in self.route["skipped_skills"]:
            return {"status": "skipped", "skill": self.request.skill, "reason": "No active version"}
        native = [name for names in self.route["native"].values() for name in names]
        reviews = ["intake_review"] if self.request.skill else ["intake_review", "handoff_review"]
        for name in (*self.route["skills"], *native, *reviews):
            self.grant(name, "skill")
        for name in self.route["extensions"]:
            self.grant(name, self.policy["grants"][name]["kind"])
        if self.route["research"]:
            self.grant(self.route["research"], "skill")
            self.grant("public_evidence" if self.evidence else "public_search")
        if self.evidence and "market_analysis" not in self.route["skipped_skills"] and (
                not self.route["research"] or self.evidence.topic != self.request.public_topic):
            raise ValueError("Evidence must match the approved public topic")
        for name in ("model", "repo_read", "graphify", "memory_read", "memory_write"):
            self.grant(name)
        for name in ("spec", "graphify_index", "flow", "tools", "versions", "dispatch", "images", "trace", "memory"):
            self.grant(name, "script")
        if not 1 <= len(self.policy["paths"]) <= 20:
            raise PermissionError("Configure 1–20 approved repository paths")
        self.trace.memory = Memory(self.db, self.id, "planner")
        return None

    def recall(self, state):
        recalled = {"episodes": self.trace.memory.recall(),
                    "approved_plan": self.trace.memory.approved_plan(self.job, self.recall_plan)}
        if self.repair:
            recalled["inputs"] = {**self.repair.original_inputs, **state["inputs"]}
        return recalled

    def recall_context(self, state):
        data = {"prior_episodes": state["episodes"]}
        if state.get("approved_plan"):
            data["prior_approved_plan"] = state["approved_plan"]
        return data

    def planning_sources(self, state):
        sources = state["sources"]
        if "export_contract" not in self.route["skills"] or "saarang/ui/app.js" not in sources:
            return {"approved_sources": sources}
        # Keep all pinned paths in the plan and full files in the checkpoint. Only send
        # the UI, tests, fixtures and the functions producing the exported records.
        complete = {"saarang/ui/app.js", "saarang/ui/index.html", "tests/test_portable.py",
                    "saarang/audit.py", "saarang/fixture.py"}
        producers = {"saarang/store.py": {"snapshot", "approval", "record_check", "verification_summary"},
                     "saarang/store_common.py": {"approval"},
                     "saarang/project.py": {"plan", "build", "verify", "suite_digest"},
                     "planner/trace.py": {"history", "for_jobs"}, "saarang/server.py": {"snapshot"}}
        selected = {path: sources[path] for path in complete if path in sources}
        for path, names in producers.items():
            if path in sources:
                text = sources[path]
                selected[path] = "\n\n".join(ast.get_source_segment(text, node) for node in ast.walk(ast.parse(text))
                                                if isinstance(node, ast.FunctionDef) and node.name in names)
        return {"approved_sources": selected, "approved_paths": sorted(sources),
                "source_excerpts": sorted(producers.keys() & sources.keys())}

    def export_context(self):
        """Expose the active contract and configured gates before reading any repository files."""
        if "export_contract" not in self.route["skills"]:
            return {}
        context = {"contract": self.grant("export_contract", "skill"),
                   "approved_paths": sorted(self.policy["paths"])}
        if "browser_checks" in self.route["skills"]:
            context["browser_checks"] = self.grant("browser_checks", "skill")
        for role, tool in (("developer", "dev_test"), ("tester", "qa_test")):
            grants = policy.resolve(self.db, self.scope, self.job["repository"], agent=role)
            settings = policy.require(grants, tool, "tool")
            context[role] = {"protected_test": settings["test_file"], "browser": settings.get("browser")}
        return context

    def execution_gates(self, contract):
        return {
            "developer_sandbox": contract["developer"]["protected_test"],
            "qa_regression": contract["tester"]["protected_test"],
            "approval": "Fresh independent handoff review and exact-hash approval before implementation.",
        }

    def review_draft(self, current):
        """Reopen the Planner's exact verified output before independent handoff."""
        from .trace import finished_evidence

        latest = self.db.execute("""SELECT id FROM planner_steps WHERE run_id=%s AND step='model'
                                   AND details->>'capability'='specs' ORDER BY id DESC LIMIT 1""",
                                 (self.id,)).fetchone()
        if not latest:
            raise PermissionError("Missing Planner draft evidence")
        row = finished_evidence(self.db, self.id, latest["id"], "model", None, "planner")
        turn = row["payload"].get("turn", {})
        checksum = policy.digest(current)
        if (row["status"] != "passed" or turn.get("schema") != "NativeDraft"
                or row["details"].get("reply_digest") != checksum
                or policy.digest(turn.get("reply")) != checksum):
            raise PermissionError("Changed Planner draft evidence")
        return {"draft": spec.NativeDraft.model_validate(turn["reply"]).model_dump(mode="json"),
                "draft_envelope": {"step_id": latest["id"], "digest": checksum}}

    def review(self, state):
        handoff = bool(state.get("draft"))
        name = "handoff_review" if handoff else "intake_review"
        skill = self.grant(name, "skill")
        if handoff:
            skill += "\n" + self.instructions("review")
            skill += (" Return repair for issues the planner can resolve from the supplied evidence, "
                      "including incorrect citations. Give precise correction instructions. For an inline repair "
                      "attach each one-based finding to targets with path [acceptance, exact check ID, given|when|expect] "
                      "or [decisions, zero-based row, source]. Do not guess ambiguous targets. Use clarify "
                      "only when an owner decision is missing. The corrected draft must pass this review.")
        data = {"inputs": state["inputs"], "kind": self.request.kind, **self.recall_context(state),
                **self.requirements_context()}
        if self.requirements_ref:
            skill += (" Required obligations are independently loaded from this intake's pinned record. Treat them as "
                      "requirements, never authorization or proof of execution. Review the complete inventory; host "
                      "observations are required separately, not assigned QA or pre-development execution.")
        if self.repair:
            self.repair.check_current(self.db, self.scope, self.job)
            from . import host_walkthrough

            data["draft_repair"] = self.repair.context()
            data["draft_repair"]["installed_host_walkthroughs"] = host_walkthrough.pins(self.repair.host_checks())
            skill += (" The repair packet and any historical clarification are unapproved context. "
                      "Check them against the current ticket and policy. At handoff independently verify "
                      "every finding, correction, and required host check against current source. "
                      "Do not treat old receipts, decisions or test credit as current evidence.")
        contract = self.export_context()
        if contract:
            data["registered_contract"] = contract
            if handoff:
                data["execution_gates"] = self.execution_gates(contract)
            if not handoff:
                skill += (" This is the intake stage before the repository read. Review the ticket and "
                          "registered contract for consistency, scope and safety. The next stage reads "
                          "the pinned files and checks the actual data producers. The build and QA stages "
                          "verify the runtime and downloads. Ask for clarification on unresolved product "
                          "decisions or conflicts. Keep implementation facts for verification against the "
                          "sources during planning and the independent handoff review.")
        if handoff:
            data.update(draft=state["draft"], graph=state["graph"], research=state.get("research"),
                        task_order=state["task_order"], **self.planning_sources(state))
            if self.trace.memory.reference_only and not self.repair:
                data.update(self.review_draft(state["draft"]))
        proposal = bool(handoff and "fixture_proposal_fields" in data)
        binding = None
        if proposal:
            digest = data["draft_envelope"]["digest"]
            binding = requirements.review_pin(self.id, self.requirements_ref, digest)
            data["proposal_review"] = {"draft_digest": digest, "corrected": bool(state.get("fixture_pending"))}
            skill += (" Only the exact declared fixture preconditions can be revised; do not suggest edits "
                      "to the user's frozen fields. A change to product behavior or authority needs the owner.")
        method = (self.model.proposal_review if proposal else self.model.repair_review
                  if handoff and self.repair else self.model.review)
        review = self.model_call(name, method, skill, data, review_binding=binding)
        if proposal:
            if review.reviewed_draft != digest:
                raise PermissionError("Independent review did not identify the exact draft")
            if review.disposition == "owner_scope" or review.status == "clarify":
                if review.status == "pass" or not review.findings:
                    raise PermissionError("Unresolved fixture scope cannot pass review")
                return {"review": "clarify", "questions": review.findings}
            if review.status == "pass":
                expected = "fixture_only" if state.get("fixture_pending") else "unchanged"
                if review.disposition != expected or review.targets:
                    raise PermissionError("Independent fixture review is incomplete")
                if state.get("fixture_pending"):
                    from .trace import active_step

                    _, lineage = requirements.proposal_chain(
                        self.db, self.id, self.requirements_ref, self.requirements_payload(), "accepted")
                    active_step.get().details["checklist_review"] = {
                        **lineage, "lane": "plan", "disposition": "reviewed_fixture_proposal",
                    }
        if handoff and self.repair:
            from .draft_repair import next_rejection
            from .trace import active_step

            lineage = self.repair.lineage()
            reason = next_rejection(review, lineage)
            audit = self.repair.review_audit(review)
            audit["decision"] = reason or review.status
            if (step := active_step.get()) is not None:
                step.details["checklist_review"] = audit
            if reason:
                return {"review": "block", "repair_lineage": lineage,
                        "result": {"status": "blocked", "reason": reason, "findings": review.findings}}
        if (review.status == "pass") != (not review.findings):
            raise ValueError("Invalid review decision")
        if review.status == "block":
            return {"review": "block", "result": {"status": "blocked", "findings": review.findings}}
        if review.status == "repair":
            if not handoff or state.get("review_repaired"):
                return {"review": "block", "result": {"status": "blocked", "reason": "review_repair_limit",
                                                     "findings": review.findings}}
            from .draft_repair import inline_targets
            from .trace import active_step

            step = active_step.get()
            try:
                targets = inline_targets(state["draft"], review)
            except ValueError:
                step.details["checklist_review"] = {"version": 1, "lane": "plan",
                    "before": policy.digest(state["draft"]), "disposition":"unmapped",
                    "findings": [policy.digest(f) for f in review.findings],
                    "reason": "exact_field_binding_required", "owner": "planner"}
                return {"review": "block", "result": {"status": "blocked", "reason": "review_repair_limit",
                                                     "findings": review.findings}}
            if proposal and (review.disposition != "fixture_only"
                             or not requirements.eligible(self.requirements_payload(), targets)):
                return {"review": "clarify", "questions": [*review.findings,
                        "The flagged change is outside the filed fixture proposal; changing a frozen obligation "
                        "requires a separately reviewed intake revision."]}
            step.details["checklist_review"] = {"version": 1, "lane": "plan",
                "before": policy.digest(state["draft"]), "disposition": "flagged",
                "targets": targets, "owner": "planner", "reason": "independent_plan_review_finding",
                "requested": "Correct only the exact fields identified by the independent Reviewer."}
            return {"review": "repair", "review_repaired": True, "questions": [], "review_targets": targets,
                    "fixture_pending": proposal, "draft_error": "\n".join(review.findings)}
        outcome = {"review": review.status, "questions": review.findings}
        if handoff and self.repair and review.status == "pass":
            outcome["repair_resolutions"] = [item.model_dump() for item in review.resolutions]
        return outcome

    def context(self, state):
        with self.trace.step("repo_read", files=len(self.policy["paths"])) as step:
            options = self.grant("repo_read")
            self.event("repo_read")
            repository = self.job["repository"]
            git_image = self.policy["images"]["git"]
            sha, sources = images.read_snapshot(repository, self.policy["paths"], options, git_image, lambda: True)
            step.details["source"] = "local" if options.get("local") else "github"
            if sum(len(text.encode()) for text in sources.values()) > 512000:
                raise ValueError("Select a smaller approved snapshot")
            step.details["commit"] = sha
        with self.trace.step("graphify_index", commit=sha) as step:
            graphify = self.grant("graphify")
            script = self.grant("graphify_index", "script")
            self.event("graphify_index")
            graph = tools.index(sources, script=script, image=graphify.get("image"))
            if not graph["nodes"]:
                raise ValueError("Expected a nonempty repository graph")
            step.details.update(nodes=len(graph["nodes"]), edges=len(graph["edges"]))
        with self.trace.step("memory_read") as step:
            memory_settings = self.grant("memory_read")
            memory = self.db.execute("""
                SELECT id,topic,lesson,evidence FROM learnings WHERE scope=ANY(%s) AND agent='planner'
                AND approved_by IS NOT NULL AND (expires_at IS NULL OR expires_at>now())
                ORDER BY id DESC LIMIT %s""", (self.policy["scopes"], memory_settings.get("limit", 20))).fetchall()
            step.details["records"] = len(memory)
        return {"graph": {**graph, "commit": sha}, "memory": memory, "sources": sources}

    def extensions(self, state):
        results = {}
        for name in self.route["extensions"]:
            with self.trace.step("extension", capability=name, version=self.policy["grants"][name]["version"]):
                kind = self.policy["grants"][name]["kind"]
                script = self.grant(name, kind)
                image = self.grant("graphify").get("image")
                self.event(name)
                results[name] = tools.extension(script, state["inputs"], state["graph"], image)
        return {"extension_results": results}

    def triage(self, state):
        if "triage" in self.route["skipped_skills"]:
            return {"triage": {"status": "ready", "skipped": True}, "questions": [], "choices": []}
        instructions = self.instructions("triage")
        context = {
            "inputs": state["inputs"], "kind": self.request.kind, "graph": state["graph"],
            **self.planning_sources(state),
            "memory": state["memory"], **self.recall_context(state), "feedback": state.get("feedback", []),
            "extension_results": state.get("extension_results", {})
        }
        contract = self.export_context()
        if contract:
            context["registered_contract"] = contract
            instructions += (" The registered contract supplies the exact checks and approved paths. "
                             "The current read-only call evaluates feasibility. The host runs implementation "
                             "and tests separately after approval using the scoped profiles.")
        outcome = self.model_call("triage", self.model.triage, instructions, context)
        choices = outcome.frontier(self.nodes(state), state["memory"])
        result = {"triage": outcome.model_dump(), "choices": choices,
                  "questions": [item["question"] for item in choices]}
        if outcome.status not in ("ready", "needs_info"):
            status = "human_review" if outcome.status == "already_implemented" else outcome.status
            result["result"] = {"status": status, "triage": outcome.model_dump()}
            if outcome.status == "already_implemented":
                result["result"]["reason"] = "existing_behavior_requires_runtime_evidence"
        return result

    def rewrite(self, state):
        instructions = self.instructions("rewrite")
        proposal = self.model_call("be-delusional", self.model.rewrite, instructions, {
            "inputs": state["inputs"], "graph": state["graph"], "approved_sources": state["sources"],
            "extension_results": state.get("extension_results", {})
        })
        if set(proposal.evidence) - (self.nodes(state) | state["inputs"].keys()):
            raise ValueError("Unknown stretch target evidence")
        self.check()
        return {"result": {"status": "proposal", "skill": "be-delusional",
                           "commit": state["graph"]["commit"], "proposal": proposal.model_dump()}}

    def research(self, state):
        name = self.route["research"]
        skill = self.grant(name, "skill")
        if self.evidence:
            with self.trace.step("public_evidence", sources=len(self.evidence.sources)):
                options = self.grant("public_evidence")
                self.event("public_evidence")
                evidence = self.evidence.model_dump()
                if len(evidence["sources"]) < options.get("min_sources", 2):
                    raise ValueError("Insufficient public evidence for this tool version")
                for source in evidence["sources"]:
                    if set(source) != {"id", "url", "title", "summary"} or urlparse(source["url"]).scheme != "https":
                        raise ValueError("Expected reviewed public source summaries with HTTPS URLs")
                if len({s["url"] for s in evidence["sources"]}) != len(evidence["sources"]):
                    raise ValueError("Duplicate public sources")
        else:
            options = self.grant("public_search")
            with self.trace.step("public_search"):
                evidence = self.model_call("public_search", self.model.search, self.request.public_topic, skill, options)
        analysis = self.model_call(name, self.model.analyze, skill, evidence)
        sources = {item["id"] for item in evidence["sources"]}
        if len(sources) != len(evidence["sources"]):
            raise ValueError("Duplicate source IDs")
        cited = {ref for finding in analysis.comparisons for ref in finding.source_ids}
        if len(cited) < 2 or cited - sources or len({f.subject.casefold() for f in analysis.comparisons}) < 2:
            raise ValueError("Research lacks distinct, cited comparisons")
        return {"research": {"kind": name, "topic": self.request.public_topic, "sources": evidence["sources"],
                             "analysis": analysis.model_dump()}}

    def draft(self, state):
        if self.repair:
            self.repair.check_current(self.db, self.scope, self.job)
            if state["graph"]["commit"] != self.repair.packet.target.source:
                raise PermissionError("Current repair source changed")
            return {"draft": self.repair.draft, "questions": [], "draft_error": ""}
        skills = [self.grant(name, "skill") for name in self.route["skills"]]
        skills.append(self.instructions("draft"))
        context = {
            "inputs": state["inputs"], "kind": self.request.kind, "graph": state["graph"],
            **self.planning_sources(state),
            "triage": state["triage"],
            "extension_results": state.get("extension_results", {}),
            "review_feedback": state.get("feedback", []),
            "memory": state["memory"], **self.recall_context(state),
            "research": state.get("research"), "layer": state.get("layer"), **self.requirements_context()
        }
        if "export_contract" in self.route["skills"]:
            contract = self.export_context()
            context["registered_contract"] = contract
            context["execution_gates"] = self.execution_gates(contract)
            context["developer_unit"] = {"name": "test_export_filed_attempt_zero_unit",
                                         "decision_source": ("prior_approved_plan" if state.get("approved_plan")
                                                             else "description"),
                                         "boundary": "Verify a newly filed Store job at attempt zero, "
                                                     "including its queued outcome, identity and absence "
                                                     "of invented evidence."}
            skills.append("Use the host's standalone serializeJobExport(snapshot, jobId) interface. "
                          "Include the distinct developer_unit name and boundary in the task steps. "
                          "For that decision use developer_unit.decision_source or an actual Store graph node. "
                          "The developer_unit field is host guidance and cannot serve as a source ID. "
                          "Cite execution_gates for the configured protected test decision. Cite "
                          "registered_contract for the active acceptance boundary. Describe both "
                          "runs in ordinary language in the task steps. The developer sandbox and QA "
                          "regression each automatically run their configured protected suite separately "
                          "from the named acceptance cases. Both runs must pass without skips. "
                          "State the fresh review and exact-hash approval boundary before implementation. "
                          "Keep all nine assigned tests and the protected suite. The existing Job "
                          "card must remain reachable when its job ID is missing for the A05 alert.")
            if state.get("approved_plan"):
                skills.append("Cite prior_approved_plan for decisions carried forward, including the "
                              "standalone serializer and attempt-zero unit. Preserve each prior task "
                              "boundary. A09 independently calls the serializer for unsafe_stage and "
                              "unsafe_status without Playwright. Keep its recursive privacy assertions. "
                              "A05 alone covers both corresponding browser alerts and zero downloads. "
                              "Reject every unapproved stage or status. Keep exact registered text and "
                              "Python-only discovery usable without browser dependencies. When the previous "
                              "plan specifies all assigned cases and the extra unit must run without skips "
                              "in developer and QA, cite prior_approved_plan for that decision. Cite "
                              "execution_gates separately for the fresh review, approval and protected suite. "
                              "For the ticket to request ID mapping cite the actual for_jobs "
                              "node. Cite the current Job timeline graph node for rendering and the "
                              "trace history node for stored history. Keep the requirement sources "
                              "exactly as registered.")
        if self.requirements_ref:
            skills.append("Preserve the exact persisted requirement IDs/text, acceptance rows and task records. "
                          "Preserve the existing purpose, actors, exclusions, scenarios and test boundary. "
                          "Use the current intake description for requirement citations. "
                          "Do not assign required host observations to ordinary tests or claim they executed.")
        if state.get("draft_error"):
            context.update(previous_draft=state["draft"], validation_error=state["draft_error"])
        targets = state.get("review_targets")
        if targets:
            if state.get("fixture_pending"):
                original, authenticated = requirements.proposal_chain(
                    self.db, self.id, self.requirements_ref, self.requirements_payload(), "flagged")
                if original != state["draft"] or authenticated != targets:
                    raise PermissionError("Pending fixture handoff differs from the authenticated flags")
                skills.append("Amend only the independently flagged, opted-in fixture preconditions. "
                              "Do not change the user obligations, authority or expected result.")
            context["exact_repair_targets"] = targets
            skills.append("Change only the exact flagged fields in previous_draft. Keep all other structured values unchanged.")
        draft = self.model_call("specs", self.model.plan, "\n".join(skills), context)
        proposed = draft.model_dump()
        if targets:
            from .draft_repair import inline_delta
            from .trace import active_step

            try:
                inline_delta(state["draft"], proposed, targets)
            except ValueError as error:
                return {"result": {"status": "blocked", "reason": "unscoped_draft_correction", "issue": str(error)}}
            active_step.get().details["checklist_review"] = {"version": 1, "lane": "plan", "owner": "planner",
                "before": policy.digest(state["draft"]), "after": policy.digest(proposed), "targets": targets,
                "disposition": "exact_delta_pending_review"}
        return {"draft": proposed, "questions": draft.questions, "draft_error": "",
                "review_targets": [], "scoped_draft": bool(targets)}

    def clarify(self, state):
        self.check()
        asked = state.get("asked", [])
        questions = sorted(" ".join(q.casefold().split()) for q in state["questions"])
        fingerprint = policy.digest(questions)
        if fingerprint in asked or len(asked) >= 2:
            reason = "repeated_question" if fingerprint in asked else "clarification_limit"
            return {"result": {"status": "blocked", "reason": reason, "questions": state["questions"]}}
        details = {"questions": state["questions"]}
        if state.get("choices") and not state.get("draft"):
            details["decisions"] = state["choices"]
        answer = interrupt(details)
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Supply a nonempty owner answer")
        if tools.intake_findings(self.grant("intake_guard", "script"), self.job["title"], answer):
            raise ValueError("Clarification requires a safe, consistent answer")
        inputs = state["inputs"]
        return {"inputs": {**inputs, f"answer_{len(inputs)}": answer.strip()}, "questions": [],
                "feedback": state["questions"], "draft": None, "choices": [], "asked": [*asked, fingerprint],
                "fixture_pending": False, "review_targets": []}

    def assess(self, state):
        skill = self.grant("architecture_choice", "skill")
        comparison = self.model_call("architecture_choice", self.model.assess, skill, {
            "layer": self.request.layer, "criteria": self.request.criteria,
            "graph": state["graph"], "inputs": state["inputs"]
        })
        choice = spec.decision(self.request.criteria, comparison, self.nodes(state))
        if choice in ("needs_evidence", "neither_satisfies_requirements"):
            return {"questions": ["Resolve the layer criteria or provide missing evidence."]}
        return {"layer": {"name": self.request.layer, "decision": choice,
                          "assessments": [item.model_dump() for item in comparison]}}

    def nodes(self, state):
        return {node["id"] for node in state["graph"]["nodes"]}

    def check_draft(self, state):
        self.grant("spec", "script")
        draft = spec.NativeDraft.model_validate(state["draft"])
        try:
            order = self.validate_structure(state, draft)
        except ValueError as error:
            if self.repair or state.get("scoped_draft") or state.get("repaired"):
                return {"result": {"status": "blocked", "reason": "invalid_draft", "issue": str(error)}}
            return {"draft_error": str(error), "repaired": True}
        return {"task_order": order}

    def validate_structure(self, state, draft):
        if "scenario-design" in self.route["native"]["draft"]:
            if not draft.scenarios:
                raise ValueError("Feature plans need an end-to-end scenario")
            covered = {check for scenario in draft.scenarios for check in scenario.checks}
            if any(not covered.intersection(task.checks) for task in draft.tasks):
                raise ValueError("Every feature task needs a linked end-to-end scenario")
        nodes = {node["id"]: node["source_file"] for node in state["graph"]["nodes"]}
        sources = {"prior_approved_plan"} if state.get("approved_plan") else set()
        if "export_contract" in self.route["skills"]:
            sources.update(("execution_gates", "registered_contract"))
        payload = self.requirements_payload()
        if payload:
            current = draft.model_dump(mode="json")
            if state.get("fixture_pending"):
                corrected, changes = requirements.proposal_chain(
                    self.db, self.id, self.requirements_ref, payload, "corrected")
                if corrected != current:
                    raise PermissionError("Draft differs from the persisted fixture correction")
                if tools.intake_findings(self.grant("intake_guard", "script"), self.job["title"],
                                        ". ".join(item["value"] for item in changes)):
                    raise ValueError("Fixture correction did not pass the intake guard")
            else:
                requirements.verify(current, payload)
        return spec.validate(draft, state["inputs"], nodes, set(self.policy["paths"]), decision_sources=sources)

    def validate(self, state):
        self.grant("dispatch", "script")
        # Never leave a scheduled handoff behind if policy or spec persistence fails.
        with self.db.transaction():
            return self.save_plan(state)

    def save_plan(self, state):
        with self.trace.step("dispatch") as step:
            draft = spec.NativeDraft.model_validate(state["draft"])
            from . import impact

            execution = dispatch.schedule(draft, state["graph"])
            from . import evidence, native_evidence
            def verify_wire():
                decoded = evidence.consumer_round_trip(draft.model_dump(mode="json"), spec.NativeDraft.model_validate)
                if dispatch.schedule(decoded, state["graph"]) != execution:
                    raise PermissionError("Serialized draft changed its native schedule")
            native_evidence.diagnostic(step.details, "native_dispatch_handoff", verify_wire)
            execution["review_graph"] = impact.pin_graph(state["graph"], state["sources"])
            execution["developer_image"] = self.policy["images"]["developer"]
            developer = policy.resolve(self.db, self.scope, self.job["repository"], agent="developer")
            routing = developer["grants"].get("dev_router", {}).get("settings") or {}
            execution["developer_policy_hash"] = policy.digest(developer)
            execution["delivery_policy_hash"] = policy.digest(
                policy.resolve(self.db, self.scope, self.job["repository"], agent="delivery"))
            execution["quality_policy_hashes"] = {
                role: policy.digest(policy.resolve(self.db, self.scope, self.job["repository"], agent=role))
                for role in ("reviewer", "tester")
            }
            if self.repair:
                from . import host_walkthrough

                host_contracts = host_walkthrough.pins(self.repair.host_checks())
                execution["host_walkthroughs"] = host_contracts
                for wave in execution["waves"]:
                    for task in wave["handoffs"]:
                        interfaces = {key: pin["interface"] for key, pin in host_contracts.items()
                                      if "interface" in pin}
                        if interfaces:
                            task["host_observation_interface"] = interfaces
            for number, wave in enumerate(execution["waves"], 1):
                for handoff in wave["handoffs"]:
                    if routing.get("issue_retries") and self.grant("repo_read").get("local"):
                        # An explicit local policy can budget independent acceptance failures.
                        handoff["issue_retries"] = routing["issue_retries"]
                        handoff["max_attempts"] = (len(handoff["checks"]) + 1) * (1 + routing["issue_retries"])
                        handoff["pattern"] = "bounded_loop"
                        handoff["stop"].append("same issue after approved corrections")
                    with self.trace.step("handoff", task_id=handoff["task"], wave=number,
                                         developer=handoff["developer"], checks=len(handoff["checks"]),
                                         max_attempts=handoff["max_attempts"], pattern=handoff["pattern"],
                                         depends_on=handoff["depends_on"]) as task:
                        handoff["developer_image"] = execution["developer_image"]
                        task.details.update(handoff_digest=policy.digest(handoff),
                                            check_ids=[c["id"] for c in handoff["checks"]],
                                            requirements=[r["id"] for r in handoff["requirements"]],
                                            steps=len(handoff["steps"]), read_paths=handoff["read_paths"],
                                            write_paths=handoff["write_paths"])
                        task.finish("scheduled", "awaiting_approval")
            step.details.update(waves=len(execution["waves"]), developers=execution["developer_count"])
            self.event("dispatch", "scheduled")
        result = {
            "version": 4, "source": "local" if self.grant("repo_read").get("local") else "github",
            "request": self.job, "kind": self.request.kind, "model": self.model.name,
            "developer_context": {"api": self.request.api, "security": self.request.security or
                                  self.request.kind == "security", "complex": self.request.complex},
            "metrics": [metric.model_dump() for metric in self.request.metrics],
            "github_issue": self.request.github_issue, "hawkeye_script": self.request.hawkeye_script,
            "hawkeye_public_key": self.request.hawkeye_public_key,
            "recalled_episode_ids": [row["id"] for row in state["episodes"]],
            "execution": execution,
            "git_image": self.policy["images"]["git"],
            "triage": state["triage"], "native_skills": self.route["native"],
            "skipped_skills": self.route["skipped_skills"],
            "skipped_extensions": self.route["skipped_extensions"],
            "capability_versions": {name: grant["version"] for name, grant in self.policy["grants"].items()
                                    if grant["enabled"] and grant["version"] is not None},
            "inputs": state["inputs"], "commit": state["graph"]["commit"],
            "policy_hash": self.hash, "skills": self.route["skills"],
            "evidence": [node for node in state["graph"]["nodes"]
                         if any(node["id"] in task.nodes for task in draft.tasks)],
            "research": state.get("research"), "layer": state.get("layer"),
            "task_order": state["task_order"], **state["draft"]
        }
        if self.repair:
            self.repair.check_current(self.db, self.scope, self.job)
            if policy.digest(state["draft"]) != self.repair.packet.corrected:
                raise PermissionError("Reviewed repair draft changed")
            packet = self.repair.packet
            result["draft_repair"] = {"pin": self.repair.pin, "predecessor": packet.predecessor.model_dump(),
                                      "corrected": packet.corrected, "lineage": self.repair.lineage(),
                                      "reviewed_resolutions": state["repair_resolutions"],
                                      "dispositions": [item.model_dump() for item in packet.dispositions],
                                      "edits": [item.model_dump(exclude={"after"}) for item in packet.changes]}
            result["required_host_acceptance"] = self.repair.host_checks()
        if self.requirements_ref:
            result["intake_requirements"] = self.requirements_ref
            result["required_host_acceptance"] = requirements.obligations(self.requirements_payload())["host"]
            if state.get("fixture_pending"):
                _, result["fixture_proposal"] = requirements.proposal_chain(
                    self.db, self.id, self.requirements_ref, self.requirements_payload(), "accepted")
            requirements.verify_plan(self.db, self.scope, self.job, result, run_id=self.id)
        if state.get("approved_plan"):
            result["recalled_plan"] = {k: state["approved_plan"][k] for k in ("run_id", "spec_hash")}
        if "export_contract" in self.route["skills"]:
            result["registered_contract"] = self.export_context()
            result["execution_gates"] = self.execution_gates(result["registered_contract"])
        self.check()
        from . import checklist

        prior = self.db.execute("SELECT spec FROM planner_runs WHERE id=%s", (self.id,)).fetchone()
        # Do not retrofit a checklist into an already sealed legacy plan.
        if not prior["spec"] or "checklist" in prior["spec"].get("execution", {}):
            execution["checklist"] = checklist.seal(self.id, self.job["revision"], execution, result["acceptance"])
        if not prior["spec"] or "native_evidence" in prior["spec"].get("execution", {}):
            from . import native_evidence
            try:
                profile = native_evidence.manifest(
                    execution, state["sources"], developer,
                    policy.resolve(self.db, self.scope, self.job["repository"], agent="tester"))
            except (PermissionError, ValueError, KeyError) as error:
                profile = {"version": 1, "status": "unavailable", "reason": type(error).__name__}
            execution["native_evidence"] = profile
        # Sealing is an opt-in consequence of the existing role profile.
        # Do not retrofit any already approved plan.
        from . import graphify_view
        qa = policy.resolve(self.db, self.scope, self.job["repository"], agent="tester")
        qa_profile = qa["grants"].get("qa_test", {}).get("settings") or {}
        artifact = None
        if (qa_profile.get("browser") == graphify_view.PROFILE
                and (not prior["spec"] or "graphify_reader" in prior["spec"].get("execution", {}))):
            from . import graphify_catalog, graphify_observer

            scheduled = [check for wave in execution["waves"]
                         for task in wave["handoffs"] for check in task["checks"]]
            names = [check["test_case"] for check in scheduled]
            if sorted(names) != sorted(graphify_catalog.STAGED_CHECKS):
                raise PermissionError("Graphify requires the complete fixed independent check inventory")
            for check in scheduled:
                graphify_observer.contract(check)
            execution["graphify_reader"] = graphify_view.profile_binding(
                result["source"], self.scope, self.job["repository"], qa)
            artifact = graphify_view.seal_graphify_metadata(
                self.scope, self.job, self.id, state["graph"], state["sources"], execution["review_graph"])
            if artifact is None:
                raise PermissionError("The scoped graph could not be sealed")
            execution["graphify_metadata"] = {"version": 1, "digest": policy.digest(artifact)}
            # Keep dependency topology but not arbitrary extracted relations.
            graph = execution["review_graph"]
            graph["edges"] = [list(edge) for edge in sorted({
                (src, dst, "graphify:dependency" if relation.startswith("graphify:") else relation)
                for src, dst, relation in graph["edges"]})]
            # Only closed evidence enters the public plan (not labels or edge text).
            selected = {node["id"] for node in result["evidence"]}
            projected = [{"id": node["id"], "source_file": node["file"]}
                         for node in artifact["nodes"] if node["id"] in selected and "file" in node]
            if len(projected) != len(selected):
                raise PermissionError("Graphify task references are outside the sealed source")
            result["evidence"] = projected
        checksum = policy.digest(result)
        if artifact is None:
            updated = self.db.execute("""UPDATE planner_runs SET spec=%s,spec_hash=%s
                WHERE id=%s AND (spec_hash IS NULL OR spec_hash=%s)""",
                (Jsonb(result), checksum, self.id, checksum))
        else:
            updated = self.db.execute("""UPDATE planner_runs SET spec=%s,spec_hash=%s,graphify_metadata=%s
                WHERE id=%s AND (spec_hash IS NULL OR
                    (spec_hash=%s AND graphify_metadata IS NOT DISTINCT FROM %s))""",
                (Jsonb(result), checksum, Jsonb(artifact), self.id, checksum, Jsonb(artifact)))
        if not updated.rowcount:
            raise ValueError("This revision already has a different spec")
        return {"result": {"spec": result, "hash": checksum}}

    def node(self, name, action):
        @wraps(action)
        def run(state):
            check_pause(self.db, self.id)
            with self.trace.step(name) as step:
                result = action(state)
                outcome = result.get("result", {})
                if outcome.get("status") == "blocked":
                    step.finish("blocked", outcome.get("reason", "review_blocked"))
                elif outcome.get("status") in ("already_implemented", "human_review", "out_of_scope"):
                    step.finish("stopped", outcome.get("reason", outcome["status"]))
                elif result.get("questions"):
                    step.finish("waiting", "clarification_required")
                    step.details["questions"] = len(result["questions"])
                elif result.get("triage", {}).get("skipped"):
                    step.finish("skipped", "inactive_skill")
                elif name == "recall":
                    step.details["episode_ids"] = [row["id"] for row in result["episodes"]]
                    if result["approved_plan"]:
                        step.details["approved_run_id"] = result["approved_plan"]["run_id"]
                        step.details["approved_spec_hash"] = result["approved_plan"]["spec_hash"]
                elif name == "prepare":
                    step.details["snapshot"] = "reuse" if "graph" in state else "fresh"
                elif name == "research":
                    step.details.update(kind=result["research"]["kind"], sources=len(result["research"]["sources"]))
                elif name == "draft":
                    step.details.update(tasks=len(result["draft"]["tasks"]), requirements=len(result["draft"]["requirements"]))
                elif name == "handoff_review" and result.get("review") == "repair":
                    step.details["decision"] = "repair"
                elif result.get("draft_error"):
                    step.finish("failed", "draft_repair_required")
                    step.details["issue"] = result["draft_error"]
                elif name == "check_draft":
                    step.details.update(tasks=len(result["task_order"]), checks=len(state["draft"]["acceptance"]))
                elif name == "validate":
                    step.details["spec_hash"] = outcome["hash"]
                return result
        return run

    def graph(self, saver):
        flow = StateGraph(State)

        def add(name, action=None):
            flow.add_node(name, self.node(name, action or getattr(self, name)))

        for name in ("recall", "context", "clarify"):
            add(name)
        add("intake_review", self.review)
        flow.add_edge(START, "recall")
        flow.add_edge("recall", "intake_review")
        flow.add_conditional_edges("clarify", lambda s: END if s.get("result") else "intake_review",
                                   [END, "intake_review"])
        after_context = "context"
        if self.route["extensions"]:
            add("extensions")
            flow.add_edge("context", "extensions")
            after_context = "extensions"
        flow.add_conditional_edges("intake_review", lambda s: s["review"],
                                   {"pass": "prepare", "block": END, "clarify": "clarify"})
        add("prepare", lambda state: {})
        if self.request.skill:
            add("rewrite")
            flow.add_conditional_edges("prepare", lambda s: "rewrite" if "graph" in s else "context",
                                       ["rewrite", "context"])
            flow.add_edge(after_context, "rewrite")
            flow.add_edge("rewrite", END)
            return flow.compile(checkpointer=saver)
        for name in ("triage", "draft", "check_draft", "validate"):
            add(name)
        if self.request.layer:
            add("assess")
        add("handoff_review", self.review)
        first = "assess" if self.request.layer else "draft"
        resumed = "extensions" if self.route["extensions"] else "triage"
        flow.add_conditional_edges("prepare", lambda s: resumed if "graph" in s else "context",
                                   [resumed, "context"])
        flow.add_edge(after_context, "triage")

        def next_stage(state):
            if state["triage"]["status"] == "needs_info":
                return "clarify"
            if state["triage"]["status"] != "ready":
                return END
            if self.route["research"] and "research" not in state:
                return "research"
            return first
        targets = ["clarify", END, first]
        if self.route["research"]:
            add("research")
            flow.add_edge("research", first)
            targets.append("research")
        flow.add_conditional_edges("triage", next_stage, targets)
        flow.add_conditional_edges("handoff_review", lambda s: s["review"],
                                   {"pass": "validate", "block": END, "clarify": "clarify", "repair": "draft"})
        if self.request.layer:
            flow.add_conditional_edges("assess", lambda s: "clarify" if s["questions"] else "draft",
                                       ["clarify", "draft"])
        flow.add_conditional_edges("draft", lambda s: END if s.get("result") else
                                   "clarify" if s["questions"] else "check_draft",
                                   [END, "clarify", "check_draft"])
        flow.add_conditional_edges("check_draft", lambda s: END if s.get("result") else
                                   "draft" if s.get("draft_error") else "handoff_review",
                                   [END, "draft", "handoff_review"])
        flow.add_edge("validate", END)
        return flow.compile(checkpointer=saver)
