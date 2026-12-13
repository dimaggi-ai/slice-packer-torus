"""Offline regressions for request identity in the static torus model."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from slicepacker import Domains, Fabric, Request, Topology, place_isolated
from slicepacker.cli import main


def submit(command, demand, **extra):
    raw = json.dumps(dict(pod={"k": 4, "n": 3}, demand=demand, **extra))
    output, errors = io.StringIO(), io.StringIO()
    with patch("sys.stdin", io.StringIO(raw)), redirect_stdout(output), redirect_stderr(errors):
        code = main([command, "-"])
    return code, output.getvalue(), errors.getvalue()


class RequestIdentity(unittest.TestCase):
    def test_existing_slice_survives_collision_then_can_be_released(self):
        pod = Fabric(Topology.cube(4, 3))
        original = pod.place(Request("X", 32))
        with self.assertRaisesRegex(ValueError, "already placed"):
            pod.place(Request("X", 32))
        self.assertEqual(pod.allocations, {"X": original})
        self.assertEqual(pod.free_chips(), 32)
        self.assertEqual(pod.release("X"), original)
        pod.place(Request("X", 64))
        self.assertEqual(pod.free_chips(), 0)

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
