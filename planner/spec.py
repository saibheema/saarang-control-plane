"""Shared contract. The host owns the request, provenance, policy and approval."""
from graphlib import TopologicalSorter
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Text = Annotated[str, Field(min_length=1, max_length=2000)]
Refs = Annotated[list[Text], Field(min_length=1, max_length=50)]
Detail = Annotated[str, Field(min_length=20, max_length=2000)]
Steps = Annotated[list[Detail], Field(min_length=2, max_length=12)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Requirement(Record):
    id: Text
    source: Text
    statement: Detail


class Acceptance(Record):
    id: Text
    covers: Refs
    given: Detail
    when: Detail
    expect: Detail
    test_file: Text
    test_case: str = Field(pattern=r"^([A-Za-z_][A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]{1,120}$")


class Metric(Record):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    unit: str = Field(min_length=1, max_length=32)
    operator: Literal["<=", ">=", "=="]
    target: float = Field(allow_inf_nan=False)


class Task(Record):
    id: Text
    action: Detail
    covers: Refs
    depends_on: list[Text]
    nodes: Refs
    files: Refs
    read_files: list[Text] = Field(default_factory=list, max_length=50)
    steps: Steps
    deliverable: Detail
    checks: Refs


class Draft(Record):
    goal: Text
    actors: Refs
    exclusions: list[Text]
    requirements: list[Requirement] = Field(min_length=1, max_length=50)
    acceptance: list[Acceptance] = Field(min_length=1, max_length=100)
    tasks: list[Task] = Field(min_length=1, max_length=50)
    questions: list[Text]


class DraftTarget(Record):
    finding: int = Field(ge=1)
    path: list[str | int] = Field(min_length=3, max_length=3)


class Review(Record):
    status: Literal["pass", "clarify", "block", "repair"]
    findings: list[Text]
    targets: list[DraftTarget] = Field(default_factory=list, max_length=30)


class ProposalReview(Review):
    reviewed_draft: str = Field(pattern=r"^[a-f0-9]{64}$")
    disposition: Literal["unchanged", "fixture_only", "owner_scope"]


class RepairResolution(Record):
    finding: str = Field(pattern=r"^[a-f0-9]{64}$")
    status: Literal["resolved", "unresolved"]
    reason: Detail


class RepairReview(Review):
    resolutions: list[RepairResolution] = Field(min_length=1, max_length=100)


class Choice(Record):
    id: Text
    question: Text
    options: list[Text] = Field(min_length=2, max_length=3)
    recommended: Text
    after: list[Text]


class Triage(Record):
    status: Literal["ready", "needs_info", "already_implemented", "out_of_scope", "human_review"]
    reason: Detail
    nodes: list[Text]
    learning_ids: list[int]
    decisions: list[Choice]

    def frontier(self, nodes, memory):
        if set(self.nodes) - nodes or set(self.learning_ids) - {row["id"] for row in memory}:
            raise ValueError("Unknown triage evidence")
        if self.status == "already_implemented" and not self.nodes:
            raise ValueError("An existing implementation requires code evidence")
        if self.status == "out_of_scope" and not self.learning_ids:
            raise ValueError("A prior rejection requires approved memory evidence")
        if bool(self.decisions) != (self.status == "needs_info"):
            raise ValueError("Only unresolved triage may include questions")
        ids = {item.id for item in self.decisions}
        if len(ids) != len(self.decisions):
            raise ValueError("Duplicate decision ID")
        for item in self.decisions:
            if set(item.after) - ids or len(set(item.options)) != len(item.options):
                raise ValueError("Invalid decision prerequisites or options")
            if item.recommended not in item.options:
                raise ValueError("Recommend one of the stated options")
        tuple(TopologicalSorter({item.id: item.after for item in self.decisions}).static_order())
        return [item.model_dump() for item in self.decisions if not item.after]


class ImplementationDecision(Record):
    choice: Detail
    rationale: Detail
    source: Text


class Scenario(Record):
    actor: Text
    flow: Detail
    failure: Detail
    expected: Detail
    checks: Refs


class NativeDraft(Draft):
    problem: Detail
    solution: Detail
    decisions: list[ImplementationDecision] = Field(min_length=1, max_length=30)
    test_boundary: Detail
    scenarios: list[Scenario] = Field(max_length=20)


class Stretch(Record):
    ceiling: Detail
    axis: Text
    baseline: Detail
    evidence: Refs
    mode: Literal["multiplier", "subtraction", "coverage", "proof"]
    target: Detail
    multiplier: int | None
    invariant: Detail
    verification: Detail
    fallback: Detail

    @model_validator(mode="after")
    def check_target(self):
        if self.mode == "multiplier":
            if self.multiplier is None or not 10 <= self.multiplier <= 100:
                raise ValueError("Choose a multiplier between 10 and 100")
            if not re.search(rf"\b{self.multiplier}\s*[x×]", self.target, re.I):
                raise ValueError("Target must state the multiplier")
        elif self.multiplier is not None:
            raise ValueError("Only a multiplier target takes a factor")
        if self.mode == "subtraction" and not any(
                50 <= int(value) <= 100 for value in re.findall(r"(\d+)\s*%", self.target)):
            raise ValueError("State a removal target of at least 50%")
        if self.mode in ("coverage", "proof") and not re.search(
                r"\b(?:every|all|each|exhaustive|entire)\b|100%", self.target, re.I):
            raise ValueError("Define the complete surface to verify")
        return self


class Sources(Record):
    topic: Text
    sources: list[dict[str, Text]] = Field(min_length=2, max_length=10)


class Finding(Record):
    subject: Text
    strengths: Text
    weaknesses: Text
    source_ids: Refs


class Research(Record):
    comparisons: list[Finding] = Field(min_length=2, max_length=10)
    recommendation: Text
    verification: Text
    limitations: Text


class Assessment(Record):
    criterion: Text
    existing: Literal["pass", "fail", "unknown"]
    proposed: Literal["pass", "fail", "unknown"]
    evidence: Refs


def decision(criteria, assessments, node_ids):
    if [item.criterion for item in assessments] != criteria:
        raise ValueError("Assess every supplied criterion in order")
    if any(set(item.evidence) - node_ids for item in assessments):
        raise ValueError("Unknown decision evidence")
    if any("unknown" in (item.existing, item.proposed) for item in assessments):
        return "needs_evidence"
    if all(item.existing == "pass" for item in assessments):
        return "keep_existing"
    if all(item.proposed == "pass" for item in assessments):
        return "adopt"
    return "neither_satisfies_requirements"


def validate(draft, inputs, nodes, paths, *, decision_sources=()):
    if draft.questions:
        raise ValueError("Resolve open questions before handoff")
    requirements = {item.id for item in draft.requirements}
    tasks = {task.id: task.depends_on for task in draft.tasks}
    checks = {item.id: item for item in draft.acceptance}
    if isinstance(draft, NativeDraft):
        if any(item.source not in inputs and item.source not in nodes and item.source not in decision_sources
               for item in draft.decisions):
            raise ValueError("Unknown decision source")
        if any(item.actor not in draft.actors or set(item.checks) - checks.keys()
               for item in draft.scenarios):
            raise ValueError("Unknown scenario actor or acceptance check")
    if len(requirements) != len(draft.requirements) or len(tasks) != len(draft.tasks) or len(checks) != len(draft.acceptance):
        raise ValueError("Duplicate IDs")
    if any(item.source not in inputs for item in draft.requirements):
        raise ValueError("Unknown requirement source")
    for records in (draft.acceptance, draft.tasks):
        if {item for record in records for item in record.covers} != requirements:
            raise ValueError("Incomplete or unknown requirement coverage")
    if {ref for task in draft.tasks for ref in task.checks} != checks.keys():
        raise ValueError("Each acceptance check must be assigned to a task")
    if len({(c.test_file, c.test_case) for c in checks.values()}) != len(checks):
        raise ValueError("Use distinct test cases for each acceptance check")
    order = list(TopologicalSorter(tasks).static_order())
    previous = {}
    for task_id in order:
        task = next(task for task in draft.tasks if task.id == task_id)
        if set(task.depends_on) - tasks.keys() or set(task.nodes) - nodes.keys():
            raise ValueError("Unknown task dependency or repository node")
        writable = set(task.files)
        readable = writable | set(task.read_files)
        if writable.intersection(task.read_files) or readable - paths or not {nodes[n] for n in task.nodes} <= readable:
            raise ValueError("Task files must be authorized and match repository evidence")
        if {r for check in task.checks for r in checks[check].covers} != set(task.covers):
            raise ValueError("Task checks must cover exactly its assigned requirements")
        if any(checks[check].test_file not in task.files for check in task.checks):
            raise ValueError("Each task must include the file for its named checks")
        if len(set(task.steps)) != len(task.steps) or any(
                len(re.findall(r"\w+", step)) < 5 for step in task.steps):
            raise ValueError("Provide distinct, concrete implementation steps")
        ancestors = set(task.depends_on)
        for parent in task.depends_on:
            ancestors.update(previous[parent])
        previous[task.id] = ancestors
        for other in draft.tasks:
            if other.id in previous and other.id != task.id and set(other.files) & writable:
                if other.id not in ancestors:
                    raise ValueError("Order tasks that modify the same file")
    return order
