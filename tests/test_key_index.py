"""Tests for the persistent per-arc key-index (issue #25, PR 2).

A certified ``InputArc.key`` is served from a ``(key, seq)``-sorted index maintained on the
place across firings, with each entry deleted when its token leaves, instead of re-sorting
the whole available pool on every firing. The index is a **pure optimisation**: every read
can decline, and the engine then computes the same answer the slow way. So the tests come in
three groups:

- *equivalence* — the indexed path and the per-firing sort produce byte-identical
  consumption order, including under key ties and filters;
- *decline* — every condition that must fall back actually does (timed tokens, uncertified
  callables, a broken key), and the net still behaves exactly as PR 1 specified;
- *maintenance* — the index tracks deposits, removals, and post-construction key
  reassignment, holding exactly the ready tokens and never serving a stale one.

Note on what each group can actually catch. `_order_available` re-sorts whatever pool it is
given, so a *mis-ordered* index read is invisible end-to-end — the sort simply puts it back.
That is a real safety property (the index can only ever be a selection hint, never the
authority on order), but it means the equivalence tests are blind to ordering bugs inside
the index and only bite when the index returns the wrong *set* — a short read, or one
omitting an eligible token. The maintenance tests are what actually pin index behaviour;
mutation-testing the index fails them and none of the equivalence tests: making
`_TokenStore._unkey_many` a no-op, so `retrieve` and `retrieve_specific` (the FIFO drains
#93 is about, and every engine firing) stop deleting entries, fails about twenty of them.
Both groups are needed, for different reasons.
"""

import contextlib
import dataclasses
import datetime
import decimal
import enum
import fractions
import math
import random
import sys
import time
import uuid

import pytest

import cpnx.places as places_module
from cpnx.certification import certify, is_deeply_frozen, read_bindings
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


def k_key(token: Token) -> object:
    """Certified per-token key: payload ``k``, which may be NaN."""
    return token.payload["k"]


def desc_key(token: Token) -> object:
    """Certified per-token key; the payload holds `Desc` values, which define only ``__lt__``."""
    return token.payload["c"]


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

        The tie cases matter most: `(key, seq)` index order has to reproduce the *stable*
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
        """Mutually incomparable keys surface from the sorted insert, not the callable."""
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
    """Deposit, removal, back-fill, and key reassignment keep the index honest."""

    def test_removal_deletes_the_entry(self):
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (3, 1, 2, 0):
            place.deposit(Token(payload={"p": p}))
        place.retrieve(1)  # removes the FIFO head (p=3), and its index entry with it

        assert len(place._store.key_index(1)) == 3, "checked before any read, which repairs"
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


