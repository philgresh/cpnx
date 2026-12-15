"""🏃 The rush rail — one keyed queue drained two ways, at a steady depth.

Cafe role:
    All through a long rush, customers keep arriving and the rail never empties. Two people
    work it. The triage barista pulls tickets in the same triage order as the
    [📋 rush-hour triage][cafe.stations.batch_triage] queue: oat before dairy, on-spec before
    out-of-spec. The expo runner ignores all that and grabs whichever ticket has waited
    longest, so nobody waits forever behind the oat tickets. Each arriving customer rings the
    order bell once, and whoever answers the bell makes one drink, so the rail stays at the
    depth it opened the rush with.

Demonstrates:
    **A keyed place that is also drained some other way, for a long time.** The rail's
    certified [`InputArc.key`][cpnx.InputArc] is served from the place's persistent
    `(key, seq)` index. Until [#93](https://github.com/philgresh/cpnx/issues/93) that was a
    min-heap that deleted lazily: a consumed ticket's entry was dropped only when it reached
    the top of the heap during a keyed read. The runner takes tickets in FIFO order, so many
    of the entries it left behind sat deep in the heap, below anything the barista's reads
    reached, and the heap grew for as long as the rush lasted: with the rail at 100 tickets,
    about 40% of the runner's tickets stayed behind as a stale entry holding its key object
    (32,095 after 160,000 orders). #93 §1 compacted the heap whenever it held more than
    `2 * live + 64` entries; #93 §2 replaced it with a sorted index that deletes each entry
    when its ticket leaves, however it leaves.

    Every other keyed station in the fixture stocks its queue once and drains it, so its
    index only ever shrinks and this cost path never shows. This station needs arrivals that
    never stop. That is why it has a door and a bell: the door holds timed customers, so the
    logical clock lets in one per tick, and the bell is what holds the rail at a steady depth.

    With `runner=False` only the triage barista answers the bell. Every ticket then leaves
    through the keyed arc, so even the old heap left nothing stale. That is the control arm.

    Like every station, nothing here deposits: the benchmark stocks the rail and the door.
"""

from cafe.stations.batch_triage import batch_triage_key
from cafe.support import has_payload, is_order, with_work
from cpnx import AVAILABLE_NOW, InputArc, OutputArc, Place, Token, Transition


def seat_customer(tokens: list[Token]) -> list[Token]:
    """**T_Rush_Arrive**'s action: write the arriving customer's ticket and ring the bell once.

    Cafe role:
        The register clips the ticket to the rail and rings the order bell, so exactly one
        person will make exactly one drink for this arrival.

    Demonstrates:
        That the rail stays **untimed**. A customer waits on the door with a future
        `available_at`, and its ticket would inherit that if it were kept. A keyed place that
        holds any timed token declines its index (the timed×key residual, see
        [`cafe.stations.cold_brew`][cafe.stations.cold_brew]), and then this station would
        measure the fallback sort instead of the index. So the ticket is reset to
        `AVAILABLE_NOW`. The outputs are positional: the ticket goes to the first output arc
        (the rail) and the bell to the second.
    """
    customer = tokens[0]
    ticket = customer.evolve(payload_updates={"stage": "ticket"}, available_at=AVAILABLE_NOW)
    bell = Token(color="bell", payload={"bell": True})
    return [ticket, bell]


def make_rush_drink(tokens: list[Token]) -> list[Token]:
    """Action shared by **T_Rush_Triage** and **T_Rush_Runner**: make the ticket into a drink.

    Demonstrates:
        Nothing beyond the rail, deliberately. Both transitions skip the grind/pull/steam
        pipeline, so the only cost that changes between the two arms of the benchmark is how
        the rail's tickets leave it.
    """
    ticket = next(t for t in tokens if t.color != "bell")
    return [ticket.evolve(payload_updates={"stage": "drink"}, color="drink")]


def places() -> list[Place]:
    """The door, the rail and the order bell.

    `P_Rush_Door` holds customers who have not yet arrived (timed tokens). `P_Rush_Rail` is
    the keyed queue, the same shape as `P_Batch_Triage_Queue`. `P_Rush_Bell` holds one call
    per arrival that nobody has answered yet.
    """
    return [
        Place("P_Rush_Door", schema=is_order),
        Place("P_Rush_Rail", schema=is_order),
        Place("P_Rush_Bell", color_set={"bell"}, schema=has_payload),
    ]


def transitions(*, work_secs: float = 0.0, runner: bool = True) -> list[Transition]:
    """**T_Rush_Arrive**, **T_Rush_Triage** and, unless `runner=False`, **T_Rush_Runner**.

    Demonstrates:
        Two transitions reading one place through different arcs: a certified `key` on
        `T_Rush_Triage` and a plain FIFO arc on `T_Rush_Runner`. Both also take a bell, and
        they share the default `priority`, so the engine's seeded tie-break decides who
        answers each call. That puts the runner's share of the rail near one half.

    Args:
        work_secs: Physical seconds each station occupies a worker.
        runner: Add the expo runner's FIFO transition. `False` leaves the triage barista as
            the rail's only consumer, which is the benchmark's control arm. Defaults to `True`.
    """
    result = [
        Transition(
            name="T_Rush_Arrive",
            inputs=[InputArc("P_Rush_Door")],
            outputs=[OutputArc("P_Rush_Rail"), OutputArc("P_Rush_Bell")],
            action=with_work(work_secs, seat_customer),
            action_timeout_secs=0.5,
        ),
        Transition(
            name="T_Rush_Triage",
            inputs=[InputArc("P_Rush_Bell"), InputArc("P_Rush_Rail", key=batch_triage_key)],
            outputs=[OutputArc("P_Served")],
            action=with_work(work_secs, make_rush_drink),
            action_timeout_secs=0.5,
        ),
    ]
    if runner:
        result.append(
            Transition(
                name="T_Rush_Runner",
                inputs=[InputArc("P_Rush_Bell"), InputArc("P_Rush_Rail")],
                outputs=[OutputArc("P_Served")],
                action=with_work(work_secs, make_rush_drink),
                action_timeout_secs=0.5,
            )
        )
    return result
