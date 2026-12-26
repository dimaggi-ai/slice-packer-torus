"""Topology-aware contiguous slice packing and gang fragmentation economics.

Compares three deterministic scheduling policies on real 2D/3D torus grids with
conserved capacity accounting (``evidence_class="SIMULATED"``):
1. ``naive_first_fit_raw_count`` -- arrival-order spread without slab preservation.
2. ``topology_aware_best_fit_defrag`` -- compact rail-aligned best-fit + non-preemptive defrag.
3. ``preemptive_elastic_backfill`` -- reserves slabs for priority training gangs,
   reclaiming lower-priority preemptible backfill and filling residual gaps.

``topology_placement_admitted`` is kept strictly distinct from
``coherent_cluster_admitted`` (requires matching ``fabric-qualification/v1``).
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

Coord = Tuple[int, ...]
Assignment = Tuple[Optional[Coord], Optional[Coord], Tuple[Coord, ...]]

EVIDENCE_CLASSES = frozenset({"EXTERNAL", "ASSUMPTION", "SIMULATED", "EMULATED-MEASURED"})
UPSTREAM_QUALIFICATION_SCHEMA = "fabric-qualification/v1"
JOB_CLASSES = frozenset({"synchronous_training", "elastic_backfill"})
PACKING_POLICIES = (
    "naive_first_fit_raw_count",
    "topology_aware_best_fit_defrag",
    "preemptive_elastic_backfill",
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MIN_NONZERO_ASSUMPTION, _MAX_ASSUMPTION = 1e-12, 1e12
_MIN_PHYSICAL_POS, _MAX_DURATION_HOURS, _MAX_HOURLY_COST_USD, _MAX_BW_GBPS = 1e-6, 87600.0, 1e6, 1e7
_MAX_GRID_NODES = 4096


class CapacityConservationError(ValueError):
    """Raised when conserved accelerator capacity accounting fails."""


def _req_bool(val: Any, name: str) -> bool:
    if type(val) is not bool:
        raise ValueError(f"{name} must be a strict bool, got {type(val).__name__}")
    return val


def _req_int(val: Any, name: str, *, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    if type(val) is not int:
        raise ValueError(f"{name} must be a strict int, got {type(val).__name__}")
    if (lo is not None and val < lo) or (hi is not None and val > hi):
        raise ValueError(f"{name} out of bounds [{lo}, {hi}], got {val}")
    return val


def _req_float(val: Any, name: str, *, lo: float = _MIN_PHYSICAL_POS, hi: float = _MAX_ASSUMPTION) -> float:
    if type(val) not in (int, float):
        raise ValueError(f"{name} must be a finite number, got {type(val).__name__}")
    fval = float(val)
    if not math.isfinite(fval) or fval < lo or fval > hi:
        raise ValueError(f"{name} must be finite within [{lo}, {hi}], got {val!r}")
    return fval


def _req_str(val: Any, name: str) -> str:
    if type(val) is not str or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return val.strip()


def _parse_date(raw: Any, name: str) -> date:
    if type(raw) is not str or not _ISO_DATE_RE.match(raw):
        raise ValueError(f"{name} must match canonical YYYY-MM-DD, got {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid calendar date: {raw!r}") from exc


def _resolve_date(raw: str | date | None, name: str, *, default: date) -> date:
    if raw is None:
        return default
    return raw if type(raw) is date else _parse_date(raw, name)


@dataclass(frozen=True)
class DatedAssumption:
    """Explicit dated parameter with provenance and evidence classification."""

    value: float | int | str | bool
    source: str
    as_of: str
    evidence_class: str

    def __post_init__(self) -> None:
        if self.value is None:
            raise ValueError("DatedAssumption.value cannot be None")
        if type(self.value) is str:
            _req_str(self.value, "DatedAssumption.value")
        elif type(self.value) in (int, float):
            fval = float(self.value)
            if not math.isfinite(fval) or (fval != 0.0 and abs(fval) < _MIN_NONZERO_ASSUMPTION) or abs(fval) > _MAX_ASSUMPTION:
                raise ValueError(f"DatedAssumption.value out of finite physical bounds: {self.value!r}")
        elif type(self.value) is not bool:
            raise ValueError(f"Unsupported DatedAssumption.value type: {type(self.value).__name__}")
        object.__setattr__(self, "source", _req_str(self.source, "DatedAssumption.source"))
        if _parse_date(self.as_of, "DatedAssumption.as_of") > date.today():
            raise ValueError(f"DatedAssumption.as_of {self.as_of!r} cannot be in the future")
        if self.evidence_class not in EVIDENCE_CLASSES:
            raise ValueError(f"Invalid evidence_class {self.evidence_class!r}")

    def validate_freshness(
        self, reference_date: str | date, *, clock_date: str | date | None = None, allow_retrospective_assumptions: bool = False
    ) -> bool:
        """Validate against clock_date and reference_date; return True if retrospective."""
        _req_bool(allow_retrospective_assumptions, "allow_retrospective_assumptions")
        clk = _resolve_date(clock_date, "clock_date", default=date.today())
        ref = _resolve_date(reference_date, "reference_date", default=clk)
        as_of_d = _parse_date(self.as_of, "DatedAssumption.as_of")
        if as_of_d > clk:
            raise ValueError(f"as_of {self.as_of!r} is in the future relative to clock_date {clk.isoformat()!r}")
        if ref > clk:
            raise ValueError(f"reference_date {ref.isoformat()!r} is in the future relative to clock_date {clk.isoformat()!r}")
        if as_of_d > ref:
            if not allow_retrospective_assumptions:
                raise ValueError(f"as_of {self.as_of!r} is newer than reference_date {ref.isoformat()!r}")
            return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class UpstreamFabricQualification:
    """Typed binding to an upstream ``fabric-qualification/v1`` decision."""

    qualification_id: str
    site_id: str
    fabric_id: str
    workload_id: str
    scale_up_domain_size: int
    scale_out_bw_gbps_per_accel: float
    storage_checkpoint_bw_gbps: float
    qualified_as_of: str
    evidence_class: str
    schema_version: str = UPSTREAM_QUALIFICATION_SCHEMA
    admitted: bool = True

    def __post_init__(self) -> None:
        for fld in ("qualification_id", "site_id", "fabric_id", "workload_id"):
            object.__setattr__(self, fld, _req_str(getattr(self, fld), f"UpstreamFabricQualification.{fld}"))
        _req_int(self.scale_up_domain_size, "UpstreamFabricQualification.scale_up_domain_size", lo=1)
        object.__setattr__(self, "scale_out_bw_gbps_per_accel", _req_float(self.scale_out_bw_gbps_per_accel, "scale_out_bw_gbps_per_accel", hi=_MAX_BW_GBPS))
        object.__setattr__(self, "storage_checkpoint_bw_gbps", _req_float(self.storage_checkpoint_bw_gbps, "storage_checkpoint_bw_gbps", hi=_MAX_BW_GBPS))
        if _parse_date(self.qualified_as_of, "qualified_as_of") > date.today():
            raise ValueError(f"qualified_as_of {self.qualified_as_of!r} cannot be in the future")
        if self.evidence_class not in EVIDENCE_CLASSES:
            raise ValueError(f"Invalid evidence_class {self.evidence_class!r}")
        if self.schema_version != UPSTREAM_QUALIFICATION_SCHEMA:
            raise ValueError(f"Unsupported schema_version {self.schema_version!r}")
        _req_bool(self.admitted, "UpstreamFabricQualification.admitted")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TorusFabricTopology:
    """Single-site coherent torus fabric geometry and capacity envelope."""

    fabric_id: str
    single_coherent_site: bool
    torus_dims: Tuple[int, ...]
    accelerators_per_node: int
    scale_up_domain_size: int
    max_accelerators_per_fabric: int
    warm_reserve_nodes: int = 0
    unavailable_nodes: int = 0
    failure_domains: Tuple[str, ...] = ("fd-0",)
    site_id: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "fabric_id", _req_str(self.fabric_id, "TorusFabricTopology.fabric_id"))
        if not _req_bool(self.single_coherent_site, "TorusFabricTopology.single_coherent_site"):
            raise ValueError("Multi-site or non-coherent inventory refused: single_coherent_site must be True")
        if type(self.torus_dims) is not tuple or len(self.torus_dims) not in (2, 3):
            raise ValueError("torus_dims must be a 2D or 3D tuple of positive integers")
        for idx, dim in enumerate(self.torus_dims):
            _req_int(dim, f"torus_dims[{idx}]", lo=1)
        total_nodes = math.prod(self.torus_dims)
        if total_nodes > _MAX_GRID_NODES:
            raise ValueError(f"total_nodes {total_nodes} exceeds exact simulation cap {_MAX_GRID_NODES}")
        _req_int(self.accelerators_per_node, "accelerators_per_node", lo=1)
        _req_int(self.scale_up_domain_size, "scale_up_domain_size", lo=1)
        _req_int(self.max_accelerators_per_fabric, "max_accelerators_per_fabric", lo=1)
        _req_int(self.warm_reserve_nodes, "warm_reserve_nodes", lo=0)
        _req_int(self.unavailable_nodes, "unavailable_nodes", lo=0)
        total_accels = total_nodes * self.accelerators_per_node
        if total_accels > self.max_accelerators_per_fabric:
            raise ValueError(f"installed accelerators ({total_accels}) exceed max_accelerators_per_fabric ({self.max_accelerators_per_fabric})")
        if self.scale_up_domain_size > self.max_accelerators_per_fabric:
            raise ValueError(f"scale_up_domain_size ({self.scale_up_domain_size}) exceeds max_accelerators_per_fabric ({self.max_accelerators_per_fabric})")
        if self.warm_reserve_nodes + self.unavailable_nodes > total_nodes:
            raise ValueError("warm_reserve_nodes + unavailable_nodes exceed total_nodes")
        if type(self.failure_domains) is not tuple or not self.failure_domains:
            raise ValueError("failure_domains must be a non-empty tuple of non-empty strings")
        cleaned, seen = [], set()
        for idx, dom in enumerate(self.failure_domains):
            item = _req_str(dom, f"failure_domains[{idx}]")
            if item in seen:
                raise ValueError(f"Duplicate failure_domain: {item!r}")
            seen.add(item)
            cleaned.append(item)
        object.__setattr__(self, "failure_domains", tuple(cleaned))
        if self.site_id is not None:
            object.__setattr__(self, "site_id", _req_str(self.site_id, "site_id"))

    @property
    def total_nodes(self) -> int: return math.prod(self.torus_dims)
    @property
    def installed_accelerators(self) -> int: return self.total_nodes * self.accelerators_per_node
    @property
    def schedulable_nodes(self) -> int: return self.total_nodes - self.warm_reserve_nodes - self.unavailable_nodes
    @property
    def schedulable_accelerators(self) -> int: return self.schedulable_nodes * self.accelerators_per_node

    def to_dict(self) -> Dict[str, Any]:
        return {
            **asdict(self), "torus_dims": list(self.torus_dims), "failure_domains": list(self.failure_domains),
            "total_nodes": self.total_nodes, "installed_accelerators": self.installed_accelerators,
        }


@dataclass(frozen=True)
class GangJobRequest:
    """Workload request for synchronous training or elastic backfill."""

    job_id: str
    job_class: str
    required_nodes: int
    contiguous_subgrid_required: bool
    priority: int
    preemptible: bool
    duration_hours: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "job_id", _req_str(self.job_id, "GangJobRequest.job_id"))
        if self.job_class not in JOB_CLASSES:
            raise ValueError(f"Invalid job_class {self.job_class!r}")
        _req_int(self.required_nodes, "required_nodes", lo=1)
        _req_bool(self.contiguous_subgrid_required, "contiguous_subgrid_required")
        _req_int(self.priority, "priority", lo=1)
        _req_bool(self.preemptible, "preemptible")
        object.__setattr__(self, "duration_hours", _req_float(self.duration_hours, "duration_hours", hi=_MAX_DURATION_HOURS))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CapacityBuckets:
    """Conserved accelerator accounting computed directly from grid ownership."""

    installed_accelerators: int
    placed_training_accelerators: int
    placed_backfill_accelerators: int
    topology_fragmented_stranded_accelerators: int
    warm_reserve_accelerators: int
    unavailable_accelerators: int

    def to_dict(self) -> Dict[str, int]:
        return asdict(self)


def verify_capacity_conservation(buckets: CapacityBuckets) -> None:
    """Independently verify zero-sum accelerator conservation across all buckets."""
    for name, val in buckets.to_dict().items():
        if type(val) is not int or val < 0:
            raise CapacityConservationError(f"{name} must be a non-negative strict int, got {val!r}")
    accounted = (
        buckets.placed_training_accelerators + buckets.placed_backfill_accelerators
        + buckets.topology_fragmented_stranded_accelerators
        + buckets.warm_reserve_accelerators + buckets.unavailable_accelerators
    )
    if accounted != buckets.installed_accelerators:
        raise CapacityConservationError(
            f"Capacity conservation violated: accounted={accounted} != installed={buckets.installed_accelerators}"
        )


@dataclass(frozen=True)
class JobPlacementRecord:
    """Outcome for one job request under a packing policy."""

    job_id: str
    job_class: str
    required_nodes: int
    accelerators: int
    admitted: bool
    preempted: bool
    reason: str
    shape: Optional[Coord]
    origin: Optional[Coord]
    coordinates: Tuple[Coord, ...]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["shape"] = list(self.shape) if self.shape else None
        d["origin"] = list(self.origin) if self.origin else None
        d["coordinates"] = [list(c) for c in self.coordinates]
        return d


@dataclass(frozen=True)
class PackingPolicyReport:
    """Complete simulated packing and fragmentation economics report."""

    policy: str
    evidence_class: str
    topology_placement_admitted: bool
    coherent_cluster_admitted: bool
    coherent_cluster_reason: str
    capacity: CapacityBuckets
    contiguous_placeable_fraction: float
    largest_contiguous_free_accelerators: int
    gang_admission_rate: float
    overall_admission_rate: float
    useful_accelerator_hours: float
    fragmentation_waste_usd: float
    total_cluster_cost_usd: float
    cost_per_useful_accelerator_hour_usd: Optional[float]
    zero_useful_output_reason: Optional[str]
    horizon_hours: float
    defrag_relocations: int
    preempted_job_ids: Tuple[str, ...]
    placements: Tuple[JobPlacementRecord, ...]
    retrospective_assumptions_used: bool
    retrospective_assumption_keys: Tuple[str, ...]
    input_digest: str
    assumptions_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            **asdict(self), "capacity": self.capacity.to_dict(),
            "preempted_job_ids": list(self.preempted_job_ids),
            "placements": [p.to_dict() for p in self.placements],
            "retrospective_assumption_keys": list(self.retrospective_assumption_keys),
            "assumptions_snapshot": copy.deepcopy(self.assumptions_snapshot),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, allow_nan=False)


@dataclass(frozen=True)
class PolicyComparisonReport:
    """Side-by-side comparison of all three packing policies on one stream."""

    evidence_class: str
    topology_placement_admitted: bool
    coherent_cluster_admitted: bool
    coherent_cluster_reason: str
    reports: Dict[str, PackingPolicyReport]
    useful_accel_hours_delta_vs_naive: Dict[str, float]
    fragmentation_waste_savings_usd_vs_naive: Dict[str, float]
    best_policy_by_useful_hours: str
    retrospective_assumptions_used: bool
    retrospective_assumption_keys: Tuple[str, ...]
    input_digest: str
    assumptions_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "evidence_class": self.evidence_class, "topology_placement_admitted": self.topology_placement_admitted,
            "coherent_cluster_admitted": self.coherent_cluster_admitted, "coherent_cluster_reason": self.coherent_cluster_reason,
            "reports": {k: v.to_dict() for k, v in self.reports.items()},
            "useful_accel_hours_delta_vs_naive": dict(self.useful_accel_hours_delta_vs_naive),
            "fragmentation_waste_savings_usd_vs_naive": dict(self.fragmentation_waste_savings_usd_vs_naive),
            "best_policy_by_useful_hours": self.best_policy_by_useful_hours,
            "retrospective_assumptions_used": self.retrospective_assumptions_used,
            "retrospective_assumption_keys": list(self.retrospective_assumption_keys),
            "input_digest": self.input_digest, "assumptions_snapshot": copy.deepcopy(self.assumptions_snapshot),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, allow_nan=False)


# --- Deterministic 2D/3D coordinate geometry & prefix-sum engine ---


def _all_coords(dims: Tuple[int, ...]) -> List[Coord]:
    return list(itertools.product(*(range(d) for d in dims)))


def _valid_shapes(required_nodes: int, dims: Tuple[int, ...], *, compact: bool) -> List[Coord]:
    shapes: List[Coord] = []
    def _walk(ax: int, rem: int, cur: Tuple[int, ...]) -> None:
        if ax == len(dims) - 1:
            if 1 <= rem <= dims[ax]:
                shapes.append(cur + (rem,))
            return
        for s in range(1, min(dims[ax], rem) + 1):
            if rem % s == 0:
                _walk(ax + 1, rem // s, cur + (s,))
    _walk(0, required_nodes, ())
    shapes.sort(key=(lambda s: (max(s) / min(s), sum(s), s)) if compact else None)
    return shapes


def _box_coords(origin: Coord, shape: Coord) -> Tuple[Coord, ...]:
    return tuple(itertools.product(*(range(o, o + s) for o, s in zip(origin, shape))))


def _prefix_sum(dims: Tuple[int, ...], state: Mapping[Coord, str]) -> Any:
    if len(dims) == 2:
        p = [[0] * (dims[1] + 1) for _ in range(dims[0] + 1)]
        for x, y in itertools.product(range(dims[0]), range(dims[1])):
            p[x + 1][y + 1] = (state[(x, y)] != "free") + p[x][y + 1] + p[x + 1][y] - p[x][y]
        return p
    p3 = [[[0] * (dims[2] + 1) for _ in range(dims[1] + 1)] for _ in range(dims[0] + 1)]
    for x, y, z in itertools.product(range(dims[0]), range(dims[1]), range(dims[2])):
        p3[x + 1][y + 1][z + 1] = (
            (state[(x, y, z)] != "free") + p3[x][y + 1][z + 1] + p3[x + 1][y][z + 1] + p3[x + 1][y + 1][z]
            - p3[x][y][z + 1] - p3[x][y + 1][z] - p3[x + 1][y][z] + p3[x][y][z]
        )
    return p3


def _box_occ(p: Any, o: Coord, s: Coord) -> int:
    if len(o) == 2:
        x0, y0, x1, y1 = o[0], o[1], o[0] + s[0], o[1] + s[1]
        return p[x1][y1] - p[x0][y1] - p[x1][y0] + p[x0][y0]
    x0, y0, z0, x1, y1, z1 = o[0], o[1], o[2], o[0] + s[0], o[1] + s[1], o[2] + s[2]
    return p[x1][y1][z1] - p[x0][y1][z1] - p[x1][y0][z1] - p[x1][y1][z0] + p[x0][y0][z1] + p[x0][y1][z0] + p[x1][y0][z0] - p[x0][y0][z0]


def _largest_free_block(dims: Tuple[int, ...], state: Mapping[Coord, str]) -> int:
    free = sum(1 for st in state.values() if st == "free")
    if free == 0:
        return 0
    pref = _prefix_sum(dims, state)
    cands = sorted(
        ((math.prod(s), s) for s in itertools.product(*(range(1, d + 1) for d in dims)) if math.prod(s) <= free),
        key=lambda item: (-item[0], max(item[1]) / min(item[1]), item[1]),
    )
    for vol, shape in cands:
        for origin in itertools.product(*(range(d - s + 1) for d, s in zip(dims, shape))):
            if _box_occ(pref, origin, shape) == 0:
                return vol
    return 0


def _contact_score(dims: Tuple[int, ...], state: Mapping[Coord, str], origin: Coord, shape: Coord) -> int:
    score = 0
    for axis, (d, o, s) in enumerate(zip(dims, origin, shape)):
        other_ranges = [range(origin[i], origin[i] + shape[i]) for i in range(len(dims)) if i != axis]
        for other in itertools.product(*other_ranges):
            if o == 0 or state[other[:axis] + (o - 1,) + other[axis:]] != "free":
                score += 1
            if o + s == d or state[other[:axis] + (o + s,) + other[axis:]] != "free":
                score += 1
    return score


def _init_grid(topology: TorusFabricTopology) -> Dict[Coord, str]:
    coords = _all_coords(topology.torus_dims)
    state: Dict[Coord, str] = {c: "free" for c in coords}
    idx = len(coords) - 1
    for _ in range(topology.unavailable_nodes):
        state[coords[idx]], idx = "unavailable", idx - 1
    for _ in range(topology.warm_reserve_nodes):
        state[coords[idx]], idx = "warm_reserve", idx - 1
    return state


def _label(job: GangJobRequest) -> str:
    return "training" if job.job_class == "synchronous_training" else "backfill"


def _find_contiguous(
    dims: Tuple[int, ...], state: Mapping[Coord, str], required_nodes: int, *, mode: str
) -> Optional[Tuple[Coord, Coord]]:
    shapes = _valid_shapes(required_nodes, dims, compact=(mode != "naive"))
    if not shapes:
        return None
    pref = _prefix_sum(dims, state)
    if mode == "naive":
        for shape in shapes:
            for origin in itertools.product(*(range(d - s + 1) for d, s in zip(dims, shape))):
                if _box_occ(pref, origin, shape) == 0:
                    return origin, shape
        return None
    best, best_key, far = None, None, (mode == "best_fit_far")
    for rank, shape in enumerate(shapes):
        for origin in itertools.product(*(range(d - s + 1) for d, s in zip(dims, shape))):
            if _box_occ(pref, origin, shape) != 0:
                continue
            aligned = sum(1 for o, s in zip(origin, shape) if o % s == 0)
            key = (rank, -aligned, -_contact_score(dims, state, origin, shape), tuple(-o for o in origin) if far else origin)
            if best_key is None or key < best_key:
                best_key, best = key, (origin, shape)
    return best


def _select_noncontiguous(
    dims: Tuple[int, ...], state: Mapping[Coord, str], required_nodes: int, *, spread: bool
) -> Optional[Tuple[Coord, ...]]:
    all_coords = _all_coords(dims)
    free = [c for c in all_coords if state[c] == "free"]
    if len(free) < required_nodes:
        return None
    if not spread:
        return tuple(reversed(free[-required_nodes:]))
    occupied = [c for c in all_coords if state[c] != "free"]
    rem, picked = list(free), []
    if occupied:
        min_d = {c: min(sum(abs(a - b) for a, b in zip(c, o)) for o in occupied) for c in rem}
    else:
        first = rem.pop(0)
        picked.append(first)
        min_d = {c: sum(abs(a - b) for a, b in zip(c, first)) for c in rem}
    while len(picked) < required_nodes:
        best = max(rem, key=lambda c: (min_d[c], tuple(-x for x in c)))
        rem.remove(best)
        picked.append(best)
        for c in rem:
            d = sum(abs(a - b) for a, b in zip(c, best))
            if d < min_d[c]:
                min_d[c] = d
    return tuple(picked)


def _place_direct(
    dims: Tuple[int, ...], state: Dict[Coord, str], job: GangJobRequest, *, mode: str, spread: bool
) -> Optional[Assignment]:
    if job.contiguous_subgrid_required:
        placed = _find_contiguous(dims, state, job.required_nodes, mode=mode)
        if placed is None:
            return None
        origin, shape = placed
        coords = _box_coords(origin, shape)
        for c in coords:
            state[c] = _label(job)
        return (origin, shape, coords)
    coords = _select_noncontiguous(dims, state, job.required_nodes, spread=spread)
    if coords is None:
        return None
    for c in coords:
        state[c] = _label(job)
    return (None, None, coords)


def _try_repack(
    topology: TorusFabricTopology, jobs_to_pack: Sequence[GangJobRequest]
) -> Optional[Tuple[Dict[Coord, str], Dict[str, Assignment]]]:
    state, dims, assigned = _init_grid(topology), topology.torus_dims, {}
    ordered = sorted((j for j in jobs_to_pack if j.contiguous_subgrid_required), key=lambda j: (-j.required_nodes, -j.priority, j.job_id))
    ordered += sorted((j for j in jobs_to_pack if not j.contiguous_subgrid_required), key=lambda j: (-j.priority, -j.required_nodes, j.job_id))
    for job in ordered:
        mode = "best_fit_far" if job.job_class == "elastic_backfill" else "best_fit"
        placed = _place_direct(dims, state, job, mode=mode, spread=False)
        if placed is None:
            return None
        assigned[job.job_id] = placed
    return state, assigned


def _compute_buckets(
    topology: TorusFabricTopology, state: Mapping[Coord, str], active: Mapping[str, Assignment], jobs_by_id: Mapping[str, GangJobRequest]
) -> CapacityBuckets:
    if set(state.keys()) != set(_all_coords(topology.torus_dims)):
        raise CapacityConservationError("Grid coordinate domain mismatch")
    unavail = {c for c, s in state.items() if s == "unavailable"}
    warm = {c for c, s in state.items() if s == "warm_reserve"}
    free = {c for c, s in state.items() if s == "free"}
    train: set[Coord] = set()
    backfill: set[Coord] = set()
    for jid, (_, _, coords) in active.items():
        tgt = train if jobs_by_id[jid].job_class == "synchronous_training" else backfill
        for c in coords:
            if c in tgt or c in unavail or c in warm:
                raise CapacityConservationError(f"Overlapping ownership at {c} for {jid!r}")
            tgt.add(c)
    if (train & backfill) or ((train | backfill) & free):
        raise CapacityConservationError("Coordinate partition overlap")
    if train != {c for c, s in state.items() if s == "training"} or backfill != {c for c, s in state.items() if s == "backfill"}:
        raise CapacityConservationError("Grid state diverged from job assignments")
    apn = topology.accelerators_per_node
    buckets = CapacityBuckets(
        topology.installed_accelerators, len(train) * apn, len(backfill) * apn,
        len(free) * apn, len(warm) * apn, len(unavail) * apn,
    )
    verify_capacity_conservation(buckets)
    return buckets


def _check_upstream_binding(
    topology: TorusFabricTopology, qual: Optional[UpstreamFabricQualification], *, ref: date, clk: date, allow_retro: bool
) -> Tuple[bool, str, bool]:
    if qual is None:
        return False, "topology placement alone does not confer full coherent-cluster admission; attach matching fabric-qualification/v1 binding", False
    if not isinstance(qual, UpstreamFabricQualification):
        raise ValueError("upstream_qualification must be UpstreamFabricQualification or None")
    q_date = _parse_date(qual.qualified_as_of, "qualified_as_of")
    if q_date > clk:
        raise ValueError(f"qualified_as_of {qual.qualified_as_of!r} is in the future relative to clock_date {clk.isoformat()!r}")
    retro = q_date > ref
    if retro and not allow_retro:
        raise ValueError(f"qualified_as_of {qual.qualified_as_of!r} is newer than reference_date {ref.isoformat()!r}")
    errs = []
    if not qual.admitted:
        errs.append("upstream fabric qualification did not admit fabric")
    if qual.fabric_id != topology.fabric_id:
        errs.append(f"fabric_id mismatch ({qual.fabric_id!r} != {topology.fabric_id!r})")
    if qual.scale_up_domain_size != topology.scale_up_domain_size:
        errs.append(f"scale_up_domain_size mismatch ({qual.scale_up_domain_size} != {topology.scale_up_domain_size})")
    if topology.site_id is not None and qual.site_id != topology.site_id:
        errs.append(f"site_id mismatch ({qual.site_id!r} != {topology.site_id!r})")
    if errs:
        return False, "; ".join(errs), retro
    return True, f"matched admitted {UPSTREAM_QUALIFICATION_SCHEMA} binding {qual.qualification_id!r}", retro


def _validate_jobs(jobs: Sequence[GangJobRequest]) -> Tuple[GangJobRequest, ...]:
    if not isinstance(jobs, (list, tuple)):
        raise ValueError("jobs must be a sequence of GangJobRequest")
    seen, out = set(), []
    for job in jobs:
        if not isinstance(job, GangJobRequest):
            raise ValueError(f"Expected GangJobRequest, got {type(job).__name__}")
        if job.job_id in seen:
            raise ValueError(f"Duplicate job_id in job stream: {job.job_id!r}")
        seen.add(job.job_id)
        out.append(job)
    return tuple(out)


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def evaluate_packing_policy(
    topology: TorusFabricTopology, jobs: Sequence[GangJobRequest], *, policy: str,
    hourly_cost_per_accelerator_usd: DatedAssumption, reference_date: str | date,
    clock_date: str | date | None = None, allow_retrospective_assumptions: bool = False,
    upstream_qualification: Optional[UpstreamFabricQualification] = None,
    extra_assumptions: Optional[Mapping[str, DatedAssumption]] = None,
    horizon_hours: Optional[float] = None,
) -> PackingPolicyReport:
    """Run one deterministic slice-packing policy on a coherent torus cluster."""
    if not isinstance(topology, TorusFabricTopology):
        raise ValueError("topology must be a TorusFabricTopology")
    if policy not in PACKING_POLICIES:
        raise ValueError(f"policy must be one of {PACKING_POLICIES}, got {policy!r}")
    if not isinstance(hourly_cost_per_accelerator_usd, DatedAssumption):
        raise ValueError("hourly_cost_per_accelerator_usd must be a DatedAssumption")
    hourly_cost = _req_float(hourly_cost_per_accelerator_usd.value, "hourly_cost_per_accelerator_usd.value", hi=_MAX_HOURLY_COST_USD)
    _req_bool(allow_retrospective_assumptions, "allow_retrospective_assumptions")
    clk = _resolve_date(clock_date, "clock_date", default=date.today())
    ref = _resolve_date(reference_date, "reference_date", default=clk)
    if ref > clk:
        raise ValueError(f"reference_date {ref.isoformat()!r} cannot be after clock_date {clk.isoformat()!r}")

    job_tuple = _validate_jobs(jobs)
    jobs_by_id = {j.job_id: j for j in job_tuple}
    assumptions_map: Dict[str, DatedAssumption] = {"hourly_cost_per_accelerator_usd": hourly_cost_per_accelerator_usd}
    if extra_assumptions is not None:
        if not isinstance(extra_assumptions, Mapping):
            raise ValueError("extra_assumptions must be a mapping")
        for key, item in extra_assumptions.items():
            ckey = _req_str(key, "extra_assumptions key")
            if ckey == "hourly_cost_per_accelerator_usd" or not isinstance(item, DatedAssumption):
                raise ValueError(f"Invalid extra_assumptions entry {ckey!r}")
            assumptions_map[ckey] = item

    retro_keys = [
        k for k in sorted(assumptions_map)
        if assumptions_map[k].validate_freshness(ref, clock_date=clk, allow_retrospective_assumptions=allow_retrospective_assumptions)
    ]
    coherent_admitted, coherent_reason, retro_qual = _check_upstream_binding(
        topology, upstream_qualification, ref=ref, clk=clk, allow_retro=allow_retrospective_assumptions
    )
    if retro_qual:
        retro_keys.append("upstream_qualification.qualified_as_of")
    eff_horizon = (
        (max(j.duration_hours for j in job_tuple) if job_tuple else 1.0)
        if horizon_hours is None
        else _req_float(horizon_hours, "horizon_hours", hi=_MAX_DURATION_HOURS)
    )

    state, dims = _init_grid(topology), topology.torus_dims
    active: Dict[str, Assignment] = {}
    rejections: Dict[str, str] = {}
    preempted_ids: List[str] = []
    defrag_relocations = 0

    for job in job_tuple:
        free_nodes = sum(1 for st in state.values() if st == "free")
        if policy == "naive_first_fit_raw_count":
            placed = _place_direct(dims, state, job, mode="naive", spread=True)
            if placed is not None:
                active[job.job_id] = placed
            elif job.contiguous_subgrid_required and not _valid_shapes(job.required_nodes, dims, compact=False):
                rejections[job.job_id] = "no_valid_subgrid_shape"
            else:
                rejections[job.job_id] = "fragmented_no_contiguous_subgrid" if (job.contiguous_subgrid_required and free_nodes >= job.required_nodes) else "insufficient_free_nodes"
            continue

        mode = "best_fit_far" if job.job_class == "elastic_backfill" else "best_fit"
        placed = _place_direct(dims, state, job, mode=mode, spread=False)
        placed_ok = placed is not None
        if placed is not None:
            active[job.job_id] = placed
        elif job.contiguous_subgrid_required and _valid_shapes(job.required_nodes, dims, compact=True) and free_nodes >= job.required_nodes:
            repacked = _try_repack(topology, [jobs_by_id[j] for j in active] + [job])
            if repacked is not None:
                new_state, new_active = repacked
                defrag_relocations += sum(1 for j, v in active.items() if new_active[j][2] != v[2])
                state, active, placed_ok = new_state, new_active, True

        if not placed_ok and policy == "preemptive_elastic_backfill" and job.job_class == "synchronous_training":
            if not job.contiguous_subgrid_required or _valid_shapes(job.required_nodes, dims, compact=True):
                victims = sorted(
                    (jobs_by_id[j] for j in active if jobs_by_id[j].preemptible and jobs_by_id[j].priority < job.priority),
                    key=lambda v: (v.priority, v.required_nodes, v.job_id),
                )
                for k in range(1, len(victims) + 1):
                    evicted = victims[:k]
                    ev_set = {v.job_id for v in evicted}
                    repacked = _try_repack(topology, [jobs_by_id[j] for j in active if j not in ev_set] + [job])
                    if repacked is None:
                        continue
                    new_state, new_active = repacked
                    re_admitted: set[str] = set()
                    for ev in sorted(evicted, key=lambda v: (-v.priority, -v.required_nodes, v.job_id)):
                        r_pl = _place_direct(dims, new_state, ev, mode="best_fit_far", spread=False)
                        if r_pl is not None:
                            new_active[ev.job_id] = r_pl
                            re_admitted.add(ev.job_id)
                    for ev in evicted:
                        if ev.job_id not in re_admitted:
                            preempted_ids.append(ev.job_id)
                            rejections[ev.job_id] = f"preempted_for_priority_gang:{job.job_id}"
                    defrag_relocations += sum(1 for j, v in active.items() if j in new_active and new_active[j][2] != v[2])
                    state, active, placed_ok = new_state, new_active, True
                    break

        if not placed_ok:
            if job.contiguous_subgrid_required and not _valid_shapes(job.required_nodes, dims, compact=True):
                rejections[job.job_id] = "no_valid_subgrid_shape"
            else:
                rejections[job.job_id] = "fragmented_no_contiguous_subgrid" if free_nodes >= job.required_nodes else "insufficient_free_nodes"

    buckets = _compute_buckets(topology, state, active, jobs_by_id)
    free_final = sum(1 for st in state.values() if st == "free")
    largest_free_nodes = _largest_free_block(dims, state)
    placeable_frac = 0.0 if topology.schedulable_nodes == 0 else (1.0 if free_final == 0 else largest_free_nodes / free_final)

    preempted_set, records = set(preempted_ids), []
    adm_train = tot_train = adm_tot = 0
    useful_hours = 0.0
    for job in job_tuple:
        tot_train += int(job.job_class == "synchronous_training")
        if job.job_id in active:
            orig, shp, coords = active[job.job_id]
            accels = len(coords) * topology.accelerators_per_node
            adm_tot += 1
            adm_train += int(job.job_class == "synchronous_training")
            useful_hours += accels * min(job.duration_hours, eff_horizon)
            records.append(JobPlacementRecord(job.job_id, job.job_class, job.required_nodes, accels, True, False, "admitted", shp, orig, coords))
        else:
            records.append(JobPlacementRecord(job.job_id, job.job_class, job.required_nodes, 0, False, job.job_id in preempted_set, rejections.get(job.job_id, "not_admitted"), None, None, ()))

    overall_rate = adm_tot / len(job_tuple) if job_tuple else 0.0
    gang_rate = adm_train / tot_train if tot_train else overall_rate
    total_cost = topology.installed_accelerators * hourly_cost * eff_horizon
    frag_waste = buckets.topology_fragmented_stranded_accelerators * hourly_cost * eff_horizon
    if useful_hours <= 0.0:
        cost_per_useful: Optional[float] = None
        zero_reason: Optional[str] = "no_jobs_submitted" if not job_tuple else ("no_schedulable_nodes_available" if topology.schedulable_nodes == 0 else "no_jobs_admitted_under_topology_constraints")
    else:
        cost_per_useful, zero_reason = total_cost / useful_hours, None

    snapshot = copy.deepcopy({
        "reference_date": ref.isoformat(), "allow_retrospective_assumptions": allow_retrospective_assumptions,
        "horizon_hours": eff_horizon, "parameters": {k: assumptions_map[k].to_dict() for k in sorted(assumptions_map)},
        "upstream_qualification": upstream_qualification.to_dict() if upstream_qualification else None,
    })
    return PackingPolicyReport(
        policy=policy, evidence_class="SIMULATED", topology_placement_admitted=True,
        coherent_cluster_admitted=coherent_admitted, coherent_cluster_reason=coherent_reason,
        capacity=buckets, contiguous_placeable_fraction=placeable_frac,
        largest_contiguous_free_accelerators=largest_free_nodes * topology.accelerators_per_node,
        gang_admission_rate=gang_rate, overall_admission_rate=overall_rate,
        useful_accelerator_hours=useful_hours, fragmentation_waste_usd=frag_waste,
        total_cluster_cost_usd=total_cost, cost_per_useful_accelerator_hour_usd=cost_per_useful,
        zero_useful_output_reason=zero_reason, horizon_hours=eff_horizon,
        defrag_relocations=defrag_relocations, preempted_job_ids=tuple(preempted_ids),
        placements=tuple(records), retrospective_assumptions_used=bool(retro_keys),
        retrospective_assumption_keys=tuple(retro_keys),
        input_digest=_digest({"policy": policy, "topology": topology.to_dict(), "jobs": [j.to_dict() for j in job_tuple], "assumptions": snapshot}),
        assumptions_snapshot=snapshot,
    )


def compare_packing_policies(
    topology: TorusFabricTopology, jobs: Sequence[GangJobRequest], *,
    hourly_cost_per_accelerator_usd: DatedAssumption, reference_date: str | date,
    clock_date: str | date | None = None, allow_retrospective_assumptions: bool = False,
    upstream_qualification: Optional[UpstreamFabricQualification] = None,
    extra_assumptions: Optional[Mapping[str, DatedAssumption]] = None,
    horizon_hours: Optional[float] = None,
) -> PolicyComparisonReport:
    """Compare all three packing policies on the exact same topology and job stream."""
    reports = {
        name: evaluate_packing_policy(
            topology, jobs, policy=name, hourly_cost_per_accelerator_usd=hourly_cost_per_accelerator_usd,
            reference_date=reference_date, clock_date=clock_date,
            allow_retrospective_assumptions=allow_retrospective_assumptions,
            upstream_qualification=upstream_qualification, extra_assumptions=extra_assumptions,
            horizon_hours=horizon_hours,
        )
        for name in PACKING_POLICIES
    }
    naive = reports["naive_first_fit_raw_count"]
    snapshot = copy.deepcopy(naive.assumptions_snapshot)
    best = max(PACKING_POLICIES, key=lambda n: (reports[n].useful_accelerator_hours, reports[n].gang_admission_rate, -reports[n].fragmentation_waste_usd))
    return PolicyComparisonReport(
        evidence_class="SIMULATED", topology_placement_admitted=naive.topology_placement_admitted,
        coherent_cluster_admitted=naive.coherent_cluster_admitted, coherent_cluster_reason=naive.coherent_cluster_reason,
        reports=reports,
        useful_accel_hours_delta_vs_naive={n: r.useful_accelerator_hours - naive.useful_accelerator_hours for n, r in reports.items()},
        fragmentation_waste_savings_usd_vs_naive={n: naive.fragmentation_waste_usd - r.fragmentation_waste_usd for n, r in reports.items()},
        best_policy_by_useful_hours=best,
        retrospective_assumptions_used=naive.retrospective_assumptions_used,
        retrospective_assumption_keys=naive.retrospective_assumption_keys,
        input_digest=_digest({"policies": list(PACKING_POLICIES), "topology": topology.to_dict(), "jobs": [j.to_dict() for j in _validate_jobs(jobs)], "assumptions": snapshot}),
        assumptions_snapshot=snapshot,
    )
