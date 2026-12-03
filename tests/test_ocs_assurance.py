"""Regressions for the assurance findings on the OCS mode (2026-11-09, A1-A8).

Each test here was written and run *before* its fix, and failed; the failing
run is kept with the build evidence. A1 is the static baseline: a torus that
may re-form a slab across its seam. A3 and A4 are the reserve-policy spare
pool. A8 is the OCS port check.
"""

from __future__ import annotations

import pytest

from slicepacker.cordon import cheapest_shrink
from slicepacker.ocs import (GKE_SUBCUBE_SHAPES, OCSConfig, OCSPod, SubSlice,
                             StitchedSlice, stitch_circuits)
from slicepacker.packing import Fabric, NoPlacement, Request
from slicepacker.torus import SliceRect, Topology


# -- A3: reserved spares are held per domain ------------------------------------


def test_reserve_holds_spares_in_every_domain():
    """64 ports serve 32 cubes, so 64 cubes make two domains. Two spares each."""
    pod = OCSPod(64, OCSConfig(ocs_ports=64), spares=2, spare_policy="reserve")
    assert len(pod.domains()) == 2
    for members in pod.domains():
        assert sum(c in pod.spare_pool for c in members) == 2
    # a slice in the first domain finds a spare in its own domain
    s = pod.place("a", 64 * 8)
    assert {pod.domain(c) for c in s.cubes} == {0}
    assert pod.recover("a", s.cubes[0], (0, 0, 0)).can_swap


def test_reserve_feasibility_matches_what_is_held_back():
    pod = OCSPod(64, OCSConfig(ocs_ports=64, max_cubes_per_axis=None),
                 spares=2, spare_policy="reserve")
    # 30 of each domain's 32 cubes are placeable, in either domain
    assert pod.shape_feasible(30 * 64)
    assert not pod.shape_feasible(31 * 64)
    pod.place("a", 30 * 64)
    pod.place("b", 30 * 64)


def test_reserve_rejects_more_spares_than_a_domain_holds():
    with pytest.raises(ValueError):
        OCSPod(64, OCSConfig(ocs_ports=64), spares=32, spare_policy="reserve")


# -- A4: copy() keeps a used-up spare pool used up ------------------------------


def test_copy_after_the_spares_are_used_has_no_spares():
    pod = OCSPod(64, spares=1, spare_policy="reserve")
    s = pod.place("a", 1024)
    pod.apply_swap("a", s.cubes[0], (0, 0, 0))
    assert pod.spare_pool == []
    twin = pod.copy()
    assert twin.spare_pool == []
    assert twin.recover("a", twin.stitched["a"].cubes[1], (0, 0, 0)).can_swap is False


def test_copy_keeps_a_partly_used_pool():
    pod = OCSPod(64, spares=2, spare_policy="reserve")
    s = pod.place("a", 1024)
    pod.apply_swap("a", s.cubes[0], (0, 0, 0))
    assert pod.copy().spare_pool == pod.spare_pool == [63]


# -- A8: the port check looks at the face positions actually used --------------


def _looped_sub(pod: OCSPod, job: str, cube: int, origin, extent) -> SubSlice:
    rect = SliceRect(origin, extent)
    circuits = frozenset((axis, cube, cube) for axis, (e, g)
                         in enumerate(zip(extent, pod.config.geometry)) if e == g)
    s = SubSlice(job, cube, rect, circuits, pod.config.geometry)
    pod.sub[job] = s
    return s


def test_sub_slices_looping_disjoint_face_positions_pass():
    pod = OCSPod(4, OCSConfig(subcube_rings=True))
    _looped_sub(pod, "a", 0, (0, 0, 0), (2, 2, 4))
    _looped_sub(pod, "b", 0, (2, 0, 0), (2, 2, 4))
    pod.port_usage()  # disjoint positions on the axis-2 face: legal


