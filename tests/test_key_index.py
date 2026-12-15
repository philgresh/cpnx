"""Tests for the persistent per-arc key-index (issue #25, PR 2).

A certified ``InputArc.key`` is served from a ``(key, seq)`` min-heap maintained on the
place across firings, instead of re-sorting the whole available pool on every firing. The
index is a **pure optimisation**: every read can decline, and the engine then computes the
same answer the slow way. So the tests come in three groups:

- *equivalence* — the indexed path and the per-firing sort produce byte-identical
  consumption order, including under key ties and filters;
- *decline* — every condition that must fall back actually does (timed tokens, uncertified
  callables, a broken key), and the net still behaves exactly as PR 1 specified;
- *maintenance* — the heap tracks deposits, removals, and post-construction key
  reassignment without leaking stale entries or serving them.

Note on what each group can actually catch. `_order_available` re-sorts whatever pool it is
given, so a *mis-ordered* index read is invisible end-to-end — the sort simply puts it back.
That is a real safety property (the index can only ever be a selection hint, never the
authority on order), but it means the equivalence tests are blind to ordering bugs inside
the heap and only bite when the index returns the wrong *set* — a short read, or one
omitting an eligible token. The maintenance tests are what actually pin heap behaviour;
mutation-testing the index (reversing the order, rotating the selection, defeating the
staleness check) fails 6-8 of them and none of the equivalence tests. Both groups are
needed, for different reasons.
"""

import random
import time

import pytest

import cpnx.places as places_module
from cpnx.certification import certify
from cpnx.engine import PetriNet
from cpnx.places import Place
from cpnx.tokens import Token
from cpnx.transitions import InputArc, OutputArc, Transition


def priority_key(token: Token) -> int:
    """Certified per-token key: ascending payload priority."""
    return token.payload["p"]


def even_filter(token: Token) -> bool:
    """Certified per-token eligibility: even priorities only."""
    return token.payload["p"] % 2 == 0


def not_hidden(token: Token) -> bool:
    """Certified per-token eligibility: every token not marked hidden."""
    return "hidden" not in token.payload


_MUTABLE: dict[str, int] = {}


def payload_key(token: Token) -> object:
    """Certified per-token key: the payload's ``k``, whatever it holds."""
    return token.payload["k"]


def has_deadline(token: Token) -> bool:
    """Certified per-token eligibility: the payload key's deadline is set."""
    return token.payload["k"][1] is not None


def uncertified_key(token: Token) -> int:
    """Reads mutable external state, so `certify` rejects it."""
    return _MUTABLE.get("offset", 0) + token.payload["p"]


class TestKeyIndexEquivalence:
    """The index must never change *what* the engine does, only how fast it does it."""

    @staticmethod
    def _drain(n, *, use_index, with_filter=False, tie_mod=None, monkeypatch=None):
        """Run a keyed drain and return the consumption order, optionally forcing fallback."""
        if not use_index:
            monkeypatch.setattr(places_module._TokenStore, "peek_by_key", lambda self, i, k, p=None: None)
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        order: list[int] = []
        arc = InputArc("in", key=priority_key, filter=even_filter) if with_filter else InputArc("in", key=priority_key)
        net.add_transition(
            Transition(
                "t",
                inputs=[arc],
                outputs=[OutputArc("out")],
                action=lambda toks: order.append(toks[0].payload["id"]) or toks,
            )
        )
        for i in range(n):
            p = (i % tie_mod) if tie_mod else (i * 7919) % (n * 3)
            net.deposit("in", Token(payload={"p": p, "id": i}))
        net.run(deadline=time.monotonic() + 30)
        return order

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},  # distinct keys
            {"with_filter": True},  # filter applied at pop
            {"tie_mod": 3},  # heavy key ties -> seq tiebreak
            {"tie_mod": 3, "with_filter": True},
        ],
        ids=["distinct-keys", "with-filter", "key-ties", "ties-and-filter"],
    )
    def test_index_and_sort_agree_exactly(self, kwargs, monkeypatch):
        """Indexed and non-indexed drains consume the same tokens in the same order.

        The tie cases matter most: `(key, seq)` heap order has to reproduce the *stable*
        ascending sort PR 1 documented, or a keyed drain stops being deterministic.
        """
        with_index = self._drain(120, use_index=True, **kwargs)
        with monkeypatch.context() as m:
            without_index = self._drain(120, use_index=False, monkeypatch=m, **kwargs)

        assert with_index == without_index
        assert with_index, "the drain must actually consume something for this to mean anything"

    def test_ties_resolve_to_insertion_order(self):
        """Equal keys are consumed oldest-first — the documented `seq` tiebreak."""
        order = self._drain(20, use_index=True, tie_mod=1)  # every key identical
        assert order == sorted(order), "identical keys must degrade to pure FIFO"


