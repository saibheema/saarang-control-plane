"""Host-only shadow contract. Nothing here confers execution or release authority."""
import ast
from dataclasses import dataclass
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .policy import digest

Stage = Literal["preflight", "developer", "impact", "wave_qa", "scenario_design", "scenario_execution"]
Order = ("preflight", "developer", "impact", "wave_qa", "scenario_design", "scenario_execution")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Identity(Record):
    run: str = Field(min_length=1)
    revision: int = Field(ge=1)
    plan: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: str = Field(pattern=r"^[0-9a-f]{64}$")
    patch: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate: str = Field(pattern=r"^[0-9a-f]{64}$")
    checklist: str = Field(min_length=1)
    requirement: str = Field(min_length=1)
    test: str = Field(min_length=1)
    scenario: str = Field(min_length=1)
    fixture: str = Field(pattern=r"^[0-9a-f]{64}$")
    observer: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: str = Field(pattern=r"^[0-9a-f]{64}$")


class Receipt(Record):
    version: Literal[1] = 1
    identity: Identity
    producer: Stage
    status: Literal["passed", "failed", "not_tested"]
    owner: str = Field(min_length=1)
    reason: str = ""
    origin: str = Field(min_length=1)
    observation: JsonValue = None


@dataclass(frozen=True)
class Need:
    identity: Identity
    producer: Stage
    earliest: Stage
    owner: str
    capability: str


@dataclass(frozen=True)
class Resolution:
    status: str
    owner: str
    reason: str
    receipt: Receipt | None = None


def preflight(needs, capabilities, readiness, dependencies=()):
    """Compare installed capability IDs and actual native readiness results."""
    by_test = {need.identity.test: need for need in needs}
    if len(by_test) != len(needs):
        raise ValueError("Duplicate test identity")
    outcomes = {}
    for need in needs:
        cause = ""
        if Order.index(need.producer) > Order.index(need.earliest):
            cause = "fixture_produced_after_earliest_consumer"
        elif need.capability not in capabilities:
            cause = "missing_capability"
        elif readiness.get(need.identity.test) is not True:
            cause = "collection_or_runtime_not_verified"
        outcomes[need.identity.test] = Resolution("not_tested" if cause else "ready", need.owner, cause)
    for predecessor, consumer in dependencies:
        if predecessor not in by_test or consumer not in by_test or predecessor == consumer:
            raise ValueError("Unknown or cyclic dependency")
        if Order.index(by_test[predecessor].earliest) >= Order.index(by_test[consumer].earliest):
            raise ValueError("Dependency does not precede consumer")
    for test in sorted(by_test, key=lambda key: Order.index(by_test[key].earliest)):
        if any(end == test and outcomes[start].status != "ready" for start, end in dependencies):
            outcomes[test] = Resolution("not_tested", by_test[test].owner, "prerequisite_not_ready")
    return outcomes


def resolve(need, consumer, load, authenticate):
    """Load exact identity records; authenticate through the existing native reader.

    The caller supplies host-owned bindings and a trusted native verification
    function. Digests and self-reported PASS are never substitutes for it.
    """
    if Order.index(need.producer) > Order.index(need.earliest):
        return Resolution("not_tested", need.owner, "fixture_produced_after_earliest_consumer")
    if Order.index(consumer) < Order.index(need.earliest):
        raise PermissionError("Unexpected evidence consumer")
    rows = list(load(need.identity))
    if not rows:
        return Resolution("not_tested", need.owner, "missing_evidence")
    if len(rows) != 1:
        raise PermissionError("Duplicate evidence")
    receipt = Receipt.model_validate_json(rows[0])
    if receipt.identity != need.identity or receipt.producer != need.producer or receipt.owner != need.owner:
        raise PermissionError("Foreign, stale or incorrectly owned evidence")
    native = authenticate(receipt)
    if native is None or native != receipt or digest(native.model_dump()) != digest(receipt.model_dump()):
        raise PermissionError("Evidence differs from the native verified receipt")
    if receipt.status != "passed" and not receipt.reason:
        raise PermissionError("Unresolved evidence needs a reason")
    if receipt.status == "passed" and (receipt.reason or receipt.observation is None):
        raise PermissionError("No authenticated passing observation")
    return Resolution(receipt.status, receipt.owner, receipt.reason, receipt)


def consumer_round_trip(value, consume):
    """Use the real next consumer on the JSON form, not the producer's object."""
    return consume(json.loads(json.dumps(value, allow_nan=False)))


def fingerprint(source, method, dependency_digest):
    """Conservative structural identity, not a proof of arbitrary equivalence."""
    tree = ast.parse(source)
    matches = [node for cls in tree.body if isinstance(cls, ast.ClassDef)
               for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == method]
    if len(matches) != 1 or not method.startswith("test_"):
        raise ValueError("Missing or ambiguous collected test")
    node, = matches
    if node.decorator_list or any(
        isinstance(term, ast.Constant) and term.value == method
        or isinstance(term, ast.Name) and term.id == method
        or isinstance(term, ast.Attribute) and term.attr == method
        for term in ast.walk(tree)
    ):
        raise ValueError("Name-sensitive or decorated tests need independent review")
    # Include helpers, imports, setup and surrounding tests. This may refuse
    # some safe reuse, but cannot quietly ignore a changed setup or assertion.
    node.name = "__checked_case__"
    return digest([ast.dump(tree, include_attributes=False), dependency_digest])


def classify(prior, current, *, reviewed_replacement=None):
    """prior/current maps from (stable requirement, scenario) to assertion digest."""
    decisions = {}
    if prior.keys() - current.keys():
        raise PermissionError("Previously tested scenario was removed")
    for key, value in current.items():
        old = prior.get(key)
        if old is None:
            decisions[key] = "new"
        elif old == value:
            decisions[key] = "inherited_unchanged"
        elif reviewed_replacement is not None and reviewed_replacement(key, old, value) is True:
            decisions[key] = "reviewed_replacement"
        else:
            decisions[key] = "requires_independent_replacement_review"
    return decisions
