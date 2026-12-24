# SPDX-License-Identifier: Apache-2.0
"""G4 capacity policy (SDK port) with synthetic facts and a fake verifier.

Copied from the reviewed private suite ``g4/tests/test_g4_policy.py`` (sha256
f0c5aa213b70) with imports pointed at the SDK port; the cases are unchanged.
"""

# Standard
from dataclasses import replace
from typing import cast
import unittest

# First Party
from kvprobe.nfs_capacity_policy import (
    CapacityError,
    Collection,
    Entry,
    Observation,
    Plan,
    Point,
    Request,
    Selection,
    Service,
    ServingResult,
    assess_g4,
)
from kvprobe.nfs_capacity_reader import PendingServingVerifier


def fixture() -> tuple[Plan, tuple[Observation, ...]]:
    """Build labelled test facts with nominal 16 bytes and one displaced entry.

    Returns:
        Synthetic 1/2/3-entry plan and observations; no device was measured.
    """
    points = (
        Point("below", ("a",)),
        Point("boundary", ("a", "b")),
        Point("above", ("a", "b", "c")),
    )
    plan = Plan("a" * 64, 16, tuple(Entry(name, 8) for name in "abc"), points, "b" * 64)
    observations = []
    for point in points:
        keys = tuple((entry, "key-" + entry) for entry in point.entry_ids)
        retained = tuple(key for _, key in keys)
        if point.point_id == "above":
            retained = retained[1:]
        requests = tuple(
            Request(
                entry,
                f"op-{offset:04d}",
                Collection.OBSERVED,
                8 if point.point_id == "above" and entry == "a" else 0,
                0,
                0,
                0,
            )
            for offset, entry in enumerate(point.entry_ids, len(point.entry_ids))
        )
        observations.append(Observation(point.point_id, 16, keys, retained, requests))
    return plan, tuple(observations)


class FixtureVerifier:
    """Fake reviewed dependency for policy tests; never used by the live reader."""

    def __init__(self) -> None:
        """Retain calls to inspect the public integration contract."""
        self.calls: list[Selection] = []

    def verify(self, selection: Selection) -> ServingResult:
        """Simulate qualified counter/correctness evidence for exactly this fixture.

        Args:
            selection: Synthetic request identity from the policy under test.
        Returns:
            Test-only verified-target or verified-no-target result.
        """
        self.calls.append(selection)
        return ServingResult(
            selection,
            Service.TARGET if selection.observed_read_bytes else Service.NO_TARGET,
            (),
        )


