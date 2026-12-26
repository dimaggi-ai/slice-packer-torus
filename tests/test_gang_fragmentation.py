"""Tests for topology-aware contiguous slice packing and gang fragmentation economics."""

from __future__ import annotations

import json
import math
import unittest

from slicepacker.gang_fragmentation import (
    CapacityBuckets,
    CapacityConservationError,
    DatedAssumption,
    GangJobRequest,
    PACKING_POLICIES,
    TorusFabricTopology,
    UpstreamFabricQualification,
    compare_packing_policies,
    evaluate_packing_policy,
    verify_capacity_conservation,
)


def _topo(**kw) -> TorusFabricTopology:
    params = dict(
        fabric_id="fabric-a1", site_id="site-west-1", single_coherent_site=True,
        torus_dims=(8, 8), accelerators_per_node=8, scale_up_domain_size=64,
        max_accelerators_per_fabric=512, warm_reserve_nodes=4, unavailable_nodes=0,
        failure_domains=("rack-0", "rack-1", "rack-2", "rack-3"),
    )
    params.update(kw)
    return TorusFabricTopology(**params)


def _cost(**kw) -> DatedAssumption:
    params = dict(value=4.0, source="internal-unit-economics-baseline", as_of="2026-12-01", evidence_class="ASSUMPTION")
    params.update(kw)
    return DatedAssumption(**params)


def _qual(**kw) -> UpstreamFabricQualification:
    params = dict(
        qualification_id="fq-2026-12-01-a1", site_id="site-west-1", fabric_id="fabric-a1",
        workload_id="pretrain-dense-70b", scale_up_domain_size=64,
        scale_out_bw_gbps_per_accel=400.0, storage_checkpoint_bw_gbps=1600.0,
        qualified_as_of="2026-12-01", evidence_class="SIMULATED", admitted=True,
    )
    params.update(kw)
    return UpstreamFabricQualification(**params)