class TestKeyIndexStaysBounded:
    """Entries of tokens taken by other drains do not pile up (issue #93 §1).

    A keyed place is often drained some other way too: FIFO `Place.retrieve`,
    `retrieve_specific`, or another arc. Each of those must delete the token's index entry, or
    the index grows for as long as the place is used: a lazily deleted index held 200,000
    entries over 100 live tokens after 200k steps. These tests assert a constant-factor
    ceiling, ``2 * len(ready) + _STALE_ENTRY_SLACK``, and, more strictly, that the index is
    exactly the ready set at every step. They also cover incomparable keys, which the sorted
    insert meets at deposit, and how the engine re-arms an index disabled that way.
    """

    LIVE = 100
    STEPS = 20_000

    @staticmethod
    def _bound(peak_live):
        """A constant-factor ceiling, ``2 * len(ready) + _STALE_ENTRY_SLACK``, at the place's peak size."""
        return 2 * peak_live + places_module._STALE_ENTRY_SLACK

    def _steady_drain(self, *, peek_every_step, drain="fifo", live=None):
        """Hold ``live`` tokens with random keys, consuming one per deposit.

        Returns the place, its index, the peak index size and how many times the key function
        ran beyond once per deposit. Any rebuild re-keys every ready token, so that count is
        zero only if nothing rebuilt the index.
        """
        live = self.LIVE if live is None else live
        rng = random.Random(0)
        place = Place("q")
        keyings = 0

        def counting_key(token):
            nonlocal keyings
            keyings += 1
            return token.payload["k"]

        place.register_key_index(1, counting_key)
        index = place._store.key_index(1)
        peak = 0
        for step in range(1, self.STEPS + 1):
            place.deposit(Token(payload={"k": rng.random()}))
            if step > live:
                if drain == "fifo":
                    place.retrieve(1)
                else:
                    tokens = list(place._store.iter_insertion_order())
                    place.retrieve_specific([tokens[rng.randrange(len(tokens))]])
            if peek_every_step:
                place.peek_by_key(1, 1)
            assert len(index) <= self._bound(live + 1)
            assert len(index) == len(place)
            peak = max(peak, len(index))
        return place, index, peak, keyings - self.STEPS

    @pytest.mark.parametrize("peek_every_step", [False, True], ids=["fifo", "fifo+keyed-peeks"])
    def test_index_stays_within_a_constant_factor_of_the_place(self, peek_every_step):
        place, index, peak, _ = self._steady_drain(peek_every_step=peek_every_step)
        assert len(place) == self.LIVE
        assert peak <= self._bound(self.LIVE + 1)

    def test_index_stays_bounded_under_retrieve_specific(self):
        place, index, peak, _ = self._steady_drain(peek_every_step=False, drain="specific")
        assert len(place) == self.LIVE
        assert peak <= self._bound(self.LIVE + 1)

    @pytest.mark.parametrize("live", [100, 1], ids=["live=100", "live=1"])
    @pytest.mark.parametrize("drain", ["fifo", "specific"])
    def test_deposits_never_rebuild(self, drain, live, monkeypatch):
        """Each deposit keys its own token once and nothing else: no rebuild ever re-keys the place."""
        builds: list[int] = []
        real_build = places_module._KeyIndex.build

        def counting_build(self, ready):
            builds.append(len(ready))
            return real_build(self, ready)

        monkeypatch.setattr(places_module._KeyIndex, "build", counting_build)
        _, _, _, extra_keyings = self._steady_drain(peek_every_step=False, drain=drain, live=live)
        assert extra_keyings == 0
        assert builds == [0], "only the registration, on an empty place, builds the index"

    def test_keyed_reads_keep_key_seq_order_after_a_long_drain(self):
        """Every live entry is kept, so reads stay in ascending ``(key, seq)`` order."""
        place, index, _, _ = self._steady_drain(peek_every_step=False)
        expected = sorted(place._store.iter_insertion_order(), key=lambda t: t.payload["k"])
        assert place.peek_by_key(1, self.LIVE) == expected

    def test_a_long_drain_preserves_insertion_order_within_key_ties(self):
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
        assert len(index) == len(live)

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
        assert len(index) == 0
        assert place.peek_by_key(1, 1) is None

    @pytest.mark.parametrize("drain", ["fifo", "specific", "all"])
    def test_a_drained_place_keeps_no_entries(self, drain):
        """Draining the ready set, while a timed token stays, leaves no entry and no key object."""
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
        assert len(index) == 0 and not index._entry_of

        for i in range(500):  # timed deposits never reach the key index
            place.deposit(Token(payload={"k": 0.0}, available_at=1e9 + i))
        assert len(index) == 0

        place.deposit(Token(payload={"k": 0.5}))  # and the index still serves afterwards
        assert not index.disabled
        assert [t.payload["k"] for t in index.peek_ordered(place._store._ready, 1)] == [0.5]

    @staticmethod
    def _stock_incomparable_keys(place, index_id):
        """Deposit ``(0, 0)``, ``(1, "x")`` and ``(1, 2)``, then 79 fillers, and remove all but two.

        The sorted insert of ``(1, 2)`` compares it with ``(1, "x")``, which raises, so the
        index disables itself at that deposit. The root and the fillers then leave, which also
        moves the deposit clock past the re-arm rate limit. Returns the ``(1, "x")`` token.
        """
        root, odd, even = (Token(payload={"k": k}) for k in ((0, 0), (1, "x"), (1, 2)))
        place.deposit(root)
        place.deposit(odd)
        index = place._store.key_index(index_id)
        assert not index.disabled
        place.deposit(even)  # must not raise
        assert index.disabled
        fillers = [Token(payload={"k": (0, i)}) for i in range(1, 80)]
        for token in fillers:
            place.deposit(token)
        place.retrieve_specific([root, *fillers])
        return odd

    def test_incomparable_keys_met_at_deposit_disable_the_index(self):
        """The deposit that meets them must not raise; the index disables instead."""
        place = Place("q")
        place.register_key_index(1, payload_key)
        self._stock_incomparable_keys(place, 1)
        place.deposit(Token(payload={"k": (2, 0)}))

        index = place._store.key_index(1)
        assert index.disabled
        assert len(index) == 0
        assert {t.payload["k"] for t in place.peek(len(place))} == {(1, "x"), (1, 2), (2, 0)}
        assert place.peek_by_key(1, 1) is None

    @staticmethod
    def _stock_keys_with_a_none(place):
        """Deposit ``(0, 0.0)``, ``(1, None)`` and ``(1, 2.0)``. Returns the ``(1, None)`` token.

        The last insert compares ``(1, 2.0)`` with ``(1, None)``, which raises.
        """
        root, waiting, later = (Token(payload={"k": k}) for k in ((0, 0.0), (1, None), (1, 2.0)))
        for token in (root, waiting, later):
            place.deposit(token)
        return waiting

    def test_a_keyed_read_after_incomparable_keys_declines_instead_of_raising(self):
        place = Place("q")
        place.register_key_index(1, payload_key)
        self._stock_keys_with_a_none(place)
        index = place._store.key_index(1)
        assert index.disabled, "the sorted insert met the pair at deposit"

        assert place.peek_by_key(1, 1) is None  # the fallback signal, not a TypeError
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
        assert [t.payload["k"] for t in place.peek_by_key(1, 1)] == [(0, 0.0)]

    def test_a_keyed_read_never_compares_keys(self):
        """A keyed read walks the entries without comparing any, so it cannot fail on a key.

        NaN compares false both ways, so ``(nan, None)`` and ``(nan, 2)`` are inserted without
        their second elements ever meeting. A read that compared entries could meet them there
        and raise; this one serves all four tokens.
        """
        nan = float("nan")
        place = Place("q")
        place.register_key_index(1, payload_key)
        for key in ((nan, None), (1.0, 0), (1.0, 1), (nan, 2)):
            place.deposit(Token(payload={"k": key}))
        index = place._store.key_index(1)
        assert not index.disabled
        served = place.peek_by_key(1, 4)
        assert served is not None and len(served) == 4
        assert not index.disabled
        assert len(place) == 4

    def test_engine_serves_around_an_incomparable_token_its_filter_rejects(self):
        """A key of ``(priority, deadline)`` and a filter of ``deadline is not None``: a token with
        no deadline waits forever, and its key cannot be compared with some of the others.

        The index holds only the tokens the filter accepts, so the token with no deadline is
        never keyed and never meets ``(1, 2.0)``. The index stays serving through every
        round, every read is answered from it, and nothing is reported.
        """
        net = PetriNet(max_workers=1, seed=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        errors: list[Exception] = []
        net.on_error = lambda name, exc, tok: errors.append(exc)
        arc = InputArc("in", key=payload_key, filter=has_deadline)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        net._ensure_key_index(arc, place)

        declined: list[bool] = []
        real_peek = place.peek_by_key

        def spy_peek(index_id, k, predicate=None):
            result = real_peek(index_id, k, predicate)
            declined.append(result is None)
            return result

        place.peek_by_key = spy_peek

        waiting = self._stock_keys_with_a_none(place)
        index = place._store.key_index(id(arc))
        assert not index.disabled
        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 2

        for _ in range(4):
            for i in range(100):
                place.deposit(Token(payload={"k": (1, 2.0) if i == 50 else (0, float(i))}))
            net.drive_to_quiescence(inline_actions=True)
        assert net.places["in"].peek(len(place)) == [waiting]
        assert len(net.places["out"]) == 402
        assert declined and not any(declined), "every keyed read is served from the index"
        assert not index.disabled
        assert errors == []

    def test_engine_rearms_an_index_disabled_at_deposit(self):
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
        odd = self._stock_incomparable_keys(place, id(arc))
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
    `_KEY_INDEX_REARM_MIN_DEPOSITS` deposits so a flapping key cannot thrash the index. The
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
        b = Token(payload={"p": "x"})  # int vs str: the sorted insert raises TypeError
        place.deposit(a)
        place.deposit(b)
        assert place.key_index_disabled(1) is True

        place.retrieve_specific([a])  # the newer token stays; the rebuild must still run
        assert place.rearm_key_index(1) is True
        served = place.peek_by_key(1, 1)
        assert served is not None
        assert served == [b]

    def test_a_bad_token_the_filter_hides_never_disables_the_index(self, monkeypatch):
        """End to end: the index holds only the tokens the arc's filter accepts.

        `hidden` would make `priority_key` raise, but the filter rejects it, so it is never
        keyed and cannot disable the index, however long it stays. `visible` passes the
        filter and its key raises, which disables the index and is reported. Once `visible`
        is removed, one rebuild re-arms the index, and every later read is served from it.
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
        assert net._ensure_key_index(arc, place) is True
        hidden = Token(payload={"hidden": True})  # filtered out, so it stays for good
        net.deposit("in", hidden)
        index = place._store.key_index(id(arc))
        assert not index.disabled and len(index) == 0, "a rejected token is neither keyed nor indexed"

        visible = Token(payload={})  # passes the filter; priority_key raises on it
        net.deposit("in", visible)
        assert index.disabled and index._bad_seq == place._store._seq_of[id(visible)]
        net.drive_to_quiescence()
        assert errors, "the selection fault must be reported"
        place.retrieve_specific([visible])

        builds: list[int] = []
        real_build = places_module._KeyIndex.build

        def counting_build(self, ready):
            builds.append(len(ready))
            return real_build(self, ready)

        monkeypatch.setattr(places_module._KeyIndex, "build", counting_build)
        for p in range(20):
            net.deposit("in", Token(payload={"p": p}))
            net.drive_to_quiescence()
        assert len(net.places["out"]) == 20
        assert not index.disabled
        assert len(builds) == 1, "one rebuild re-arms the index; `hidden` never fails it"
        assert place.peek(len(place)) == [hidden]
        assert len(index) == 0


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


class TestSortedKeyIndex:
    """The sorted, eagerly deleted index (issue #93 §2).

    The index holds exactly one entry per ready token, in ``(key, seq)`` order, and a read walks
    it without changing it. `_SORTED_LOAD` is shrunk in most of these tests so that a handful of
    tokens already spans several sublists of `places._SortedEntries`.
    """

    @staticmethod
    def _entries(place, index_id=1):
        return list(place._store.key_index(index_id)._entries)

    @staticmethod
    def _expected(place):
        """The ``(key, seq)`` order the index must hold: ready tokens by key, then by seq."""
        ready = place._store._ready
        return sorted((priority_key(token), seq) for seq, token in ready.items())

    def test_entries_follow_key_then_seq_across_sublists(self, monkeypatch):
        """Random keys with heavy ties, inserted and removed at random, stay in ``(key, seq)`` order."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 4)
        rng = random.Random(93)
        place = Place("p")
        place.register_key_index(1, priority_key)
        live: list[Token] = []
        for _ in range(600):
            if live and rng.random() < 0.4:
                victim = live.pop(rng.randrange(len(live)))
                place.retrieve_specific([victim])
            else:
                token = Token(payload={"p": rng.randrange(10)})
                place.deposit(token)
                live.append(token)
            assert self._entries(place) == self._expected(place)
        index = place._store.key_index(1)
        assert len(index._entries._lists) > 1, "the run must span several sublists to mean anything"
        assert all(len(sub) <= 8 for sub in index._entries._lists)
        assert index._entries._maxes == [sub[-1] for sub in index._entries._lists]

    def test_ties_read_in_insertion_order(self, monkeypatch):
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        place = Place("p")
        place.register_key_index(1, priority_key)
        tokens = [Token(payload={"p": i % 2, "id": i}) for i in range(10)]
        for token in tokens:
            place.deposit(token)
        served = place.peek_by_key(1, 10)
        assert [t.payload["id"] for t in served] == [0, 2, 4, 6, 8, 1, 3, 5, 7, 9]

    def test_filter_rejects_leave_the_index_unchanged(self, monkeypatch):
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (5, 3, 8, 1, 4, 7, 2, 6):
            place.deposit(Token(payload={"p": p}))
        before = self._entries(place)
        assert [t.payload["p"] for t in place.peek_by_key(1, 2, even_filter)] == [2, 4]
        assert [t.payload["p"] for t in place.peek_by_key(1, 99, even_filter)] == [2, 4, 6, 8]
        assert place.peek_by_key(1, 3, lambda t: False) == []
        assert self._entries(place) == before

    def test_a_raising_predicate_leaves_the_index_intact(self):
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (3, 1, 2):
            place.deposit(Token(payload={"p": p}))
        before = self._entries(place)

        def boom(token):
            if token.payload["p"] == 2:
                raise RuntimeError("bad filter")
            return False

        with pytest.raises(RuntimeError):
            place.peek_by_key(1, 3, boom)
        assert self._entries(place) == before
        assert [t.payload["p"] for t in place.peek_by_key(1, 3)] == [1, 2, 3]

    @staticmethod
    def _filled(n=12):
        place = Place("p")
        place.register_key_index(1, priority_key)
        place.register_key_index(2, lambda t: -t.payload["p"])
        tokens = [Token(payload={"p": (i * 5) % n}) for i in range(n)]
        for token in tokens:
            place.deposit(token)
        return place, tokens

    def _assert_index_matches_ready(self, place):
        store = place._store
        for index_id in (1, 2):
            index = store.key_index(index_id)
            assert len(index) == len(store._ready)
            assert len(index._entry_of) == len(store._ready)
            assert {seq for _, seq in index._entries} == set(store._ready)
        assert self._entries(place, 1) == self._expected(place)

    @pytest.mark.parametrize(
        "remove",
        [
            pytest.param(lambda place, tokens: place.retrieve(5), id="take_available-retrieve"),
            pytest.param(lambda place, tokens: place.retrieve_all(), id="take_available-retrieve_all"),
            pytest.param(lambda place, tokens: place.retrieve_specific(tokens[3:8]), id="remove_identity"),
            pytest.param(lambda place, tokens: place._store.drop(place._store._seq_of[id(tokens[4])]), id="drop"),
            pytest.param(lambda place, tokens: place._restore_tokens(tuple(tokens[::3])), id="drop_all"),
            pytest.param(lambda place, tokens: place._store.drop_all(), id="drop_all-empty"),
        ],
    )
    def test_every_removal_path_deletes_eagerly(self, remove, monkeypatch):
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        place, tokens = self._filled()
        self._assert_index_matches_ready(place)
        before = len(place)
        remove(place, tokens)
        assert len(place) < before, "the removal must actually remove something"
        self._assert_index_matches_ready(place)

    def test_incomparable_insert_leaves_the_entries_unchanged(self, monkeypatch):
        """A failed insert raises before it touches anything, so the structure stays sorted."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        entries = places_module._SortedEntries()
        for seq, key in enumerate((5, 1, 9, 3, 7)):
            entries.add((key, seq))
        before = (list(entries), [list(sub) for sub in entries._lists], list(entries._maxes), len(entries))
        for bad in (("x", 10), (None, 11)):
            with pytest.raises(TypeError):
                entries.add(bad)
            assert (list(entries), [list(sub) for sub in entries._lists], list(entries._maxes), len(entries)) == before

    def test_incomparable_keys_disable_then_rearm(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        good = [Token(payload={"p": p}) for p in (3, 1, 2)]
        for token in good:
            place.deposit(token)
        bad = Token(payload={"p": "x"})
        place.deposit(bad)
        index = place._store.key_index(1)
        assert index.disabled and len(index) == 0 and not index._entry_of
        assert place.peek_by_key(1, 3) is None
        place.retrieve_specific([bad])  # removing a token from a disabled index is harmless

        assert place.rearm_key_index(1) is True
        assert [t.payload["p"] for t in place.peek_by_key(1, 3)] == [1, 2, 3]
        assert len(index) == len(place) == 3

    def test_a_raising_key_disables_then_rearms(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("p")
        place.register_key_index(1, priority_key)
        place.deposit(Token(payload={"p": 2}))
        poison = Token(payload={})
        place.deposit(poison)
        index = place._store.key_index(1)
        assert index.disabled and len(index) == 0
        assert place.rearm_key_index(1) is False, "no rebuild while the bad token is still ready"

        place.retrieve_specific([poison])
        place.deposit(Token(payload={"p": 1}))
        assert place.rearm_key_index(1) is True
        assert [t.payload["p"] for t in place.peek_by_key(1, 5)] == [1, 2]
        assert len(index) == len(place) == 2

    def test_a_raising_key_during_registration_disables(self):
        place = Place("p")
        place.deposit(Token(payload={"p": 1}))
        place.deposit(Token(payload={}))
        place.register_key_index(1, priority_key)
        index = place._store.key_index(1)
        assert index.disabled and index._bad_seq == 1 and len(index) == 0

    def test_incomparable_keys_during_registration_disable(self):
        place = Place("p")
        place.deposit(Token(payload={"p": 1}))
        place.deposit(Token(payload={"p": "x"}))
        place.register_key_index(1, priority_key)
        index = place._store.key_index(1)
        assert index.disabled and index._bad_seq is None

    def test_timed_tokens_still_force_the_fallback(self):
        """Timed tokens stay outside the index; while any is held, reads decline."""
        place = Place("p")
        place.register_key_index(1, priority_key)
        for p in (3, 1):
            place.deposit(Token(payload={"p": p}))
        timed = Token(payload={"p": 0}, available_at=1e18)
        place.deposit(timed)
        index = place._store.key_index(1)
        assert place.peek_by_key(1, 3) is None
        assert len(index) == 2, "the timed token is not indexed"

        place.retrieve_specific([timed], model_time=2e18)
        assert [t.payload["p"] for t in place.peek_by_key(1, 3)] == [1, 3]
        assert len(index) == len(place) == 2

    def test_nan_keys_are_still_removed(self, monkeypatch):
        """NaN orders inconsistently, which can mislead bisection; removal must still find it."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        place = Place("p")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": k}) for k in (1.0, math.nan, 0.5, math.nan, 2.0, 0.1, math.nan)]
        for token in tokens:
            place.deposit(token)
        index = place._store.key_index(1)
        for token in tokens:
            place.retrieve_specific([token])
            assert not index.disabled
            assert len(index) == len(place)
        assert len(index) == 0


