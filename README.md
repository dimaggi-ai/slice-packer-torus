# slice-packer-torus

**A pod's free-chip count is not its capacity, and a chip failure does not cost
one chip.**

A job on a torus-connected pod does not need chips. It needs a *rectangle* --- an
axis-aligned sub-grid, because that is the only shape whose diameter, bisection
and collective schedule anyone has computed. That one constraint turns four
ordinary operational questions into different questions than the ones capacity
reports answer:

| The question people ask | The question that decides the outcome |
| --- | --- |
| How many chips are free? | How large a job can still be placed? |
| What does a chip failure cost? | *Where* did the chip fail? |
| Can we recover automatically? | What does waiting for a human cost? |
| Can tenants be isolated? | Which requests make isolation impossible? |

Six geometric models, one measured failure history, a command line, and a
validation registry that prints what it declines to check before it prints
anything it does check.

**There is exactly one measurement in this repository** --- the Titan failure
history the hazard model reads. The geometry has no empirical anchor. See
[What this does not check](#what-this-does-not-check).

## Seven findings

**1. A pod described as a torus hands most jobs a mesh.** A slice inherits a
closed ring in a dimension only if it spans that dimension *completely*. Over
485 slices placed at random on a 16-ary 3-cube, not one received a
three-dimensional torus, and every slice lost at least one ring. The wraparound belongs to the pod; the job gets what is left.

**2. Free chips overstate capacity, and the gap widens as the pod fills.**

```
   occupancy      free  placeable  overstated  trials with a gap
         10%     3,217      2,953          8%           31/60
         40%     2,131      1,696         20%           51/60
         55%     1,547      1,090         30%           55/60
         85%       634        448         29%           41/60
```

**3. One chip failure costs between 6% and 50% of a `16x16x16` slice, depending
on where it was** --- when the slice must stay a rectangle in absolute coordinates.
Getting back to a rectangle then means pulling a face in past the failure. A
corner costs one plane; the centre costs half the slice.

These figures assume a face-pull-only shrink with no seam crossing (ASSUMPTIONS
A2, DECISIONS D2). They are a property of that rule, not of torus hardware. A
slice that spans a whole ring, like the `16x16x16` below, can instead drop the
failed plane and re-form through the wraparound: it loses 256 chips at any
location, at the cost of that axis's ring. A slice that does not own a whole
ring has no seam to cross, and the figures stand for it. See
`docs/ocs-cubes.md` (section 2) and `src/slicepacker/seam.py`.

```
  where     coordinate      chips lost    share
  corner    (0, 0, 0)              256     6.2%
  face      (0, 8, 8)              256     6.2%
  interior  (4, 8, 8)            1,280    31.2%
  centre    (8, 8, 8)            2,048    50.0%
```

Under the face-pull rule, the worst case is **half the slice when a non-unit
axis has even extent**.
Odd-only shapes can lose more: a central failure in `3x3x3` loses 18 of 27 chips.
The best case is `chips / longest axis` --- which means the compact
shape that wins on diameter is the one with the *highest* typical failure cost.
At 4,096 chips in a 64-ary pod, the compact `16x16x16` loses 256 chips to its
cheapest failure and the flat `1x64x64` loses 64.

**4. The option that keeps your checkpoint is the one that runs out first.**
Shrinking in place is cheap in hardware and breaks the rank grid, so the
checkpoint no longer restores. Moving at the same shape keeps the checkpoint and
costs other tenants their chips. Of 120 simulated failures a shrink existed in
all 120 and a same-shape move in only 97.

**5. Isolation has a price, and one request it cannot fill at any price.**
Dedicating a rack per tenant admitted 40,000 chips where an open pod took
75,392. And a job that wants a closed ring must span the axis, which means
touching every rack in it --- so "give me a torus" and "keep me off other
tenants' hardware" are contradictory, not merely competing.

**6. The approval queue becomes the outage exactly when the pod is busiest.**
Confining autonomous action to the failing job means anything that evicts a
neighbour needs a person. Share of failures that reach that boundary:

```
  occupancy   25%: 0/40    50%: 0/40    75%: 5/40    95%: 38/40
```

`cost_of_waiting` prints what the L1 action gives up against the best action
available, and returns `None` --- never zero --- when there is no autonomous
action at all.

**7. On the one measured fleet, hazard-ranked *placement* pays and hazard-ranked
*eviction* does not.** New in 1.1: `hazard` reads the public Titan GPU lifetime
dataset --- 30,207 GPUs, 100,889 GPU-years (Ostrouchov et al., SC '20), fetched
and SHA-pinned by `make data`. Deaths per GPU-year climb 0.0009 → 0.0082 →
0.119 → 0.134 across the old batch's first four years (no infant mortality ---
the first year is the safest), and order 0.034 → 0.071 → 0.115 by cage, bottom
of the cooling path to top. Rank held-out chips by cohort hazard learned on the
other half of the fleet and the top 30% hold 55% of the deaths (lift 1.84×).
But price a preemptive drain against an unplanned reconstitution and even the
worst cohort rides unless the drain costs under ~3% of the rebuild: the
break-even hazard at a 90-day window and a 4:1 cost ratio is 1.17/GPU-year,
nearly nine times anything the fleet ever measured. Titan's operators reached the same
verdict in production: they re-cut the job mix onto reliable nodes; they did
not evict ahead of failure. The rates are Titan's own and do not transfer
(ASSUMPTIONS A12); the shape --- cohort beats fleet-uniform --- is the claim.

## Quickstart

```bash
make venv
make smoke-test          # tests, registry and examples, under a minute
```

```bash
slicepacker example                          # the reference scenario end to end
slicepacker shapes 4096 -k 64 -n 3           # legal shapes, and which objective picks which
slicepacker cordon --shape 16,16,16          # what one chip costs, best to worst
slicepacker pack examples/pod-fragmented.json
slicepacker isolate examples/tenants-contradictory.json
slicepacker reconstitute examples/failure-no-room.json pretrain-7 4,8,8
```

Exit codes are part of the interface: `0` answered, `1` **refused**, `2` the
input could not be read. A refusal is a correct answer, and a scheduler that
treats it as an error papers over the conditions this tool exists to surface.

**SIMULATED · pod requests (2026-12-13).** Use one case-sensitive
string `job_id` per job and a positive integer `chips` count. Optional
`priority` metadata accepts signed integers and defaults to zero. Placement
follows arrival order. The CLI rejects blank or whitespace-padded IDs,
repeated demand IDs and invalid chip counts or priorities with exit 2.
In Python, `Fabric.place`, `SeamFabric.place`, `place_isolated` and
`OCSPod.place` raise `ValueError` on a repeated active ID, preserving
the existing allocation. Release the old slice before reusing its ID.
`Fabric.unservable` includes requests whose IDs are
already active. Both it and `isolation_cost` reject duplicate pending IDs.

Scenario JSON requires unique object keys. Preloaded slices must fit the
pod and cannot overlap other slices. A failed chip can lie inside a running
slice. The `isolate` CLI compares two empty, healthy pods and returns exit 2
for nonempty `allocations` or `unhealthy` inputs. For a populated pod use
`place_isolated` with its fabric and owner map. The geometry model reports
placeable rectangles without verifying scale-out or checkpoint throughput.

Run the identity and recovery checks offline from the repository root
with `PYTHONPATH=src python3 -m unittest discover -s tests -p test_request_identity.py -v`.

## The models

| Module | What it decides |
| --- | --- |
| `torus` | k-ary n-cube diameter and bisection; whether a slice inherits a ring |
| `packing` | placement, fragmentation, the largest job still placeable |
| `cordon` | what it costs to get back to a rectangle after a chip dies |
| `embed` | shrink versus move, and the drain a move requires |
| `tenant` | blast-domain isolation, its price, and its contradictions |
| `reconstitute` | what a control plane may do alone, and what waiting costs |
| `hazard` | when a chip earns eviction before it fails, measured on the Titan fleet |

`docs/the-models.md` explains each in prose. `docs/integration.md` covers
wiring it to a scheduler.

## What this does not check

The validation registry prints sixteen declined items above its results on
every run. The first two matter most:

> No measured **packing**. Every geometry number here is a model output:
> nothing has been compared against a real torus pod or a real scheduler. The
> one measured thing is the **failure history** the hazard module reads, and
> it anchors failure rates only --- not one packing figure.

> The calibrated points pin textbook **closed forms**, which are identities
> about an idealised k-ary n-cube. Agreeing with them shows this code implements
> the model correctly. It is not evidence that the model describes any machine.
> The Titan points are the only cells anchored to a measured fleet --- and they
> anchor the *failure process*, not one packing figure.

Also declined: link failures, routing, time, correlated failure, non-rectangular
allocation, the reshard cost model, the L0/L1 boundary itself, first-fit
placement, what a rack is, the cost of refusing seam-straddling slices, the
paper's filtered device-level counts (the summary file cannot express them),
any transfer of Titan's rates to another machine, and repeated-play eviction.

The mutation tests in `tests/test_mutations.py` delete machinery on purpose and
assert the exact set of registry points that turns red. Nineteen mutations, a
green unmutated control so no red set can be an artefact, and two tests that
apply a real change and assert the registry does **not** notice --- because on
the geometry side it genuinely cannot. One Titan mutation earned its point a
sharper assertion: dropping the exposure clamp preserved every ordering and
first went red only once the mid-life magnitude was pinned. Every asserted red set was measured. Predicting them first was
wrong nine times out of seventeen, and two of those surprises were points that
had been passing on machinery that was no longer there.

## Reproducing

```bash
make data          # fetch + SHA-verify the Titan dataset (once; ~4 MB)
make test          # static, identity, mutation and OCS suites (each mutation reruns the registry)
make validate      # 29 registry points and 16 declined items, then the OCS registry (18 points, 13 declined)
make examples      # 24 examples, each pinned to its exit code
make experiments   # the three figures quoted above; each exits 1 if it stops holding
```

## Optical cube stitching (unreleased)

Everything above assumes one static torus. `ocs` models the other design: a
pod of 4x4x4 cubes joined by optical circuit switches, as in TPU v4 (Jouppi et
al., ISCA 2023) and GKE dynamic slicing. It is compared with the static torus
on matched pods, arrivals, failures and seeds. `docs/ocs-cubes.md` has the
model, every table and its limits.

- **For cube-aligned jobs the free-chip gap goes to zero** when any cube shape
  is allowed (static: 8--32%; 7--28% if the static torus may place across its
  seam), and every stitched slice gets a ring on all three axes (static: none
  of 372 placed slices). The zero is true by construction: any free cube count
  can be stitched, so it measures the rule, not an advantage found by search.
  Each fabric fills toward the same target and the reached occupancy is
  reported beside it; at 70--85% the OCS pods are 2--6 points fuller.
- **It comes back** with a shape menu (2--10% at 4 cubes per axis), with
  sub-cube jobs (up to 5.4%), and with port limits (52.8% at 32 ports). Sizes
  that are not whole cubes are refused: from a 96--640-chip workload the capped
  pod admitted nothing.
- **A spare cube makes one chip failure cost the job nothing anywhere**, on
  more hardware: a 65th cube and 136 rather than 128 ports per switch, with no
  static spare modelled. Static loses 256--2,048 chips if its slab may not cross
  the seam of a ring (assumption A2, as above), 256 everywhere if it may. The
  cost moves to the pod: one cube per failure, and borrowing a spare failed for
  10 of 40 failures at 95% occupancy.
- **Without a spare, cubes beat only the no-seam torus** (worst case 1,024
  against 2,048). With seam-crossing on both, both lose 256 everywhere.

Google's "up to 5x faster" start and "up to 4.5x faster" recovery are vendor
claims, not inputs; this model has no time and cannot check them. The OCS
registry is separate, so the 29 points above and their output are unchanged.

```bash
PYTHONPATH=src:validation python validation/validate_ocs.py    # 18 points, 13 declined items
PYTHONPATH=src:validation python -m pytest tests/test_ocs.py tests/test_ocs_assurance.py   # 53 tests and 12 mutations
PYTHONPATH=src python experiments/ocs/compare.py               # every table; exits 1 if a headline fails
```

`make validate` and CI run the OCS registry; `make test` collects `tests/test_ocs.py`;
`make ocs-smoke` (and CI) run the comparison with reduced trials (~45 s);
`make experiments-ocs` runs the full comparison (~4 min), which CI does not.

## Reading order

- `DECISIONS.md` --- sixteen choices, what each bought and cost. Six were
  forced by defects found while building this, and say so.
- `ASSUMPTIONS.md` --- twelve things taken as given.
- `SOURCES.md` --- three, and what they are and are not.
- `STATUS.md` --- what works, what is missing, what would change the answers.

## Series

Part of a program on the usable capacity of large accelerator fleets:
[dimaggi-ai.github.io/research](https://dimaggi-ai.github.io/research).

## Licence

MIT. Copyright (c) 2026 Margaret Nanyonga.