class TestKeyIndexDeclines:
    """Every condition under which the index must refuse to answer."""

    @staticmethod
    def _place_with(tokens, key_fn=priority_key, index_id=1):
        place = Place("p")
        place.register_key_index(index_id, key_fn)
        for tok in tokens:
            place.deposit(tok)
        return place

    def test_serves_when_untimed_and_certified(self):
        place = self._place_with([Token(payload={"p": p}) for p in (3, 1, 2)])
        assert [t.payload["p"] for t in place.peek_by_key(1, 3)] == [1, 2, 3]

    def test_declines_while_a_timed_token_is_present(self):
        """A cooling token never enters `_ready`, so the index cannot see the whole pool."""
        place = self._place_with([Token(payload={"p": p}) for p in (3, 1)])
        assert place.peek_by_key(1, 3) is not None  # fine so far
        place.deposit(Token(payload={"p": 0}, available_at=1e18))
        assert place.peek_by_key(1, 3) is None, "must fall back, not serve a partial ordering"

    def test_declines_when_no_index_registered(self):
        place = Place("p")
        place.deposit(Token(payload={"p": 1}))
        assert place.peek_by_key(999, 3) is None

    def test_a_raising_key_disables_the_index_without_breaking_deposit(self):
        """`deposit()` must not raise just because an arc's key is broken."""
        place = Place("p")
        place.register_key_index(1, lambda t: 1 / 0)
        place.deposit(Token(payload={"p": 1}))  # must not raise
        assert place.peek_by_key(1, 3) is None
        assert len(place) == 1, "the token is still stored; only the index gave up"

    def test_incomparable_keys_disable_the_index_without_breaking_deposit(self):
        """Mutually incomparable keys surface from the heap comparison, not the callable."""
        place = Place("p")
        place.register_key_index(1, lambda t: t.payload["p"])
        place.deposit(Token(payload={"p": 1}))
        place.deposit(Token(payload={"p": "x"}))  # must not raise
        assert place.peek_by_key(1, 3) is None
        assert len(place) == 2

    def test_incomparable_keys_still_disable_the_transition_end_to_end(self):
        """The PR 1 guarantee survives the index: the arc goes unsatisfiable, quietly."""
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        net.add_transition(
            Transition(
                "t",
                inputs=[InputArc("in", key=priority_key)],
                outputs=[OutputArc("out")],
                action=lambda toks: toks,
            )
        )
        net.deposit("in", Token(payload={"p": 1}))
        net.deposit("in", Token(payload={"p": "x"}))

        assert net.step() is False
        net.run(deadline=time.monotonic() + 0.5)
        assert len(net.places["in"]) == 2

    def test_uncertified_key_is_never_indexed(self):
        """An uncertified key must not run on the deposit path — the engine must not ask."""
        assert certify(uncertified_key).certified is False
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=uncertified_key)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        for p in (3, 1, 2):
            net.deposit("in", Token(payload={"p": p}))

        assert net._ensure_key_index(arc, net.places["in"]) is False
        net.run(deadline=time.monotonic() + 5)
        assert len(net.places["out"]) == 3, "still drains, just via the per-firing sort"

    def test_uncertified_filter_blocks_indexing_even_with_a_certified_key(self):
        """A capped index read plus an after-the-fact filter would silently under-select."""
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        arc = InputArc("in", key=priority_key, filter=lambda t: _MUTABLE.get("x", True))
        net.add_transition(Transition("t", inputs=[arc], outputs=[], action=lambda toks: toks))
        assert net._ensure_key_index(arc, net.places["in"]) is False