class Desc(str):
    """A key type that defines only ``__lt__``, reversed: its inherited ``__gt__`` disagrees."""

    def __lt__(self, other):
        return str.__gt__(self, other)


class TestSortedKeyIndexReviewFixes:
    """Regressions from the first review of #95."""

    def test_a_key_defining_only_lt_orders_as_sorted_does(self):
        """Every comparison must be ``<``, as in `heapq`, `bisect` and `sorted`, never ``>``."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["p"])
        first = Token(payload={"p": Desc("m")})
        place.deposit(first)
        place.retrieve_specific([first])
        tokens = [Token(payload={"p": Desc(c)}) for c in "azkc"]
        for token in tokens:
            place.deposit(token)
        expected = sorted(tokens, key=lambda t: t.payload["p"])
        assert [str(t.payload["p"]) for t in expected] == ["z", "k", "c", "a"]
        assert place.peek_by_key(1, 4) == expected

    def test_a_key_defining_only_lt_drains_as_the_fallback_does(self, monkeypatch):
        """End to end, the indexed drain fires in the same order as the per-firing sort."""

        def drain(use_index):
            with monkeypatch.context() as m:
                if not use_index:
                    m.setattr(places_module._TokenStore, "peek_by_key", lambda self, i, k, p=None: None)
                net = PetriNet(max_workers=1)
                net.add_place(Place("in"))
                net.add_place(Place("out"))
                fired: list[str] = []
                net.add_transition(
                    Transition(
                        "t",
                        inputs=[InputArc("in", key=desc_key)],
                        outputs=[OutputArc("out")],
                        action=lambda toks: fired.append(str(toks[0].payload["c"])) or toks,
                    )
                )
                net.deposit("in", Token(payload={"c": Desc("m")}))
                net.drive_to_quiescence()  # registers the index, then drains `m`
                for c in "azkcqb":
                    net.deposit("in", Token(payload={"c": Desc(c)}))
                net.drive_to_quiescence()
                return fired

        assert certify(desc_key).certified, "the key must be certified, or the index is never used"
        assert drain(use_index=True) == drain(use_index=False) == list("mzqkcba")

    def test_a_failed_retrieve_all_leaves_keyed_reads_working(self):
        """A token deposited twice makes `retrieve_all` raise partway; later reads must not."""
        place = Place("q")
        place.register_key_index(1, priority_key)
        twice = Token(payload={"p": 5})
        place.deposit(Token(payload={"p": 3}))
        place.deposit(twice)
        place.deposit(twice)
        place.deposit(Token(payload={"p": 1}))
        with pytest.raises(KeyError):
            place.retrieve_all()
        index = place._store.key_index(1)
        ready = place._store._ready
        served = place.peek_by_key(1, 10)
        assert served is not None
        assert served == sorted(ready.values(), key=priority_key)
        assert len(index) == len(ready)
        place.deposit(Token(payload={"p": 0}))
        assert [t.payload["p"] for t in place.peek_by_key(1, 1)] == [0]

    def test_a_failed_retrieve_all_does_not_wedge_the_engine(self):
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=priority_key)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda t: t))
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True
        twice = Token(payload={"p": 0})  # its stale entry sorts first, so every read meets it
        for token in (Token(payload={"p": 3}), twice, twice, Token(payload={"p": 1})):
            place.deposit(token)
        with pytest.raises(KeyError):
            place.retrieve_all()
        left = len(place)
        assert left > 0
        net.drive_to_quiescence()
        assert len(net.places["out"]) == left
        assert len(place) == 0

    def test_a_stale_entry_is_skipped_and_deleted(self):
        """An entry whose token is gone is never served, and the read removes it."""
        place = Place("q")
        place.register_key_index(1, priority_key)
        gone = Token(payload={"p": 0})
        for token in (gone, Token(payload={"p": 1}), Token(payload={"p": 2})):
            place.deposit(token)
        store = place._store
        del store._ready[store._seq_of.pop(id(gone))]  # bypass every hook, as a failed removal would
        index = store.key_index(1)
        assert len(index) == 3
        assert [t.payload["p"] for t in place.peek_by_key(1, 1)] == [1]
        assert len(index) == 2
        assert not index.disabled

    def test_registering_on_a_deep_place_builds_several_sublists(self, monkeypatch):
        """The engine registers lazily, so a net loaded first takes the constructor's path."""
        rng = random.Random(7)
        place = Place("q")
        tokens = [Token(payload={"p": rng.randrange(40)}) for _ in range(50)]
        for token in tokens:
            place.deposit(token)
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 4)
        place.register_key_index(1, priority_key)
        entries = place._store.key_index(1)._entries
        assert len(entries._lists) == 13
        assert entries._maxes == [sub[-1] for sub in entries._lists]
        expected = TestSortedKeyIndex._expected

        live = list(tokens)
        for _ in range(300):
            if live and rng.random() < 0.5:
                place.retrieve_specific([live.pop(rng.randrange(len(live)))])
            else:
                token = Token(payload={"p": rng.randrange(40)})
                place.deposit(token)
                live.append(token)
            assert list(entries) == expected(place)
            assert entries._maxes == [sub[-1] for sub in entries._lists]
            assert len(entries) == len(place)

    def test_removal_falls_back_to_the_scan_when_bisection_raises(self, monkeypatch):
        """NaN can steer bisection into comparing incomparable keys; removal must still work."""
        full_scans = record_full_scans(monkeypatch)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": k}) for k in ((1, "a"), (math.nan, 0), (2, 0), (1, 3))]
        for token in tokens:
            place.deposit(token)
        index = place._store.key_index(1)
        assert not index.disabled, "every insert compared only comparable keys"
        place.retrieve_specific([tokens[0]])
        assert not index.disabled
        assert len(index) == len(place) == 3
        assert full_scans == ["_scan"], "one token leaves through the single removal, which scans"

    def test_retrieving_one_token_among_nan_keys_skips_the_bulk_fallback(self, monkeypatch):
        """One token leaves through `_unkey`: the bulk fallback would rewrite the whole index."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 4)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": math.nan if i % 2 else float(i)}) for i in range(200)]
        for token in tokens:
            place.deposit(token)
        bulk: list[int] = []
        real = places_module._SortedEntries.remove_many

        def spy(self, entries):
            bulk.append(len(entries))
            return real(self, entries)

        monkeypatch.setattr(places_module._SortedEntries, "remove_many", spy)
        for token in tokens[50:60]:
            place.retrieve_specific([token])
        assert bulk == [], "each token left through the single removal"
        index = place._store.key_index(1)
        assert not index.disabled and len(index) == len(place) == 190

    def test_draining_every_ready_token_clears_the_index(self):
        place = Place("q")
        place.register_key_index(1, priority_key)
        place.register_key_index(2, lambda t: -t.payload["p"])
        for p in range(50):
            place.deposit(Token(payload={"p": p}))
        place.retrieve(50)
        for index_id in (1, 2):
            index = place._store.key_index(index_id)
            assert len(index) == 0
            assert not index._entry_of
        place.deposit(Token(payload={"p": 7}))
        assert [t.payload["p"] for t in place.peek_by_key(2, 1)] == [7]

    def test_draining_every_ready_token_clears_a_disabled_index_gate(self):
        place = Place("q")
        place.register_key_index(1, priority_key)
        place.deposit(Token(payload={}))  # disables the index and sets `_bad_seq`
        index = place._store.key_index(1)
        assert index._bad_seq is not None
        place.retrieve_all()
        assert index._bad_seq is None


class Prio:
    """A key type with ``__lt__`` but no ``__eq__``: its ties compare by identity, so never reach ``seq``."""

    __slots__ = ("v",)

    def __init__(self, v):
        self.v = v

    def __lt__(self, other):
        return self.v < other.v


def record_full_scans(monkeypatch) -> list[str]:
    """Record every fall-back from bisection to a whole-sequence pass in `_SortedEntries`.

    `_scan` is a single removal's fall-back and `_filter_out` a bulk removal's. Both still
    return the right answer, so only this record shows that bisection failed.
    """
    calls: list[str] = []
    for name in ("_scan", "_filter_out"):
        real = getattr(places_module._SortedEntries, name)

        def spy(self, *args, _real=real, _name=name):
            calls.append(_name)
            return _real(self, *args)

        monkeypatch.setattr(places_module._SortedEntries, name, spy)
    return calls


class TestTiesWithoutEq:
    """Equal keys of a type with no ``__eq__`` stay in deposit order and remove without a full scan."""

    @staticmethod
    def _place(monkeypatch, n, prio_of):
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 4)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": Prio(prio_of(i)), "i": i}) for i in range(n)]
        for token in tokens:
            place.deposit(token)
        return place, tokens

    def test_ties_across_sublists_read_in_deposit_order(self, monkeypatch):
        place, tokens = self._place(monkeypatch, 40, lambda i: 0)
        assert len(place._store.key_index(1)._entries._lists) > 3
        assert place.peek_by_key(1, 40) == tokens == sorted(tokens, key=lambda t: t.payload["k"])

    def test_mixed_ties_read_as_sorted_does(self, monkeypatch):
        rng = random.Random(5)
        place, tokens = self._place(monkeypatch, 60, lambda i: rng.randrange(3))
        assert place.peek_by_key(1, 60) == sorted(tokens, key=lambda t: t.payload["k"])

    def test_tied_removals_never_fall_back_to_the_full_scan(self, monkeypatch):
        place, tokens = self._place(monkeypatch, 40, lambda i: i % 3)
        misses: list[object] = []
        searches: list[object] = []
        real = places_module._SortedEntries._find_in_ties

        def spy(self, entry, start):
            found = real(self, entry, start)
            (searches if found is not None else misses).append(entry)
            return found

        monkeypatch.setattr(places_module._SortedEntries, "_find_in_ties", spy)
        full_scans = record_full_scans(monkeypatch)
        rng = random.Random(1)
        live = list(tokens)
        place.retrieve(5)  # FIFO head first
        del live[:5]
        while live:
            place.retrieve_specific([live.pop(rng.randrange(len(live)))])
            assert place.peek_by_key(1, len(live) + 1) == sorted(live, key=lambda t: t.payload["k"])
        assert misses == []
        assert full_scans == [], "a removal fell back from bisection to a whole-sequence pass"
        assert searches, "some removals must land mid-run for this to mean anything"
        assert len(place._store.key_index(1)) == 0


class TestPartialDrainKeepsTheIndexExact:
    @pytest.mark.parametrize(
        "drain",
        [
            pytest.param(lambda place: place.retrieve_all(), id="whole-retrieve_all"),
            pytest.param(lambda place: place.retrieve(4), id="partial-retrieve"),
        ],
    )
    def test_a_drain_that_raises_leaves_one_entry_per_ready_token(self, drain):
        """Checked without a read first: reads repair dead entries, which would hide a leak.

        `retrieve_all` takes every ready token and clears the index; `retrieve(4)` leaves one
        and deletes each entry as it goes. Both must leave the index exact when they raise.
        """
        place = Place("q")
        place.register_key_index(1, priority_key)
        twice = Token(payload={"p": 5})
        for token in (Token(payload={"p": 3}), twice, twice, Token(payload={"p": 1}), Token(payload={"p": 2})):
            place.deposit(token)
        with pytest.raises(KeyError):
            drain(place)
        store = place._store
        index = store.key_index(1)
        assert store._ready, "the drain must stop partway for this to mean anything"
        assert len(index) == len(store._ready)
        assert set(index._entry_of) == set(store._ready) == {seq for _, seq in index._entries}


class TestNaNDoesNotMisorderLaterDeposits:
    @pytest.mark.parametrize("make_nan", [lambda: math.nan, lambda: float("nan")], ids=["shared-nan", "distinct-nans"])
    def test_tokens_deposited_after_a_nan_read_in_key_order(self, make_nan):
        """A NaN maximum must not turn every later insert into an append (review of #95)."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        nan_token = Token(payload={"k": make_nan()})
        for token in (Token(payload={"k": 5}), Token(payload={"k": 9}), nan_token):
            place.deposit(token)
        for k in (1, 2, 3):
            place.deposit(Token(payload={"k": k}))
        place.retrieve_specific([nan_token])
        assert [t.payload["k"] for t in place.peek_by_key(1, 5)] == [1, 2, 3, 5, 9]
        assert len(place._store.key_index(1)) == len(place) == 5

    @pytest.mark.parametrize("make_nan", [lambda: math.nan, lambda: float("nan")], ids=["shared-nan", "distinct-nans"])
    def test_a_nan_maximum_does_not_steer_a_smaller_insert(self, make_nan):
        """5, NaN, 1: the search for 1 must not land on the NaN and go past 5."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        nan_token = Token(payload={"k": make_nan()})
        for token in (Token(payload={"k": 5}), nan_token, Token(payload={"k": 1})):
            place.deposit(token)
        assert [t.payload["k"] for t in place.peek_by_key(1, 2)] == [1, 5]
        place.retrieve_specific([nan_token])
        assert [t.payload["k"] for t in place.peek_by_key(1, 2)] == [1, 5]

    @pytest.mark.parametrize("make_nan", [lambda: math.nan, lambda: float("nan")], ids=["shared-nan", "distinct-nans"])
    def test_small_keys_after_a_deep_nan_fire_first(self, make_nan):
        """2,000 ascending keys, a NaN, then 1, 2, 3: the engine fires those three first.

        The NaN is then the last maximum of several sublists' worth of entries, so both the
        sublist search and the search inside the last sublist used to land on it.
        """
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        fired: list[float] = []
        arc = InputArc("in", key=k_key)
        net.add_transition(
            Transition(
                "t",
                inputs=[arc],
                outputs=[OutputArc("out")],
                action=lambda toks: fired.append(toks[0].payload["k"]) or toks,
            )
        )
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True  # register first, so deposits take `add`
        for k in range(10, 2_010):
            net.deposit("in", Token(payload={"k": k}))
        net.deposit("in", Token(payload={"k": make_nan()}))
        for k in (1, 2, 3):
            net.deposit("in", Token(payload={"k": k}))
        assert len(place._store.key_index(id(arc))._entries._lists) > 1
        assert [t.payload["k"] for t in place.peek_by_key(id(arc), 3)] == [1, 2, 3]

        net.drive_to_quiescence()
        assert fired[:3] == [1, 2, 3]
        assert [k for k in fired if k == k] == [1, 2, 3, *range(10, 2_010)]  # NaN may fire anywhere

    def test_small_keys_after_a_deep_nan_read_first_once_it_leaves(self):
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        for k in range(10, 2_010):
            place.deposit(Token(payload={"k": k}))
        nan_token = Token(payload={"k": float("nan")})
        place.deposit(nan_token)
        for k in (1, 2, 3):
            place.deposit(Token(payload={"k": k}))
        place.retrieve_specific([nan_token])
        assert [t.payload["k"] for t in place.peek_by_key(1, len(place))] == [1, 2, 3, *range(10, 2_010)]


class CountingPrio(Prio):
    """`Prio` that counts its ``__lt__`` calls."""

    __slots__ = ()
    calls = 0

    def __lt__(self, other):
        CountingPrio.calls += 1
        return self.v < other.v


def test_removing_mid_run_ties_costs_log_comparisons(monkeypatch):
    """A removal from the middle of a run of ties bisects on ``seq``, not by walking ``__lt__``.

    Few comparisons alone would also pass for the full scan, which compares nothing, so the
    test also fails if a removal falls back to it.
    """
    full_scans = record_full_scans(monkeypatch)
    place = Place("q")
    place.register_key_index(1, lambda t: t.payload["k"])
    tokens = [Token(payload={"k": CountingPrio(0)}) for _ in range(5_000)]
    for token in tokens:
        place.deposit(token)
    rng = random.Random(2)
    for _ in range(20):
        victim = tokens.pop(rng.randrange(len(tokens)))
        CountingPrio.calls = 0
        place.retrieve_specific([victim])
        assert CountingPrio.calls < 64, f"{CountingPrio.calls} comparisons for one removal"
    assert full_scans == [], "a removal fell back from bisection to a whole-sequence pass"
    assert place.peek_by_key(1, len(tokens)) == tokens


class TestBulkRemovalWithInconsistentKeys:
    """A bulk removal pays for at most one whole-sequence pass, however many NaN keys it meets."""

    @staticmethod
    def _nan_place(monkeypatch, n=2_000):
        """A keyed place of *n* tokens, 10% with NaN keys, over sublists of at most 16 entries."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 8)
        rng = random.Random(4)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": math.nan if rng.random() < 0.1 else rng.random()}) for _ in range(n)]
        for token in tokens:
            place.deposit(token)
        return place, tokens

    @staticmethod
    def _assert_kept_in_order(index, before, ready):
        """The index holds exactly *before*'s entries for *ready*, in *before*'s order, rechunked."""
        expected = [entry for entry in before if entry[1] in ready]
        entries = index._entries
        assert list(entries) == expected
        load = places_module._SORTED_LOAD
        assert entries._lists == [expected[i : i + load] for i in range(0, len(expected), load)]
        assert entries._maxes == [sub[-1] for sub in entries._lists]
        assert set(index._entry_of) == set(ready)
        assert all(index._entry_of[entry[1]] is entry for entry in expected)

    def test_a_bulk_take_with_nan_keys_filters_once_and_keeps_the_rest_in_order(self, monkeypatch):
        place, _ = self._nan_place(monkeypatch)
        index = place._store.key_index(1)
        before = list(index._entries)
        assert len(index._entries._lists) > 100
        full_scans = record_full_scans(monkeypatch)
        place.retrieve(1_200)
        assert not index.disabled
        assert full_scans == ["_filter_out"], "the take must reach the fallback, once, and never `_scan`"
        assert len(index) == len(place) == 800
        self._assert_kept_in_order(index, before, place._store._ready)

    def test_retrieve_specific_with_nan_keys_filters_once_and_keeps_the_rest_in_order(self, monkeypatch):
        """`retrieve_specific` is the path every engine firing takes tokens by."""
        place, tokens = self._nan_place(monkeypatch)
        index = place._store.key_index(1)
        before = list(index._entries)
        full_scans = record_full_scans(monkeypatch)
        place.retrieve_specific(random.Random(9).sample(tokens, 1_200))
        assert not index.disabled
        assert full_scans == ["_filter_out"], "the removal must reach the fallback, once, and never `_scan`"
        assert len(index) == len(place) == 800
        self._assert_kept_in_order(index, before, place._store._ready)

    def test_a_batch_firing_of_nan_keyed_tokens_filters_once(self, monkeypatch):
        """One engine firing that consumes many tokens removes them through `retrieve_specific`."""
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 8)
        rng = random.Random(4)
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=payload_key, count=600)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True
        for _ in range(2_000):
            net.deposit("in", Token(payload={"k": math.nan if rng.random() < 0.1 else rng.random()}))
        full_scans = record_full_scans(monkeypatch)
        assert net.step()
        net.drive_to_quiescence(inline_actions=True)
        index = place._store.key_index(id(arc))
        assert "_scan" not in full_scans
        assert full_scans.count("_filter_out") <= 3, "at most one pass per firing"
        assert len(index) == len(place)
        assert set(index._entry_of) == set(place._store._ready)

    def test_a_bulk_take_with_consistent_keys_never_filters(self, monkeypatch):
        rng = random.Random(4)
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        for _ in range(2_000):
            place.deposit(Token(payload={"k": rng.random()}))
        full_scans = record_full_scans(monkeypatch)
        place.retrieve(1_500)
        assert full_scans == []
        assert len(place._store.key_index(1)) == len(place) == 500

    def test_remove_many_raises_for_a_missing_entry(self):
        entries = places_module._SortedEntries()
        for seq, key in enumerate((3.0, math.nan, 1.0)):
            entries.add((key, seq))
        with pytest.raises(ValueError):
            entries.remove_many([(math.nan, 99)])