def test_two_loops_on_the_same_face_position_are_caught():
    """Overlapping sub-slices are illegal anyway; the port check must still see
    the shared position rather than waive every self-loop on a shared cube."""
    pod = OCSPod(4, OCSConfig(subcube_rings=True))
    _looped_sub(pod, "a", 0, (0, 0, 0), (2, 2, 4))
    _looped_sub(pod, "b", 0, (1, 0, 0), (2, 2, 4))
    with pytest.raises(ValueError):
        pod.port_usage()


def test_a_stitched_loop_on_a_shared_cube_is_caught():
    """A one-cube stitched slice with closed rings loops its cube on every
    axis, using every face position. A sub-slice looping the same cube collides."""
    pod = OCSPod(4, OCSConfig(subcube_rings=True))
    _looped_sub(pod, "a", 0, (0, 0, 0), (2, 2, 4))
    pod.stitched["b"] = StitchedSlice("b", (1, 1, 1), (0,),
                                      stitch_circuits((1, 1, 1), (0,), close_rings=True),
                                      pod.config.geometry)
    with pytest.raises(ValueError):
        pod.port_usage()


def test_sub_slice_loops_count_only_their_positions():
    pod = OCSPod(4, OCSConfig(subcube_rings=True))
    _looped_sub(pod, "a", 0, (0, 0, 0), (2, 2, 4))
    usage = pod.port_usage()
    # four face positions on axis 2 (2x2 cross-section), two ports each
    assert sum(usage.values()) == 4 * 2
    assert {k[1] for k in usage} == {2}


# -- A1: a torus that may re-form its slab across the seam ---------------------


LOCATIONS = ((0, 0, 0), (0, 0, 8), (0, 8, 8), (4, 8, 8), (8, 8, 8))


def test_seam_crossing_shrink_loses_one_plane_anywhere():
    from slicepacker.seam import cheapest_shrink_across_seam

    rect = SliceRect((0, 0, 0), (16, 16, 16))
    for coord in LOCATIONS:
        best = cheapest_shrink_across_seam(rect, coord, (True, True, True))
        assert best.chips_lost == 256
        assert best.wraps_after.count(False) == 1


def test_seam_crossing_needs_a_ring():
    from slicepacker.seam import cheapest_shrink_across_seam

    rect = SliceRect((0, 0, 0), (16, 16, 16))
    for coord in LOCATIONS:
        best = cheapest_shrink_across_seam(rect, coord, (False, False, False))
        assert best.chips_lost == cheapest_shrink(rect, coord).chips_lost
        assert best.kind == "face"


def test_seam_crossing_prefers_the_face_on_a_tie():
    from slicepacker.seam import cheapest_shrink_across_seam

    best = cheapest_shrink_across_seam(SliceRect((0, 0, 0), (16, 16, 16)),
                                       (0, 0, 0), (True, True, True))
    assert best.kind == "face" and best.chips_lost == 256


def test_ocs_recovery_with_seam_crossing_matches_the_torus():
    pod = OCSPod(64)
    s = pod.place("all", 4096)
    rec = pod.recover("all", s.cube_at((2, 2, 2)), (0, 0, 0), seam_crossing=True)
    assert rec.best_without_spare() == ("cordon", 256)
    assert rec.cordon_wraps.count(False) == 1
    # and the default is unchanged
    assert pod.recover("all", s.cube_at((2, 2, 2)), (0, 0, 0)).best_without_spare() \
        == ("restitch", 1024)


def test_seam_fabric_places_across_the_seam():
    from slicepacker.seam import SeamFabric

    pod = Topology.cube(4, 1)
    fab = SeamFabric(pod)
    fab.place(Request(job_id="a", chips=2))      # chips 0 and 1
    fab.place(Request(job_id="b", chips=1))      # chip 2
    fab.release("a")
    # free: 0, 1 and 3 --- three in a row only across the seam (3, 0, 1)
    assert Fabric(pod, dict(fab.allocations)).largest_placeable() == 2
    assert fab.largest_placeable() == 3
    assert fab.free_chips() == 3
    r = fab.place(Request(job_id="d", chips=3))
    assert r.origin == (3,) and fab.free_chips() == 0


