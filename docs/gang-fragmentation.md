# Topology-Aware Contiguous Slice Packing & Gang Fragmentation Economics

`slicepacker.gang_fragmentation` quantifies why raw free accelerator counts
overstate usable capacity on coherent 2D/3D torus clusters and measures the
economic impact of topology fragmentation across three deterministic scheduling
policies.

> **Evidence label:** All policy simulation outputs carry
> `evidence_class="SIMULATED"`. Results come from deterministic placement on
> explicit 2D/3D coordinate grids, not measured hardware telemetry.

## Coherent-Cluster & Upstream Qualification Gate

- `TorusFabricTopology` refuses multi-site inventories (`single_coherent_site`
  must be strict `True`), enforces 2D/3D positive integer `torus_dims`,
  `installed_accelerators <= max_accelerators_per_fabric`,
  `scale_up_domain_size <= max_accelerators_per_fabric`,
  `warm_reserve_nodes + unavailable_nodes <= total_nodes`, and non-empty unique
  `failure_domains`.
- `topology_placement_admitted` stays strictly separate from
  `coherent_cluster_admitted`. Valid torus geometry admits topology placement,
  while `coherent_cluster_admitted=True` requires an admitted, freshness-checked
  `UpstreamFabricQualification` (`fabric-qualification/v1`) matching
  `fabric_id`, `scale_up_domain_size`, and (when set) `site_id`.
- Every economic assumption uses `DatedAssumption(value, source, as_of,
  evidence_class)` with canonical `YYYY-MM-DD` validation, hard `clock_date`
  future rejection, and freshness vs `reference_date` (assumptions newer than
  `reference_date` fail unless `allow_retrospective_assumptions=True` is passed
  and explicitly flagged).

## Policies Compared (`compare_packing_policies`)

| Policy | Behavior on real 2D/3D coordinates |
| --- | --- |
| `naive_first_fit_raw_count` | FIFO order; anti-affinity spreads non-contiguous jobs and places first-fit shapes without slab preservation, stranding contiguous capacity. |
| `topology_aware_best_fit_defrag` | Compact rail-aligned best-fit packing, far-corner non-contiguous backfill, and non-preemptive defragmentation. |
| `preemptive_elastic_backfill` | Reserves contiguous slabs for higher-priority synchronous training gangs, reclaiming lower-priority `preemptible=True` backfill and packing elastic backfill into residual gaps. |

## Conserved Capacity Accounting & Unit Economics

All five accelerator buckets are computed independently from grid coordinate
ownership and checked by `verify_capacity_conservation`:

```text
installed_accelerators
  == placed_training_accelerators
   + placed_backfill_accelerators
   + topology_fragmented_stranded_accelerators
   + warm_reserve_accelerators
   + unavailable_accelerators
```

When `useful_accelerator_hours <= 0`, `cost_per_useful_accelerator_hour_usd` is
`None` with an explicit `zero_useful_output_reason` (never `Infinity` or
`NaN`), and `.to_json()` enforces `allow_nan=False`.

## Running From a Clean Clone

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:validation python3 -B -W error -m unittest -v tests/test_gang_fragmentation.py
```