class TestIncomparablePairBehindLowerKeys:
    """Two waiting tokens whose keys cannot be compared stop an unfiltered keyed arc at once.

    The sorted insert meets the pair as soon as the second of them is deposited, wherever the
    pair sorts, so the index disables itself. The fallback sort then meets the same pair, so
    an unfiltered keyed arc is unsatisfiable while both wait, even with lower keys ahead of
    them; the selection fault is reported once through ``on_error``. A filter that rejects
    one of the pair keeps it out of the index, so the index keeps serving. So does a
    comparable stand-in (``math.inf`` for "no deadline").
    """

    @staticmethod
    def _net(key_filter=None):
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        errors: list[Exception] = []
        net.on_error = lambda name, exc, tok: errors.append(exc)
        arc = InputArc("in", key=payload_key, filter=key_filter)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True
        return net, arc, place, errors

    def test_an_unfiltered_arc_stops_with_one_report(self):
        net, arc, place, errors = self._net()
        for i in range(50):
            place.deposit(Token(payload={"k": (1, float(i))}))
        place.deposit(Token(payload={"k": (9, None)}))
        place.deposit(Token(payload={"k": (9, 2.0)}))
        assert place.key_index_disabled(id(arc))

        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 0, "the fallback sort meets the pair too"
        assert len(place) == 52
        assert len(errors) == 1

    def test_a_filter_that_rejects_one_of_the_pair_keeps_the_index_serving(self):
        """The rejected `(9, None)` is never keyed, so it never meets `(9, 2.0)`."""
        net, arc, place, errors = self._net(has_deadline)
        for i in range(50):
            place.deposit(Token(payload={"k": (1, float(i))}))
        waiting = Token(payload={"k": (9, None)})
        place.deposit(waiting)
        place.deposit(Token(payload={"k": (9, 2.0)}))
        assert not place.key_index_disabled(id(arc))

        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 51
        assert place.peek(len(place)) == [waiting]
        assert errors == []
        assert not place.key_index_disabled(id(arc))

    def test_a_comparable_stand_in_keeps_the_index_serving(self):
        net, arc, place, errors = self._net()
        for i in range(50):
            place.deposit(Token(payload={"k": (1, float(i))}))
        place.deposit(Token(payload={"k": (9, math.inf)}))
        place.deposit(Token(payload={"k": (9, 2.0)}))
        assert not place.key_index_disabled(id(arc))

        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 52
        assert errors == []