def test_seam_fabric_matches_fabric_when_nothing_wraps():
    from slicepacker.seam import SeamFabric

    mesh = Topology((4, 4), (False, False))
    a, b = Fabric(mesh), SeamFabric(mesh)
    for i, chips in enumerate((4, 2, 6, 1)):
        ra = a.place(Request(job_id=f"j{i}", chips=chips))
        rb = b.place(Request(job_id=f"j{i}", chips=chips))
        assert ra == rb
    assert a.largest_placeable() == b.largest_placeable()
    assert a.free_chips() == b.free_chips()


def _brute_largest(fab) -> int:
    """Every shape, every origin, the slow modular test: the reference."""
    from slicepacker.packing import _shapes_by_volume
    for shape, volume in _shapes_by_volume(tuple(fab.pod.extents)):
        if volume > fab.free_chips():
            continue
        if any(fab.is_free(r) for r in fab.positions(shape)):
            return volume
    return 0


@pytest.mark.parametrize("extents,wrap", [
    ((4, 4, 4), (True, True, True)),
    ((4, 3, 5), (True, False, True)),
    ((5, 4), (False, True)),
    ((6,), (True,)),
])
def test_seam_fabric_bitmasks_match_the_brute_force(extents, wrap):
    import random
    from slicepacker.seam import SeamFabric

    r = random.Random(f"seam:{extents}")
    for trial in range(15):
        fab = SeamFabric(Topology(extents, wrap))
        for i in range(r.randint(1, 12)):
            try:
                fab.place(Request(job_id=f"j{i}", chips=r.choice([1, 2, 3, 4, 6, 8])))
            except Exception:
                pass
        for j in [k for k in fab.allocations if r.random() < 0.3]:
            fab.release(j)
        if r.random() < 0.5:
            fab.unhealthy.add(tuple(r.randrange(e) for e in extents))
        # every placement is legal and disjoint
        cells = [c for rect in fab.allocations.values() for c in
                 (tuple(x % e for x, e in zip(cc, extents)) for cc in rect.coords())]
        assert len(cells) == len(set(cells))
        assert fab.largest_placeable() == _brute_largest(fab)
        # and first-fit agrees with the slow scan
        for shape in ((2,) + (1,) * (len(extents) - 1), (1,) * len(extents)):
            slow = next((rr.origin for rr in fab.positions(shape) if fab.is_free(rr)), None)
            assert fab._first_origin(shape) == slow


# -- CTO review of PR #1 (2026-11-10): reserve spares stay in their domain ------


def test_reserve_swap_takes_the_spare_of_the_failed_cubes_domain():
    """Two domains of 32 cubes, two spares each. Fill domain 0, so the next job
    lands in domain 1, then fail one of its cubes. The swap must take domain
    1's spare (62), not domain 0's (30), which no circuit can reach."""
    pod = OCSPod(64, OCSConfig(ocs_ports=64), spares=2, spare_policy="reserve")
    assert pod.spare_pool == [30, 31, 62, 63]
    for name, chips in (("a", 1024), ("b", 512), ("c", 256), ("d", 128)):
        assert {pod.domain(c) for c in pod.place(name, chips).cubes} == {0}
    victim = pod.place("v", 512)
    assert {pod.domain(c) for c in victim.cubes} == {1}
    failed = victim.cubes[0]
    assert pod.swap_target("v", failed) == 62
    assert pod.recover("v", failed, (0, 0, 0)).swap_cube == 62
    swapped = pod.apply_swap("v", failed, (0, 0, 0))
    assert {pod.domain(c) for c in swapped.cubes} == {1}
    assert pod.spare_pool == [30, 31, 63]
    pod.port_usage()  # raises if any circuit crosses a domain