class TestKeyIndexMaintenance:
    """Deposit, removal, back-fill, and key reassignment keep the heap honest."""

    def test_removal_is_lazily_invalidated(self):
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (3, 1, 2, 0):
            place.deposit(Token(payload={"p": p}))
        place.retrieve(1)  # removes the FIFO head (p=3), leaving a stale heap entry

        assert [t.payload["p"] for t in place.peek_by_key(1, 4)] == [0, 1, 2]

    def test_reads_are_non_destructive(self):
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (2, 0, 1):
            place.deposit(Token(payload={"p": p}))

        first = [t.payload["p"] for t in place.peek_by_key(1, 3)]
        second = [t.payload["p"] for t in place.peek_by_key(1, 3)]
        assert first == second == [0, 1, 2]
        assert len(place) == 3

    def test_registration_backfills_an_existing_marking(self):
        """An index can be added to a place that already holds tokens."""
        place = Place("p")
        for p in (5, 4, 6):
            place.deposit(Token(payload={"p": p}))
        place.register_key_index(7, priority_key)

        assert [t.payload["p"] for t in place.peek_by_key(7, 3)] == [4, 5, 6]

    def test_filter_at_pop_skips_without_stopping(self):
        """A rejected token is skipped but stays indexed, so the scan continues past it."""
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (0, 1, 2, 3, 4):
            place.deposit(Token(payload={"p": p}))

        assert [t.payload["p"] for t in place.peek_by_key(1, 2, even_filter)] == [0, 2]
        # the odd tokens it skipped are still there for another arc
        assert [t.payload["p"] for t in place.peek_by_key(1, 5)] == [0, 1, 2, 3, 4]

    def test_reassigning_arc_key_rebuilds_the_index(self):
        """PR 1 allows `arc.key = f` post-construction; the index must not serve stale order."""
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        arc = InputArc("in", key=priority_key)
        net.add_transition(Transition("t", inputs=[arc], outputs=[], action=lambda toks: toks))
        place = net.places["in"]
        for p in (0, 1, 2):
            net.deposit("in", Token(payload={"p": p}))

        net._ensure_key_index(arc, place)
        assert [t.payload["p"] for t in place.peek_by_key(id(arc), 3)] == [0, 1, 2]

        arc.key = lambda t: -t.payload["p"]  # now descending
        net._ensure_key_index(arc, place)
        assert [t.payload["p"] for t in place.peek_by_key(id(arc), 3)] == [2, 1, 0]