class TestInterruptsLeaveTheIndexSafe:
    """A `KeyboardInterrupt` partway through keying, building or removing disables the index.

    It must never leave an index that is enabled but disagrees with the ready set: an empty
    one reads as "no tokens" and stops the net silently, and one with dead entries that
    `_entry_of` no longer records walks them on every read.
    """

    @staticmethod
    def _interrupting_key(at):
        """A key that raises `KeyboardInterrupt` on its *at*-th call, once."""
        calls = 0

        def key(token):
            nonlocal calls
            calls += 1
            if calls == at:
                raise KeyboardInterrupt
            return token.payload["k"]

        return key

    @staticmethod
    def _assert_disabled_then_rearms(place, monkeypatch, expected_len):
        index = place._store.key_index(1)
        assert index.disabled
        assert len(index) == 0 and not index._entry_of
        assert place.peek_by_key(1, 1) is None, "reads must fall back, not answer 'no tokens'"
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        assert place.rearm_key_index(1) is True
        served = place.peek_by_key(1, expected_len + 1)
        assert len(served) == len(place) == expected_len
        assert served == sorted(place._store._ready.values(), key=lambda t: t.payload["k"])
        assert len(index) == expected_len

    def test_an_interrupted_registration_leaves_the_index_disabled(self, monkeypatch):
        place = Place("q")
        for i in range(2_000):
            place.deposit(Token(payload={"k": (i * 7919) % 2_000}))
        with pytest.raises(KeyboardInterrupt):
            place.register_key_index(1, self._interrupting_key(1_500))
        self._assert_disabled_then_rearms(place, monkeypatch, 2_000)

    def test_an_interrupted_rebuild_leaves_the_index_disabled(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("q")
        key = self._interrupting_key(0)  # never interrupts until re-pointed below
        place.register_key_index(1, key)
        poison = Token(payload={})
        place.deposit(poison)  # KeyError from the key: disables
        for i in range(100):
            place.deposit(Token(payload={"k": i}))
        place.retrieve_specific([poison])
        index = place._store.key_index(1)
        index.key_fn = self._interrupting_key(50)
        with pytest.raises(KeyboardInterrupt):
            place.rearm_key_index(1)
        self._assert_disabled_then_rearms(place, monkeypatch, 100)

    @staticmethod
    def _interrupt_once(monkeypatch, name, after=0):
        """Make `_SortedEntries.<name>` raise `KeyboardInterrupt` once, after *after* calls."""
        real = getattr(places_module._SortedEntries, name)
        calls = 0

        def flaky(self, *args):
            nonlocal calls
            calls += 1
            if calls == after + 1:
                raise KeyboardInterrupt
            return real(self, *args)

        monkeypatch.setattr(places_module._SortedEntries, name, flaky)

    @pytest.mark.parametrize(
        "remove",
        [
            pytest.param(lambda place, tokens: place.retrieve(4_990), id="retrieve"),
            pytest.param(lambda place, tokens: place.retrieve_specific(tokens[5:4_995]), id="retrieve_specific"),
        ],
    )
    def test_an_interrupted_bulk_removal_leaves_the_index_disabled(self, monkeypatch, remove):
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": (i * 7919) % 5_000}) for i in range(5_000)]
        for token in tokens:
            place.deposit(token)
        self._interrupt_once(monkeypatch, "_delete_at", after=1_000)
        with pytest.raises(KeyboardInterrupt):
            remove(place, tokens)
        assert len(place) == 10
        self._assert_disabled_then_rearms(place, monkeypatch, 10)

    def test_an_interrupted_single_removal_leaves_the_index_disabled(self, monkeypatch):
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        for i in range(20):
            place.deposit(Token(payload={"k": i}))
        self._interrupt_once(monkeypatch, "remove")
        store = place._store
        with pytest.raises(KeyboardInterrupt):
            store.drop(next(iter(store._ready)))
        self._assert_disabled_then_rearms(place, monkeypatch, 19)

    def test_an_interrupted_deposit_leaves_the_index_disabled(self, monkeypatch):
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        for i in range(20):
            place.deposit(Token(payload={"k": i}))
        self._interrupt_once(monkeypatch, "add")
        with pytest.raises(KeyboardInterrupt):
            place.deposit(Token(payload={"k": 99}))
        self._assert_disabled_then_rearms(place, monkeypatch, 21)

    def test_an_interrupted_deposit_disables_every_index_not_yet_updated(self, monkeypatch):
        """Only the interrupted index would disable itself; the ones after it never see the token."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        place.register_key_index(2, lambda t: -t.payload["k"])
        place.register_join_index(3, lambda t: t.payload["k"] % 2)
        for i in range(10):
            place.deposit(Token(payload={"k": i}))
        self._interrupt_once(monkeypatch, "add")
        with pytest.raises(KeyboardInterrupt):
            place.deposit(Token(payload={"k": 99}))
        store = place._store
        assert len(place) == 11
        assert store.key_index(1).disabled and store.key_index(2).disabled
        assert store._join_indexes[3].disabled
        assert place.peek_by_key(2, 20) is None, "no index serves without the new token"

    def test_retrieve_specific_stopped_partway_keeps_the_index_exact(self, monkeypatch):
        """Tokens that already left lose their entries even when the loop stops partway."""
        place = Place("q")
        place.register_key_index(1, lambda t: t.payload["k"])
        tokens = [Token(payload={"k": i}) for i in range(50)]
        for token in tokens:
            place.deposit(token)
        store = place._store
        real = places_module._TokenStore._drop_unkeyed
        calls = 0

        def stop_at_the_tenth(self, seq):
            nonlocal calls
            calls += 1
            if calls == 10:
                raise KeyboardInterrupt
            return real(self, seq)

        monkeypatch.setattr(places_module._TokenStore, "_drop_unkeyed", stop_at_the_tenth)
        with pytest.raises(KeyboardInterrupt):
            place.retrieve_specific(tokens[:30])
        index = store.key_index(1)
        assert not index.disabled
        assert len(index) == len(store._ready) == 41
        assert set(index._entry_of) == set(store._ready)


def odd_priority(token: Token) -> bool:
    """Certified per-token eligibility: odd priorities only."""
    return token.payload["p"] % 2 == 1


class TestIndexHoldsOnlyAcceptedTokens:
    """An arc's index holds only the ready tokens its `filter` accepts, decided once at deposit."""

    def test_rejected_tokens_are_not_indexed_and_reads_never_refilter(self):
        place = Place("q")
        place.register_key_index(1, priority_key, even_filter)
        with count_calls(even_filter) as calls:
            for p in (5, 2, 9, 4, 0, 7, 6):
                place.deposit(Token(payload={"p": p}))
            index = place._store.key_index(1)
            assert sorted(key for key, _ in index._entries) == [0, 2, 4, 6]
            assert len(index) == len(index._entry_of) == 4
            assert calls[0] == 7, "the filter runs once per deposit"
            assert [t.payload["p"] for t in place.peek_by_key(1, 10, even_filter)] == [0, 2, 4, 6]
            assert calls[0] == 7, "reads walk only accepted entries and never call the filter"

    @pytest.mark.parametrize("predicate", [None, odd_priority], ids=["none", "another"])
    def test_a_read_for_another_predicate_falls_back(self, predicate):
        """The index lacks the tokens its filter rejected, so it cannot answer for another predicate."""
        place = Place("q")
        place.register_key_index(1, priority_key, even_filter)
        for p in range(6):
            place.deposit(Token(payload={"p": p}))
        assert place.peek_by_key(1, 10, predicate) is None
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, even_filter)] == [0, 2, 4]

    def test_a_key_that_raises_only_on_rejected_tokens_leaves_the_index_serving(self):
        """A rejected token is never keyed, so a key that cannot handle it never fails."""
        place = Place("q")
        place.register_key_index(1, priority_key, not_hidden)
        place.deposit(Token(payload={"hidden": True}))  # priority_key would raise KeyError
        for p in (3, 1, 2):
            place.deposit(Token(payload={"p": p}))
        assert not place.key_index_disabled(1)
        assert [t.payload["p"] for t in place.peek_by_key(1, 5, not_hidden)] == [1, 2, 3]

    def test_a_raising_filter_disables_the_index_and_is_reported(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        errors: list[Exception] = []
        net.on_error = lambda name, exc, tok: errors.append(exc)
        arc = InputArc("in", key=priority_key, filter=even_filter)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True
        bad = Token(payload={})  # even_filter raises KeyError on it
        net.deposit("in", bad)
        index = place._store.key_index(id(arc))
        assert index.disabled and index._bad_seq == place._store._seq_of[id(bad)]
        net.deposit("in", Token(payload={"p": 2}))
        net.drive_to_quiescence(inline_actions=True)
        assert len(errors) == 1, "the fallback meets the raising filter and reports it once"
        assert "disabled that arc's place key-index" in str(errors[0])
        assert len(net.places["out"]) == 0

        place.retrieve_specific([bad])
        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 1
        net.deposit("in", Token(payload={"p": 4}))
        net.drive_to_quiescence(inline_actions=True)
        assert not index.disabled, "the index re-arms once the bad token is gone"
        assert len(net.places["out"]) == 2

    def test_reassigning_the_arc_filter_rebuilds_the_index(self):
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        arc = InputArc("in", key=priority_key, filter=even_filter)
        net.add_transition(Transition("t", inputs=[arc], outputs=[], action=lambda toks: toks))
        place = net.places["in"]
        for p in range(6):
            net.deposit("in", Token(payload={"p": p}))
        net._ensure_key_index(arc, place)
        assert [t.payload["p"] for t in place.peek_by_key(id(arc), 6, arc.filter)] == [0, 2, 4]

        arc.filter = odd_priority
        net._ensure_key_index(arc, place)
        assert [t.payload["p"] for t in place.peek_by_key(id(arc), 6, arc.filter)] == [1, 3, 5]

        arc.filter = None
        net._ensure_key_index(arc, place)
        assert [t.payload["p"] for t in place.peek_by_key(id(arc), 6)] == [0, 1, 2, 3, 4, 5]

    @pytest.mark.parametrize(
        "remove",
        [
            pytest.param(lambda place, tokens: place.retrieve(7), id="retrieve"),
            pytest.param(lambda place, tokens: place.retrieve_specific(tokens[2:15]), id="retrieve_specific"),
            pytest.param(lambda place, tokens: place.retrieve_all(), id="retrieve_all"),
            pytest.param(lambda place, tokens: place._store.drop(place._store._seq_of[id(tokens[3])]), id="drop"),
        ],
    )
    def test_every_removal_path_keeps_exactly_the_accepted_ready_tokens(self, remove, monkeypatch):
        monkeypatch.setattr(places_module, "_SORTED_LOAD", 2)
        place = Place("q")
        place.register_key_index(1, priority_key, even_filter)
        tokens = [Token(payload={"p": (i * 7) % 20}) for i in range(20)]
        for token in tokens:
            place.deposit(token)
        remove(place, tokens)
        store = place._store
        index = store.key_index(1)
        accepted = {seq for seq, token in store._ready.items() if even_filter(token)}
        assert set(index._entry_of) == accepted == {seq for _, seq in index._entries}
        expected = sorted((t for s, t in store._ready.items() if s in accepted), key=priority_key)
        assert place.peek_by_key(1, 20, even_filter) == expected


#: Rebound by `TestFilterAnswersThatChange`, as a late-bound threshold would be.
_THRESHOLD = 5


def under_threshold(token: Token) -> bool:
    """Accept a token whose priority is below the module-level `_THRESHOLD`, read at call time."""
    return token.payload["p"] < _THRESHOLD


class _Job:
    """A mutable object held in a frozen payload, as a job with a cancel flag would be."""

    def __init__(self, ready: bool = True) -> None:
        self.ready = ready

    def __hash__(self) -> int:
        return id(self)


def job_ready(token: Token) -> bool:
    return token.payload["job"].ready


def job_ready_or_absent(token: Token) -> bool:
    return "job" not in token.payload or token.payload["job"].ready


@contextlib.contextmanager
def count_calls(fn):
    """Count the calls to the Python function *fn* inside the block, without wrapping it.

    A wrapper that counts would itself read changing state, and the index would then filter
    every token at read (see `_KeyIndex`), which is not what these tests measure.
    """
    calls = [0]
    code = fn.__code__

    def profile(frame, event, arg):
        if event == "call" and frame.f_code is code:
            calls[0] += 1

    previous = sys.getprofile()
    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


class TestFilterAnswersThatChange:
    """A filter's answer can change after deposit, and the index serves what a live filter would.

    Each case fires as 0.8.0 does, where the filter ran on every read.
    """

    @staticmethod
    def _net(filter_fn) -> "tuple[PetriNet, InputArc]":
        net = PetriNet(max_workers=1)
        net.add_place(Place("in"))
        net.add_place(Place("out"))
        arc = InputArc("in", key=priority_key, filter=filter_fn)
        net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
        return net, arc

    @staticmethod
    def _fired(net: PetriNet) -> list[int]:
        net.drive_to_quiescence(inline_actions=True)
        return sorted(t.payload["p"] for t in net.places["out"].tokens)

    def test_a_job_cancelled_while_waiting_is_skipped_and_the_rest_fire(self):
        net, arc = self._net(job_ready)
        jobs = [_Job() for _ in range(10)]
        for p, job in enumerate(jobs):
            net.deposit("in", Token(payload={"p": p, "job": job}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        jobs[0].ready = False
        assert self._fired(net) == list(range(1, 10))
        assert not net.places["in"].key_index_disabled(id(arc))

    def test_a_job_that_becomes_ready_after_deposit_fires(self):
        net, arc = self._net(job_ready)
        jobs = [_Job(ready=p != 3) for p in range(10)]
        for p, job in enumerate(jobs):
            net.deposit("in", Token(payload={"p": p, "job": job}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        assert self._fired(net) == [p for p in range(10) if p != 3]
        jobs[3].ready = True
        net.deposit("in", Token(payload={"p": 10, "job": _Job()}))
        assert self._fired(net) == list(range(11))

    def test_raising_a_rebound_threshold_admits_the_tokens_waiting(self, monkeypatch):
        net, arc = self._net(under_threshold)
        place = net.places["in"]
        for p in range(10):
            net.deposit("in", Token(payload={"p": p}))
        assert net._ensure_key_index(arc, place) is True
        assert self._fired(net) == [0, 1, 2, 3, 4]
        monkeypatch.setattr(sys.modules[__name__], "_THRESHOLD", 10)
        net.deposit("in", Token(payload={"p": 10}))
        assert self._fired(net) == list(range(10))
        assert [t.payload["p"] for t in place.tokens] == [10]

    def test_lowering_a_rebound_threshold_holds_back_tokens_already_accepted(self, monkeypatch):
        place = Place("q")
        place.register_key_index(1, priority_key, under_threshold)
        for p in range(8):
            place.deposit(Token(payload={"p": p}))
        monkeypatch.setattr(sys.modules[__name__], "_THRESHOLD", 2)
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, under_threshold)] == [0, 1]

    def test_a_deposit_between_two_rebindings_is_classified_again(self, monkeypatch):
        """A rebinding that is undone before any read still rebuilds: a deposit saw it."""
        place = Place("q")
        place.register_key_index(1, priority_key, under_threshold)
        for p in (1, 6):
            place.deposit(Token(payload={"p": p}))
        module = sys.modules[__name__]
        monkeypatch.setattr(module, "_THRESHOLD", 10)
        place.deposit(Token(payload={"p": 7}))  # accepted while the threshold is 10
        monkeypatch.setattr(module, "_THRESHOLD", 5)
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, under_threshold)] == [1]

    def test_a_rebound_closure_variable_is_seen(self):
        place = Place("q")
        limit = 3

        def below_limit(token: Token) -> bool:
            return token.payload["p"] < limit

        place.register_key_index(1, priority_key, below_limit)
        for p in range(6):
            place.deposit(Token(payload={"p": p}))
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, below_limit)] == [0, 1, 2]
        limit = 5
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, below_limit)] == [0, 1, 2, 3, 4]

    def test_reads_rebuild_nothing_while_nothing_is_rebound(self, monkeypatch):
        builds: list[int] = []
        original = places_module._KeyIndex.build

        def counting_build(self, ready):
            builds.append(len(ready))
            return original(self, ready)

        monkeypatch.setattr(places_module._KeyIndex, "build", counting_build)
        place = Place("q")
        place.register_key_index(1, priority_key, under_threshold)
        for p in range(10):
            place.deposit(Token(payload={"p": p}))
            place.peek_by_key(1, 3, under_threshold)
        assert builds == [0], "only the registration builds"
        place.retrieve(2)
        place.peek_by_key(1, 3, under_threshold)
        assert builds == [0]

    def test_a_rebuild_reuses_the_keys_it_holds(self, monkeypatch):
        keyed: list[int] = []

        def counting_key(token: Token) -> int:
            keyed.append(token.payload["p"])
            return token.payload["p"]

        place = Place("q")
        place.register_key_index(1, counting_key, under_threshold)
        for p in range(8):
            place.deposit(Token(payload={"p": p}))
        assert sorted(keyed) == [0, 1, 2, 3, 4]
        monkeypatch.setattr(sys.modules[__name__], "_THRESHOLD", 7)
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, under_threshold)] == list(range(7))
        assert place._store.key_index(1)._all_live, "the index filters at read from the first rebinding"
        assert sorted(keyed) == list(range(8)), "each token is keyed once: the rebuild reuses the keys it held"

    def test_only_tokens_with_a_mutable_payload_are_filtered_at_read(self):
        place = Place("q")
        place.register_key_index(1, priority_key, job_ready_or_absent)
        for p in range(6):
            place.deposit(Token(payload={"p": p}))
        place.deposit(Token(payload={"p": 6, "job": _Job(ready=False)}))
        index = place._store.key_index(1)
        assert len(index._live) == 1 and not index._all_live
        with count_calls(job_ready_or_absent) as calls:
            assert [t.payload["p"] for t in place.peek_by_key(1, 10, job_ready_or_absent)] == list(range(6))
        assert calls[0] == 1, "the read runs the filter on the one mutable payload only"

    def test_a_filter_whose_reads_cannot_be_listed_runs_at_every_read(self):
        class Gate:
            def __init__(self) -> None:
                self.limit = 2

            def accept(self, token: Token) -> bool:
                return token.payload["p"] < self.limit

        gate = Gate()
        place = Place("q")
        place.register_key_index(1, priority_key, gate.accept)
        for p in range(5):
            place.deposit(Token(payload={"p": p}))
        index = place._store.key_index(1)
        assert index._all_live and len(index) == 5
        accept = index.accept
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, accept)] == [0, 1]
        gate.limit = 4
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, accept)] == [0, 1, 2, 3]

    def test_live_tokens_leave_the_live_set_with_their_entries(self):
        place = Place("q")
        place.register_key_index(1, priority_key, job_ready)
        tokens = [Token(payload={"p": p, "job": _Job()}) for p in range(6)]
        for token in tokens:
            place.deposit(token)
        index = place._store.key_index(1)
        place.retrieve(2)
        place.retrieve_specific([tokens[4]])
        assert index._live == set(index._entry_of) and len(index._live) == 3
        place.retrieve_all()
        assert index._live == set() == set(index._entry_of)