def test_reserve_swap_is_refused_when_only_another_domain_has_a_spare():
    pod = OCSPod(64, OCSConfig(ocs_ports=64), spares=1, spare_policy="reserve")
    assert pod.spare_pool == [31, 63]
    first = pod.place("a", 512)
    assert {pod.domain(c) for c in first.cubes} == {0}
    pod.apply_swap("a", first.cubes[0], (0, 0, 0))
    assert pod.spare_pool == [63]
    # domain 0 has used its spare; domain 1's spare is out of reach
    rec = pod.recover("a", pod.stitched["a"].cubes[1], (0, 0, 0))
    assert rec.swap_cube is None and not rec.can_swap
    with pytest.raises(NoPlacement):
        pod.apply_swap("a", pod.stitched["a"].cubes[1], (0, 0, 0))


# -- CTO review: the shape cap is clamped to the domain size ---------------------


def test_cube_shapes_never_exceed_the_limit_passed_in():
    """No caller inside the model passes more cubes than ``limit``, so the
    clamp changes nothing there. Called directly, ``limit`` still bounds every
    axis: 4 cubes in a 2-cube limit have (1, 2, 2) and not (1, 1, 4)."""
    pod = OCSPod(64, OCSConfig(max_cubes_per_axis=4))
    shapes = pod.cube_shapes(4, 2)
    assert shapes and all(max(s) <= 2 for s in shapes)
    assert pod.cube_shapes(3, 2) == ()


# -- CTO review: a sub-cube slice has no failure path, and says so ---------------


def test_recover_refuses_a_sub_cube_job_by_name():
    pod = OCSPod(4)
    small = pod.place("small", 32)
    with pytest.raises(ValueError, match="sub-cube slice"):
        pod.recover("small", small.cube, (0, 0, 0))


def test_apply_swap_refuses_a_sub_cube_job_and_changes_nothing():
    pod = OCSPod(4)
    small = pod.place("small", 32)
    with pytest.raises(ValueError, match="sub-cube slice"):
        pod.apply_swap("small", small.cube, (0, 0, 0))
    assert pod.unhealthy == {} and pod.sub["small"] == small


def test_recover_on_an_unknown_job_is_still_a_key_error():
    with pytest.raises(KeyError):
        OCSPod(4).recover("nobody", 0, (0, 0, 0))


# -- Verifier mutation survivors (compute-assurance-tasks#114, 2026-11-17) -------
# Each test below pins behaviour that a one-line mutant of ocs.py changed without
# any test failing.


def test_allocated_chips_adds_stitched_and_sub_cube_chips():
    pod = OCSPod(64)
    pod.place("big", 64)
    pod.place("s1", 8)
    pod.place("s2", 8)
    assert "big" in pod.stitched and set(pod.sub) == {"s1", "s2"}
    assert pod.allocated_chips() == 80


def test_unhealthy_chips_counts_each_failed_chip_once():
    pod = OCSPod(64)
    assert pod.unhealthy_chips() == 0
    pod.fail(0, (0, 0, 0))
    pod.fail(0, (1, 0, 0))
    pod.fail(5, (0, 0, 0))
    assert pod.unhealthy_chips() == 3
    pod.fail(5, (0, 0, 0))
    assert pod.unhealthy_chips() == 3


def test_restitch_loss_for_1_2_8_and_64_cubes():
    """One cube has nothing to re-stitch to; 2 drop to 1; 8 drop to 6, since 7
    cubes have no shape under the default cap; 64 drop to 48."""
    for cubes, lost in ((1, 64), (2, 64), (8, 128), (64, 1024)):
        pod = OCSPod(64)
        s = pod.place("j", cubes * 64)
        assert len(s.cubes) == cubes
        assert pod.recover("j", s.cubes[0], (0, 0, 0)).restitch_chips_lost == lost