class GangFragmentationTest(unittest.TestCase):
    def test_mixed_stream_fragmentation_recovery_and_economics(self) -> None:
        topo = _topo(warm_reserve_nodes=0, unavailable_nodes=0)
        jobs = [
            GangJobRequest("bf-1", "elastic_backfill", 4, False, 1, True, 20.0),
            GangJobRequest("bf-2", "elastic_backfill", 4, False, 1, True, 20.0),
            GangJobRequest("bf-3", "elastic_backfill", 4, False, 1, True, 20.0),
            GangJobRequest("train-32", "synchronous_training", 32, True, 10, False, 20.0),
            GangJobRequest("train-16", "synchronous_training", 16, True, 8, False, 20.0),
        ]
        cmp_rep = compare_packing_policies(topo, jobs, hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        naive = cmp_rep.reports["naive_first_fit_raw_count"]
        defrag = cmp_rep.reports["topology_aware_best_fit_defrag"]
        preempt = cmp_rep.reports["preemptive_elastic_backfill"]

        naive_map = {p.job_id: p for p in naive.placements}
        self.assertFalse(naive_map["train-32"].admitted)
        self.assertEqual(naive_map["train-32"].reason, "fragmented_no_contiguous_subgrid")
        self.assertGreater(naive.capacity.topology_fragmented_stranded_accelerators, defrag.capacity.topology_fragmented_stranded_accelerators)
        self.assertEqual(defrag.gang_admission_rate, 1.0)
        self.assertEqual(preempt.gang_admission_rate, 1.0)
        self.assertGreater(defrag.useful_accelerator_hours, naive.useful_accelerator_hours)
        self.assertGreater(preempt.useful_accelerator_hours, naive.useful_accelerator_hours)
        self.assertLess(defrag.fragmentation_waste_usd, naive.fragmentation_waste_usd)
        self.assertLess(preempt.fragmentation_waste_usd, naive.fragmentation_waste_usd)
        self.assertGreater(cmp_rep.useful_accel_hours_delta_vs_naive["topology_aware_best_fit_defrag"], 0.0)
        self.assertGreater(cmp_rep.fragmentation_waste_savings_usd_vs_naive["preemptive_elastic_backfill"], 0.0)
        assert defrag.cost_per_useful_accelerator_hour_usd is not None and naive.cost_per_useful_accelerator_hour_usd is not None
        self.assertLess(defrag.cost_per_useful_accelerator_hour_usd, naive.cost_per_useful_accelerator_hour_usd)

    def test_preemptive_backfill_reclaims_slab_when_nonpreemptive_defrag_cannot(self) -> None:
        topo = _topo(warm_reserve_nodes=0, unavailable_nodes=0)
        jobs = [
            GangJobRequest("bf-a", "elastic_backfill", 12, False, 1, True, 10.0),
            GangJobRequest("bf-b", "elastic_backfill", 12, False, 2, True, 10.0),
            GangJobRequest("bf-c", "elastic_backfill", 12, False, 3, True, 10.0),
            GangJobRequest("train-48", "synchronous_training", 48, True, 10, False, 10.0),
        ]
        cmp_rep = compare_packing_policies(topo, jobs, hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        defrag = cmp_rep.reports["topology_aware_best_fit_defrag"]
        preempt = cmp_rep.reports["preemptive_elastic_backfill"]
        self.assertEqual(defrag.gang_admission_rate, 0.0)
        self.assertEqual(preempt.gang_admission_rate, 1.0)
        self.assertGreaterEqual(len(preempt.preempted_job_ids), 1)
        self.assertEqual(preempt.capacity.placed_training_accelerators, 48 * 8)
        self.assertEqual(preempt.capacity.placed_backfill_accelerators, 12 * 8)
        self.assertGreater(preempt.useful_accelerator_hours, defrag.useful_accelerator_hours)

    def test_3d_torus_packing_and_zero_sum_conservation(self) -> None:
        topo = _topo(torus_dims=(4, 4, 4), max_accelerators_per_fabric=512, warm_reserve_nodes=4, unavailable_nodes=4)
        jobs = [
            GangJobRequest("bf-1", "elastic_backfill", 4, False, 1, True, 12.0),
            GangJobRequest("bf-2", "elastic_backfill", 4, False, 1, True, 12.0),
            GangJobRequest("train-32", "synchronous_training", 32, True, 9, False, 12.0),
            GangJobRequest("train-8", "synchronous_training", 8, True, 7, False, 12.0),
        ]
        cmp_rep = compare_packing_policies(topo, jobs, hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        for name in PACKING_POLICIES:
            rep = cmp_rep.reports[name]
            verify_capacity_conservation(rep.capacity)
            self.assertEqual(rep.capacity.warm_reserve_accelerators, 32)
            self.assertEqual(rep.capacity.unavailable_accelerators, 32)
            self.assertEqual(rep.evidence_class, "SIMULATED")

    def test_corrupted_capacity_bucket_fails_loudly(self) -> None:
        verify_capacity_conservation(CapacityBuckets(512, 256, 64, 128, 32, 32))
        with self.assertRaisesRegex(CapacityConservationError, "Capacity conservation violated"):
            verify_capacity_conservation(CapacityBuckets(512, 264, 64, 128, 32, 32))
        with self.assertRaisesRegex(CapacityConservationError, "non-negative strict int"):
            verify_capacity_conservation(CapacityBuckets(512, 520, -8, 0, 0, 0))

    def test_topology_invariants_refuse_invalid_fabrics(self) -> None:
        with self.assertRaisesRegex(ValueError, "Multi-site"):
            _topo(single_coherent_site=False)
        with self.assertRaisesRegex(ValueError, "exceed max_accelerators_per_fabric"):
            _topo(max_accelerators_per_fabric=256)
        with self.assertRaisesRegex(ValueError, "scale_up_domain_size"):
            _topo(scale_up_domain_size=1024, max_accelerators_per_fabric=512)
        with self.assertRaisesRegex(ValueError, "scale_up_domain_size must be a strict int"):
            _topo(scale_up_domain_size=0.5)
        for bad in ((), (None,), (" ",), ("rack-0", "  "), ("rack-0", "rack-0")):
            with self.assertRaises(ValueError):
                _topo(failure_domains=bad)
        with self.assertRaisesRegex(ValueError, "exceed total_nodes"):
            _topo(warm_reserve_nodes=40, unavailable_nodes=30)

    def test_strict_bool_validation_rejects_strings_and_ints(self) -> None:
        with self.assertRaisesRegex(ValueError, "strict bool"):
            _topo(single_coherent_site="false")
        with self.assertRaisesRegex(ValueError, "strict bool"):
            _topo(single_coherent_site=1)
        with self.assertRaisesRegex(ValueError, "contiguous_subgrid_required must be a strict bool"):
            GangJobRequest("j1", "synchronous_training", 4, "false", 5, False, 4.0)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "preemptible must be a strict bool"):
            GangJobRequest("j2", "elastic_backfill", 4, False, 1, "false", 4.0)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "allow_retrospective_assumptions must be a strict bool"):
            evaluate_packing_policy(_topo(), [], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20", allow_retrospective_assumptions="true")  # type: ignore[arg-type]

    def test_topology_admission_separate_from_coherent_cluster_admission(self) -> None:
        topo = _topo()
        jobs = [GangJobRequest("t1", "synchronous_training", 16, True, 10, False, 8.0)]
        no_q = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        self.assertTrue(no_q.topology_placement_admitted)
        self.assertFalse(no_q.coherent_cluster_admitted)
        self.assertIn("fabric-qualification/v1", no_q.coherent_cluster_reason)

        with_q = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20", upstream_qualification=_qual())
        self.assertTrue(with_q.topology_placement_admitted and with_q.coherent_cluster_admitted)

        wrong_q = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20", upstream_qualification=_qual(fabric_id="fabric-other"))
        self.assertTrue(wrong_q.topology_placement_admitted)
        self.assertFalse(wrong_q.coherent_cluster_admitted)
        self.assertIn("fabric_id mismatch", wrong_q.coherent_cluster_reason)

        refused_q = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20", upstream_qualification=_qual(admitted=False))
        self.assertTrue(refused_q.topology_placement_admitted)
        self.assertFalse(refused_q.coherent_cluster_admitted)

    def test_canonical_date_future_and_retrospective_assumption_gates(self) -> None:
        with self.assertRaisesRegex(ValueError, "canonical YYYY-MM-DD"):
            DatedAssumption(1.0, "src", "2026-W23-1", "ASSUMPTION")
        with self.assertRaisesRegex(ValueError, "valid calendar date"):
            DatedAssumption(1.0, "src", "2026-02-30", "ASSUMPTION")
        with self.assertRaisesRegex(ValueError, "cannot be in the future"):
            DatedAssumption(1.0, "src", "2099-01-01", "ASSUMPTION")

        newer = _cost(as_of="2026-12-15")
        with self.assertRaisesRegex(ValueError, "future relative to clock_date"):
            evaluate_packing_policy(_topo(), [], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=newer, reference_date="2026-12-10", clock_date="2026-12-10")
        with self.assertRaisesRegex(ValueError, "newer than reference_date"):
            evaluate_packing_policy(_topo(), [], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=newer, reference_date="2026-12-10", clock_date="2026-12-20", allow_retrospective_assumptions=False)

        retro = evaluate_packing_policy(_topo(), [], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=newer, reference_date="2026-12-10", clock_date="2026-12-20", allow_retrospective_assumptions=True)
        self.assertTrue(retro.retrospective_assumptions_used)
        self.assertIn("hourly_cost_per_accelerator_usd", retro.retrospective_assumption_keys)

    def test_extreme_subnormal_and_nonfinite_inputs_raise_value_error(self) -> None:
        for bad in (1e-309, 5e-324, 1e308, float("nan"), float("inf"), float("-inf"), True):
            with self.assertRaises(ValueError):
                GangJobRequest("j-bad", "synchronous_training", 4, True, 5, False, bad)  # type: ignore[arg-type]
        for bad in (1e-309, 5e-324, 1e308, float("nan"), float("inf"), -1e308):
            with self.assertRaises(ValueError):
                DatedAssumption(bad, "src", "2026-12-01", "ASSUMPTION")
        with self.assertRaises(ValueError):
            evaluate_packing_policy(_topo(), [], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=DatedAssumption(True, "src", "2026-12-01", "ASSUMPTION"), reference_date="2026-12-15", clock_date="2026-12-20")

    def test_zero_useful_output_returns_none_and_strict_json_serializable(self) -> None:
        topo = _topo(warm_reserve_nodes=32, unavailable_nodes=32)
        rep = evaluate_packing_policy(topo, [GangJobRequest("t1", "synchronous_training", 8, True, 10, False, 10.0)], policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        self.assertEqual(rep.useful_accelerator_hours, 0.0)
        self.assertIsNone(rep.cost_per_useful_accelerator_hour_usd)
        self.assertEqual(rep.zero_useful_output_reason, "no_schedulable_nodes_available")
        self.assertEqual(rep.contiguous_placeable_fraction, 0.0)
        verify_capacity_conservation(rep.capacity)
        parsed = json.loads(rep.to_json())
        self.assertIsNone(parsed["cost_per_useful_accelerator_hour_usd"])
        json.dumps(parsed, allow_nan=False)

    def test_report_mutation_isolation_and_deterministic_input_digest(self) -> None:
        topo = _topo()
        jobs = [GangJobRequest("t1", "synchronous_training", 16, True, 10, False, 8.0)]
        cost = _cost(value=3.25)
        first = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=cost, reference_date="2026-12-15", clock_date="2026-12-20")
        orig = json.loads(json.dumps(first.assumptions_snapshot, allow_nan=False))
        first.assumptions_snapshot["parameters"]["hourly_cost_per_accelerator_usd"]["value"] = 999999.0
        first.assumptions_snapshot["injected"] = "corrupted"
        first.to_dict()["assumptions_snapshot"]["parameters"]["hourly_cost_per_accelerator_usd"]["source"] = "tampered"

        second = evaluate_packing_policy(topo, jobs, policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=cost, reference_date="2026-12-15", clock_date="2026-12-20")
        self.assertEqual(second.assumptions_snapshot, orig)
        self.assertEqual(second.input_digest, first.input_digest)
        self.assertEqual(len(second.input_digest), 64)

    def test_duplicate_job_ids_and_invalid_shape_handled_cleanly(self) -> None:
        topo = _topo(torus_dims=(8, 8), warm_reserve_nodes=0, unavailable_nodes=0)
        with self.assertRaisesRegex(ValueError, "Duplicate job_id"):
            evaluate_packing_policy(topo, [GangJobRequest("dup", "elastic_backfill", 4, False, 1, True, 4.0), GangJobRequest("dup", "elastic_backfill", 4, False, 1, True, 4.0)], policy="naive_first_fit_raw_count", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        rep = evaluate_packing_policy(topo, [GangJobRequest("prime-13", "synchronous_training", 13, True, 10, False, 5.0)], policy="topology_aware_best_fit_defrag", hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        self.assertFalse(rep.placements[0].admitted)
        self.assertEqual(rep.placements[0].reason, "no_valid_subgrid_shape")
        self.assertIsNone(rep.cost_per_useful_accelerator_hour_usd)
        self.assertTrue(math.isfinite(rep.fragmentation_waste_usd))

    def test_non_preemptive_defrag_packs_mixed_stream_without_waste(self) -> None:
        topo = _topo(torus_dims=(4, 4), max_accelerators_per_fabric=128, warm_reserve_nodes=0)
        jobs = [
            GangJobRequest("small-1", "synchronous_training", 4, True, 5, False, 6.0),
            GangJobRequest("bf-1", "elastic_backfill", 4, False, 1, True, 6.0),
            GangJobRequest("big-8", "synchronous_training", 8, True, 10, False, 6.0),
        ]
        cmp_rep = compare_packing_policies(topo, jobs, hourly_cost_per_accelerator_usd=_cost(), reference_date="2026-12-15", clock_date="2026-12-20")
        defrag = cmp_rep.reports["topology_aware_best_fit_defrag"]
        self.assertEqual(defrag.gang_admission_rate, 1.0)
        self.assertEqual(defrag.capacity.topology_fragmented_stranded_accelerators, 0)
        self.assertGreaterEqual(defrag.useful_accelerator_hours, cmp_rep.reports["naive_first_fit_raw_count"].useful_accelerator_hours)
        self.assertIn(json.loads(cmp_rep.to_json())["best_policy_by_useful_hours"], PACKING_POLICIES)

    def test_upstream_qualification_validation_guards(self) -> None:
        with self.assertRaisesRegex(ValueError, "schema_version"):
            _qual(schema_version="fabric-qualification/v99")
        with self.assertRaises(ValueError):
            _qual(scale_out_bw_gbps_per_accel=1e-309)
        with self.assertRaises(ValueError):
            _qual(storage_checkpoint_bw_gbps=1e308)
        with self.assertRaisesRegex(ValueError, "canonical YYYY-MM-DD"):
            _qual(qualified_as_of="2026-W01-1")
        with self.assertRaisesRegex(ValueError, "strict bool"):
            _qual(admitted="true")

    def test_package_reexports_match_module_symbols(self) -> None:
        import slicepacker

        self.assertIs(slicepacker.compare_packing_policies, compare_packing_policies)
        self.assertIs(slicepacker.verify_capacity_conservation, verify_capacity_conservation)
        self.assertIs(slicepacker.TorusFabricTopology, TorusFabricTopology)


if __name__ == "__main__":
    unittest.main()