#: Rebound by `TestWatchedFilterEdgeCases`: a global the filter reads that starts unset.
_BLOCKED: "set[int] | None" = None

#: Rebound by `TestWatchedFilterEdgeCases`: a limit of ``None`` makes the filter raise.
_LIMIT: "int | None" = None

#: A global that shares its name with the attribute filters read (`t.payload`).
payload: object = None


def not_blocked(token: Token) -> bool:
    return _BLOCKED is None or token.payload["p"] not in _BLOCKED


def under_limit(token: Token) -> bool:
    return token.payload["p"] < _LIMIT  # TypeError while `_LIMIT` is None


class FlagStr(str):
    """A `str` whose instances carry a mutable flag, so a payload holding one is not frozen."""

    halted = False


@dataclasses.dataclass(frozen=True)
class JobToken(Token):
    """A `Token` subclass with a field of its own that holds a mutable object."""

    job: object = None


class _Colour(enum.Enum):
    RED = 1


def _drive(net: PetriNet) -> list[int]:
    net.drive_to_quiescence(inline_actions=True)
    return sorted(t.payload["p"] for t in net.places["out"].tokens)


def _keyed_net(filter_fn, errors: "list[Exception] | None" = None, key=priority_key) -> "tuple[PetriNet, InputArc]":
    net = PetriNet(max_workers=1)
    net.add_place(Place("in"))
    net.add_place(Place("out"))
    if errors is not None:
        net.on_error = lambda name, exc, tok: errors.append(exc)
    arc = InputArc("in", key=key, filter=filter_fn)
    net.add_transition(Transition("t", inputs=[arc], outputs=[OutputArc("out")], action=lambda toks: toks))
    return net, arc