def test_releasing_one_sub_slice_keeps_the_other():
    pod = OCSPod(64)
    a = pod.place("a", 8)
    b = pod.place("b", 8)
    assert a.cube == b.cube
    free = pod.free_chips()
    pod.release("a")
    assert "a" not in pod.sub and pod.sub["b"] == b
    assert pod.free_chips() == free + 8
    assert a.cube in pod.partial_cubes()


def test_releasing_the_last_sub_slice_frees_the_whole_cube():
    pod = OCSPod(1)
    pod.place("a", 8)
    pod.place("b", 8)
    with pytest.raises(NoPlacement):
        pod.place("whole", 64)
    pod.release("a")
    pod.release("b")
    assert pod.partial_cubes() == set() and pod.is_whole_free(0)
    assert pod.place("whole", 64).cubes == (0,)


def test_releasing_a_sub_slice_twice_is_a_key_error():
    pod = OCSPod(64)
    pod.place("a", 8)
    pod.place("b", 8)
    for job in ("a", "b"):
        pod.release(job)
        with pytest.raises(KeyError):
            pod.release(job)


def test_cube_shapes_at_limits_zero_and_one():
    pod = OCSPod(64)
    assert pod.cube_shapes(1, 0) == ()
    assert pod.cube_shapes(1, 1) == ((1, 1, 1),)


def test_a_one_cube_pod_places_a_whole_cube_slice():
    pod = OCSPod(1)
    s = pod.place("x", 64)
    assert isinstance(s, StitchedSlice) and s.cubes == (0,)


def test_default_sub_cube_shapes_are_the_documented_four():
    assert GKE_SUBCUBE_SHAPES == ((2, 2, 1), (2, 2, 2), (2, 2, 4), (2, 4, 4))
    assert OCSConfig().subcube_shapes == GKE_SUBCUBE_SHAPES


def test_sub_cube_candidates_are_the_allowed_axis_orders():
    expected = {
        4: [(1, 2, 2), (2, 1, 2), (2, 2, 1)],
        8: [(2, 2, 2)],
        16: [(2, 2, 4), (2, 4, 2), (4, 2, 2)],
        32: [(2, 4, 4), (4, 2, 4), (4, 4, 2)],
    }
    for chips, orders in expected.items():
        pod = OCSPod(64)
        assert pod.subcube_candidates(chips) == orders
        s = pod.place("z", chips)
        assert isinstance(s, SubSlice) and s.rect.extent == orders[0]


# Task114 behavior contracts from CTO review7224879862; allocator unchanged.
def test_survivor_stitched_shape_refusal_preserves_state():
    pod = OCSPod(8, OCSConfig(max_cubes_per_axis=4))
    with pytest.raises(NoPlacement):
        pod.place("bad", 5 * 64)
    assert pod.allocated_chips() == 0
    assert pod.place("good", 64).chips == 64


def test_survivor_subcube_no_room_refuses_and_recovers():
    pod = OCSPod(1)
    pod.place("whole", 64)
    with pytest.raises(NoPlacement):
        pod.place("sub", 32)
    assert pod.allocated_chips() == 64
    pod.release("whole")
    assert pod.place("sub", 32).chips == 32


def test_survivor_cube_fabric_respects_host_and_failed_chips():
    pod = OCSPod(2)
    pod.place("a", 32)
    pod.place("b", 16)
    assert pod.place("c", 32).cube == 1
    failed = OCSPod(1)
    failed.place("a", 32)
    failed.fail(0, (2, 0, 0))
    with pytest.raises(NoPlacement):
        failed.place("b", 32)
    assert failed.allocated_chips() == 32


def test_survivor_subcube_hosts_use_fullest_after_release():
    for release in (False, True):
        pod = OCSPod(3)
        pod.place("a", 32)
        pod.place("b", 16)
        pod.place("c", 32)
        if release:
            pod.release("a")
        assert pod.place("d", 16).cube == (1 if release else 0)


