"""Benchmark: the place key index behind a certified ``InputArc.key`` (#93 §2, ADR 0004).

A certified ``key`` is served from `places._KeyIndex`, a per-place structure over the ready
tokens in ``(key, seq)`` order. Two workloads stress it from opposite ends:

- **filter** -- a deep drain through a keyed arc with a selective ``filter``. The place holds
  ``R`` tokens the filter rejects, all with keys *below* every token it accepts: an index that
  held them would walk past all ``R`` on every read. ``N`` accepted tokens are drained one
  firing at a time with ``drive_to_quiescence``; the rejected ones stay put. The column is µs
  per firing. ``probe`` is the same read on its own: one `Place.peek_by_key` with ``R``
  rejected tokens in the place, µs per call. The index holds only the tokens the filter
  accepts, so neither column should grow with ``R``.
- **deposit** -- a keyed place with no filter, best of three runs. ``fill`` deposits ``N``
  tokens with random keys into an empty place (µs per deposit). ``fifo`` holds a steady state
  of ``D`` tokens: each step deposits one token and FIFO-retrieves one, so every consumed
  token leaves the place
  without passing through the key index (µs per deposit+retrieve, and the index's size at the
  end).

Report the *shape* (how each column grows as the depth doubles) and the before/after ratio, not
raw microseconds; absolute figures are hardware- and interpreter-specific. Native stdlib only.

    python benchmarks/bench_key_index.py
"""

import random
import sys
import time
import timeit
from pathlib import Path

# Make ``src/`` importable when run from a checkout without installation.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from cpnx.engine import PetriNet  # noqa: E402
from cpnx.places import Place  # noqa: E402
from cpnx.tokens import Token  # noqa: E402
from cpnx.transitions import InputArc, OutputArc, Transition  # noqa: E402

REJECTS = (0, 100, 1_000, 10_000)
DRAIN = 2_000
PROBE_CALLS = 50
FILL_DEPTHS = (1_000, 10_000, 100_000)
FIFO_DEPTHS = (100, 1_000, 10_000, 100_000)
FIFO_STEPS = 20_000
REPEATS = 3  # fill and fifo report the best of this many runs


# Selection callables are module-level `def`s so the certifier can read their source; a
# certified key and filter are what put the arc on the index.
def by_priority(token: Token) -> object:
    """Ascending ``p``."""
    return token.payload["p"]


def accepted(token: Token) -> bool:
    """Take only tokens not marked ``skip``."""
    return "skip" not in token.payload


def _filter_net(rejects: int) -> PetriNet:
    """A keyed, filtered drain: `rejects` skipped tokens below `DRAIN` accepted ones."""
    net = PetriNet(max_workers=1)
    net.add_place(Place("in"))
    net.add_place(Place("out"))
    net.add_transition(
        Transition(
            "take",
            inputs=[InputArc("in", key=by_priority, filter=accepted)],
            outputs=[OutputArc("out")],
            action=lambda tokens: tokens,
        )
    )
    for i in range(rejects):
        net.deposit("in", Token(payload={"p": i, "skip": True}))
    for i in range(DRAIN):
        net.deposit("in", Token(payload={"p": rejects + DRAIN - i}))
    return net


def _drain_us_per_firing(rejects: int) -> float:
    net = _filter_net(rejects)
    start = time.perf_counter()
    net.drive_to_quiescence()
    elapsed = time.perf_counter() - start
    assert len(net.places["out"]) == DRAIN, "every accepted token must be drained"
    assert len(net.places["in"]) == rejects, "every rejected token must stay"
    return elapsed / DRAIN * 1e6


def _probe_us(rejects: int) -> float:
    place = Place("in")
    try:
        place.register_key_index(1, by_priority, accepted)  # as the engine registers a filtered arc
    except TypeError:  # a checkout whose index takes no filter: every token is indexed
        place.register_key_index(1, by_priority)
    for i in range(rejects):
        place.deposit(Token(payload={"p": i, "skip": True}))
    place.deposit(Token(payload={"p": rejects}))
    assert place.peek_by_key(1, 1, accepted)[0].payload["p"] == rejects
    best = min(timeit.repeat(lambda: place.peek_by_key(1, 1, accepted), number=PROBE_CALLS, repeat=5))
    return best / PROBE_CALLS * 1e6


def _keyed_place() -> Place:
    place = Place("q")
    place.register_key_index(1, by_priority)
    return place


def _fill_us_per_deposit(depth: int) -> float:
    rng = random.Random(0)
    tokens = [Token(payload={"p": rng.random()}) for _ in range(depth)]
    best = float("inf")
    for _ in range(REPEATS):
        place = _keyed_place()
        start = time.perf_counter()
        for token in tokens:
            place.deposit(token)
        best = min(best, time.perf_counter() - start)
    return best / depth * 1e6


def _index_size(place: Place) -> int:
    """Entries the index holds, whichever structure backs it."""
    index = place._store.key_index(1)
    for attr in ("_heap", "_entries"):
        held = getattr(index, attr, None)
        if held is not None:
            return len(held)
    return len(index)


def _fifo_us_per_step(depth: int) -> tuple[float, int]:
    runs = [_fifo_run(depth) for _ in range(REPEATS)]
    return min(us for us, _ in runs), runs[-1][1]


def _fifo_run(depth: int) -> tuple[float, int]:
    rng = random.Random(0)
    place = _keyed_place()
    for _ in range(depth):
        place.deposit(Token(payload={"p": rng.random()}))
    tokens = [Token(payload={"p": rng.random()}) for _ in range(FIFO_STEPS)]
    start = time.perf_counter()
    for token in tokens:
        place.deposit(token)
        place.retrieve(1)
    elapsed = time.perf_counter() - start
    return elapsed / FIFO_STEPS * 1e6, _index_size(place)


def main() -> None:
    print(f"-- filter: keyed drain of {DRAIN} tokens past R rejected ones (us per firing) --")
    print(f"{'R':>8} {'drain':>10} {'probe':>10}")
    for rejects in REJECTS:
        print(f"{rejects:>8} {_drain_us_per_firing(rejects):>10.1f} {_probe_us(rejects):>10.2f}")

    print("\n-- deposit: keyed place, no filter --")
    print(f"{'N':>8} {'fill us/deposit':>16}")
    for depth in FILL_DEPTHS:
        print(f"{depth:>8} {_fill_us_per_deposit(depth):>16.2f}")
    print(f"\n{'D':>8} {'fifo us/step':>13} {'index size after':>18}  ({FIFO_STEPS} steps)")
    for depth in FIFO_DEPTHS:
        us, size = _fifo_us_per_step(depth)
        print(f"{depth:>8} {us:>13.2f} {size:>18}")


if __name__ == "__main__":
    main()