class CapacityPolicyTests(unittest.TestCase):
    """Qualified validity, adverse findings and missing evidence stay distinct."""

    def setUp(self) -> None:
        """Create isolated synthetic facts and a public fake verifier."""
        self.plan, self.observations = fixture()
        self.verifier = FixtureVerifier()

    def assess(self) -> dict[str, object]:
        """Exercise only the public policy API."""
        return assess_g4(self.plan, self.observations, self.verifier)

    def modify_request(self, **values: object) -> None:
        """Replace the first above-pool request in synthetic fixture data."""
        point = self.observations[-1]
        request = replace(point.requests[0], **values)
        self.observations = (
            *self.observations[:-1],
            replace(point, requests=(request, *point.requests[1:])),
        )

    def test_complete_qualified_service_after_displacement_passes(self) -> None:
        """One qualified NFS request is enough; every request need not hit NFS."""
        result = self.assess()
        self.assertEqual(result["gate4"], "PASS")
        self.assertEqual(len(self.verifier.calls), 6)
        points = cast(list[dict[str, object]], result["points"])
        self.assertEqual(points[-1]["displaced_stored_keys_before_first_retrieve"], 1)
        self.assertEqual(
            points[-1]["classification_counts"],
            {
                Service.TARGET.value: 1,
                Service.NO_TARGET.value: 2,
                Service.WRONG_OUTPUT.value: 0,
                Service.UNPROVEN.value: 0,
            },
        )
        self.assertEqual(result["overall"], "not_assessed")
        self.assertEqual(result["numeric_performance_claims"], "suppressed")

    def test_production_verifier_cannot_grant_credit(self) -> None:
        """A complete raw fixture with matching bytes still lacks serving proof."""
        result = assess_g4(self.plan, self.observations, PendingServingVerifier())
        self.assertEqual(result["gate4"], "UNPROVEN")
        self.assertTrue(any("trusted_scope" in reason for reason in result["gaps"]))

    def test_no_target_service_after_displacement_fails(self) -> None:
        """Fully qualified zero-target observations are an adverse G4 finding."""
        self.modify_request(read_bytes=0)
        result = self.assess()
        self.assertEqual(result["gate4"], "FAIL")
        self.assertIn(
            "above:no_verified_nfs_service_after_displacement", result["failures"]
        )

    def test_no_displacement_is_unproven(self) -> None:
        """Planned bytes beyond a pool never substitute for observed displacement."""
        point = self.observations[-1]
        self.observations = (
            *self.observations[:-1],
            replace(
                point,
                retained_keys_before_first_retrieve=tuple(
                    k for _, k in point.stored_keys
                ),
            ),
        )
        self.assertEqual(self.assess()["gate4"], "UNPROVEN")

    def test_unstarted_or_failed_read_never_passes(self) -> None:
        """All planned rows survive incomplete or absent collection."""
        for state in (Collection.INCOMPLETE, Collection.MISSING):
            with self.subTest(state=state):
                self.plan, self.observations = fixture()
                self.modify_request(collection=state)
                result = self.assess()
                self.assertEqual(result["gate4"], "UNPROVEN")
                self.assertEqual(
                    sum(p["planned_requests"] for p in result["points"]), 6
                )

    def test_raw_counter_adversity_blocks_fake_positive_verifier(self) -> None:
        """Errors, quiet noise, writes and partial/excess payload cannot be blessed."""
        for field, value in (
            ("read_bytes", 7),
            ("read_bytes", 9),
            ("quiet_bytes", 1),
            ("write_bytes", 1),
            ("rpc_errors_timeouts", 1),
        ):
            with self.subTest(field=field, value=value):
                self.plan, self.observations = fixture()
                self.verifier = FixtureVerifier()
                self.modify_request(**{field: value})
                self.assertEqual(self.assess()["gate4"], "UNPROVEN")
                self.assertEqual(len(self.verifier.calls), 5)

    def test_missing_counter_is_not_zero_filled(self) -> None:
        """Unknown bytes/errors cannot enter verified classifications."""
        for field in (
            "read_bytes",
            "quiet_bytes",
            "write_bytes",
            "rpc_errors_timeouts",
        ):
            with self.subTest(field=field):
                self.plan, self.observations = fixture()
                self.modify_request(**{field: None})
                self.assertEqual(self.assess()["gate4"], "UNPROVEN")

    def test_zero_target_bytes_do_not_imply_dram_service(self) -> None:
        """The API names no DRAM hit or recompute source from zero NFS bytes."""
        result = self.assess()
        text = str(result)
        self.assertNotIn("dram_hit", text)
        self.assertIn("verified_no_nfs_service", text)

    def test_missing_store_or_membership_is_unproven(self) -> None:
        """Successful read evidence cannot replace unavailable store/capacity facts."""
        point = self.observations[-1]
        for replacement in (
            replace(point, stored_keys=()),
            replace(point, retained_keys_before_first_retrieve=None),
            replace(point, allocator_bytes=None),
        ):
            with self.subTest(replacement=replacement):
                observations = (*self.observations[:-1], replacement)
                self.assertEqual(
                    assess_g4(self.plan, observations, self.verifier)["gate4"],
                    "UNPROVEN",
                )

    def test_changed_allocator_is_invalid(self) -> None:
        """Different effective configurations cannot share a pool declaration."""
        point = replace(self.observations[-1], allocator_bytes=32)
        with self.assertRaises(CapacityError):
            assess_g4(self.plan, (*self.observations[:-1], point), self.verifier)

    def test_missing_nominal_brackets_stays_unproven(self) -> None:
        """A subset of planned capacity regions is not a full G4 sweep."""
        for excluded in range(3):
            plan = replace(
                self.plan,
                points=tuple(
                    p for i, p in enumerate(self.plan.points) if i != excluded
                ),
            )
            obs = tuple(p for i, p in enumerate(self.observations) if i != excluded)
            with self.subTest(excluded=excluded):
                self.assertEqual(
                    assess_g4(plan, obs, self.verifier)["gate4"], "UNPROVEN"
                )

    def test_point_or_request_filter_is_invalid(self) -> None:
        """Omitting planned rows cannot turn a partial execution into PASS."""
        with self.assertRaises(CapacityError):
            assess_g4(self.plan, self.observations[:-1], self.verifier)
        point = self.observations[-1]
        for requests in (
            point.requests[:-1],
            tuple(reversed(point.requests)),
            (*point.requests, point.requests[0]),
        ):
            with self.subTest(requests=requests), self.assertRaises(CapacityError):
                assess_g4(
                    self.plan,
                    (*self.observations[:-1], replace(point, requests=requests)),
                    self.verifier,
                )

    def test_bad_bytes_and_booleans_refused(self) -> None:
        """Nonfinite/boolean/negative counters and nonpositive geometry are invalid."""
        for value in (-1, True, 1.5, float("nan")):
            with self.subTest(value=value):
                self.plan, self.observations = fixture()
                self.modify_request(read_bytes=value)
                with self.assertRaises(CapacityError):
                    self.assess()
        for value in (0, -1, True):
            plan = replace(
                self.plan, entries=(Entry("a", value), *self.plan.entries[1:])
            )
            with self.subTest(value=value), self.assertRaises(CapacityError):
                assess_g4(plan, self.observations, self.verifier)

    def test_duplicate_entry_key_point_or_operation_refused(self) -> None:
        """Aliased inputs cannot manufacture displacement or count twice."""
        point = self.observations[-1]
        bad = (
            replace(point, stored_keys=(("a", "key"), ("b", "key"), ("c", "other"))),
            replace(point, stored_keys=(*point.stored_keys, point.stored_keys[0])),
            replace(point, retained_keys_before_first_retrieve=("key-a", "key-a")),
        )
        for value in bad:
            with self.subTest(value=value), self.assertRaises(CapacityError):
                assess_g4(self.plan, (*self.observations[:-1], value), self.verifier)
        self.modify_request(operation_id="op-9999")
        with self.assertRaises(CapacityError):
            self.assess()

    def test_stored_success_dictionary_is_not_a_verifier_result(self) -> None:
        """A normalized success assertion cannot impersonate the in-process API."""

        class Assertions:
            """Synthetic invalid dependency, never a production plugin."""

            def verify(self, selection: Selection) -> ServingResult:
                """Return a deliberately mistyped success dictionary."""
                return cast(
                    ServingResult,
                    {
                        "selection": selection,
                        "service": "verified_nfs_service",
                        "PASS": True,
                    },
                )

        with self.assertRaises(CapacityError):
            assess_g4(self.plan, self.observations, Assertions())

    def test_foreign_or_contradictory_serving_verdict_refused(self) -> None:
        """Wrong campaign/selection, wrong bytes or unresolved positive flags fail."""

        class Contradictory:
            """Malformed fake dependency for public boundary rejection tests."""

            def __init__(self, mode: str) -> None:
                """Select a synthetic contradiction to return."""
                self.mode = mode

            def verify(self, selection: Selection) -> ServingResult:
                """Return one explicitly invalid verification response."""
                if self.mode == "foreign-seal":
                    return ServingResult(
                        replace(selection, seal_sha256="f" * 64), Service.NO_TARGET, ()
                    )
                if self.mode == "foreign":
                    return ServingResult(
                        replace(selection, bundle_sha256="f" * 64),
                        Service.NO_TARGET,
                        (),
                    )
                if self.mode == "positive-reasons":
                    return ServingResult(
                        selection, Service.NO_TARGET, ("scope_missing",)
                    )
                return ServingResult(selection, Service.TARGET, ())

        for mode in ("foreign", "foreign-seal", "positive-reasons", "wrong-bytes"):
            with self.subTest(mode=mode), self.assertRaises(CapacityError):
                assess_g4(self.plan, self.observations, Contradictory(mode))

    def test_verified_wrong_output_fails(self) -> None:
        """A fully checked wrong output is a failure, not missing measurement."""

        class WrongOutput(FixtureVerifier):
            """Keep fixture scope checked but inject a wrong output finding."""

            def verify(self, selection: Selection) -> ServingResult:
                """Return an actual known violation in this synthetic scenario."""
                if selection.point_id == "above" and selection.entry_id == "a":
                    return ServingResult(selection, Service.WRONG_OUTPUT, ())
                return super().verify(selection)

        result = assess_g4(self.plan, self.observations, WrongOutput())
        self.assertEqual(result["gate4"], "FAIL")
        self.assertIn("above:wrong_output:a", result["failures"])

    def test_unknown_reason_cannot_be_empty_or_promoted(self) -> None:
        """An undecided verifier always leaves an explicit qualification gap."""

        class Unknown:
            """Synthetic dependency with an explicitly unknown result."""

            def verify(self, selection: Selection) -> ServingResult:
                """Return unknown without inventing a failure or target source."""
                return ServingResult(selection, Service.UNPROVEN, ())

        result = assess_g4(self.plan, self.observations, Unknown())
        self.assertEqual(result["gate4"], "UNPROVEN")
        self.assertTrue(
            any("serving_qualification_unavailable" in r for r in result["gaps"])
        )

    def test_collection_gap_with_known_violation_keeps_failure_visible(self) -> None:
        """Collection uncertainty cannot disappear because another finding is known."""

        class Mixed:
            """Return a synthetic known wrong output for valid non-target rows."""

            def verify(self, selection: Selection) -> ServingResult:
                """Return checked wrong output while another request is missing."""
                return ServingResult(selection, Service.WRONG_OUTPUT, ())

        self.modify_request(collection=Collection.MISSING)
        result = assess_g4(self.plan, self.observations, Mixed())
        self.assertEqual(result["gate4"], "UNPROVEN")
        self.assertTrue(result["failures"])

    def test_every_above_pool_point_must_have_qualified_target_service(self) -> None:
        """An earlier positive point cannot hide a later no-target point."""
        plan = replace(
            self.plan,
            entries=(*self.plan.entries, Entry("d", 8)),
            points=(*self.plan.points, Point("above2", ("a", "b", "c", "d"))),
        )
        last = Observation(
            "above2",
            16,
            tuple((e, "key-" + e) for e in "abcd"),
            ("key-c", "key-d"),
            tuple(
                Request(e, f"op-{i:04d}", Collection.OBSERVED, 0, 0, 0, 0)
                for i, e in enumerate("abcd", 4)
            ),
        )
        result = assess_g4(plan, (*self.observations, last), self.verifier)
        self.assertEqual(result["gate4"], "FAIL")
        self.assertIn(
            "above2:no_verified_nfs_service_after_displacement", result["failures"]
        )

    def test_plan_contradictions_are_refused(self) -> None:
        """Malformed hashes, shared IDs and reordered scales are input conflicts."""
        plans = [
            replace(self.plan, bundle_sha256="invalid"),
            replace(self.plan, declared_pool_bytes=True),
            replace(self.plan, entries=(*self.plan.entries, self.plan.entries[0])),
            replace(self.plan, points=tuple(reversed(self.plan.points))),
            replace(self.plan, points=(*self.plan.points, self.plan.points[-1])),
        ]
        for plan in plans:
            with self.subTest(plan=plan), self.assertRaises(CapacityError):
                assess_g4(plan, self.observations, self.verifier)

    def test_missing_seal_blocks_even_a_positive_fake_verifier(self) -> None:
        """An unsealed observation population can never enter serving verification."""
        result = assess_g4(
            replace(self.plan, seal_sha256=None), self.observations, self.verifier
        )
        self.assertEqual(result["gate4"], "UNPROVEN")
        self.assertIn("campaign_seal_missing", result["gaps"])
        self.assertEqual(self.verifier.calls, [])