def test_survivor_largest_placeable_checks_all_sizes():
    assert OCSPod(7, OCSConfig(max_cubes_per_axis=4)).largest_placeable() == 384
    pod = OCSPod(1)
    pod.place("a", 32)
    assert pod.largest_placeable() == 32


def test_survivor_no_spare_strands_no_chips_on_swap():
    pod = OCSPod(1)
    pod.place("a", 64)
    outcome = pod.recover("a", 0, (0, 0, 0))
    assert not outcome.can_swap
    assert outcome.stranded_on_swap == 0


def test_survivor_cube_coordinates_and_face_indices():
    from slicepacker.ocs import _face_positions
    pod = OCSPod(64)
    placed = pod.place("a", 4096)
    cube = placed.cube_at((2, 2, 2))
    assert placed.position(placed.cubes.index(cube)) == (2, 2, 2)
    assert pod.recover("a", cube, (0, 0, 0)).cordon_chips_lost == 2048
    assert _face_positions(SliceRect((2, 2, 0), (2, 2, 4)), 2, (4, 4, 4)) == [10, 11, 14, 15]


# Additional contract probes from independent review; not original mutant IDs.
def test_failed_chip_in_nonzero_cube_refuses_subslice_and_recovers():
    pod = OCSPod(2)
    pod.place("whole", 64)
    partial = pod.place("partial", 32)
    assert partial.cube == 1
    healthy = pod.copy()
    assert healthy.place("healthy", 32).cube == partial.cube

    pod.fail(partial.cube, (2, 0, 0))
    before = dict(pod.sub)
    with pytest.raises(NoPlacement):
        pod.place("refused", 32)
    assert pod.sub == before

    pod.release("whole")
    recovered = pod.place("recovered", 32)
    assert recovered.cube == 0
    assert recovered.chips == 32


def test_stitched_cube_coordinates_invert_documented_row_major_order():
    stitched = OCSPod(64).place("whole", 4096)
    # Pin order independently: consistently reversed encoding/decoding is not row-major.
    assert stitched.position(1) == (0, 0, 1)
    assert stitched.cube_at((0, 0, 1)) == stitched.cubes[1]
    assert stitched.position(4) == (0, 1, 0)
    assert stitched.cube_at((0, 1, 0)) == stitched.cubes[4]
    # Check every coordinate, including asymmetric (1, 2, 3); no host-ID tie rule.
    for index, cube in enumerate(stitched.cubes):
        pos = stitched.position(index)
        assert stitched.cube_at(pos) == cube


def test_uncapped_five_cubes_are_valid_with_capped_refusal_control():
    uncapped = OCSPod(8, OCSConfig(max_cubes_per_axis=None))
    stitched = uncapped.place("five", 320)
    assert stitched.chips == 320
    assert len(set(stitched.cubes)) == 5
    assert len({uncapped.domain(c) for c in stitched.cubes}) == 1

    capped = OCSPod(8)
    with pytest.raises(NoPlacement):
        capped.place("five", 320)
    assert not capped.stitched
    assert capped.place("four", 256).chips == 256


def test_equal_occupancy_uses_existing_partial_without_host_id_tie_rule():
    pod = OCSPod(3)
    for job, size in (("a", 32), ("b", 16), ("c", 32), ("d", 16)):
        pod.place(job, size)
    pod.release("a")
    existing = pod.partial_cubes()
    assert len(existing) == 2
    assert {sum(s.chips for s in pod.sub.values() if s.cube == c)
            for c in existing} == {32}
    fresh = {c for c in range(pod.n_cubes) if pod.is_whole_free(c)}
    assert len(fresh) == 1
    assert pod.place("equal", 16).cube in existing
    # Fullest-first does not specify which equal-occupancy cube wins.
    assert all(pod.is_whole_free(c) for c in fresh)