class _MutableTz(datetime.tzinfo):
    """A `tzinfo` of the user's own, which may hold state."""

    def utcoffset(self, dt):
        return datetime.timedelta(0)


class TestWatchedFilterEdgeCases:
    """State a filter reads that can change without a rebinding makes the index filter at read."""

    def test_a_mutable_default_argument_is_filtered_at_read(self):
        halted: set[int] = set()
        net, arc = _keyed_net(lambda t, halted=halted: t.payload["p"] not in halted)
        for p in range(5):
            net.deposit("in", Token(payload={"p": p}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        assert net.places["in"]._store.key_index(id(arc))._all_live
        halted.add(0)
        assert _drive(net) == [1, 2, 3, 4]

    def test_a_set_bound_to_a_global_after_registration_is_filtered_at_read(self, monkeypatch):
        place = Place("q")
        place.register_key_index(1, priority_key, not_blocked)
        for p in range(4):
            place.deposit(Token(payload={"p": p}))
        blocked: set[int] = set()
        monkeypatch.setattr(sys.modules[__name__], "_BLOCKED", blocked)
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, not_blocked)] == [0, 1, 2, 3]
        blocked.add(0)  # changed in place: no rebinding to see
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, not_blocked)] == [1, 2, 3]

    def test_a_str_subclass_with_a_mutable_flag_is_filtered_at_read(self):
        net, arc = _keyed_net(lambda t: not t.payload["s"].halted)
        names = [FlagStr(f"n{p}") for p in range(5)]
        for p, name in enumerate(names):
            net.deposit("in", Token(payload={"p": p, "s": name}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        names[0].halted = True
        assert _drive(net) == [1, 2, 3, 4]

    def test_a_flag_on_an_enum_member_is_filtered_at_read(self):
        """An enum member is an ordinary object: a flag set on it can flip after deposit."""

        class Lane(enum.Enum):
            A = 1
            B = 2

        Lane.A.paused = Lane.B.paused = False
        net, arc = _keyed_net(lambda t: not t.payload["lane"].paused)
        for p in range(6):
            net.deposit("in", Token(payload={"p": p, "lane": Lane.A if p == 0 else Lane.B}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        Lane.A.paused = True
        assert _drive(net) == [1, 2, 3, 4, 5]

    def test_a_token_subclass_is_filtered_at_read(self):
        net, arc = _keyed_net(lambda t: t.job.ready)
        jobs = [_Job() for _ in range(5)]
        for p, job in enumerate(jobs):
            net.deposit("in", JobToken(payload={"p": p}, job=job))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        jobs[0].ready = False
        assert _drive(net) == [1, 2, 3, 4]

    @pytest.mark.parametrize(
        "value",
        [
            datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            datetime.date(2026, 1, 1),
            datetime.timedelta(seconds=3),
            decimal.Decimal("1.5"),
            fractions.Fraction(1, 3),
            uuid.UUID(int=7),
            (1, ("a", frozenset({2}))),
        ],
        ids=["datetime", "date", "timedelta", "Decimal", "Fraction", "UUID", "nested"],
    )
    def test_common_immutable_payload_values_are_filtered_at_deposit(self, value):
        place = Place("q")
        place.register_key_index(1, priority_key, even_filter)
        for p in range(6):
            place.deposit(Token(payload={"p": p, "v": value}))
        index = place._store.key_index(1)
        assert not index._live and len(index) == 3

    @pytest.mark.parametrize(
        "value",
        [FlagStr("x"), [1], (1, _Job()), datetime.datetime(2026, 1, 1, tzinfo=_MutableTz()), _Colour.RED],
        ids=["str-subclass", "list", "tuple-holding-an-object", "custom-tzinfo", "enum-member"],
    )
    def test_is_deeply_frozen_rejects_what_can_change(self, value):
        assert not is_deeply_frozen(value)


class TestReadBindings:
    """`read_bindings` lists only what a rebinding can change, or gives up."""

    def test_attribute_names_are_not_recorded_as_globals(self):
        names = {name for _, name, _ in read_bindings(even_filter)}
        assert "payload" not in names

    def test_globals_closures_and_followed_helpers_are_recorded(self):
        limit = 3

        def helper(token: Token) -> bool:
            return token.payload["p"] < _THRESHOLD

        def accept(token: Token) -> bool:
            return helper(token) and token.payload["p"] < limit

        bindings = read_bindings(accept)
        assert bindings is not None
        assert {name for _, name, _ in bindings} >= {"_THRESHOLD"}
        assert any(name is None and value == 3 for _, name, value in bindings)

    @pytest.mark.parametrize(
        "make",
        [
            lambda: lambda t, seen=set(): t in seen,
            lambda: lambda t, *, seen=[]: t in seen,
            lambda: lambda t: t in _MUTABLE_GLOBAL,
            lambda: _Gate().accept,
            lambda: len,
        ],
        ids=["set-default", "list-kwdefault", "mutable-global", "method-of-mutable-object", "not-a-function"],
    )
    def test_reads_that_can_change_in_place_give_up(self, make):
        assert read_bindings(make()) is None

    def test_a_module_builtin_counts_as_fixed(self):
        assert read_bindings(lambda t: math.floor(t.payload["p"]) > 0) is None  # `math` is a module
        floor = math.floor
        assert read_bindings(lambda t: floor(t.payload["p"]) > 0) is not None


_MUTABLE_GLOBAL: list[int] = []


class _Gate:
    def accept(self, token: Token) -> bool:
        return True


class TestRebindingCost:
    """A rebinding costs at most one rebuild, and an unrelated one costs none."""

    @staticmethod
    def _counting_builds(monkeypatch) -> list[int]:
        builds: list[int] = []
        original = places_module._KeyIndex.build

        def counting_build(self, ready):
            builds.append(len(ready))
            return original(self, ready)

        monkeypatch.setattr(places_module._KeyIndex, "build", counting_build)
        return builds

    def test_rebinding_a_global_named_like_an_attribute_rebuilds_nothing(self, monkeypatch):
        builds = self._counting_builds(monkeypatch)
        place = Place("q")
        place.register_key_index(1, priority_key, even_filter)
        module = sys.modules[__name__]
        for p in range(50):
            monkeypatch.setattr(module, "payload", {"p": p})
            place.deposit(Token(payload={"p": p}))
            place.peek_by_key(1, 1, even_filter)
        assert len(builds) == 1, "only the registration builds"
        assert not place._store.key_index(1)._all_live

    def test_a_variable_rebound_every_step_rebuilds_once(self, monkeypatch):
        builds = self._counting_builds(monkeypatch)
        place = Place("q")
        place.register_key_index(1, priority_key, under_threshold)
        module = sys.modules[__name__]
        for p in range(50):
            monkeypatch.setattr(module, "_THRESHOLD", p)
            place.deposit(Token(payload={"p": p}))
            assert [t.payload["p"] for t in place.peek_by_key(1, 100, under_threshold)] == list(range(p))
        assert len(builds) == 2, "the registration, then one switch to filtering at read"


class TestFilterFaultsAfterTheChange:
    def test_a_filter_raising_at_read_is_reported_not_raised(self):
        """A token filtered at read (a mutable payload) whose filter raises stops the arc and reports once."""
        errors: list[Exception] = []
        net, arc = _keyed_net(even_filter, errors, key=k_key)
        for p in (2, 4):
            net.deposit("in", Token(payload={"k": p, "p": p, "job": _Job()}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        net.deposit("in", Token(payload={"k": 0, "job": _Job()}))  # even_filter raises KeyError at read
        assert _drive(net) == []
        assert len(errors) == 1
        assert net.places["in"].key_index_disabled(id(arc))

    def test_a_raising_filter_with_a_datetime_payload_is_reported_not_raised(self):
        errors: list[Exception] = []
        net, arc = _keyed_net(even_filter, errors, key=k_key)
        when = datetime.datetime(2026, 1, 1)
        for p in (2, 4):
            net.deposit("in", Token(payload={"k": p, "p": p, "at": when}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        net.deposit("in", Token(payload={"k": 0, "at": when}))
        assert _drive(net) == []
        assert len(errors) == 1

    def test_a_second_bad_token_is_reported_while_a_rejected_one_waits(self):
        errors: list[Exception] = []
        net, arc = _keyed_net(even_filter, errors)
        net.deposit("in", Token(payload={"p": 1}))  # rejected for good
        bad = Token(payload={})
        net.deposit("in", bad)
        _drive(net)
        assert len(errors) == 1
        net.places["in"].retrieve_specific([bad])
        net.deposit("in", Token(payload={"p": 2}))
        assert _drive(net) == [2]
        net.deposit("in", Token(payload={}))
        net.deposit("in", Token(payload={"p": 4}))
        _drive(net)
        assert len(errors) == 2, "the second bad token is a new fault"

    def test_fixing_a_variable_the_filter_raised_on_rearms_the_index(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("q")
        place.register_key_index(1, priority_key, under_limit)
        for p in range(10):
            place.deposit(Token(payload={"p": p}))
        index = place._store.key_index(1)
        assert index.disabled and index._bad_in_accept
        assert place.rearm_key_index(1) is False, "nothing has changed yet"
        monkeypatch.setattr(sys.modules[__name__], "_LIMIT", 4)
        assert place.rearm_key_index(1) is True
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, under_limit)] == [0, 1, 2, 3]

    def test_a_filter_fault_with_nothing_rebound_waits_for_its_token(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("q")
        place.register_key_index(1, priority_key, under_threshold)
        place.deposit(Token(payload={"p": 1}))
        place.deposit(Token(payload={"p": "x"}))  # under_threshold raises TypeError comparing "x" < 5
        place.deposit(Token(payload={"p": 2}))
        index = place._store.key_index(1)
        assert index.disabled and index._bad_in_accept
        assert place.rearm_key_index(1) is False, "nothing it reads was rebound"

    def test_a_key_fault_waits_for_its_token_even_after_a_rebinding(self, monkeypatch):
        """Rebinding what the filter reads cannot fix a key that raises: the gate holds."""
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("q")
        place.register_key_index(1, k_key, under_threshold)
        place.deposit(Token(payload={"p": 1, "k": 1}))
        place.deposit(Token(payload={"p": 2}))  # accepted, then k_key raises KeyError
        index = place._store.key_index(1)
        assert index.disabled and not index._bad_in_accept
        monkeypatch.setattr(sys.modules[__name__], "_THRESHOLD", 9)
        builds = TestRebindingCost._counting_builds(monkeypatch)
        assert place.rearm_key_index(1) is False
        assert builds == [], "no rebuild while the token its key raised on waits"

    def test_fixing_the_variable_rearms_under_the_default_rate_limit(self, monkeypatch):
        """An attempt refused by the rate limit must not use up the rebinding."""
        place = Place("q")
        place.register_key_index(1, priority_key, under_limit)
        for p in range(10):
            place.deposit(Token(payload={"p": p}))
        monkeypatch.setattr(sys.modules[__name__], "_LIMIT", 4)
        assert place.rearm_key_index(1) is False, "the first rebuild is not due yet"
        for p in range(10, 10 + places_module._KEY_INDEX_REARM_MIN_DEPOSITS):
            place.deposit(Token(payload={"p": p}))
            place.rearm_key_index(1)
        assert not place._store.key_index(1).disabled
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, under_limit)] == [0, 1, 2, 3]

    def test_a_token_filtered_at_read_that_raised_rearms_once_the_filter_stops(self, monkeypatch):
        monkeypatch.setattr(places_module, "_KEY_INDEX_REARM_MIN_DEPOSITS", 0)
        place = Place("q")
        place.register_key_index(1, k_key, job_ready)
        job = _Job()
        del job.ready  # job_ready raises AttributeError at read
        for k in range(3):
            place.deposit(Token(payload={"k": k, "job": job if k == 0 else _Job()}))
        assert place.peek_by_key(1, 3, job_ready) is None
        index = place._store.key_index(1)
        assert index.disabled and index._bad_in_accept
        job.ready = True
        assert place.rearm_key_index(1) is True, "the rebuild does not run the filter on that token"
        assert len(place.peek_by_key(1, 3, job_ready)) == 3


class TestOtherReviewFixes:
    def test_an_interrupted_drop_all_leaves_the_index_disabled(self, monkeypatch):
        place = Place("q")
        place.register_key_index(1, priority_key)
        for p in range(4):
            place.deposit(Token(payload={"p": p}))
        real = places_module._TokenStore.drop
        calls = [0]

        def flaky(self, seq):
            calls[0] += 1
            if calls[0] == 3:
                raise KeyboardInterrupt
            return real(self, seq)

        monkeypatch.setattr(places_module._TokenStore, "drop", flaky)
        with pytest.raises(KeyboardInterrupt):
            place._store.drop_all()
        assert len(place) == 2
        assert place.peek_by_key(1, 10) is None, "fall back rather than read 'no tokens'"

    def test_a_bound_method_filter_matches_on_each_access(self):
        class Gate:
            def ok(self, token: Token) -> bool:
                return token.payload["p"] > 0

        gate = Gate()
        place = Place("q")
        place.register_key_index(1, priority_key, gate.ok)
        for p in range(3):
            place.deposit(Token(payload={"p": p}))
        assert [t.payload["p"] for t in place.peek_by_key(1, 10, gate.ok)] == [1, 2]
        index = place._store.key_index(1)
        place.register_key_index(1, priority_key, gate.ok)
        assert place._store.key_index(1) is index, "re-registering the same method keeps the index"


class TestOneReportPerFilterFault:
    """A filter that raises on many tokens reports once while those tokens drain."""

    @pytest.mark.parametrize("keyed", [False, True], ids=["unkeyed", "keyed"])
    def test_a_filter_raising_on_every_token_reports_once_while_they_drain(self, keyed):
        errors: list[str] = []
        net = PetriNet(max_workers=1)
        for name in ("in", "a", "b"):
            net.add_place(Place(name))
        net.on_error = lambda name, exc, token: errors.append(name)
        arc = InputArc("in", filter=under_limit, key=priority_key if keyed else None)
        net.add_transition(Transition("filtered", inputs=[arc], outputs=[OutputArc("a")], action=lambda x: x))
        net.add_transition(Transition("drain", inputs=[InputArc("in")], outputs=[OutputArc("b")], action=lambda x: x))
        for p in range(50):
            net.deposit("in", Token(payload={"p": p}))
        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["b"]) == 50
        assert errors.count("filtered") == 1

    def test_an_uncertified_filter_is_not_run_again_to_find_witnesses(self, monkeypatch):
        calls: list[int] = []

        def counting_filter(token: Token) -> bool:  # reads a mutable list, so not certified
            calls.append(token.payload.get("p", -1))
            return token.payload["p"] > 0

        reruns: list[int] = []
        real = PetriNet._filter_raisers
        monkeypatch.setattr(
            PetriNet, "_filter_raisers", staticmethod(lambda arc, pool: reruns.append(1) or real(arc, pool))
        )
        errors: list[Exception] = []
        net, arc = _keyed_net(counting_filter, errors, key=None)
        assert not certify(counting_filter).certified
        net.deposit("in", Token(payload={}))
        net.deposit("in", Token(payload={"p": 1}))
        net.drive_to_quiescence(inline_actions=True)
        assert len(errors) == 1 and reruns == []

    def test_a_certified_filter_is_run_again_once_per_report(self, monkeypatch):
        reruns: list[int] = []
        real = PetriNet._filter_raisers
        monkeypatch.setattr(
            PetriNet, "_filter_raisers", staticmethod(lambda arc, pool: reruns.append(1) or real(arc, pool))
        )
        errors: list[Exception] = []
        net, arc = _keyed_net(even_filter, errors, key=None)
        net.deposit("in", Token(payload={}))
        for _ in range(5):
            net.deposit("in", Token(payload={"p": 2}))
            net.drive_to_quiescence(inline_actions=True)
        assert len(errors) == 1 and reruns == [1]


def _settings() -> None:
    """A helper function that carries a setting as an attribute, read by `under_setting`."""


_settings.limit = 3  # type: ignore[attr-defined]


def under_setting(token: Token) -> bool:
    return token.payload["p"] < _settings.limit  # type: ignore[attr-defined]


class TestFifthReviewRound:
    def test_a_setting_stored_on_a_helper_function_is_filtered_at_read(self, monkeypatch):
        monkeypatch.setattr(_settings, "limit", 3, raising=False)
        net, arc = _keyed_net(under_setting)
        assert net._ensure_key_index(arc, net.places["in"]) is True
        for p in range(10):
            net.deposit("in", Token(payload={"p": p}))
        assert _drive(net) == [0, 1, 2]
        _settings.limit = 100  # type: ignore[attr-defined]
        assert _drive(net) == list(range(10))

    def test_read_bindings_gives_up_on_a_function_with_attributes(self):
        def helper() -> int:
            return 1

        assert read_bindings(lambda t: helper() > 0) is not None
        helper.flag = True  # type: ignore[attr-defined]
        assert read_bindings(lambda t: helper() > 0) is None
        assert read_bindings(under_setting) is None

    def test_shared_frozen_containers_are_walked_once(self):
        value: object = (1, "a")
        for _ in range(24):  # 2**24 paths through 25 objects: seconds if each path is walked
            value = (value, value)
        start = time.perf_counter()
        assert is_deeply_frozen(value)
        assert time.perf_counter() - start < 1.0

    def test_an_arc_reassigned_to_an_uncertified_filter_drops_its_index(self):
        net, arc = _keyed_net(even_filter)
        place = net.places["in"]
        assert net._ensure_key_index(arc, place) is True
        assert place._store.key_index(id(arc)) is not None

        state = {"seen": []}

        def uncertified(token: Token) -> bool:  # reads a mutable dict, so not certified
            state["seen"].append(1)
            return True

        arc.filter = uncertified
        assert net._ensure_key_index(arc, place) is False
        assert place._store.key_index(id(arc)) is None, "deposits must stop filtering for it"
        for p in range(5):
            net.deposit("in", Token(payload={"p": p}))
        assert state["seen"] == []

    def test_an_uncertified_filter_keeps_the_whole_pool_as_witnesses(self):
        """As documented on `InputArc.filter`: a rejected token keeps its later fault quiet."""
        errors: list[Exception] = []
        state = {"calls": 0}

        def uncertified_even(token: Token) -> bool:
            state["calls"] += 1
            return token.payload["p"] % 2 == 0

        net, arc = _keyed_net(uncertified_even, errors, key=None)
        net.deposit("in", Token(payload={"p": 1}))  # rejected for good
        bad = Token(payload={})
        net.deposit("in", bad)
        _drive(net)
        net.places["in"].retrieve_specific([bad])
        net.deposit("in", Token(payload={"p": 2}))
        assert _drive(net) == [2]
        net.deposit("in", Token(payload={}))
        _drive(net)
        assert len(errors) == 1

    def test_a_raising_filter_on_a_token_filtered_at_read_lets_the_tokens_ahead_fire(self):
        errors: list[Exception] = []
        net, arc = _keyed_net(even_filter, errors, key=k_key)
        for k in range(5):
            net.deposit("in", Token(payload={"k": k, "p": 2 * k, "job": _Job()}))
        assert net._ensure_key_index(arc, net.places["in"]) is True
        net.deposit("in", Token(payload={"k": 99, "job": _Job()}))  # keyed last; even_filter raises on it
        net.drive_to_quiescence(inline_actions=True)
        assert len(net.places["out"]) == 5, "the good tokens keyed ahead of it fire first"
        assert len(errors) == 1