class TestKeyIndexCompaction:
    """Stale entries left by other drains are compacted away (issue #93 §1).

    Deletion is lazy, and a peek drops only the stale entries above the live ones it reads, so
    a keyed place drained FIFO (or by `retrieve_specific`, or another arc) used to keep every
    consumed token's entry forever: 200,000 entries over 100 live tokens after 200k steps.
    """

    LIVE = 100
    STEPS = 20_000

    @staticmethod
    def _bound(peak_live):
        """The documented ceiling, ``2 * len(ready) + _STALE_ENTRY_SLACK``, at the place's peak size.

        Compaction runs at deposit, when the place holds one token more than after the drain.
        """
        return 2 * peak_live + places_module._STALE_ENTRY_SLACK

    def _steady_drain(self, *, peek_every_step, drain="fifo", live=None):
        """Hold ``LIVE`` tokens with random keys, consuming one per deposit.

        Returns the place, its index, the peak heap size and how many deposits rebuilt the heap.
        A deposit pushes one entry, so a heap that comes out of a deposit no larger than it went
        in was rebuilt.
        """
        live = self.LIVE if live is None else live
        rng = random.Random(0)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        index = place._store.key_index(1)
        peak = 0
        rebuilds = 0
        for step in range(1, self.STEPS + 1):
            before = len(index._heap)
            place.deposit(Token(payload={"k": rng.random()}))
            rebuilds += len(index._heap) <= before
            if step > live:
                if drain == "fifo":
                    place.retrieve(1)
                else:
                    tokens = list(place._store.iter_insertion_order())
                    place.retrieve_specific([tokens[rng.randrange(len(tokens))]])
            if peek_every_step:
                place.peek_by_key(1, 1)
            assert len(index._heap) <= self._bound(live + 1)
            peak = max(peak, len(index._heap))
        return place, index, peak, rebuilds

    @pytest.mark.parametrize("peek_every_step", [False, True], ids=["fifo", "fifo+keyed-peeks"])
    def test_heap_stays_within_a_constant_factor_of_the_place(self, peek_every_step):
        place, index, peak, _ = self._steady_drain(peek_every_step=peek_every_step)
        assert len(place) == self.LIVE
        assert peak <= self._bound(self.LIVE + 1)

    def test_heap_stays_bounded_under_retrieve_specific(self):
        place, index, peak, _ = self._steady_drain(peek_every_step=False, drain="specific")
        assert len(place) == self.LIVE
        assert peak <= self._bound(self.LIVE + 1)

    @pytest.mark.parametrize("live", [100, 1], ids=["live=100", "live=1"])
    @pytest.mark.parametrize("drain", ["fifo", "specific"])
    def test_rebuilds_are_amortized_over_many_deposits(self, drain, live):
        """The upper bound alone passes for a heap rebuilt on every deposit, which is O(live) each.

        A rebuild leaves about ``live`` entries, so about ``live + _STALE_ENTRY_SLACK`` deposits
        pass before the next one. The ceiling allows 10% over that. It fails if compaction runs
        at ``entries > live``, and also without the slack: at ``live=100`` that is about 195
        rebuilds against a ceiling of 133, and at ``live=1``, which is what the slack is for,
        about 6,666 against 338.
        """
        _, _, _, rebuilds = self._steady_drain(peek_every_step=False, drain=drain, live=live)
        expected = self.STEPS // (live + places_module._STALE_ENTRY_SLACK)
        assert 0 < rebuilds <= expected * 11 // 10

    def test_keyed_reads_keep_key_seq_order_after_compaction(self):
        """Compaction keeps every live entry, so reads stay in ascending ``(key, seq)`` order."""
        place, index, _, _ = self._steady_drain(peek_every_step=False)
        expected = sorted(place._store.iter_insertion_order(), key=lambda t: t.payload["k"])
        assert place.peek_by_key(1, self.LIVE) == expected

    def test_compaction_preserves_insertion_order_within_key_ties(self):
        place = Place("q")
        place.register_key_index(1, priority_key)
        live: list[Token] = []
        for i in range(2_000):
            token = Token(payload={"p": i % 3, "i": i})
            place.deposit(token)
            live.append(token)
            if len(live) > 30:
                place.retrieve_specific([live.pop(0)])
        index = place._store.key_index(1)
        assert len(index._heap) <= self._bound(len(live) + 1)

        expected = sorted(live, key=lambda t: t.payload["p"])  # stable: ties stay in deposit order
        assert place.peek_by_key(1, len(live)) == expected

    def test_a_disabled_index_is_left_alone(self):
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        place.deposit(Token(payload={}))  # key_fn raises -> the index disables itself
        index = place._store.key_index(1)
        assert index.disabled
        for i in range(500):
            place.deposit(Token(payload={"k": i}))
            place.retrieve(1)
        assert index.disabled
        assert index._heap == []
        assert place.peek_by_key(1, 1) is None

    @pytest.mark.parametrize("drain", ["fifo", "specific", "all"])
    def test_a_drained_place_keeps_no_entries(self, drain):
        """Compaction runs only on an untimed deposit, so a burst that is then drained some other
        way would otherwise keep every entry, and its key object, for as long as no untimed
        deposit came. Emptying the ready set empties the index instead."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        # A far-future timed token stays put throughout: the ready set empties, the place does not.
        place.deposit(Token(payload={"k": -1.0}, available_at=1e12))
        rng = random.Random(0)
        tokens = [Token(payload={"k": rng.random()}) for _ in range(10_000)]
        for token in tokens:
            place.deposit(token)
        if drain == "fifo":
            place.retrieve(len(tokens))
        elif drain == "specific":
            place.retrieve_specific(tokens[::-1])
        else:
            place.retrieve_all()
        index = place._store.key_index(1)
        assert len(place) == 1  # only the timed token is left
        assert index._heap == []

        for i in range(500):  # timed deposits never reach the key index
            place.deposit(Token(payload={"k": 0.0}, available_at=1e9 + i))
        assert index._heap == []

        place.deposit(Token(payload={"k": 0.5}))  # and the index still serves afterwards
        assert not index.disabled
        assert [t.payload["k"] for t in index.peek_ordered(place._store._ready, 1)] == [0.5]

    @staticmethod
    def _stock_incomparable_siblings(place, index_id):
        """Leave *place*'s index with two incomparable keys that no push ever compared.

        ``(1, "x")`` and ``(1, 2)`` both sit under the root ``(0, 0)``. A push compares the new
        entry only with its parents, and a sibling is never a parent, so both pushes succeed.
        The two meet only once the root goes stale and a rebuild re-heapifies the live entries.
        The root and 79 more tokens then leave, so the next deposit finds the heap bloated
        (82 entries over 2 live tokens). Returns the ``(1, "x")`` token.
        """
        root, odd, even = (Token(payload={"k": k}) for k in ((0, 0), (1, "x"), (1, 2)))
        for token in (root, odd, even):
            place.deposit(token)
        index = place._store.key_index(index_id)
        assert [entry[0] for entry in index._heap] == [(0, 0), (1, "x"), (1, 2)]
        fillers = [Token(payload={"k": (0, i)}) for i in range(1, 80)]
        for token in fillers:
            place.deposit(token)
        place.retrieve_specific([root, *fillers])
        assert not index.disabled
        return odd

    def test_incomparable_keys_met_by_compaction_disable_the_index(self):
        """The deposit that triggers the rebuild must not raise; the index disables instead."""
        place = Place("q")
        place.register_key_index(1, payload_key)
        self._stock_incomparable_siblings(place, 1)
        place.deposit(Token(payload={"k": (2, 0)}))  # this deposit compacts

        index = place._store.key_index(1)
        assert index.disabled
        assert index._heap == []
        assert {t.payload["k"] for t in place.peek(len(place))} == {(1, "x"), (1, 2), (2, 0)}
        assert place.peek_by_key(1, 1) is None

    @staticmethod
    def _stock_sibling_keys_with_a_none(place):
        """Deposit ``(0, 0.0)``, ``(1, None)`` and ``(1, 2.0)``: every push succeeds, as siblings.

        Popping the root moves ``(1, 2.0)`` up and compares it with ``(1, None)``, which raises.
        Returns the ``(1, None)`` token.
        """
        root, waiting, later = (Token(payload={"k": k}) for k in ((0, 0.0), (1, None), (1, 2.0)))
        for token in (root, waiting, later):
            place.deposit(token)
        return waiting

    def test_a_keyed_read_that_meets_incomparable_keys_disables_instead_of_raising(self):
        place = Place("q")
        place.register_key_index(1, payload_key)
        self._stock_sibling_keys_with_a_none(place)
        index = place._store.key_index(1)
        assert not index.disabled

        assert place.peek_by_key(1, 1) is None  # the fallback signal, not a TypeError
        assert index.disabled
        assert len(place) == 3

    def test_a_predicate_exception_still_propagates(self):
        place = Place("q")
        place.register_key_index(1, payload_key)
        place.deposit(Token(payload={"k": (0, 0.0)}))

        def boom(token):
            raise ValueError("predicate")

        with pytest.raises(ValueError, match="predicate"):
            place.peek_by_key(1, 1, boom)
        assert not place._store.key_index(1).disabled
        # The popped entry was pushed back, so the index still serves the token.
        assert [t.payload["k"] for t in place.peek_by_key(1, 1)] == [(0, 0.0)]

    def test_a_push_back_that_meets_incomparable_keys_disables_instead_of_raising(self, monkeypatch):
        """Every push and the pop succeed, and only restoring the popped entry fails.

        NaN compares false both ways, so ``(nan, None)`` and ``(nan, 2)`` never get past their
        first element against each other on the way in. Restoring the popped root compares
        them on their second elements, ``None`` against ``2``, which raises.
        """
        nan = float("nan")
        place = Place("q")
        place.register_key_index(1, payload_key)
        for key in ((nan, None), (1.0, 0), (1.0, 1), (nan, 2)):
            place.deposit(Token(payload={"k": key}))
        index = place._store.key_index(1)
        assert not index.disabled

        pops = []
        real_pop = places_module._KeyIndex._pop

        def spy_pop(self):
            entry = real_pop(self)
            pops.append(entry)
            return entry

        monkeypatch.setattr(places_module._KeyIndex, "_pop", spy_pop)
        assert place.peek_by_key(1, 1) is None  # the fallback signal, not a TypeError
        assert pops and None not in pops, "the failure must come from the push-back, not the pop"
        assert index.disabled
        assert len(place) == 4

    def test_engine_serves_around_an_incomparable_token_its_filter_rejects(self):
        """A key of ``(priority, deadline)`` and a filter of ``deadline is not None``: a token with
        no deadline waits forever, and its key cannot be compared with some of the others.

        The first keyed read meets it while popping, the index disables itself, and the
        fallback sort, which never sees the filtered token, serves everything else. Each later
        round deposits one ``(1, 2.0)`` among ``(0, i)`` tokens. The rebuild succeeds, because
        no push compares ``(1, 2.0)`` with ``(1, None)``, so the engine re-arms the index, and
        then a keyed read brings the pair together. That read must disable the index again
        rather than raise out of the engine.
        """
        net = PetriNet(max_workers=1, seed=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=payload_key, filter=has_deadline)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        net._ensure_key_index(arc, place)

        events: list[tuple[str, bool]] = []
        real_rearm, real_peek = place.rearm_key_index, place.peek_by_key

        def spy_rearm(index_id):
            armed = real_rearm(index_id)
            events.append(("rearm", armed))
            return armed

        def spy_peek(index_id, k, predicate=None):
            result = real_peek(index_id, k, predicate)
            events.append(("declined", result is None and place.key_index_disabled(index_id)))
            return result

        place.rearm_key_index = spy_rearm
        place.peek_by_key = spy_peek

        waiting = self._stock_sibling_keys_with_a_none(place)
        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 2

        for _ in range(4):  # each round is past the 64-deposit re-arm rate limit
            for i in range(100):
                place.deposit(Token(payload={"k": (1, 2.0) if i == 50 else (0, float(i))}))
            net.drive_to_quiescence(inline_actions=True)
        assert net.places["in"].peek(len(place)) == [waiting]
        assert len(net.places["out"]) == 402

        rearmed = [n for n, event in enumerate(events) if event == ("rearm", True)]
        assert rearmed, "no re-arm succeeded, so the re-armed read was never exercised"
        assert all(("declined", True) in events[n + 1 :] for n in rearmed), (
            "after each successful re-arm, a keyed read should meet the pair and disable the index"
        )

    def test_engine_rearms_an_index_compaction_disabled(self):
        """No selection fault reports this disable, so the engine must notice it on the keyed read.

        Once the ``(1, "x")`` token has left, the fallback sort succeeds, and that success must
        re-arm the index instead of leaving the arc on the full-pool sort for good.
        """
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=payload_key)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        net._ensure_key_index(arc, place)
        odd = self._stock_incomparable_siblings(place, id(arc))
        place.deposit(Token(payload={"k": (2, 0)}))
        index = place._store.key_index(id(arc))
        assert index.disabled

        place.retrieve_specific([odd])
        assert net.step()
        assert not index.disabled
        assert [t.payload["k"] for t in place.peek_by_key(id(arc), 2)] == [(2, 0)]  # the step took (1, 2)


class TestKeyIndexRearm:
    """A keying failure disables the index only *until it recovers* (issue #34).

    Before #34 a certified `key` that raised even once permanently reverted its arc to the
    per-firing sort for the life of the net — correct, but silently slow. The index now
    re-arms once selection succeeds again, rebuilt at most once per
    `_KEY_INDEX_REARM_MIN_DEPOSITS` deposits so a flapping key cannot thrash the heap. The
    observable is `peek_by_key` serving (non-`None`) / `key_index_disabled` flipping back to
    `False` — the *index* is working again, not merely that results are right.
    """

    def test_rearm_reenables_a_disabled_index(self, monkeypatch):
        """Once the un-keyable token is gone, `rearm` repopulates from the ready set."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        poison = Token(payload={})  # priority_key subscripts "p" -> KeyError, disabling the index
        place.deposit(poison)
        assert place.peek_by_key(1, 3) is None
        assert place.key_index_disabled(1) is True

        place.retrieve_specific([poison])
        for p in (3, 1, 2):
            place.deposit(Token(payload={"p": p}))

        assert place.rearm_key_index(1) is True
        assert place.key_index_disabled(1) is False
        served = place.peek_by_key(1, 3)
        assert served is not None, "the index must be serving again"
        assert [t.payload["p"] for t in served] == [1, 2, 3]

    def test_rearm_is_rate_limited(self, monkeypatch):
        """A rebuild is refused until enough deposits have elapsed since the last build."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 5)
        place = Place("p")
        place.register_key_index(1, priority_key)
        poison = Token(payload={})
        place.deposit(poison)  # deposit clock -> 1, index disabled
        place.retrieve_specific([poison])

        assert place.rearm_key_index(1) is False, "too few deposits since the last build"
        assert place.key_index_disabled(1) is True

        for p in range(6):  # advance the deposit clock past the threshold
            place.deposit(Token(payload={"p": p}))
        assert place.rearm_key_index(1) is True
        assert place.key_index_disabled(1) is False

    def test_rearm_re_disables_when_the_poison_is_still_present(self, monkeypatch):
        """If the un-keyable token is still in the ready set, the back-fill re-disables."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        place.deposit(Token(payload={}))  # still here — nothing removed
        place.deposit(Token(payload={"p": 1}))

        assert place.rearm_key_index(1) is False
        assert place.key_index_disabled(1) is True

    def test_engine_rearms_index_after_fault_clears(self, monkeypatch):
        """End to end: a reported fault disables the index; a later success re-arms it."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        errors: list[Exception] = []
        net.on_error = lambda name, exc, tok: errors.append(exc)
        arc = InputArc("in", key=priority_key)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        poison = Token(payload={})  # priority_key raises KeyError
        net.deposit("in", poison)
        net.deposit("in", Token(payload={"p": 1}))

        net.step()  # registers the index (disabling it) and reports the fault
        assert place.key_index_disabled(id(arc)) is True
        assert place.peek_by_key(id(arc), 2) is None
        assert errors, "the selection fault must be reported"
        assert "issue #34" in str(errors[0])

        place.retrieve_specific([poison])
        net.run(deadline=time.monotonic() + 1)  # a successful selection re-arms the index

        assert place.key_index_disabled(id(arc)) is False, "the index must have re-armed"
        # the recovered index tracks new deposits and serves them in ascending key order
        for p in (3, 1, 2):
            net.deposit("in", Token(payload={"p": p}))
        served = place.peek_by_key(id(arc), 3)
        assert served is not None
        assert [t.payload["p"] for t in served] == [1, 2, 3]

    def test_rearm_does_not_rebuild_while_the_bad_token_stays(self, monkeypatch):
        """While the token whose key raised is still ready, `rearm` re-keys nothing.

        Before the gate every rearm past the rate limit re-keyed the whole ready set and
        failed on the same token again, once per `_KEY_INDEX_REARM_MIN_DEPOSITS` deposits.
        """
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 4)
        calls: list[Token] = []

        def counting_key(token: Token) -> int:
            calls.append(token)
            return token.payload["p"]

        place = Place("p")
        place.register_key_index(1, counting_key)
        poison = Token(payload={})
        place.deposit(poison)
        for p in range(20):
            place.deposit(Token(payload={"p": p}))
            assert place.rearm_key_index(1) is False
        assert calls == [poison], "only the bad token was ever keyed"

        place.retrieve_specific([poison])
        assert place.rearm_key_index(1) is True, "the gate lifts once the bad token leaves"
        served = place.peek_by_key(1, 3)
        assert served is not None
        assert [t.payload["p"] for t in served] == [0, 1, 2]

    def test_rearm_gates_on_the_newest_bad_token_after_a_failed_rebuild(self, monkeypatch):
        """A rebuild that meets a second bad token gates on that one next."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        first_bad, second_bad = Token(payload={}), Token(payload={})
        place.deposit(first_bad)
        place.deposit(second_bad)
        place.deposit(Token(payload={"p": 1}))

        place.retrieve_specific([first_bad])
        assert place.rearm_key_index(1) is False  # the rebuild meets `second_bad`
        assert place._store.key_index(1)._bad_seq == place._store._seq_of[id(second_bad)]

        place.retrieve_specific([second_bad])
        assert place.rearm_key_index(1) is True

    def test_emptying_the_place_clears_the_gate(self):
        """`drop_all` forgets the bad token, so the cleared index has nothing to gate on."""
        place = Place("p")
        place.register_key_index(1, priority_key)
        place.deposit(Token(payload={}))
        index = place._store.key_index(1)
        assert index._bad_seq is not None
        place._store.drop_all()
        assert index._bad_seq is None

    def test_incomparable_keys_keep_the_rate_limited_rebuild(self, monkeypatch):
        """A comparison failure names no single bad token, so a later rebuild is still tried."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        a = Token(payload={"p": 1})
        b = Token(payload={"p": "x"})  # int vs str: the heap push raises TypeError
        place.deposit(a)
        place.deposit(b)
        assert place.key_index_disabled(1) is True

        place.retrieve_specific([a])  # the newer token stays; the rebuild must still run
        assert place.rearm_key_index(1) is True
        served = place.peek_by_key(1, 1)
        assert served is not None
        assert served == [b]

    def test_engine_does_not_rebuild_while_a_filtered_bad_token_stays(self, monkeypatch):
        """End to end: a bad token the filter hides keeps the index off without rebuilds.

        `hidden` disables the index at deposit but never reaches selection. `visible` makes
        selection fail, so the engine tracks the arc, and once it is removed every success
        asks the place to re-arm. Without the gate each of those, once per
        `_KEY_INDEX_REARM_MIN_DEPOSITS` deposits, re-keyed the whole ready set and failed on
        `hidden` again, for as long as it stayed.
        """
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 2)
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        errors: list[Exception] = []
        net.on_error = lambda name, exc, tok: errors.append(exc)
        arc = InputArc("in", key=priority_key, filter=not_hidden)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        hidden = Token(payload={"hidden": True})  # filtered out, so it stays for good
        visible = Token(payload={})  # passes the filter; priority_key raises on it
        net.deposit("in", hidden)
        net.deposit("in", visible)
        net.drive_to_quiescence()  # registers the index (disabled by `hidden`); `visible` faults
        assert errors, "the selection fault must be reported"
        assert place.key_index_disabled(id(arc)) is True
        place.retrieve_specific([visible])

        keyed: list[Token] = []
        real_add = places_module._KeyIndex.add

        def counting_add(self, seq, token):
            keyed.append(token)
            return real_add(self, seq, token)

        monkeypatch.setattr(places_module._KeyIndex, "add", counting_add)
        for p in range(20):
            net.deposit("in", Token(payload={"p": p}))
            net.drive_to_quiescence()
        assert len(net.places["out"]) == 20
        assert place.key_index_disabled(id(arc)) is True
        assert len(keyed) == 20, "each deposit offers its token once; no rebuild re-keys the place"


class TestTokenArgCertification:
    """`certify` is arity-agnostic, so per-token keys/filters certify without a whitelist change."""

    @pytest.mark.parametrize(
        "fn",
        [
            lambda t: t.payload["priority"],
            lambda t: t.payload.get("is_synthetic", False),
            lambda t: (t.payload.get("tier", 0), t.payload["seq"]),
            lambda t: -t.payload.get("score", 0),
            lambda t: t.created_at,
            lambda t: t.color == "order",
        ],
        ids=["subscript", "get-with-default", "tuple", "negated", "attribute", "comparison"],
    )
    def test_token_arg_selection_callables_certify(self, fn):
        """These are the real shapes `key`/`filter` take; all must reach the inline path."""
        assert certify(fn).certified is True

    def test_mutable_closure_still_rejected_for_token_args(self):
        assert certify(uncertified_key).certified is False

    def test_certified_key_sets_the_arc_inline_flag(self):
        """`_key_inline_safe` is what the engine reads to decide indexability."""
        assert InputArc("p", key=priority_key)._key_inline_safe is True
        assert InputArc("p", key=uncertified_key)._key_inline_safe is False
