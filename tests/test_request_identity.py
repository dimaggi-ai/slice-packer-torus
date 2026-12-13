"""Offline regressions for request identity in the static torus model."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from slicepacker import (
    Domains, Fabric, NoPlacement, Request, SliceRect, Topology, isolation_cost, place_isolated,
)
from slicepacker.cli import main
from slicepacker.ocs import OCSPod
from slicepacker.seam import SeamFabric


def submit(command, demand, **extra):
    raw = json.dumps(dict(pod={"k": 4, "n": 3}, demand=demand, **extra))
    return submit_raw(command, raw)


def submit_raw(command, raw):
    output, errors = io.StringIO(), io.StringIO()
    with patch("sys.stdin", io.StringIO(raw)), redirect_stdout(output), redirect_stderr(errors):
        code = main([command, "-"])
    return code, output.getvalue(), errors.getvalue()


class RequestIdentity(unittest.TestCase):
    def test_existing_slice_survives_collision_then_can_be_released(self):
        for fabric in (Fabric, SeamFabric):
            with self.subTest(fabric=fabric):
                pod = fabric(Topology.cube(4, 3))
                original = pod.place(Request("X", 32))
                with self.assertRaisesRegex(ValueError, "already placed"):
                    pod.place(Request("X", 32))
                self.assertEqual(pod.allocations, {"X": original})
                self.assertEqual(pod.free_chips(), 32)
                self.assertEqual(pod.release("X"), original)
                pod.place(Request("X", 64))
                self.assertEqual(pod.free_chips(), 0)

    def test_wrapped_slice_cannot_be_displaced_even_by_infeasible_demand(self):
        pod = SeamFabric(Topology.cube(4, 1), unhealthy={(1,), (2,)})
        original = pod.place(Request("X", 2))
        self.assertEqual(original.origin, (3,))
        for chips in (1, 5):
            with self.assertRaisesRegex(ValueError, "already placed"):
                pod.place(Request("X", chips))
            self.assertEqual(pod.allocations, {"X": original})
            self.assertEqual(pod.free_chips(), 0)
        pod.release("X")
        self.assertEqual(pod.place(Request("X", 2)), original)

    def test_ocs_sub_and_stitched_slices_share_one_live_namespace(self):
        for before, after in ((32, 32), (32, 64), (64, 32), (64, 64)):
            with self.subTest(before=before, after=after):
                pod = OCSPod(2)
                pod.place("X", before)
                state = (dict(pod.stitched), dict(pod.sub), pod.free_chips())
                with self.assertRaisesRegex(ValueError, "already placed"):
                    pod.place("X", after)
                self.assertEqual((pod.stitched, pod.sub, pod.free_chips()), state)
                pod.release("X")
                pod.place("X", after)
                self.assertEqual(pod.allocated_chips(), after)

    def test_ocs_checks_inputs_before_selecting_a_cube(self):
        pod = OCSPod(2)
        for chips in (32, 64):
            for job_id in ("", " X", True, 1, [], None):
                with self.subTest(chips=chips, job_id=job_id):
                    with self.assertRaisesRegex(ValueError, "job_id"):
                        pod.place(job_id, chips)
        for chips in (True, 0, -1, 32.0, 64.0, "64"):
            with self.subTest(chips=chips):
                with self.assertRaisesRegex(ValueError, "chips"):
                    pod.place("X", chips)
        self.assertEqual(pod.allocated_chips(), 0)
        pod.place("X", 128)
        self.assertEqual(pod.free_chips(), 0)

    def test_priorities_are_integers_in_the_library_and_cli(self):
        for value in (True, False, 1.9, 1.0, "1", None, [], float("inf")):
            request = dict(job_id="X", chips=32, priority=value)
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "priority"):
                    Request(**request)
            for command in ("pack", "isolate"):
                with self.subTest(command=command, value=value):
                    code, output, errors = submit(command, [request])
                    self.assertEqual((code, output), (2, ""))
                    self.assertIn("priority", errors)
        for value in (-1, 0, 1):
            request = dict(job_id="X", chips=32, priority=value)
            self.assertEqual(Request(**request).priority, value)
            self.assertEqual(submit("pack", [request])[0], 0)

    def test_isolation_preserves_owner_and_geometry(self):
        pod = Fabric(Topology.cube(4, 3))
        owners = {}
        first = place_isolated(pod, Request("X", 8, tenant="A"), Domains(0), owners)
        with self.assertRaisesRegex(ValueError, "already placed"):
            place_isolated(pod, Request("X", 8, tenant="B"), Domains(0), owners)
        self.assertEqual(pod.allocations, {"X": first})
        self.assertEqual(owners, {"X": "A"})
        place_isolated(pod, Request("Y", 8, tenant="B"), Domains(0), owners)
        self.assertEqual(owners, {"X": "A", "Y": "B"})

    def test_batch_rejects_collisions_before_reporting_capacity(self):
        for command in ("pack", "isolate"):
            for chips in (32, 65):  # Even if the first request could never fit.
                with self.subTest(command=command, chips=chips):
                    code, output, errors = submit(command, [
                        {"job_id": "X", "chips": chips}, {"job_id": "X", "chips": 32}])
                    self.assertEqual(code, 2)
                    self.assertIn("duplicate job_id", errors)
                    self.assertEqual(output, "")
        code, output, _ = submit("pack", [
            {"job_id": "X", "chips": 32}, {"job_id": "Y", "chips": 32}])
        self.assertEqual(code, 0)
        self.assertIn("64 in 2 slice(s)", output)

    def test_preallocated_job_is_not_replaced(self):
        code, output, errors = submit("pack", [{"job_id": "X", "chips": 32}],
                                      allocations={"X": {"origin": [0, 0, 0],
                                                         "extent": [2, 4, 4]}})
        self.assertEqual(code, 2)
        self.assertIn("already placed", errors)
        self.assertEqual(output, "")

    def test_request_fields_are_not_coerced(self):
        for key, values in (
            ("job_id", ("", " ", " X", 0, None, True)),
            ("chips", (0, -1, "32", 32.5, 32.0, True, None)),
        ):
            for value in values:
                with self.subTest(field=key, value=value):
                    request = {"job_id": "X", "chips": 32, key: value}
                    with self.assertRaisesRegex(ValueError, key):
                        Request(**request)
                    code, output, errors = submit("pack", [request])
                    self.assertEqual(code, 2)
                    self.assertIn(key, errors)
                    self.assertEqual(output, "")

    def test_pending_admission_matches_active_ids_and_requested_rings(self):
        fabric = Fabric(Topology.cube(4, 3))
        active = Request("X", 8)
        fabric.place(active)
        copy = fabric.copy()
        bad_ring = Request("Y", 8, shape=(2, 2, 2), min_torus_dims=1)
        possible = Request("Z", 8)
        self.assertEqual(fabric.unservable([active, bad_ring, possible]), (active, bad_ring))
        self.assertEqual(fabric, copy)
        for admit in (fabric.place, lambda r: place_isolated(fabric, r, Domains(0), {})):
            with self.assertRaises(NoPlacement):
                admit(bad_ring)
        fabric.release("X")
        self.assertEqual(fabric.unservable([active]), ())
        fabric.place(active)

    def test_direct_duplicate_demand_rejected_even_when_first_cannot_fit(self):
        fabric = Fabric(Topology.cube(4, 3))
        duplicate = [Request("X", 65), Request("X", 8)]
        with self.assertRaisesRegex(ValueError, "duplicate job_id"):
            fabric.unservable(duplicate)
        with patch.object(Fabric, "place") as place:
            with self.assertRaisesRegex(ValueError, "duplicate job_id"):
                isolation_cost(fabric.pod, duplicate, Domains(0))
            place.assert_not_called()

    def test_isolate_rejects_preloaded_state_and_recovers(self):
        full = {"origin": [0, 0, 0], "extent": [4, 4, 4]}
        request = [{"job_id": "X", "chips": 32}]
        for state in ({"allocations": {"X": full}}, {"allocations": {"Y": full}},
                      {"unhealthy": [[0, 0, 0]]}):
            with self.subTest(state=state):
                code, output, errors = submit("isolate", request, **state)
                self.assertEqual((code, output), (2, ""))
                self.assertIn("empty", errors)
        code, output, errors = submit("isolate", request, allocations={}, unhealthy=[])
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("32", output)

    def test_duplicate_json_keys_are_never_last_wins(self):
        rect = '{"origin":[0,0,0],"extent":[2,4,4]}'
        for body in ('"allocations":{"X":%s,"X":%s}' % (rect, rect),
                     '"allocations":{"X":%s},"allocations":{}' % rect,
                     '"demand":[{"job_id":"A","job_id":"B","chips":8}]'):
            for command in ("pack", "isolate"):
                with self.subTest(body=body, command=command):
                    code, output, errors = submit_raw(command, '{"pod":{"k":4,"n":3},' + body + '}')
                    self.assertEqual((code, output), (2, ""))
                    self.assertIn("duplicate", errors)

    def test_preloaded_rectangles_are_disjoint_in_bounds_and_integral(self):
        pod = Topology.cube(4, 3)
        a = SliceRect((0, 0, 0), (2, 4, 4))
        b = SliceRect((1, 0, 0), (2, 4, 4))
        with self.assertRaisesRegex(ValueError, "overlap"):
            Fabric(pod, {"A": a, "B": b})
        for bad in ({"allocations": {"A": vars(a), "B": vars(b)}},
                    {"allocations": {"A": {"origin": [0, 0], "extent": [1, 1]}}},
                    {"allocations": {"A": {"origin": [3, 0, 0], "extent": [2, 1, 1]}}},
                    {"allocations": {"A": {"origin": [0, 0, 0], "extent": [1.5, 1, 1]}}},
                    {"allocations": []}, {"unhealthy": [[4, 0, 0]]},
                    {"unhealthy": [[0, 0, 0], [0, False, 0]]}):
            with self.subTest(state=bad):
                code, output, _ = submit("pack", [], **bad)
                self.assertEqual((code, output), (2, ""))
        touching = SliceRect((2, 0, 0), (2, 4, 4))
        full = Fabric(pod, {"A": a, "B": touching})
        self.assertEqual((full.free_chips(), full.allocated_chips()), (0, 64))
        # A chip may fail within a running slice. Its occupancy is still counted once.
        self.assertEqual(full.cordon((0, 0, 0)).copy().free_chips(), 0)
        code, output, _ = submit("pack", [{"job_id": "B", "chips": 32}],
                                 allocations={"A": vars(a)})
        self.assertEqual(code, 0)
        self.assertIn("64 in 2 slice(s)", output)
