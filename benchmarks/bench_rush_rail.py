"""Macro benchmark: a keyed cafe queue drained two ways at a steady depth (#93 §1).

A certified `InputArc.key` is served from a `(key, seq)` min-heap on the place, and that heap
deletes lazily: an entry goes stale when its token leaves, and is dropped only when it reaches
the top during a keyed read. When the same place is also drained FIFO, the stale entries sit
deep in the heap, below anything the keyed reads reach. Before #93 §1 nothing compacted the
heap, so it grew for as long as the run lasted. In this workload about 40% of the FIFO
consumer's tickets left a stale entry behind, each keeping its key object alive. Now each
deposit compacts the heap if it holds more than `2 * live + 64` entries.

The workload is the 🏃 rush rail (`build_cafe(rush_rail=True)`, see
`cafe/stations/rush_rail.py`). The rail opens with `DEPTH` tickets, and then `N` customers
arrive one per logical tick. Each arrival rings a bell that exactly one person answers, so the
rail stays at `DEPTH` for the whole run. Two arms:

- `runner`: the keyed triage barista and a FIFO expo runner share the rail, about half each.
  This is the shape the fix is for.
- `triage-only`: the triage barista alone. Every ticket leaves from the top of the heap, so
  nothing goes stale. This is the control.

Columns:

- `µs/order`: engine CPU per order, driven on the logical clock with inline actions
  (`PetriNet.drive_to_quiescence(inline_actions=True)`).
- `heap`: entries in the rail's key-index heap after the run. The rail holds `DEPTH` tickets,
  so anything above that is stale.
- `heap KiB`: approximate memory held by those entries: each `(key, seq)` tuple, its key tuple
  and the key's `created_at` float. A stale entry is often the only thing keeping its key
  alive, so this memory is not shared with anything else. The table leaves out the heap
  list's own pointer array.

What to read: before the fix, `heap` grows linearly with `N` in the `runner` arm. After it,
the column stays flat near `DEPTH`, and both arms look alike. The `µs/order` column barely
moves either way. One heap push costs `log` of the heap size, which is small next to the rest
of a firing, so the win is memory and not speed. To compare against a checkout without the
fix, run this script against that checkout's `src/` (see `CPNX_SRC` below).

    python benchmarks/bench_rush_rail.py
    python benchmarks/bench_rush_rail.py 10000 40000   # choose the arrival counts
    CPNX_SRC=/path/to/other/checkout/src python benchmarks/bench_rush_rail.py
"""

import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.environ.get("CPNX_SRC", str(_HERE.parent / "src")))
sys.path.insert(0, str(_HERE))

from cafe import build_cafe  # noqa: E402
from cafe.support import DOSE_TARGET_G  # noqa: E402

from cpnx import Token  # noqa: E402

#: Fixed seed. The triage barista and the runner share the default `priority`, so the
#: engine's seeded tie-break decides who answers each bell. Unseeded, the split (and with it
#: the stale-entry count) would wander run to run.
NET_SEED = 20261215

#: Tickets on the rail for the whole run.
DEPTH = 100

#: Arrival counts. Each is a full run. At about 345 µs per order, the largest takes about 55 s
#: per arm, and the whole table about 2.5 minutes.
ARRIVALS = (10_000, 40_000, 160_000)

ARMS = {"runner": True, "triage-only": False}


def _payload(i: int) -> dict:
    """An order ticket: the same oat/dairy and on/off-spec mix `bench_station_costs.py` uses."""
    return {
        "ratio": "1:2",
        "weight_g": DOSE_TARGET_G + (2.0 if i % 10 < 3 else 0.0),
        "dairy_free": i % 3 == 0,
        "order": i,
    }


def _heap_bytes(heap: list) -> int:
    """Approximate bytes held by the heap's entries, their key tuples and `created_at` floats."""
    total = 0
    for entry in heap:
        key = entry[0]
        total += sys.getsizeof(entry) + sys.getsizeof(key)
        if isinstance(key, tuple):
            total += sum(sys.getsizeof(part) for part in key if isinstance(part, float))
    return total


def run(arrivals: int, *, runner: bool) -> tuple[float, int, int, int]:
    """Run one rush; return (µs/order, heap entries, heap bytes, orders the runner took)."""
    with build_cafe(rush_rail=True, rush_rail_runner=runner, seed=NET_SEED, max_workers=1) as net:
        for i in range(DEPTH):
            net.deposit("P_Rush_Rail", Token(payload=_payload(i)))
        # Customers come due one per logical second, starting well after the clock's anchor,
        # so the driver lets them in one tick at a time rather than all at once.
        opens = time.monotonic() + 1.0
        for i in range(arrivals):
            net.deposit("P_Rush_Door", Token(payload=_payload(DEPTH + i), available_at=opens + i))

        fired: dict[str, int] = {}

        def _count(name: str, *_args) -> None:
            fired[name] = fired.get(name, 0) + 1

        net.on_transition_fired = _count
        # Inline actions, as in `bench_timed_backlog.py`: the actions are instant, so the
        # thread-pool hand-off per firing would otherwise dominate the time column.
        start = time.perf_counter()
        net.drive_to_quiescence(inline_actions=True)
        wall = time.perf_counter() - start

        rail = net.places["P_Rush_Rail"]
        served = net.places["P_Served"].stats()["absorbed"]
        assert len(rail) == DEPTH, f"the rail should stay at {DEPTH}, holds {len(rail)}"
        assert served == arrivals, f"served {served} of {arrivals}"
        arc = net.transitions["T_Rush_Triage"].inputs[1]
        index = rail._store.key_index(id(arc))
        assert index is not None and not index.disabled, "the rail's key index is not serving"
        heap = index._heap
        return wall / arrivals * 1e6, len(heap), _heap_bytes(heap), fired.get("T_Rush_Runner", 0)


def main() -> None:
    arrivals = tuple(int(a) for a in sys.argv[1:]) or ARRIVALS
    import cpnx

    print(f"🏃 Rush rail: depth={DEPTH}, seed={NET_SEED}, max_workers=1, logical clock")
    print(f"cpnx from {Path(cpnx.__file__).resolve().parent}\n")
    header = f"{'arm':<12}{'orders':>9}{'runner took':>13}{'µs/order':>10}{'heap':>9}{'heap KiB':>10}"
    print(header)
    print("-" * len(header))
    for arm, runner in ARMS.items():
        for n in arrivals:
            us, entries, nbytes, took = run(n, runner=runner)
            print(f"{arm:<12}{n:>9}{took:>13}{us:>10.1f}{entries:>9}{nbytes / 1024:>10.1f}")
    print(f"\n(the rail holds {DEPTH} tickets, so heap entries above {DEPTH} are stale)")


if __name__ == "__main__":
    main()
