"""Adversarial controls for the versioned, non-authoritative resolver."""
from dataclasses import replace
from unittest import TestCase

from . import evidence
from .policy import digest


class Resolver(TestCase):
    def setUp(self):
        sha = digest("fixture")
        ident = evidence.Identity(run="run", revision=1, plan=sha, source=sha, patch=sha, candidate=sha,
                                  checklist="list", requirement="case", test="test", scenario="assert",
                                  fixture=sha, observer=sha, runtime=sha, policy=sha)
        self.need = evidence.Need(ident, "developer", "developer", "tester", "python")
        self.record = evidence.Receipt(identity=ident, producer="developer", status="passed",
                                       owner="tester", origin="native-event", observation={"value":1})

    def resolve(self, rows, auth=True):
        return evidence.resolve(self.need, "wave_qa", lambda _: [row.model_dump_json() for row in rows],
                                lambda _: self.record if auth else None)

    def test_same_record_has_one_authentic_origin(self):
        self.assertEqual(self.resolve([self.record]).status,"passed")
        self.assertEqual(self.resolve([]).status,"not_tested")
        for rows, auth in (([self.record, self.record], True), ([self.record], False),
                           ([self.record.model_copy(update={"owner":"developer"})], True),
                           ([self.record.model_copy(update={"observation":{"value":2}})], True)):
            with self.assertRaises(PermissionError):
                self.resolve(rows, auth)

    def test_late_and_missing_producers_are_distinct(self):
        late = replace(self.need,producer="wave_qa")
        self.assertEqual(evidence.preflight([late], {"python"}, {"test":True})["test"].reason,
                         "fixture_produced_after_earliest_consumer")
        self.assertEqual(evidence.preflight([self.need], set(), {})["test"].reason,"missing_capability")
        self.assertEqual(evidence.preflight([self.need], {"python"}, {})["test"].status,"not_tested")

    def test_renamed_equivalent_does_not_get_a_result(self):
        before = "class Example:\n    def test_old(self):\n        self.assertEqual(result(), 1)\n"
        after = before.replace("test_old","test_new")
        broken = before.replace("1)", "2)")
        def fingerprint(source, name):
            return evidence.fingerprint(source, name, digest("same dependencies"))
        old = {"criterion":fingerprint(before,"test_old")}
        self.assertEqual(evidence.classify(old, {"criterion":fingerprint(after,"test_new")})["criterion"],
                         "inherited_unchanged")
        self.assertEqual(evidence.classify(old, {"criterion":fingerprint(broken,"test_old")})["criterion"],
                         "requires_independent_replacement_review")
        with self.assertRaises(PermissionError):
            evidence.classify(old,{})
