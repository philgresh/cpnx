# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- **A keyed arc with a `filter` no longer reads past the tokens it rejects**
  ([#93](https://github.com/philgresh/cpnx/issues/93) §2). A certified `InputArc.key` is
  served from an index on the place (`places._KeyIndex`). It was a min-heap over every ready
  token, so a read popped every token the arc's `filter` rejected and pushed it back
  afterwards, at O(log n) each. Each arc's index now leaves out the tokens its `filter`
  rejects at deposit, which is every token whose answer cannot change (below), and keeps the
  rest in a sorted sequence (`places._SortedEntries`: a list of sorted sublists of up to
  about 2,000 entries, stdlib-only). A read takes tokens from the front without meeting a
  token rejected at deposit: reading one token with 10,000 rejected ones in the place went
  from ~7,700 µs to ~0.8 µs, and a keyed drain behind 10,000 rejected tokens from ~6,300 µs to
  ~130 µs per firing, the same as with none. Because a token rejected at deposit is never
  keyed, a `key` that cannot handle it, or cannot be compared with the others, no longer
  disables the index; until now that fell back to the per-firing sort without a word. A token
  filtered at read (below) is still keyed, as every token was.
  Deposits into a keyed place cost a sorted insert instead of a heap push, and each token's
  entry is now deleted when it leaves (below): a deposit costs about 0.4 µs more at 1,000
  tokens and 2 µs more at 100,000. The `(key, seq)` order, ties in insertion order, is
  unchanged, as are the self-disabling on a raising key and the rate-limited re-arm.
  `benchmarks/bench_key_index.py` measures both sides.

  The filter's answer stays live, as it was when every read ran it. The index filters a
  token at deposit only when its answer cannot change: a plain `Token` whose payload holds
  only immutable values, by exact type (numbers, strings, `datetime` values, `Decimal`,
  `UUID` and frozen containers of these, but not enum members, numpy scalars or other
  classes' instances), read by a filter whose variables and default arguments are immutable
  too. Any other token, such as one holding a job whose
  `cancelled` flag flips while it waits, a `str` subclass with a flag or a `Token` subclass,
  is indexed whatever the filter says and filtered at every read, as before; so is every
  token once a variable the filter reads has been rebound, after one rebuild that reuses the
  keys the index holds. So waiting jobs still fire when an earlier one is cancelled, a token
  the filter rejected at deposit still fires once it would accept it, and a filter whose
  limit was `None` serves from the index again once the limit is set. A token filtered at
  read costs what it did in 0.8.0, so the speed-up above is for tokens filtered at deposit.

  `Place.register_key_index` takes the arc's filter as a new `accept` argument, and
  `Place.peek_by_key` on an index registered with one answers only for that filter (compared
  with `==`, so a bound method matches): with another predicate, or none, it returns `None`,
  since the tokens the filter rejected are not in it.

  **A `filter` that raises now stops a keyed arc as soon as the token it raises on is
  deposited**, when the index filters that token at deposit (for one filtered at read, the
  good tokens keyed ahead of it fire first, as in 0.8.0). The index runs the filter at
  deposit, so the raise disables it, and the per-firing sort that takes over meets the same
  token, reports once through `on_error`, and leaves the arc unsatisfiable until the token
  leaves, as the `InputArc.filter` docs have always said. With five good tokens ahead of one
  the filter raises on at deposit, 0.8.0 fired the five and then raised `KeyError` out of
  `drive_to_quiescence()`; now none fire. With a token filtered at read, the five fire and the
  fault is then reported, not raised.

  **Incomparable keys among the accepted tokens are now met at deposit.** A sorted insert
  compares a new key with its neighbours, wherever it sorts, so two waiting tokens whose keys
  cannot be compared, such as `(9, None)` and `(9, 2.0)`, disable the index as soon as the
  second is deposited, if the arc's `filter` accepts both (or it has none). The heap met such
  a pair only once a read got that deep. The per-firing sort that takes over meets the pair
  too, so the arc stops while both wait, even with lower keys ahead of them, and reports the
  fault once through `on_error`. With 1,000 lower keys ahead of the pair, 0.8.0 fired 975 of
  them and then raised `TypeError` out of `drive_to_quiescence()`; now none fire. A `filter`
  that rejects one of the pair keeps it out of the index, which then keeps serving. So does a
  comparable stand-in stored in the token itself, such as `math.inf` for a missing deadline.
  Compare against it with a literal (`deadline < 1e308`), not `math.inf`: a `key` or
  `filter` that reads the `math` module does not certify, and an uncertified one is never
  indexed. The `InputArc.key` docs now say a key must order every token the filter accepts.

### Fixed

- **A second fault in a certified `filter` is reported even while a token it rejects waits.**
  A selection fault reports once and then stays quiet while any token it was seen with is
  still in the place. A filter fault was seen with every token the filter was handed, so a
  token the filter simply rejects, waiting for good, kept a later fault on the same arc
  silent: after the first bad token was reported and removed, a second one stopped the arc
  with no report. A new report from a certified filter now records only the tokens the filter
  raises on, found with one extra pass when the report is made, so a later bad token is a new
  report, while a filter that raises on every token still reports once as those tokens drain.
  An uncertified filter is not run again, so its reports keep the old rule.

- **A keyed place drained some other way no longer grows its key index without bound**
  ([#93](https://github.com/philgresh/cpnx/issues/93), §1). The key index deleted lazily: a
  consumed token's entry was dropped only when it reached the top of the heap during a keyed
  read. A place with a keyed arc that was also drained by FIFO `retrieve`, `retrieve_specific`
  or another arc kept those entries, and their key objects, for good: 200,000 entries over 100
  live tokens after 200,000 steps, and still 183,111 with a keyed peek on every step. The key
  index now deletes a token's entry whenever a ready token leaves the place, however it
  leaves, so it always holds exactly the ready tokens it covers (see the sorted key index
  under **Changed**). The engine now re-arms an index it finds disabled even when no selection
  fault reported it. The timed
  heaps had the same leak in a place that always holds some timed token and loses them through
  `retrieve_specific` (100,000 entries over 100 live tokens after 100,000 steps); a timed
  deposit now compacts them if together they hold more than `2 * live + 64` entries, at
  amortized O(1) per deposit. Measured with the new `benchmarks/bench_rush_rail.py`, on a new
  opt-in cafe station (`build_cafe(rush_rail=True)`): a keyed queue that a FIFO runner also
  drains, held at 100 tickets. After 160,000 orders its heap held 32,095 entries (4.4 MiB); the
  key index now holds exactly the rail's 100 tickets (14 KiB). Time per order is unchanged
  within noise.

- **A keyed read that meets two incomparable keys falls back instead of raising.** A heap push
  compared a new key-index entry only with its ancestors, so two keys that cannot be compared,
  such as `(1, None)` and `(1, 2.0)`, could both be indexed as siblings. The next keyed read
  that brought them together raised `TypeError` out of `step()`, `run()` or
  `drive_to_quiescence()`, skipping `on_error` and the fallback path. A typical trigger is a
  `key` of `(priority, deadline)` with a `filter` of `deadline is not None` and one token
  waiting without a deadline. A keyed read now compares no keys at all, and an arc's index
  leaves out the tokens its `filter` rejects at deposit, so the token without a deadline is
  never keyed and never meets the others: the index keeps serving. (A token the index filters
  at read, such as one whose payload holds a mutable object, is keyed, and such a pair then
  disables the index while both wait.) Over 150 random streams of that shape,
  32 raised in 0.8.0 and none do now. Without such a filter the arc stops while the pair
  waits (see **Changed**); a comparable stand-in such as `math.inf` for `None` avoids that.

## [0.8.0] — 2026-11-13

### Changed

- **Building a transition no longer re-parses the module that defines its callables.** The
  purity check, the linter and the certifier each parsed the callable's whole source file and
  walked its whole tree for every guard, key, filter and action, on every transition built.
  They now share one parse per file (parsed again whenever the file's bytes change) and look
  each callable's node up once. One shared-place property-test example (a net built from a
  2,400-line test module) went from ~350 ms to ~1 ms, and the full test suite from ~5 min to
  ~20 s on 4 cores. Source files are now read as bytes, so a module with a PEP 263 coding
  cookie (e.g. `latin-1`) and non-ASCII text no longer makes the linter or the certifier raise
  `UnicodeDecodeError`, and the purity check takes its precise path on it instead of the
  stricter `getsource` fallback.

- **Two `consume_all` input arcs on one place are never enabled, and adding such a transition
  warns** ([#75](https://github.com/philgresh/cpnx/issues/75)). Each would drain what the
  other leaves. A guard-free `FIRST` transition of that shape used to fire, the first arc
  draining the place and the second taking nothing; with a guard or another policy it raised
  `ValueError`. Keep one of the two arcs.

- **A [`SubstitutionTransition`][cpnx.SubstitutionTransition] firing now fails loudly, runs one
  at a time, and keeps its parent busy until a failed firing has settled**
  ([#38](https://github.com/philgresh/cpnx/issues/38)). These come with the subnet restore
  under **Fixed** below:

  - **A subnet that does not reach quiescence now fails the firing.** That covers a wall-clock
    subnet still busy at `subnet_deadline_secs` (`TimeoutError`) and a logical-clock subnet that
    hits the `max_ticks` of the parent's `drive_to_quiescence` (`RuntimeError`). Each firing's
    subnet drive now gets the parent's `max_ticks` and `max_spins`; it used to run on the
    defaults, whatever the parent was given. Before, the parent took whatever
    had reached the output ports. If that was enough to commit, the leftover work came out in a
    later firing. The parent's `on_error` now reports why, where it used to get a "returned 0
    non-resource token(s)" error. A subnet left holding only tokens parked at
    `available_at = inf` has finished: nothing can ever fire, so the firing completes as before.
  - **While a failed firing's action is still running, its subnet is not settled.** The parent
    is not quiescent until it settles, so `run()` without a deadline waits for it, as it would
    for any running action in a flat net; `subnet_deadline_secs` bounds the firing, not the
    parent's `run()`. The next firing of the transition waits up to `subnet_deadline_secs` for
    it, then fails with `RuntimeError` without depositing anything, and that failure counts
    toward `max_retries`. Firings queued together share one wait, so a backlog behind a hung
    action does not hold shutdown for one deadline per order. To bound a subnet action that may hang, set `action_timeout_secs` on
    it. `subnet_deadline_secs=None` removes both bounds, so a hung subnet action then holds the
    transition and the parent's shutdown indefinitely. Any other value must be a positive real
    number (`TypeError` for a non-number, `ValueError` otherwise), is checked on assignment too,
    and is stored as a float.
  - **Firings of one `SubstitutionTransition` now run one at a time.** A firing selected while
    another is in progress waits for it on a worker thread. With `max_workers > 1`, concurrent
    firings shared the subnet's ports, so a firing could collect another's output. The surplus
    was dropped and the starved firing retried, so some orders were served twice and others
    never.
  - **A subnet that produces more outputs than the parent's active output arcs take now fails
    the firing** with `ValueError`, and the subnet is restored. The extra tokens used to be
    dropped silently. Plain transitions are unchanged.
  - **A port and socket that both declare a `color_set` must declare the same one.**
    `add_transition`, `add_place` and `validate` raise `ValueError`. An undeclared colour set
    still matches anything.
  - **A resource pool mapped as a port must have `capacity=0`, and a firing must hand back
    exactly the permit copies its ports were lent.** `add_transition` and `validate` raise
    `ValueError` for a pool port with permits of its own, and `add_transition`, `add_place` and
    `validate` raise it when only one of a port and its socket is a resource pool. A plain
    `Place(color_set={"resource"}, ...)` counts as not a pool here, although `ResourcePlace` is
    otherwise shorthand for one. A firing whose subnet keeps a borrowed permit, or returns
    permits the parent never lent, now fails with `ValueError` and the subnet is restored. See
    the shared-pool entry under **Fixed** below.
  - **A substitution transition cannot wrap the net it is in, or a net enclosing it, and one
    `SubstitutionTransition` cannot be in two nets at once.** `add_transition` raises
    `ValueError`. A substitution transition replaced by name in `add_transition` can then be
    added to another net. Reassigning a `SubstitutionTransition`'s `subnet` raises
    `AttributeError`; the engine used to pick the new subnet up at the next firing.

- **A certified callable may no longer close over a `frozenset` whose members are not themselves
  immutable.** `cpnx.certification` decides what a callable can close over and still earn the
  **inline** execution path — run directly under the engine lock, with no timeout — so that
  decision has to mean the closed-over value cannot change between firings. `frozenset` was
  trusted outright, but being frozen bounds what the *container* does, not what its members do:
  a `frozenset` requires only that its members be **hashable**, and every Python class is
  hashable by identity unless it says otherwise, so `frozenset({thing})` was accepted while
  `thing`'s attributes stayed live and observable from the guard. Frozen containers are now
  walked instead of trusted, which is what the code already claimed to do and what `tuple` and
  the frozen mappings already did.

  **This is a tightening, and it can change performance rather than behaviour.** A callable
  closing over such a `frozenset` now fails certification and runs on the executor instead of
  inline (~90× per evaluation), and an [`InputArc`][cpnx.InputArc] `key`/`filter` that does so
  loses its place's key index. Nothing is rejected that was previously accepted — certification
  only ever chooses *how* a callable runs, never *whether* — so no net stops working. A
  `frozenset` of scalars, tuples or other frozensets is unaffected, which covers the lookup-set
  idiom the arc and transition docs recommend; if you are hitting this, the closed-over set
  holds objects, and converting them to tuples or scalars restores the inline path.

### Added

- **`drive_to_quiescence(inline_actions=True)` runs each firing on the driving thread**
  ([#79](https://github.com/philgresh/cpnx/issues/79),
  [ADR 0012](https://github.com/philgresh/cpnx/blob/main/docs/adr/0012-inline-drive-actions.md)).
  The drive already keeps one firing in flight, so handing each action to the thread pool and
  spinning until it commits was pure overhead. Inline, the firings, commits, retries, dead
  letters and seeded draws happen in the same order, and substitution firings and their subnet
  drives run inline too. On #79's two-transition chain (5 000 tokens, 10 000 firings) the cost
  per firing drops from about 137 to about 50 µs, about 2.8×; `bench_timed_backlog.py`'s drive
  arm gains an `inline` column (about 1.5× there). It is opt-in because an inline action that
  blocks blocks the drive, and `max_spins` cannot cut it short; set `action_timeout_secs` on an
  action that can hang. A `KeyboardInterrupt` or `SystemExit` raised by an inline action
  hands its tokens back exactly as they were taken (no attempt counted, nothing dead-lettered,
  no permit cooldown) and propagates out of the drive. With `action_timeout_secs`, the action
  itself may still be running on its worker. Any other `BaseException` from an inline action,
  such as `asyncio.CancelledError`, fails the firing as usual (an attempt is counted, and it
  can dead-letter) and then propagates out of the drive. `step()`, `run()` and the default drive are unchanged.
- **`Transition.binding_selector` lets outside logic choose the tokens a transition binds**
  ([#80](https://github.com/philgresh/cpnx/issues/80),
  [ADR 0013](https://github.com/philgresh/cpnx/blob/main/docs/adr/0013-binding-selector.md)).
  The selector gets a read-only [`BindingView`][cpnx.BindingView] of the tokens each input arc
  could take (lazy, plus `groups`/`group` lookups served from a place index when the key
  certifies) and a `view.random` stream seeded from the net's seed, the transition and its
  firing count. It returns one choice per arc, or `None`. The engine checks that the tokens are
  available, distinct and pass the guard, then fires exactly those; an invalid choice is
  reported through `on_error` and does not fire. On #80's dispatcher (100 servers, 13 skills), a
  selector that picks uniformly among all eligible pairs costs about the same per firing at
  1 000, 2 000 and 4 000 waiting jobs (×0.96, ×1.01), while `RANDOM`'s roughly doubles to
  about 2.2× the selector's, and its
  first pick over 200 seeds ranges over the whole queue where `RANDOM`'s stays within the first
  10 jobs. `BindingPolicy` now documents that truncation. New benchmark:
  `benchmarks/bench_dispatch_selector.py`. `Place.holds_available` is new too.
- **`InputArc.join_key` joins input arcs on equal keys, and a join with no match no longer
  walks every candidate** ([#64](https://github.com/philgresh/cpnx/issues/64),
  [ADR 0010](https://github.com/philgresh/cpnx/blob/main/docs/adr/0010-equi-join-index.md)).
  Every input arc of a transition that sets `join_key` must agree on it, so a binding is
  considered only when those arcs' tokens have equal keys, and the guard runs as before on
  what remains. The candidates keep the product search's order, so adding `join_key` to a
  guard that already tests the same equality fires exactly the same bindings under `FIRST`,
  `RANDOM` (same seeded stream) and `PRIORITY`. A certified join key is served from a
  per-place index that also covers timed tokens, so a probe costs O(keys in the smallest join
  place) lookups. In `bench_guard_join.py`, a miss over 8 workers holds at about 7 µs from
  1 000 to 16 000 jobs (the guard takes 7 → 113 ms). The engine also tracks, per join
  transition, which keys every join place holds and when each becomes available, so a probe
  looks up only the keys that match rather than every key of the smallest place
  ([ADR 0011](https://github.com/philgresh/cpnx/blob/main/docs/adr/0011-incremental-join-key-match.md)).
  In #59's `shop` net (`bench_shop_join.py`), where workers grow with jobs, `join_key` now holds
  flat at about 280 to 310 µs/step from 1 000 to 16 000 jobs. Without that tracking it grew 1.2
  to 1.4× per doubling to 567 µs/step, and the equality guard reaches 1 355. A join whose
  keys all match pays about 7 µs more per probe for it (35 → 42 µs in
  `bench_guard_join.py`). Join arcs need `count == 1` and no `key`, `filter` or `consume_all`;
  `binding_search_limit` counts only agreeing candidates. **Certify the join key:** an
  uncertified one is never indexed, so each resolution keys every available token through the
  executor, and a miss over 4 000 jobs costs about 90× the equality guard. A join key that
  raises disables that place's index. No rebuild is tried while the bad token stays, and once it
  has left the index comes back through a rate-limited rebuild (at most once per 64 deposits)
  or when the place empties. Setting `join_key` back to `None`, or replacing the place, drops the
  index. Nets that do not set `join_key` are unaffected.

- **Official Python 3.15 support, and 3.14 is now a blocking CI entry.** Both versions run the
  full suite, `ruff` and the complexity gate on every PR; 3.14 had been stable for a year while
  still pinned `experimental` with `continue-on-error`, which meant its failures were invisible.
  The supported floor is **unchanged** — `requires-python = ">=3.10"` — and no shipped code uses
  version-specific syntax.

- **Guards and arc callables now handle 3.14/3.15 syntax correctly.** `cpnx.certification`,
  `cpnx.sandbox` and `cpnx.linting` inspect the Python syntax of your callables, so new grammar
  needs explicit handling. Covered, with regression tests: PEP 750 t-strings, PEP 798 unpacking
  in comprehensions, and PEP 810 lazy imports.

  Three fixes matter if you are on 3.15:

  - **`lazy import` no longer breaks certification or linting.** A deferred import leaves a
    proxy in the module until first use, which cpnx read at construction time. The linter
    **missed every hazard reached through a lazy import** (a `lazy import sqlite3` hid a
    `sqlite3.connect` in a guard that an eager import flags), the certifier wrongly rejected
    lazily-imported helpers and constants — dropping those callables off the fast inline path —
    and a verdict could change depending on whether the callable had been called yet. Lazy and
    eager imports now behave identically.
  - **Comprehension unpacking is now bounds-checked.** `[*xs for t in toks]` iterates `xs`, so
    it is subject to the same rule as `for x in xs`: it must be derived from the callable's
    argument. It previously escaped that check, which let a certified guard iterate unrelated
    data — and chain comprehensions for polynomial blow-up — while running inline under the
    engine lock with no timeout.
  - **Frozen lookup tables are now closable.** Closing over a [`FrozenDict`][cpnx.FrozenDict]
    (or 3.15's builtin `frozendict`) no longer fails certification, so the recommended
    "read immutable data once at construction time" idiom keeps the inline path and the arc key
    index. Contents are checked recursively, so a frozen mapping holding mutable state is still
    rejected — note 3.15's `frozendict` is **shallow**, and so is not a substitute for
    `FrozenDict`'s recursive freeze.

  Full audit, including the 3.15 removals and deprecations checked against cpnx (none reachable)
  and the new features assessed and declined:
  [`docs/python-version-support.md`](https://github.com/philgresh/cpnx/blob/main/docs/python-version-support.md).

- **The Concurrency Cafe gains a 📱 mobile-order rush station, `build_cafe(mobile_orders=True)`.**
  App orders land on `P_Mobile_Rail` with a due time and a single barista, a capacity-1
  [`PacedResourcePlace`][cpnx.PacedResourcePlace] with `mobile_make_secs` (default 30) per drink,
  works through them. When a rush comes due at once the rail holds a deep backlog of *matured*
  tokens while the clock advances once per drink, a shape no other station builds: the cold-brew
  tower pours each batch as it matures and advances the clock only a few dozen times.
  `bench_cafe_throughput.py` adds a "mobile-order rush" regime at 500 / 2 000 / 8 000 orders that
  runs each size twice with identical work, once timed and once with the orders deposited
  `AVAILABLE_NOW`, and prints the ratio. At 8 000 orders the timed rail costs 13.2× its untimed
  control before the matured-heap fix below, 6.5× after it, and about 1.0× with the FIFO peek
  fix below as well.

### Fixed

- **A callable that shares its source line with another is now checked against its own body.**
  The purity check, the side-effect lint and inline-safety certification found a callable in
  its source file by the line it starts on alone, so two lambdas on one line were both read
  as the last one. With `key=lambda t: print(t), filter=lambda t: t.payload["n"] > 0` on one
  line, the `key` passed the purity check and was certified to run inline, unbounded, because
  the `filter` is clean; with the two swapped, the clean one was rejected. The same held for a
  lambda and the lambda it returns, and for a `def` with a lambda default on its first line,
  which was read as that lambda. On Python 3.11 and later each callable is now found by where
  its own code lies (`code.co_positions`). Python 3.10 records no columns, and neither does
  `-X no_debug_ranges`: there a callable is told from the others on its line by what it is
  (a `def` by its name, a lambda as a lambda) and by the names its code carries, so a guard
  beside an `action=lambda b: print(b)` is still checked alone. Only lambdas on one line that
  use the same names cannot be told apart there. Those are held to what any of them does:
  one that fails the purity check or certification fails it for the others, each is
  reported with the lint findings of all, and the error, the certification reason and the
  lint message say that N functions start on that line and to put them on separate lines.

  A decorated `def` was also read as some other function: as a lambda among its decorator's
  arguments, or, inside a function, as the function around it, whose locals then counted as
  its own, so a read of an enclosing variable certified. On every Python it is now found as
  itself, starting from its first decorator, as its code does. It is not certified ("decorated
  callable"), and the purity check and the lint read its own body. That also covers a
  decorated `def` outside any function, which was not found before: the purity check then read
  its source text, which gives up at the first `=` and let a `print` or `open` in the body
  through, and the lint reported nothing. The lint now reports such a callable's findings,
  so a decorated guard may start to warn, or to raise under strict lint.

- **Certification no longer admits three callables that run more than it checked.** A
  certified guard, key or filter runs inline, so these were real gaps:

  - **A nested `def`'s annotations are now checked before 3.14** (without
    `from __future__ import annotations`). They run every time the `def` statement does, i.e.
    on every call, but were skipped like the callable's own annotations. A side effect: on
    3.10–3.13, a nested `def` whose annotations name anything other than a builtin, `typing`
    constructs included (`def rank(x: Optional[int]) -> int`, `def key(t: Token) -> int`),
    now uncertifies its callable, which then runs on the executor (a guard) or loses the
    place index (a key or filter). The reason names the annotation's name, e.g. "reads
    mutable/uncertified external 'Optional'". Drop the nested annotations or add the future
    import to keep it inline.
  - **A `class` statement inside a callable is rejected.** Its body runs on every call,
    including its annotations before 3.14, and its names were counted as the callable's own,
    hiding reads of same-named mutable globals.
  - **A walrus in the callable's own default values no longer counts as a local binding.**
    Defaults run once, at definition, so `def guard(t, _=(STATE := 0))` binds nothing when it
    runs, and its read of a mutable global `STATE` is now rejected.

- **`certify()` no longer raises `RecursionError` on a very long guard expression.** Binding
  collection recursed once per AST level, so a guard of ~1,500 `a + b + …` terms aborted
  `Transition` construction. Every AST walk in certification is now iterative, and anything
  else nested too deeply to certify is reported as not certified, as `certify` documents.

- **Two input arcs on one place now take two different tokens**
  ([#75](https://github.com/philgresh/cpnx/issues/75)). A transition with two arcs reading the
  same place, whether the same `InputArc` twice or two separate ones, with or without
  `join_key`, could bind one token to both. Firing then removed it twice and
  `retrieve_specific` raised `ValueError`. Each arc now takes tokens of its own, as one arc with
  `count=2` does. The head-only path gives each arc the head of what the earlier arcs left,
  reading the place's whole demand even past `binding_search_limit`. The product search
  draws a later arc's options from the tokens the earlier arcs left and only then cuts them to
  the limit, so a guarded `[p, p×2]` on a deep place still binds; an option that leaves a
  later arc nothing counts toward the limit. The `join_key` search builds no candidate that
  reuses a token either (below). One token no longer enables two arcs.
  A guard-free `FIRST` transition whose `filter` arc shares its place now searches (see
  below), so it can exhaust `binding_search_limit` and call `on_binding_search_exhausted`,
  which guard-free `FIRST` transitions without a `join_key` never did before.
  In a self-join (N join arcs on one place with one `join_key` function), a key binds only
  once the place holds N of its tokens; arcs with different functions need one token each.
  Its join indexes now track each key's first N tokens, so ADR 0011's match lists only keys
  that bind and the one-key existence probe stays correct. On a place read by join arcs with
  different functions, a token whose key is the same under both lists a key that only it
  holds, so such keys are filtered by Hall's condition (below). Without the index, keys with
  fewer tokens are dropped before building candidates, so a backlog of them can't use up
  `binding_search_limit` ahead of a key that holds a pair. Such a place also drops keys that
  fail Hall's condition (some set of its functions reaches fewer distinct tokens than arcs),
  so a backlog of tokens carrying one key under both functions can't hide a pair either
  ([#78](https://github.com/philgresh/cpnx/issues/78)). The place reports when each key passes
  Hall's condition as its tokens change, rechecking only the keys a deposit or removal touches
  (ADR 0011 §4a), so the guard-free existence probe asks for one key again and a backlog of
  keys that fail costs nothing per probe. Firing and guarded probes no longer merge every key's
  candidates: they sort keys by a lower bound on their candidates and open each only once the
  search reaches that bound (ADR 0011 §3), with the same candidates in the same order. On a `manager == id` chain (`benchmarks/bench_self_join_chain.py`) a `FIRST`
  firing takes about 14 µs at 1 000, 4 000 and 16 000 keys, where `main` takes 1.9, 7.7 and
  34.7 ms. A self-join of three or more arcs with one function skips a key's self-pairings
  unbuilt, so a key deeper than the limit still binds.
  Every arc on a shared place of a join transition takes tokens the earlier arcs left: join
  arcs with any `join_key`, and arcs without one, drawn from the remaining tokens as in the
  product search. Both are pruned by a residual Hall check so that neither strands a later
  join arc on its place, which a plain arc read first could do by taking a key's only token. A
  choice that leaves a later arc nothing counts toward `binding_search_limit`, so the search
  stays bounded, and arcs without a `join_key` on a place deeper than the limit still bind.
  A plain arc taking several tokens steps over the combinations it may not take rather than
  reading them, so its cost stays with the options it yields. Each key's walk costs O(1) to
  start, and plain arcs after every join arc, off the key's places, are walked once for all
  keys. The existence probe keeps its one-key shortcut unless an arc
  without a `join_key` on a shared place reads a join place, or sits before a join arc on a
  place where some arc has a `filter`. Such an arc can run a later arc out of tokens once
  per key, so firing can use up `binding_search_limit` where one key alone would bind, and
  the probe then reads every key as firing does.
  Draining 200 pairs past 16 000
  one-token keys took 1 690 ms and now takes about 170 ms, level with a two-place join.
  A guard-free `FIRST` transition whose `filter` arc shares its place
  with another arc now searches instead of taking heads greedily, which could leave the
  filtered arc without the one token it accepts and report the transition dead.
  A `consume_all` arc that shares its place with another input arc takes every token that arc
  leaves, which may be none, so "marker + drain" (`[batch(filter=is_flush),
  batch(consume_all)]`) takes the marker and drains the rest. Before, that held only for a
  guard-free `FIRST` transition with the `consume_all` arc last: the other arc order, a
  guard, `RANDOM`, `PRIORITY` or a `join_key` arc raised `ValueError`. The shared places are found once per
  resolution: a guard-free two-arc probe costs 3.16 µs against 3.04 µs on `main`.
- **`drive_to_quiescence` no longer stops before a later cooling token matures**
  ([#68](https://github.com/philgresh/cpnx/issues/68)). When a place already held two or more
  timed tokens as the incremental scheduler started, it tracked only that place's earliest
  `available_at`. Once that passed, `is_quiescent()` returned `True` even though a binding was
  still waiting on a later token, so the drive stopped at the first boundary. The scheduler now
  queues each place's next boundary whenever one elapses. A token parked at
  `available_at = inf` is never queued, so it can't keep the scheduler doing extra work on every
  pass.
- **A disabled key index no longer re-keys the whole place while its bad token stays.** When a
  certified `InputArc.key` raised, the place's key index tried a full rebuild of the ready set
  once per 64 deposits for as long as the token that disabled it was still there, and each
  rebuild failed on that token again. It now remembers that token and skips the rebuild while
  it is ready, as the join index does since
  [#64](https://github.com/philgresh/cpnx/issues/64). With 100 000 ready tokens ahead of the bad one
  and a re-arm after every deposit, a deposit cost 390 µs on average and now costs 5 µs; at
  10 000 tokens, 40 µs and now 6 µs. A key that fails only because two keys cannot be compared
  names no single bad token, so it keeps the rate-limited rebuild.
- **`Place.retrieve_specific` rejects a token passed more than once**
  ([#70](https://github.com/philgresh/cpnx/issues/70)). `retrieve_specific([t, t])` used to
  return `t` twice while removing it once. It now raises `ValueError` and leaves the place
  unchanged. The engine never passed repeats, so nets are unaffected.
- **A token parked at `available_at = inf` no longer counts as pending work.**
  [`is_quiescent`][cpnx.PetriNet.is_quiescent] used to report such a net as busy, so `run()`
  waited out its deadline, or forever without one.
- **A resource pool mapped as a port shares its socket's permits**
  ([#38](https://github.com/philgresh/cpnx/issues/38)). A committed firing used to empty a
  `ResourcePlace` mapped as a port and silently discard its permits, so its capacity lasted one
  firing. A paced port could keep a cooling permit copy that added capacity to the next firing,
  and a parent with no return arc to the socket left every copy in the port. A port and its
  socket are one compound place (`CPN-COMPOUND`), so a pool port now needs `capacity=0` and is
  emptied after every firing, and a pool the subnet owns stays out of `port_socket_map`. The
  parent returns its own permits whatever the subnet does, so the ports must hand back exactly
  the copies they were lent (`CPN-PFLOW`): a subnet that moved one into a private pool used to
  mint a permit on each firing, and one that added a permit lost it.
- **A failed [`SubstitutionTransition`][cpnx.SubstitutionTransition] firing no longer changes
  how many permits a subnet pool holds** ([#38](https://github.com/philgresh/cpnx/issues/38)).
  A `ResourcePlace` mapped as a port used to gain the parent's permit copy on every failed
  firing, and a permit moved into another pool for a later transition to return stayed there,
  starving the next firing. The restore now returns each pool to its pre-firing permit count,
  and any cooldown the failed firing started keeps running.
- **A failed [`SubstitutionTransition`][cpnx.SubstitutionTransition] firing no longer leaves
  tokens inside its subnet** ([#38](https://github.com/philgresh/cpnx/issues/38)). The parent
  rolled back its own consumed tokens, but the copies deposited into the subnet's ports, and
  anything half-processed, stayed in the reused subnet. The next firing then brewed the stale
  order as well and returned it in place of its own. Now, if the firing fails for any reason,
  every subnet place except sinks is restored to its marking from before the firing, and a
  resource pool gets back only its permit count. The reasons are a port rejecting a deposit,
  the subnet raising, the subnet not quiescing in time, or the parent being unable to commit
  the outputs. An action of the failed firing still running when the subnet gives up finishes
  through its own arcs first: the restore waits until the subnet has settled, so nothing in
  use (a permit, a recipe card, a one-token machine) is ever put back twice, and work the
  failed firing had queued, at any depth, is not started and reports nothing. A token
  deposited into a restored subnet place during the failed firing is discarded with it, even
  one deposited from outside the subnet. The rollback reaches nested subnets, and a place
  that holds the same `Token` object more than once is restored with exactly that many. A
  committed firing still leaves the subnet as it reached it, so subnets that keep state across
  firings, such as a batching port, are unaffected. `docs/cpn-invariants.json` now records the
  theory this rests on, with page references: the CPN occurrence, compound-place, timed and
  place-invariant rules (`CPN-*`), zero-safe nets' stable markings and transactions (`ZS-*`),
  and closed nested transactions (`NESTED-TX*`).

  A rolled-back firing also no longer keeps its effect on subnet-owned state: a subnet that
  updates its own tokens, such as a stamp card, used to keep the update when the parent could
  not commit, and applied it again on every retry. The behavior changes that come with this fix
  are under **Changed** above.

- **A backlog of matured timed tokens no longer makes every logical-clock advance O(backlog).**
  `_TokenStore` kept a timed token in its cooling heap after it matured, so
  [`Place.earliest_available_boundary`][cpnx.Place.earliest_available_boundary], which
  `drive_to_quiescence` calls for every place on every clock advance, popped and re-pushed each
  matured-but-unconsumed token to reach the first future one, and every FIFO read over the place
  did the same. A net whose timed work waits on a scarce resource, the normal shape of a
  discrete-event simulation, therefore drained in O(N²). Matured entries now migrate once into a
  second heap when a boundary query's finite time passes them, and reads walk ready, matured, then
  cooling, which keeps the `(available_at, seq)` order. Only the boundary query moves the split
  between the two heaps: a FIFO read on the wall clock (`peek`, `can_retrieve` or `retrieve`
  without `model_time`) never does, so it cannot push the next logical-time query onto a slow path.
  A non-finite time never migrates, a past-dated deposit lands with the matured entries, removing
  the last timed token resets the split, and a boundary query behind the split, such as the
  engine's wall-clock query before a switch to logical time, re-splits the heaps once rather than
  staying on a slow path.
  Measured with the new `benchmarks/bench_timed_backlog.py`: a boundary query holds at about
  0.32 µs from 1 000 to 16 000 matured tokens (was 346 → 7 754 µs), and the timed drive drops
  from 3 964 to 1 484 µs/step at 4 000 arrivals. The rest of the gap to its untimed control
  was the FIFO pool read, fixed in the entry below.

- **A guard-free FIFO transition now reads only the tokens it will consume.** For a
  head-only transition (`FIRST` with no guard) on a plain single-token arc, the engine peeked
  `binding_search_limit + 1` tokens (1 001 by default) on every enabling check and every
  firing, then used only the first. On an untimed place that cost an `islice`; on a place
  holding timed tokens every token read is a heap pop and push, so the per-firing cost grew
  with the backlog until it hit the limit. The peek is now bounded by the arc's `count` for a
  head-only transition. Searching transitions (a guard, `RANDOM` or `PRIORITY`) still read
  `binding_search_limit + 1` candidates, so which tokens fire, and the seeded RNG stream, are
  unchanged. With the matured-heap fix above in place, a timed backlog now costs about what
  its untimed control does: at 8 000 orders the mobile-order rush's timed rail runs 1.0× its
  control (was 5.2×), and `bench_timed_backlog.py`'s timed drive at 4 000 arrivals runs
  1.0–1.1× (was 7.2×), 9–10× faster per step. The `cold_brew` row of
  `bench_station_costs.py` is flat across its 250 → 2 000 depth ladder (was 2.2× growth) and
  2.7× lower at 2 000, and the `cold-brew` regime of `bench_cafe_throughput.py` is 1.7× faster
  at 20 000 orders. Part of [#59](https://github.com/philgresh/cpnx/issues/59) (cause B).

- **A guarded `FIRST` transition over plain single-token arcs now pays for the candidates it
  inspects, not for the depth of its input places.** The search built every arc's capped
  candidate list, and peeked up to
  `binding_search_limit + 1` tokens per arc, before trying the first combination. So even when
  the head combination satisfied the guard, each enabling check and firing cost O(min(depth,
  limit)) per arc, and draining a guard join over a deep place was O(N²). `FIRST` and the
  RNG-free enabling probe now enumerate the same lexicographic product lazily, reading each
  arc's candidates at most twice as far as the enumeration has reached. A deep pool on an arc
  with `count == 1` and no `key`, `filter` or `consume_all` is peeked in doubling chunks, so
  for such an arc `FIRST` reads a constant multiple of the tokens it inspects. This supersedes the
  entry above's note that searching transitions still read `binding_search_limit + 1`
  candidates, but only for those arcs. Other shapes still read their pool up front: a
  certified `key` reads up to `binding_search_limit + count` tokens from its index, and a
  `filter`, an uncertified `key`, `count >= 2` or `consume_all` reads the whole place, so a
  join over those stays O(depth) per check. A transition with more than 32 input arcs keeps
  the eager product.
  `RANDOM` and `PRIORITY` scan the whole bounded product anyway and keep the eager path, so
  chosen bindings and the seeded RNG stream are unchanged for every policy. Measured with the
  new `benchmarks/bench_guard_join.py` (N jobs joined to 8 workers on a `wid` guard): one
  resolution with a satisfying head holds at about 6.7 µs from 1 000 to 16 000 jobs (was
  76 → 1 207 µs), and the drive runs 106 → 133 µs/step from 500 to 8 000 jobs (was
  120 → 628). With no satisfying binding `FIRST` still walks the whole capped product, now
  1–4% slower than before; avoiding that walk needs an index on the join key. Part of
  [#59](https://github.com/philgresh/cpnx/issues/59) (cause C).

- **Consuming specific tokens no longer costs O(place size).** `retrieve_specific`, which
  every firing uses for each arc that is not a `consume_all` drain, checked the requested ids
  with `set(ids) - dict.keys()`, which walks every stored key. It now looks up only the
  requested ids. `bench_guard_join.py`'s drive holds at about 145 µs/step from 4 000 to
  16 000 jobs (was 161 → 240)
  ([#65](https://github.com/philgresh/cpnx/issues/65)). The incremental scheduler also folds
  each dirty place's dependents into its re-check set with one set union over a precomputed
  name set, 3–5× faster for that step (22 µs instead of 83 µs with 1 024 dependents).

### Known issues

- **Without column positions, an impure lambda can be certified by a clean lambda on the same
  line** ([#90](https://github.com/philgresh/cpnx/issues/90)). On Python 3.10, or under
  `-X no_debug_ranges`, a lambda is told from the others on its line by the names its code
  carries. A generator expression, comprehension or lambda in a branch the compiler drops
  (`lambda b: print(b) if 1 else (w for w in b)`) leaves its names out of the code, so the
  lambda's own node is ruled out and a clean neighbour on the same line is judged instead: the
  impure lambda passes the purity check and is certified to run inline. 0.7.0 rejected this
  shape; Python 3.11 and later with column positions are not affected. Until it is fixed, put
  each guard, key and filter lambda on its own line.
- **A callable whose source cannot be located passes the purity check**
  ([#90](https://github.com/philgresh/cpnx/issues/90)). The purity check then falls back to
  the callable's source text and lets the callable through when that text does not parse. A
  class passed as a callable, a function from a module edited after it was imported, and a
  lambda on the last line of a call in a notebook cell can reach it. Certification does not
  certify these, so they never run inline. 0.7.0 behaved the same way.

## [0.7.0] — 2026-10-20

### Removed

- **`BindingPolicy.LEGACY` is removed — ADR 0001 Phase 4.** The head-only check that evaluated a guard once against the leading `count` tokens of each input place is gone: the enum member, the `_is_head_only` branch that routed it to the O(1) head resolution, and the `CpnxDeprecationWarning` that announced its removal. It was the net-wide default through 0.5.0; 0.6.0 flipped the default to [`BindingPolicy.FIRST`][cpnx.BindingPolicy] and kept `LEGACY` selectable for exactly one release as a warning-emitting opt-out, which is the deprecation cycle ADR 0001 step 2 asked for. That window has now closed, so `BindingPolicy.LEGACY` raises `AttributeError` and `BindingPolicy("legacy")` raises `ValueError`.

  **Migration is deleting the argument.** `FIRST` — what a transition inherits when its `binding_policy` is left `None` — is a *strict superset* of `LEGACY`: the first binding it yields is exactly `LEGACY`'s head selection, so a guard the head already satisfies behaves identically and costs no search, and a guard the head fails now finds a satisfying combination deeper in the place instead of stalling. A guard-free transition is wholly unaffected, because `_is_head_only` still routes it to the same O(1) head resolution and ADR 0005's `consume_all` count-only fast path still engages. There is deliberately **no replacement** for head-only resolution *with* a guard: that incompleteness is the head-of-line blocking this ADR exists to fix, and it was the only thing `LEGACY` uniquely provided. A net that genuinely must bound the search to the head candidate can set `PetriNet(binding_search_limit=1)`, but that is net-wide and fires `on_binding_search_exhausted` whenever the head fails, so it is a diagnostic knob rather than a silent `LEGACY` equivalent.

  [`CpnxDeprecationWarning`][cpnx.CpnxDeprecationWarning] itself is **retained** and still exported, though nothing currently emits it. Its contract is public API — its own filterable category, deliberately subclassing `UserWarning` so Python's default filters cannot hide it the way they hid 0.5.0's documentation-only deprecation — and users were told to add `filterwarnings` entries naming it, which removing the class would break. The next deprecation inherits that contract.

### Changed

- **`binding_policy` is now validated at assignment, on both [`Transition`][cpnx.Transition] and [`PetriNet`][cpnx.PetriNet].** A value that is not a [`BindingPolicy`][cpnx.BindingPolicy] member raises `TypeError` where it is written, instead of being stored and silently degrading the net. It was never checked — nothing downstream re-validates it either: `_effective_policy` returns whatever it holds and `_is_head_only` tests `policy is BindingPolicy.FIRST`, which simply comes back `False` for anything else. So a typo'd string or a `None` net default dropped **every guard-free transition in the net** off the O(1) head resolution *and* ADR 0005's `consume_all` count-only fast path, re-routing them through a full binding search that can fire `on_binding_search_exhausted` on a deep place — a large, puzzling slowdown with no error to trace it to. The gap is old, but it matters most now: `binding_policy="legacy"` and a net-level `binding_policy=None` are the two things a net migrating off `LEGACY` is most likely to try, and both used to be accepted in silence.

  `None` remains legal on a `Transition`, where it means "inherit the net-wide default", and is **rejected on a `PetriNet`**, which *is* that default and so has nothing to inherit from. Both setters validate before taking the engine lock, so a rejected assignment can neither hold the lock nor leave `_binding_policy` reassigned while `_has_search_policy_transition` and `_scheduler_ready` still describe the old one.

- **[`PetriNet.advance_time`][cpnx.PetriNet.advance_time] now rejects a non-finite timestamp, and the logical clock never advances to one.** `advance_time` enforced only that the clock move strictly forward, so `math.inf` (and `math.nan`) were accepted. An infinite clock is not merely odd, it is unrecoverable: at `_model_time = inf` every `available_at > t_limit` comparison is false, so **every** delay, cooldown and settle window in the net reads as already elapsed. An uncapped `RetryPolicy` reaching that state could get there on its own — a saturated delay parks its token at `available_at = inf`, which `_next_availability_boundary` reported as the next boundary, and `drive_to_quiescence` dutifully advanced the clock to it; the parked token then matured immediately and re-fired forever inside a single tick, ignoring `max_ticks`. A non-finite boundary is now treated as no boundary at all — unreachable by definition — so the drive stops on a genuinely parked token instead of spinning on it, and the setter refuses the value outright so no other caller can reach that state either. Passing `math.inf` or `math.nan` to `advance_time` raises `ValueError` where it was previously accepted.

### Added

- **Per-transition retry scheduling (`RetryPolicy`) — a rolled-back data token now waits longer on each retry (capped exponential backoff with optional full jitter), on a schedule the *transition* sets, instead of the same net-wide `retry_delay` every time.** Disposition B (bounded atomic-retry) rolled a failed data token back to its source place with `available_at = now + retry_delay`, a *flat* delay: the token already carried an `attempts` counter, but the delay ignored it, so a transition failing against a struggling dependency re-fired at a fixed rate and a batch of tokens that failed together retried in lockstep — the retry storm the AWS Builders' Library's [Timeouts, retries, and backoff with jitter](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/) warns about. The new [`RetryPolicy`][cpnx.RetryPolicy] (exported from the top-level package) is an immutable, comparable value with four fields — `delay` (base, the wait before the first retry), `backoff` (multiplier per failed attempt, must be `>= 1.0`), `max_delay` (ceiling on a single delay, applied **before** jitter) and `jitter` (draw the delay uniformly from `[0, capped delay]` — the "full jitter" shape from the AWS Architecture Blog's [Exponential Backoff And Jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/), also the AWS SDKs' `standard` retry mode). The delay for a 0-based attempt `n` is `min(delay * backoff ** n, max_delay)`, so `RetryPolicy(delay=1.0, backoff=2.0, max_delay=30.0)` retries at 1s, 2s, 4s, 8s, 16s, 30s, 30s… **The policy is attached per transition** ([`Transition.retry_policy`][cpnx.Transition]), because retry behaviour belongs to the *dependency* a transition talks to rather than to the net: a throttled third-party API wants a doubling delay with a 30 s ceiling and jitter while a local write wants 50 ms flat, and one net-wide schedule forces the slowest dependency's pacing onto everything. This also closes a split that already existed — `max_retries` (how *many* times) was per transition while the delay (how *long*) was not. A transition that declares no policy inherits the net's [`PetriNet.retry_policy`][cpnx.PetriNet], which defaults to `RetryPolicy()` — **a flat 1-second delay, exactly the previous behaviour** — and `PetriNet(retry_delay=...)` remains as shorthand for `retry_policy=RetryPolicy(delay=...)` (the two are mutually exclusive; `PetriNet.retry_delay` stays readable and assignable as a view onto the default policy's `delay`). Three details worth knowing: (a) jitter draws from a **dedicated** RNG (`PetriNet(retry_rng=...)`, defaulting to a private `random.Random(seed)`) rather than the net's `_rng`, because a draw per failed firing would otherwise shift the seeded stream that drives scheduling tie-breaks and `BindingPolicy.RANDOM` — i.e. how often actions fail could change a seeded net's firing sequence; one stream per net, shared by every transition's policy; (b) the delay is still applied against the net's resolved clock, so it stays correct under `advance_time` (logical time); (c) an uncapped `backoff > 1.0` under `max_retries=None` eventually overflows the float exponent, which saturates to infinity (parking the token) rather than raising — hence the advice to always pair a backoff with `max_delay`. `Transition.max_retries=0` still dead-letters on the first failure with no delay at all, and `max_retries` keeps saying how many times a transition retries while the policy says how long each wait is. **Validation happens where the value is written** — `RetryPolicy` validates its fields on construction, `Transition.retry_policy` and `PetriNet.retry_policy`/`retry_delay` on assignment — and never on the rollback path, which runs under the engine lock holding tokens it has consumed but not yet returned, and so must not raise. Rejected: a non-number (`TypeError`), a negative (retry scheduled in the past — a hot loop on a failing transition), `NaN` (compares false against every clock, so the token is never retrievable again — a silently stalled net, and it slips past every `<` check), an infinity on `delay` or `backoff` (parks the token for good; on `max_delay` it is accepted as a spelling of *uncapped*), and `backoff < 1.0`. A `retry_rng` is likewise checked at construction rather than at the draw, and checked by **taking a trial draw** rather than by asking whether `uniform` is callable — `random.Random` (the class, not an instance) passes the callable test and then raises on the draw, which on the rollback path lost the data token *and* the resource permit silently, with `on_error` unfired and the net reporting itself quiescent. The probe snapshots and restores the generator's state, so validating a seeded generator does not shift its stream. Behind that, the rollback resolves its delay through a wrapper that **cannot raise**: a draw that fails anyway degrades to the unjittered delay and warns, because the jitter source is the one piece of caller-supplied code the engine invokes while holding consumed tokens. Two related details: a seeded net derives its jitter stream from a salted seed, so it neither shifts *nor mirrors* the scheduler's draws (re-seeding with the same integer emitted the identical sequence), and a `delay` of `0.0` stays `0.0` at every attempt instead of saturating to an infinite park once `backoff ** attempt` overflows. **Numeric fields are stored as `float`, which is load-bearing rather than cosmetic:** `int ** int` is arbitrary-precision and *never* raises `OverflowError`, so an `int`-typed policy (`RetryPolicy(delay=1, backoff=2)` — the natural way to write it) skipped the saturation entirely and handed the rollback a thousand-bit `int`; `ref_time + delay` then raised `OverflowError` in `_rollback_data_token`, *outside* the wrapper that cannot raise, losing the data token and the resource permit exactly as the jitter case did. An `int` too large to be a `float` at all (`10**400`) is now rejected as the out-of-range value it is rather than escaping as a raw `OverflowError` from the conversion. Three further guarantees on the same path: the jitter **draw itself is validated** (`None`, a string, `NaN`, a negative or an infinity from a caller's `uniform` falls back to the unjittered delay instead of deferring a `TypeError` to `ref_time + delay` or parking the token on a `NaN` `available_at` that corrupts the cooling heaps' ordering, since a construction-time probe can only try `uniform(0.0, 0.0)` and a real window may behave differently); the wrapper's "cannot raise" is now true **under `-W error`**, where `warnings.warn` itself raises; and a positive delay is nudged to the next representable float when `ref_time + delay` rounds back onto `ref_time`, because a retry landing *on* the clock is never queued for reactivation (`_mark_place_dirty` requires `available_at > now`) and re-fires inside the same `drive_to_quiescence` tick — the float hazard already guarded in `_pending_settle_boundary`. Finally, `backoff ** attempt` overflowing no longer implies the *product* does: a sub-unit base is recomputed in log space, so `RetryPolicy(delay=0.1, backoff=2.0).delay_for(1024)` is `1.8e307` rather than an infinite park. Rejected loudly for the same reason as the rest: a non-`bool` `jitter` (`jitter="false"` is truthy, so it silently turned jitter *on*) and a negative `attempt` (it returned `delay`, hiding the caller's bug). **Note that `retry_delay` was previously unvalidated**, so a net constructed with a negative or `NaN` delay — which could only stall or hot-loop — now raises instead of being silently accepted. One limitation to know, pinned by tests rather than changed: the schedule is indexed by `Token.attempts`, which counts failed firings **anywhere in the net** and which `Token.evolve` carries forward, so a token that failed three times upstream takes its *first* retry here at attempt 3 (4 s rather than 0.5 s under `RetryPolicy(delay=0.5, backoff=2.0)`). `Transition.max_retries` reads the same counter and so spends the same inherited budget — that is the documented meaning of `attempts`, and backoff only makes it visible. Keep `backoff=1.0`, bound it with `max_delay`, or return a token with `attempts=0` from an action once it has made progress.

## [0.6.0] — 2026-10-19

### Added

- **Best-effort side-effect linting (`cpnx.linting`) — an *advisory* AST scan that flags decidability-corrosive I/O in enabling logic.** `cpnx` admits arbitrary Python callables in guards, arc `key`/`filter` selectors, and output-arc conditions, deliberately forfeiting the static decidability the ISO/IEC 15909-1:2019 high-level-net core enjoys. `lint_callable(func)` walks the callable's AST (reusing `cpnx.certification`'s source-recovery and name-resolution helpers) and returns `LintFinding`s in three categories: **network** (`requests`, `httpx`, `urllib`, `http`, `socket`, `smtplib`, …), **database** (`sqlite3`, `psycopg`/`psycopg2`, `sqlalchemy`, `pymysql`, `asyncpg`, `pymongo`, `redis`, …), and **nondeterminism** (`random` whole-surface, plus the *specific* non-deterministic members of the mixed-surface stdlib packages `time`, `datetime` (`now`/`utcnow`/`today`), `uuid` (`uuid1`/`uuid4`), and `secrets`, and a small by-name clock/entropy table for local-alias receivers). Detection resolves the called symbol **to the package that defines it**, so `import requests as r; r.get(...)` and `from requests import get; get(...)` resolve identically; whole-surface packages flag outright, mixed-surface packages flag only their listed members (so `datetime.timedelta`, `uuid.UUID("…")`, `time.strftime(…)` are **not** flagged), and names that collide with token-payload/dict methods (`.get`, `.execute`, `.connect`, `.time`) are excluded from the by-name table to avoid misfiring on a plain dict. This is the **third, softest** of `cpnx`'s confidence layers — below `cpnx.certification` (whitelist inline-safety proof, never raises) and `cpnx.sandbox.verify_callable_purity` (blocklist purity gate, raises) — and it fills the gap between them: findings emit as `CpnxLintWarning` (a dedicated, independently filterable category) at construction time, and a process-wide strict switch (`cpnx.set_strict(True)` or `CPNX_LINT_STRICT=1`) promotes them to `SideEffectLintError` for CI gating. It is **advisory, not a hard gate**, because sound static side-effect detection is impossible in a language with `getattr`, dynamic dispatch, monkeypatching, and late binding (Eghbali, Burk & Pradel, "DyLin: A Dynamic Linter for Python," *Proc. ACM Softw. Eng.* 2, FSE 2025) — a clock read or occasional lookup in a guard is legal, sometimes-intentional Python, so hard-rejecting it would break valid nets and overstate what static analysis can prove. Best-effort by construction: only the callable's **own body** is scanned (not transitively-called helpers), and fully dynamic dispatch is invisible. Paired with **dynamic invariant fuzzing** ([`tests/test_invariants_fuzz.py`](tests/test_invariants_fuzz.py), Hypothesis) that asserts no orphaned tokens outside sinks, quiescence within a step budget linear in token count, and by-design deadlock only in a negative-control net — the empirical counterpart for everything static analysis cannot see. The Concurrency Cafe grows a `build_cafe(hazards=True)` decidability-hazards station (a gallery of guards/keys/filters that smuggle network/database/clock/randomness reads into enabling logic) as the negative control; the base cafe stays lint-clean ([`tests/test_cafe_lint.py`](tests/test_cafe_lint.py)), and [`benchmarks/lint_cafe.py`](benchmarks/lint_cafe.py) prints the before/after report. See [`docs/adr/0007-best-effort-side-effect-linting.md`](docs/adr/0007-best-effort-side-effect-linting.md) ([#49](https://github.com/philgresh/cpnx/pull/49)).

- **Declarative colour-domain blast-radius (impact) analysis (`cpnx.analysis`) — a sound forward cone-of-influence slice, fused with the linter into one report.** ADR 0007's linter answers *which* transitions reach outside the decidable core; it does not bound *how far* a hazard's effect can spread. Since `cpnx` cannot decide which colours an arbitrary Python `action` produces (the same Halting-Problem wall), impact is **declared, not inferred**: a transition carries a new optional, purely-declarative annotation [`Transition.impacts_colors: frozenset[str] | None`][cpnx.Transition] naming the token colour domain(s) it mutates (e.g. `impacts_colors={"order", "refund"}`) — never evaluated at run time, no effect on firing. Any iterable of colour-name strings is coerced to a `frozenset` by `coerce_color_domain`; a **bare `str` raises `TypeError`** (pass `{"order"}`, not `"order"`); `None` (default) means *undeclared*, and an empty set is a distinct *narrowing* declaration. `trace_impact(net, transition_name, *, colors=None) -> ImpactMap` (also [`net.trace_impact(...)`][cpnx.PetriNet.trace_impact]) walks the static topology **forward** by BFS from the seed's **output** places, hopping place → consuming-transition → its output places, terminating on cycles (each transition expanded once; the seed never re-expanded). The COI gate is a **colour-set disjointness test**: a downstream place is pruned when its declared `color_set` is disjoint from the traced domain. The slice is deliberately **over-approximate** and thus sound — grounded in COI-SOUND (Telbisz et al., SPIN'25, Thm 1: an over-approximate slice never hides a reachable fault) and COALG-COI (Watanabe et al., ENTCS 164 (2006): the reduced model (bi)simulates the original): an **undeclared** origin traces *every* colour (no pruning), and a place with `color_set is None` (accepts any colour) is *always* included. So an `ImpactMap` (fields `origin`, `colors`, `places`, `transitions` with the seed excluded, `edges`; `.to_dict()` is JSON-serialisable and sorted) may over-name but never omits a genuinely-reachable node — it **bounds** risk, it does not prove its absence. `risk_report(net) -> dict` (also [`net.risk_report()`][cpnx.PetriNet.risk_report]) **fuses the two prongs**: it lints every transition's enabling inscriptions via ADR 0007's `lint_callable`, and for any transition that trips the linter *or* declares `impacts_colors` it attaches that transition's blast radius — one JSON-serialisable `{"findings": [...], "impact_maps": {...}}` object answering both "which transitions are hazards?" and "how far does each spread?". `to_dot(net, *, highlight_impact_from=<name>)` shades a blast radius into the DOT export (impacted nodes filled `#ffd9d9`, seed `#ff8080` with a heavier border; `None` leaves the rendering unchanged). `ImpactMap`, `trace_impact`, and `risk_report` are exported from the top-level `cpnx` package, and a `docs/cpn-invariants.json` records the grounding literature. Complexity is `O(V + E)` over places + arcs. The running demonstration is [`benchmarks/impact_cafe.py`](benchmarks/impact_cafe.py) (with [`tests/test_cafe_impact.py`](tests/test_cafe_impact.py)), the companion to `lint_cafe.py`. See [`docs/adr/0008-color-domain-impact-analysis.md`](docs/adr/0008-color-domain-impact-analysis.md).

- **The Concurrency Cafe is now a CPN-faithful topology, and `to_dot` renders place *roles* honestly.** The benchmark fixture previously showed many places with **no input arc**, obscuring how they filled. Two structural fixes make the net honest: a single **front door** `P_New_Order` — the one external source where a customer's order enters, written into `P_Ticket_Line` by a new `T_Take_Order` transition — and **explicit resource self-loops**, so each borrowing transition returns its permit through a matching output arc (a visible `M' = M − Pre + Post` borrow-and-return on the scales, grinders, group heads, and wands) instead of relying on the engine's implicit leftover-return. `to_dot` gains role-distinct rendering for the places whose tokens arrive or leave **off-arc**: a **resource pool** is a double circle filled `#dbe9ff` (seeded at construction); a **sink / terminal** and the net's **error place** are radial-gradient "wells" (an inset-shadow inverted cone a token falls into — the error place tinted salmon); an **external source** (arc in-degree 0) is dashed. Two off-arc token paths are now drawn dashed so no place looks isolated and no path is hidden: a pale, thin **dead-letter** side channel from every finite-`max_retries` transition to the error place, and a **`return (implicit)`** edge from any transition that borrows a permit without a matching output arc. Place labels de-emphasise counts (shown only when a place actually holds tokens) so the picture reads as a token's *valid paths*, not a marking snapshot; the legend lists only the encodings actually present. Benchmark drivers deposit through the new front door (micro-benchmarks that measure priority depth still target `P_Ticket_Line` directly, by design).

### Changed

- **Resource-permit returns are now *structural* by default — the engine auto-synthesizes the self-loop instead of returning permits off-arc.** cpnx returned a consumed resource permit (`Token.is_resource`) to its pool through two mechanisms: an author-declared `OutputArc(pool)` (CPN-faithful, mechanism 1), or — when no such arc existed — an implicit *leftover-return* that swept the permit back **outside the arc structure** (mechanism 2). Mechanism 2 made the marking effect `M' = M − Pre(t) + Post(t) + (auto-returned resources)`, a last term expressed by no arc, so a purely structural reading of the net was **wrong for pools**: `to_dot` could not draw the return (pools looked sourceless), `analysis.trace_impact` (ADR 0008) walked `transition.outputs` and so never saw a borrowing transition impact its pool, and P-invariants / boundedness-by-inspection did not hold from the arcs alone — the ADR 0008 caveat, and what #50's dashed `return (implicit)` edge papered over cosmetically. [`PetriNet.validate`][cpnx.PetriNet.validate] now **synthesizes the missing arc**: for every transition borrowing from a [`ResourcePlace`][cpnx.ResourcePlace] via an `InputArc` with no matching `OutputArc`, it appends an `OutputArc(pool)` marked [`synthesized=True`][cpnx.OutputArc], converting mechanism 2 into mechanism 1 with no author change. It is **behaviour-preserving** (permits were already always returned on success — only the *representation* of the return changes, off-arc sweep → on-arc deposit) and **non-breaking** (no warning, no migration). Synthesis is one-time and idempotent, triggered before the first firing or introspection from every entry point that needs it — `validate` (hence `run`), `step` (hence `drive_to_quiescence`), `to_dot`, `trace_impact`, `risk_report` — and re-armed when a place or transition is added. **Overrides:** declaring your own `OutputArc(pool)` already suppresses synthesis for that pool, and [`Transition(auto_return_resources=False)`][cpnx.Transition] suppresses it entirely (keeping the raw implicit return). **Left on the implicit path** (still correct, just not structural): `consume_all` resource borrows (a fixed-count arc cannot express "return however many you drained"), asymmetric-count borrows (already have a matching output arc by name), and the failure/rollback return (a failed firing must return the permit regardless of the self-loop). `_return_leftover_resources` is retained for exactly those cases and is a no-op for the common synthesized one. See [`docs/adr/0009-structural-resource-return.md`](docs/adr/0009-structural-resource-return.md).

- **`to_dot` pins terminal places to the sink rank, so the flow reads left-to-right end to end.** A place with incoming tokens but **no outgoing arc** (nothing consumes from it) is where the flow ends — a `SinkPlace`, or the dead-letter bin. Such a bin previously floated at rank 0 (far left, beside the sources), because its only edges were the dead-letter channels, drawn `constraint=false` so they would not warp the flow — which also left the bin rank-less. `to_dot` now emits a `{ rank=sink; ... }` group for every terminal place, inferred purely from the arc structure (out-degree 0 while produced, or the `error_place`) with no per-net hard-coding, so endpoints like the cafe's `P_Served` and `P_Trash_Can` land at the far right where they belong. To keep the dead-letter edges from splining as long, wonky curves across the diagram to a now-far-right bin, they are drawn **`constraint=true, weight=0`**: ranked (so the bin sits downstream of its feeders and the edges fan in cleanly) but weightless (so they still never pull nodes together or warp the main flow). The cafe fixture (`benchmarks/cafe`) also now showcases all three resource-return modes at once — explicit (`P_Digital_Scales`), synthesized (`P_Burr_Grinder`, `P_Espresso_Machine`), and implicit/opt-out (`P_Steam_Wand`, drawn as the dashed `return (implicit)` edge) — so it demonstrates default *and* explicit behaviour in one net.

- **`BindingPolicy.FIRST` is now the net-wide default, replacing `BindingPolicy.LEGACY`** — the Phase 3 default flip planned in [`docs/adr/0001-combinatorial-binding-search.md`](docs/adr/0001-combinatorial-binding-search.md). `FIRST` is the default for `PetriNet(binding_policy=...)` and for the policy a `Transition` inherits when its own `binding_policy` is left `None`.

  **Who is affected.** Exactly one shape changes behaviour: a transition **with a `guard`** that does not set a policy explicitly. It previously evaluated the guard once against the head of each input place and reported itself disabled if that single candidate failed; it now searches input-token combinations and fires on the first guard-satisfying one — the **head-of-line blocking** fix ADR 0001 exists to deliver. A place holding `[AAPL, MSFT]` whose guard wants `MSFT` now fires instead of stalling, so tokens previously skipped over are consumed. **Guard-free transitions are unaffected**: `_is_head_only` still routes them to the same O(1) head resolution, and ADR 0005's `consume_all` count-only fast path still engages, so neither the hot path nor the seeded RNG stream moves for them.

  **If the old behaviour is load-bearing, opt out for this release** by passing `binding_policy=BindingPolicy.LEGACY` — at `PetriNet` construction for the whole net, or on the individual transitions that need it. `LEGACY` is unchanged and still resolves head-only, so an opted-out net is byte-for-byte unaffected. It is deprecated and removed in 0.7.0 (see below), so treat the opt-out as a migration window rather than a destination.

### Deprecated

- **`BindingPolicy.LEGACY` now warns at run time and will be removed in 0.7.0.** Selecting it raises [`CpnxDeprecationWarning`][cpnx.CpnxDeprecationWarning] from every entry point that can put it in force — `PetriNet(binding_policy=...)`, the `PetriNet.binding_policy` setter, and `Transition(binding_policy=...)` including post-construction reassignment — with a message naming the transition and the removal release.

  This is the runtime signal the previous deprecation never had: 0.5.0 announced `LEGACY` as deprecated **in documentation only**, so a net relying on it had nothing to notice short of reading the changelog. The new warning category deliberately subclasses `UserWarning` rather than `DeprecationWarning`, because Python's default filters ignore `DeprecationWarning` outside `__main__` — which would have reproduced that silence in a subtler form. Filter it by its own category (`warnings.filterwarnings("ignore", category=CpnxDeprecationWarning)`) to silence it during a staged migration, or `"error"` to gate CI on it.

  **Migration.** Delete the argument to inherit the `FIRST` default, or pass `binding_policy=BindingPolicy.FIRST` explicitly. `FIRST` is a strict superset — identical selection whenever the head already satisfies the guard, plus the head-of-line fix when it doesn't, and no search cost at all without a guard — so the only thing `LEGACY` uniquely offered was the incompleteness, which is the bug. When it is removed in 0.7.0 there will deliberately be **no replacement** for head-only resolution *with* a guard; a net that must bound the search to the head candidate can set `PetriNet(binding_search_limit=1)`, but that is net-wide and signals `on_binding_search_exhausted` whenever the head fails, so it is a diagnostic knob rather than a silent `LEGACY` equivalent. Selecting *among* satisfying bindings rather than taking the first is still `BindingPolicy.RANDOM`/`PRIORITY`, both unchanged.

  Note on sequencing: [#43](https://github.com/philgresh/cpnx/issues/43) and the 0.5.0 changelog announced `LEGACY`'s **removal** for v0.6.0. That is superseded — ADR 0001's migration plan asked for the default flip and the removal to land in separate releases one deprecation cycle apart, with `LEGACY` surviving as the opt-out in between, and since `LEGACY` was still the *default* in 0.5.0 that cycle had not actually run yet. 0.6.0 is therefore the flip, and 0.7.0 the removal.

### Fixed

- **A side-effect lint finding raised while *constructing* a transition or arc now names the user's own line instead of `<string>`.** [`CpnxLintWarning`][cpnx.CpnxLintWarning] exists to tell an author which `guard`, `key`, `filter` or `condition` to fix, so the reported location is the whole point — but every lint site in `cpnx.transitions` passed a fixed `stacklevel=3`, which is correct only for post-construction *reassignment*. A dataclass assigns its fields through a **generated** `__init__`, one frame deeper, and that frame reports as `<string>`: so the common case — a finding on a callable passed straight to `Transition(...)`, `InputArc(...)` or `OutputArc(...)` — pointed at generated code naming no user line at all, while the rarer reassignment case was right. Affected `Transition.guard`, `Transition.binding_priority_key`, `InputArc.key`, `InputArc.filter` and `OutputArc.condition`. The depth is now resolved per assignment by a shared helper (`_assignment_stacklevel`) that walks outward from the caller to the first frame that is neither cpnx's own code nor the generated `__init__`, so it is correct whichever path reached it and cannot be invalidated by refactoring the validators. The walk is resolved inside the emitting helper, after the no-findings early return, so a clean callable never pays for frame inspection. `InputArc._warn_if_drain_ignores_selection`, which already took its own `stacklevel` and was passed the correct depth from each path, is unchanged. Regression tests in [`tests/test_linting.py`](tests/test_linting.py) pin `WarningMessage.filename` across all five fields for construction *and* reassignment, and pin the exact `lineno` for both — filename alone passes even with a residual off-by-one, since the intervening frames are in the test file too.

## [0.5.0] — 2026-07-27

### Added

- **Incremental enablement scheduler — the per-step transition scan is now `O(K)`, not `O(T)`.** Before this change every `step()`, `is_quiescent()`, and `is_dead()` looped over **every** registered transition (`_enabled_transition_bindings` / `_is_transition_potentially_enabled` / `_is_transition_enabled` over `self.transitions.values()`), resolving a fresh binding for each and then firing one — so a single step was `O(T)` in the transition count `T`, a `K`-firing run `O(K·T)`, all under the single global engine lock (the lock-hold time that starves the `ThreadPoolExecutor` on a wide fan-out net). The engine now maintains an incremental scheduler: a static reverse-routing table (`_input_routing`: place → transitions with an `InputArc` on it; `_output_routing`: place → transitions with an *unconditional* `OutputArc` on it) plus a per-place dirty set (`_dirty_places`), so a step re-evaluates only the `K` transitions routed from the places the last firing actually mutated. Selection is `O(1)` — a `_rng.choice` over the minimum non-empty priority bucket — and `is_quiescent()`/`is_dead()` are `O(1)` for untimed nets (`not _potentially_enabled` / `not _enabled_bindings`), which lifts `run()`'s per-iteration ceiling, not just `step()`'s. Measured by [`benchmarks/bench_transition_scan.py`](benchmarks/bench_transition_scan.py): the `scan us` probe (1-of-`T` enabled) flattens from a linear climb to a constant ~0.6 µs, and the drive's `us/step` from linear to a constant ~33 µs (total drive `O(T²)` → `O(T)`), both growth factors ~1.0 across `T` doubling 50→1600.

  **Eligibility gate and full-scan fallback (`_incremental_eligible`).** The fast path engages only when the net has no clock-driven re-enablement (`not _has_timed_features` — no `PacedResourcePlace`, no `settle_secs > 0` arc) **and** no transition uses effective `BindingPolicy.RANDOM`/`PRIORITY`. Otherwise the engine falls back to the original full-scan methods, **unchanged and byte-identical** to before. The `RANDOM`/`PRIORITY` exclusion is a determinism guarantee: those policies draw the seeded RNG *during binding resolution, per enabled transition, per step*, so resolving a different count of them would shift the seeded stream and break the pinned golden sequence in [`tests/test_seeded_determinism.py`](tests/test_seeded_determinism.py) (which therefore runs on the fallback path and passes identically). `LEGACY`/`FIRST` draw RNG only for the scheduler's own tie-break, whose stream advance depends on the candidate *count* — reproduced exactly by the maintained enabled set. The gate re-evaluates when `net.binding_policy` is reassigned, so mutating the net-level default after construction cannot leave a search-policy net on the fast path.

  **Four re-enablement hazards a naive dirty set would miss, all handled:** (a) **back-pressure release** — consuming from a place can free output capacity for a transition whose *output* arc targets it, covered by dirty-on-consume + `_output_routing`, plus `_capacity_blocked` for an *out-of-band* `place.retrieve()` the dirty set never sees; (b) **retry re-arm** — a retry-delayed rollback token becomes available purely as time passes, handled on the fast path by a `_reactivation` min-heap that re-dirties the place when `retry_delay` elapses; (c) **external-state callables / source transitions** — a `guard`/`key`/`filter` may read a rebindable global or free variable (certification's documented late-binding rule permits it — e.g. `guard=lambda toks: gate_open`), and an input-less source transition routes from no place, so both are folded into an always-re-evaluated `_volatile_transitions` set; (d) **cross-process determinism** — reconcile re-evaluates the affected transitions in registration order (`_transition_order`), not hash-seed-randomized `set` order, so a seeded net fires identically across processes. See [`docs/adr/0006-incremental-enablement.md`](docs/adr/0006-incremental-enablement.md) and [`tests/test_incremental_enablement.py`](tests/test_incremental_enablement.py).

### Deprecated

- **`BindingPolicy.LEGACY` is deprecated and will be removed in v0.6.0**, including as the default for `PetriNet(binding_policy=...)` and the implicit default a `Transition` inherits when its own `binding_policy` is left `None`. `LEGACY`'s head-of-queue behavior was retained as the default through the migration window described in [`docs/adr/0001-combinatorial-binding-search.md`](docs/adr/0001-combinatorial-binding-search.md); `BindingPolicy.FIRST` is a strict superset — identical selection whenever the head token already satisfies the guard, plus the head-of-line fix when it doesn't — and is free (no search) for guard-free transitions, so there is no remaining case where `LEGACY` behaves differently in a way worth keeping. Migrate by passing `binding_policy=BindingPolicy.FIRST` explicitly wherever `LEGACY` is relied on today, including at `PetriNet` construction.

  > **Superseded:** the removal did not land in v0.6.0. That release flips the default to `FIRST` and keeps `LEGACY` as a deprecated, warning-emitting opt-out; removal moved to 0.7.0. See the `Changed`/`Deprecated` entries under `[Unreleased]`.

### Fixed

- **A raising certified `InputArc.key` no longer disables that arc's place key-index permanently — it re-arms once selection recovers.** A **certified** `key` is served from a persistent `(key, seq)` min-heap on the place (`places._KeyIndex`), which is what makes a deep keyed drain ≈ O(N log N) instead of O(N² log N) (#30). That heap **self-disables** if the key raises on a single token — or two keys are mutually incomparable — falling back to the per-firing filter+sort, which produces identical results (so the regression was invisible). The disable used to be **one-way**: `register_key_index` rebuilt only on a *different* `key_fn` identity and `_ensure_key_index` re-registered only when `arc.key` changed identity, so one malformed token reverted that arc to the slow path for the life of the net. Removing the offending token restored correctness but left the performance regression, with nothing reporting it — and #33's fault message told the operator the fault was clearable, which was true for correctness but not for performance. The disable is now reversible: `_KeyIndex` gains `rearm()` (re-enable and back-fill from the ready set, re-disabling if a token still can't be keyed), exposed via `_TokenStore.rearm_key_index` / `Place.rearm_key_index`. The engine tracks arcs whose index disabled on a *reported* selection fault (`_key_index_disabled_arcs`) and re-arms via `Place.rearm_key_index` the next time `_order_available` selects successfully for that arc — so the fast path recovers once the offending token is gone. A **flapping** key (one that raises intermittently) cannot thrash the heap: a rebuild happens **at most once per `_KEY_INDEX_REARM_MIN_DEPOSITS` deposits** (the deposit clock is the store's monotonic `_next_seq`), and never permanently surrenders the fast path. The healthy path is untouched — the tracking set is empty for a net whose keys never raise, so `_order_available`'s success path pays only a set-membership test. Scope is the reported-fault recovery edge: a `key` that raises only on tokens its `filter` rejects disables the index silently (no fault is reported) and is left as-is; a raising `filter` never touches the index, so this is `key`-specific. The #33 `on_error` message no longer claims the disable is permanent. Regression tests in [`tests/test_key_index.py`](tests/test_key_index.py) (`TestKeyIndexRearm`) assert the *index* is serving again (`peek_by_key` non-`None`, `key_index_disabled` `False`) after recovery, plus the rate-limit and re-disable guards. Resolves [#34](https://github.com/philgresh/cpnx/issues/34); related [#30](https://github.com/philgresh/cpnx/issues/30), [#33](https://github.com/philgresh/cpnx/issues/33).

- **`drive_to_quiescence` no longer strands tokens inside a `SubstitutionTransition`'s subnet, and a subnet's internal cooldowns are now free to simulate.** Driving a net that contains a subnet on the **logical** clock silently produced a wrong result: tokens stuck in the subnet's input port (measured: 14 of 20), `is_quiescent()` reporting `True`, and a normal `DriveResult` returned. The cause was clock *value coupling* — the parent pushed its logical time onto the subnet via `advance_time` on every firing, but a `SubstitutionTransition` fires once per binding, so the second firing at the same parent instant moved the subnet clock backward-or-equal, which `advance_time` rejects; that `ValueError` surfaced as a firing failure and rolled the transition back, leaving the already-deposited token copy inside the subnet. It had never surfaced because the only subnet in the corpus (`benchmarks/cafe/stations/pastry_case.py`) was exercised only via wall-clock `run()`, where the coupling is a no-op.

  The fix separates the two things the old code conflated. A subnet's clock **value** is now isolated — the parent's logical time never crosses the port boundary, like all other parent context. Its clock **regime** (logical vs. wall) is instead **inherited** from how the parent is driven: under `drive_to_quiescence` the subnet is driven logically too, so its internal cooldowns/settles are jumped for free (deterministic, and cheap — the tight `drive_to_quiescence` loop, not `run()`'s wall-clock wait) on the subnet's *own* independent clock; under `run()` (production) the subnet runs on the wall clock, so real cooldowns are genuinely waited out. Net effect: simulating a subnet with real internal friction is now ~380× faster (a 0.05 s cooldown over 8 tokens: ~388 ms waited → ~1 ms jumped), while production timing is unchanged. `subnet_deadline_secs` bounds only the wall-clock path; a logically-driven subnet is bounded by `drive_to_quiescence`'s `max_ticks`/`max_spins`. Tradeoff: a *friction-free* subnet is ~20% heavier per firing under the logical driver (its clock machinery vs. `run()`'s), a simulation-only cost. The previously-tested behaviour that the parent pushes its clock *value* onto the subnet was itself the bug and has been removed. Regression tests in [`tests/test_subnet.py`](tests/test_subnet.py); per-firing cost, the driver-mode win, and the friction-free tradeoff are measured by [`benchmarks/bench_subnet.py`](benchmarks/bench_subnet.py).

## [0.4.0] — 2026-07-22

### Removed

- **String guards and arc expressions removed (BREAKING).** `guard=` and `InputArc`/`OutputArc` `expression=` now accept a `Callable` only; passing a `str` raises `TypeError` at construction, with a message pointing to the callable form and the config-via-closure pattern. The string-expression evaluator (`SandboxEvaluator.evaluate_compiled` and the string-eval entry point) was deleted. The former "two forms" model — a string whitelist-sandbox alongside a callable — is gone; callables are now the sole expression surface. Migration: replace `guard="expr"` with a lambda/`def`; parameterise from config by reading the value at construction time and closing over the immutable result (which certifies). See [`docs/adr/0003-inline-execution-and-string-removal.md`](docs/adr/0003-inline-execution-and-string-removal.md).
- **`InputArc.expression` removed (BREAKING).** The single `Callable[[list[Token]], list[Token]]` selection transform is replaced by two keyword-only, per-token fields: `key: Callable[[Token], object] | None` (a pure per-token sort key — eligible tokens are consumed in **ascending**/min-first key order, mirroring `Transition.binding_priority_key`, ties broken by insertion order via a stable sort; descending is `key=lambda t: -f(t)`) and `filter: Callable[[Token], bool] | None` (a pure per-token eligibility predicate — a rejected token simply stays in the place). The engine applies `filter`, then orders survivors by `key`, then consumes the first `count`; with neither set the arc is plain FIFO, unchanged. Each callable is purity-verified independently with its own inline-safe flag (`_key_inline_safe` / `_filter_inline_safe`) — a certified one runs inline under the engine lock, an uncertified one on the timeout-bounded expression pool, exactly as guards do (see the Unreleased "Inline fast path" entry above); uncertified `key`/`filter` remain fully allowed — but note they are evaluated **per token** over the whole available pool, so on a deep place an uncertified one costs a thread round-trip per token per enabling check, with a worst-case lock-hold of `len(place) * expr_timeout_secs` that `binding_search_limit` does **not** bound (it truncates candidate *bindings*, downstream of selection). A guard, by contrast, is bounded at one evaluation per candidate binding. Certifying a selection callable matters most on deep places. Relatedly, `expr_timeout_secs` bounds a `key`'s *extraction* but not the **comparisons** between the values it returns, since the sort runs inline under the lock — return plain comparables. `filter` gets the same construction-time annotated-`-> bool` check as `Transition.guard`/`OutputArc.condition`; `key` does not, since it returns an arbitrary comparable rather than `bool`. A `key`/`filter` that raises, or a `key` whose values are mutually incomparable, makes the arc unsatisfiable for that firing, exactly as a raising `expression` did before. Migration: `InputArc(expression=lambda tokens: sorted(tokens, key=f))` → `InputArc(key=f)`; `InputArc(expression=lambda tokens: [t for t in tokens if p(t)])` → `InputArc(filter=p)`; a combined sort-then-filter callable → pass both `key=` and `filter=` (the engine always filters *then* sorts, regardless of the order in an old combined callable — re-check equivalence if the old callable filtered after a positional sort). An `expression` that performed an arbitrary `list[Token] -> list[Token]` transform that is neither a sort nor a filter (e.g. positional truncation, or an order depending on relationships between tokens rather than each token's own value) has **no direct equivalent** — this is by design, since exactly that opacity made the transform unindexable. **`consume_all=True` ignores both `key` and `filter`** — a draining arc takes the whole available pool in FIFO order, so a token the `filter` rejects is still consumed; this preserves exactly what `consume_all` did to `expression`. Because that combination is never meaningful, constructing (or reassigning into) such an arc now emits a `UserWarning` naming the ignored parameter(s) — engine behavior is unchanged, the documented bypass is merely audible at the call site. Silence it with `warnings.filterwarnings("ignore", message="consume_all=True ignores")`. For "drain everything eligible", use a large `count` instead of `consume_all`. **This is the API/correctness half only: draining a deep keyed place is still `O(N^2 log N)`** (the per-firing filter+sort in `engine.py::_order_available` still re-scans and re-sorts the whole pool every firing); the per-token `key` makes a persistent per-arc key-index *possible*, but that index is not part of this change. See [`docs/adr/0004-arc-selection-key-filter.md`](docs/adr/0004-arc-selection-key-filter.md) and [issue #25](https://github.com/philgresh/cpnx/issues/25).

### Added

- **A raising `InputArc.key`/`filter` now reports through `on_error`.** Previously a selection callable that raised made its arc unsatisfiable *silently*: the transition simply looked disabled, `run()` reached quiescence with work still sitting in the place, and nothing was logged. The engine signals every other comparable degradation — `on_binding_search_exhausted`, and a wholly-broken `binding_priority_key` — so selection was the odd one out, and the per-token split sharpened it: an opaque `expression` at least let the author `try/except` internally, whereas a per-token callable's exception escapes into the engine's blanket handler and one poison token wedges the arc indefinitely. The failure behaviour is **unchanged** (the arc is still treated as unsatisfiable); only the report is new. Reports are **edge-triggered and de-duplicated** per `(transition, place)`: selection re-runs on every enabling check, so a persistent fault fires once when it starts rather than once per `step()`. The edge is identified by the *tokens* the failing attempt saw — a later fault sharing none of them is a new event and reports again. Identifying it that way rather than by "the next successful selection clears it" matters in two directions: draining the place below `count` means selection is never reached, so a success never arrives and the arc would be muted permanently (and removing the offending token is the likeliest response to the report); and `step()` versus `is_quiescent()` evaluate different pools (only the latter sees cooling tokens), so a poison token awaiting a retry would otherwise have the two alternate — clear, report, clear, report — once per poll. An ordinary empty selection — a `filter` that legitimately rejects every token, or too few eligible tokens — is a normal "not enabled" and stays silent. The original exception is wrapped in a `RuntimeError` naming the transition and place, and chained as `__cause__`; the message also notes that a raising *certified* key permanently disables that arc's place key-index, so selection reverts to the per-firing sort even once the fault clears ([#34](https://github.com/philgresh/cpnx/issues/34)). Note the pre-existing `binding_priority_key` report is de-duplicated per pass, not edge-triggered. Resolves [#29](https://github.com/philgresh/cpnx/issues/29).

- **Persistent per-arc key-index — a deep keyed drain is now ≈ O(N log N) (was O(N² log N)).** A **certified** [`InputArc.key`][cpnx.InputArc] is now served from a `(key, seq)` min-heap maintained on the place across firings, instead of re-sorting the whole available pool on every firing. Keys are computed once, at deposit; entries are deleted lazily (an entry is stale once its `seq` leaves the ready set), exactly like the existing cooling heap. The engine reads only as many ordered tokens as the resolution can actually consume — `count` for a head-only binding, `binding_search_limit + count` for a searching policy — so a firing's cost no longer scales with the depth of the place. Measured on the `batch-triage` benchmark: **128 → 299 → 2441 µs/order** at 500/2000/20000 becomes **71 → 77 → 143**, i.e. per-order cost grows 2.0× across a 40× increase in depth (was 19×), a **17× speed-up at 20 000 orders**. This completes [#25](https://github.com/philgresh/cpnx/issues/25); see [`docs/adr/0004-arc-selection-key-filter.md`](docs/adr/0004-arc-selection-key-filter.md).

  Measured against the last published release (`cpnx==0.3.2` from PyPI, identical workload through each version's own API, interleaved repeats, consumption order verified identical): **5.3× / 10.6× / 21.9× faster** at 500 / 2 000 / 20 000 tokens, with growth across a 40× depth increase falling from 29.8× to 7.3×. That A/B also caught a regression the PR-1-vs-PR-2 comparison could not see: with the index unavailable, the arc-selection split had made a deep *certified*-key drain slower than 0.3.2 (3 053 vs 2 273 µs/order), because one C-level `sorted(tokens, key=k)` had become N interpreted per-token dispatches plus a decorate-sort. Since a certified callable is called directly regardless, `_order_available` now passes it straight to `sorted(key=...)` (and a certified `filter` straight to a comprehension), which restores the C-driven loop and leaves that path **1.4× faster** than 0.3.2 instead of 0.7× slower. This matters because it is the path the timed×key residual takes.

  **This is a pure optimisation with no semantic change.** `_order_available` remains the authority on ordering — it re-sorts whatever pool it is handed — so the index can only ever be a selection hint, never a source of order, and every read can decline. It declines, falling back to the per-firing filter+sort, whenever it cannot represent the whole available pool: an **uncertified** `key` (keying runs on the deposit path, which cannot host an unbounded callable), an **uncertified** `filter` (it could not be applied at pop, and applying it after a capped read would silently under-select), a **keying failure** (a `key` that raises, or keys that are mutually incomparable — the index disables itself rather than letting a bad key turn a `deposit()` into an exception), or **timed tokens present** (the index covers ready tokens only, and a cooling token never migrates into the ready set). The last of these is the timed×key residual: such a place keeps the previous cost, and no promotion pipeline was built. Reassigning `arc.key` after construction rebuilds the index rather than serving a stale ordering.

- **Closed-world certification (`cpnx.certification`).** A new module that proves a callable guard/expression is closed-world and provably terminating: a fixed whitelist of builtins/methods, iteration bounded by the argument, transitive certification of user helpers with cycle rejection, and immutable closure cells. Exposes `certify(func) -> Verdict` and `is_inline_safe(func) -> bool`; never raises for an un-certifiable callable.
- **Inline fast path.** A **certified** callable now runs **inline** — directly, under the engine lock, with no timeout — instead of via the `ThreadPoolExecutor`; an uncertified callable keeps the existing timeout-bounded executor path unchanged. This removes a ~90×-per-call dispatch cost on the hot path, since guards are re-evaluated per transition per `step()`, and per candidate binding under `RANDOM`/`PRIORITY`. Certification changes *how* a callable runs, never *whether* it is allowed. See [`docs/adr/0003-inline-execution-and-string-removal.md`](docs/adr/0003-inline-execution-and-string-removal.md).
- **Construction-time guard return-type check.** An annotated `Transition.guard` / `OutputArc.expression` is now verified to return `bool` at construction — a non-`bool` return annotation raises `TypeError` — while unannotated callables (including all lambdas) pass through unchecked. Enforces the CPN guard contract `Type[G(t)] = Bool`. See [`docs/adr/0002-guard-type-checking-scope.md`](docs/adr/0002-guard-type-checking-scope.md).

### Changed

- **`OutputArc.expression` renamed to `condition` (BREAKING).** Same type (`Callable[[list[Token]], bool] | None`), same skip-the-arc-on-`False` semantics, same construction-time annotated-`-> bool` check — this is a pure rename, not a behavior change. `OutputArc.on_color()` now builds a `condition=` internally. The rename makes the field name honest about the mechanism: on the output side an arc expression is, in every real use, a boolean *activation* predicate, not the token-selection mechanism the (now-split) input side used the same name for. Migration: `OutputArc(expression=p)` → `OutputArc(condition=p)`. See [`docs/adr/0004-arc-selection-key-filter.md`](docs/adr/0004-arc-selection-key-filter.md).
- **Guard contract documented.** A guard is a pure predicate over a candidate binding, evaluated an unbounded number of times, possibly under the engine lock — a side-effecting guard violates this contract. Effect-freedom is documented, not enforced; certification proves closed-world termination, not the absence of side effects.

### Notes

- **Executor batching stays deferred.** A certification hit-rate of **88.7%** across the combined corpus (81.7% of cpnx's own tests, 100% of a private downstream consumer) clears the ~80% go/no-go threshold, so inline certification already covers the common case and chunked-submit batching for uncertified callables is not being pursued now.

### Fixed

- **Transient-failure retries now honour the logical clock.** When a transition's action failed and its data token was rolled back for retry, the token's `available_at` was computed as `time.monotonic() + retry_delay` — the wall clock — while every other availability check (`Place.retrieve`/`can_retrieve`, `PacedResourcePlace` pacing, input-arc settle windows) compares against the net's `model_time`. On a net driven by `advance_time`, the rolled-back token therefore received a deadline of seconds-since-boot (order 10^6–10^7) against a logical clock typically near zero, so it could **never** become retrievable again: the retry was stranded in its source place indefinitely, and `run()` could return quiescent with that work still pending. The rollback path now applies `retry_delay` against the same clock as pacing and settle, resolved through the same `PetriNet._get_model_time_under_lock()` helper the deposit path already uses. Nets that never call `advance_time` are unaffected — the fallback reproduces the previous value exactly.

---

## [0.3.2] — 2026-07-11

### Added

- **`BindingPolicy.RANDOM`** — Enumerates the guard-satisfying bindings and selects one **uniformly at random**. Reproducible when the net is constructed with a `seed` (and `max_workers=1`); otherwise it varies run to run. Unlike `FIRST`, a guard-free `RANDOM` transition still selects among *all* eligible token groups (there is no guard-free fast path), so it always enumerates. Phase 2 of the plan in [`docs/adr/0001-combinatorial-binding-search.md`](docs/adr/0001-combinatorial-binding-search.md).
- **`BindingPolicy.PRIORITY`** — Enumerates the guard-satisfying bindings and selects the one **minimizing** `Transition.binding_priority_key`. Deterministic; ties fall to insertion order.
- **`Transition.binding_priority_key`** — Optional pure `Callable[[list[Token]], object]` mapping a candidate binding (its flat token list) to a comparable sort key for `PRIORITY`. `None` (default) means oldest-first — the minimum `Token.created_at` across the binding's **data** tokens (resource permits are excluded, so an ancient permit can't tie every candidate and collapse the choice to insertion order). Must be callable or `None` — a non-callable (e.g. a string expression, which is not supported) raises `TypeError` at assignment. A candidate whose key raises or is incomparable with the running best is skipped; if every candidate is skipped the first satisfying binding (insertion order) is used, so the firing path never disagrees with the enabling probe — and `on_error` fires (once per pass, off the lock) so a wholly-broken key is not silent. The key runs **inline under the engine lock with no timeout** (unlike callable guards, which use the expression pool), so it must be trivially cheap.

### Notes (search-limit clarification)

- `RANDOM`/`PRIORITY` over the limit only "select from a truncated prefix and fire" **when that prefix contains a satisfying binding**. A guarded `RANDOM`/`PRIORITY` transition whose only satisfying binding lies beyond the first `binding_search_limit` candidates finds nothing in the prefix and is disabled for that check — it can stall and let `run()` return quiescent exactly like `FIRST`. Raise `binding_search_limit` if this matters.
- **`PetriNet(seed=...)`** — Optional integer seed for the net's internal `random.Random`. When set it makes the run reproducible, driving **both** the scheduler's tie-break among equal-priority enabled transitions **and** `RANDOM` binding selection. Pair with `max_workers=1` for strict replay.

### Changed

- The scheduler's tie-break among equal-priority enabled transitions now draws from the net's `random.Random(seed)` instance instead of the global `random` module. Behavior is unchanged when unseeded, but the global `random.seed()` no longer influences cpnx scheduling — seed the net instead.

### Notes

- **Reproducibility is probe-independent.** Enabling/quiescence checks (`is_dead`, `is_quiescent`) use an existence-only probe that never draws the RNG, so a timing-dependent number of `run()` poll iterations cannot perturb a seeded `RANDOM` run.
- **Cost.** `RANDOM`/`PRIORITY` cannot short-circuit — they scan the whole (bounded) candidate set to sample or rank — so they are typically several times costlier than `FIRST` on the firing path. `binding_search_limit` still bounds the work; if the candidate space exceeds it, selection is over the first `limit` candidates (a **truncated prefix**) and `on_binding_search_exhausted` fires even though a binding is returned.
- The default policy remains `BindingPolicy.LEGACY`; `LEGACY`/`FIRST` behavior is unchanged from 0.3.1.

---

## [0.3.1] — 2026-07-10

### Added

- **`BindingPolicy`** — A new public enum (exported from `cpnx`) controlling how a transition resolves which input tokens bind it. `BindingPolicy.LEGACY` (the default) preserves the historical behavior: only the leading `count` tokens of each input place (FIFO / `InputArc.expression` ordering) are tested, with the guard evaluated once — subject to head-of-line (HoL) blocking. `BindingPolicy.FIRST` performs a **deterministic-complete binding search**, walking input-token combinations in stable insertion order and selecting the first combination whose guard holds; this fixes HoL blocking while remaining reproducible, and reduces to `LEGACY` (no search) when the transition has no guard.
- **`Transition.binding_policy`** — Optional per-transition policy (`BindingPolicy | None`, default `None`). `None` inherits the owning net's default, so binding search is **opt-in per transition or net-wide**.
- **`PetriNet(binding_policy=..., binding_search_limit=...)`** — The net-wide default policy (`binding_policy`, default `BindingPolicy.LEGACY`) and the cap on combinations tried per enabling check under `FIRST` (`binding_search_limit`, default `1000`).
- **`PetriNet.on_binding_search_exhausted`** — A new optional callback (`Callable[[str], None] | None`) fired **outside** the engine lock (so it may call back into the net) with the transition name when a `FIRST` search reaches `binding_search_limit` without finding a satisfying binding; the transition is treated as disabled for that check, never a silent hang. Exhaustions are de-duplicated *within* a single enabling pass before dispatch; a busy `run()` loop still fires it once per `step()`/`is_quiescent()` iteration, so keep the callback cheap and debounce on your side if needed. `binding_search_limit` must be `>= 1` (validated in the constructor).

### Notes

- The default remains **`BindingPolicy.LEGACY`**, so existing nets keep their historical enabling/consumption behavior; HoL blocking is only fixed when `FIRST` is explicitly selected. Two deliberate, engine-wide refinements to the resolve/consume path apply even under `LEGACY`, so behavior is not strictly byte-for-byte for two edge cases: (1) an input arc's selection **expression is now evaluated once per firing** (at resolution) rather than a second time at consumption — nets relying on a stateful/nondeterministic `InputArc.expression` observe the single evaluation; (2) token **consumption now goes exclusively through `Place.retrieve_specific`** (by token id) for every arc, so third-party `Place` subclasses that override `retrieve`/`retrieve_all` but not `retrieve_specific` no longer see their overrides invoked during firing.
- Under `FIRST`, `binding_search_limit` bounds the search's time **and** memory (each arc's candidate stream is truncated to `binding_search_limit + 1` groups before the Cartesian product is formed), and with a callable guard also bounds the lock-hold time to roughly `binding_search_limit × expr_timeout_secs`. Because an exhausted search counts as "disabled", a net whose only satisfiable binding lies past the limit can reach quiescence with that work still pending, signalled only via `on_binding_search_exhausted`.
- Resource (`ResourcePlace`/`PacedResourcePlace`) permit arcs contribute `C(capacity, count)` interchangeable combinations to the search; list resource arcs before data arcs in `Transition.inputs` (and/or raise the limit) so the data dimension varies first. See `BindingPolicy` for details.
- This is the **opt-in realization of the combinatorial binding** that the 0.3.0 **Notes** section had said was intentionally not implemented. The search walks the `itertools.product` of each arc's `count`-sized combinations and short-circuits on the first satisfying binding; each dimension is truncated to `binding_search_limit + 1` groups first, so both work and memory stay bounded by the limit rather than by `C(N, count)`. It is Phase 1 of the plan in [`docs/adr/0001-combinatorial-binding-search.md`](docs/adr/0001-combinatorial-binding-search.md).
- Planned follow-ups: **Phase 2** (`RANDOM`/`PRIORITY` selection policies) and **Phase 3** (flip the default to complete binding search at a major version bump).

---

## [0.3.0] — 2026-06-30

### Added

- **`SandboxEvaluator.compile_expression`** — Validates a string expression via the static AST security walk and returns a compiled `eval`-mode code object. Results are cached by source text, so an identical expression is parsed and compiled at most once.
- **`SandboxEvaluator.evaluate_compiled`** — Evaluates a pre-compiled code object against a context dictionary, skipping the parse/compile step.
- **`SandboxEvaluator.maybe_compile`** — Compiles a value if it is a string expression, otherwise returns `None` (for callables/`None`), centralizing the string-vs-callable rule.
- **Benchmarks** — `benchmarks/bench_enablement.py` (native stdlib, no dependencies) plus a `benchmarks/README.md` documenting methodology for pre/post performance comparison.

### Changed

- **Compile-once string expressions** — Guard and arc string expressions are now parsed, security-walked, and compiled once at `Transition`/`InputArc`/`OutputArc` construction time and reused on every enablement check, instead of re-parsing/re-compiling on every `SandboxEvaluator.evaluate()` call. The engine's `_is_transition_enabled` hot path reuses the compiled object via `evaluate_compiled`. End-to-end enablement checks on the string-guard path improved roughly 7–8×; the isolated compile path is ~215× faster. `SandboxEvaluator.evaluate()` is preserved as a thin, cached wrapper — the public API and `PermissionError` semantics are unchanged.
- **Eager validation of string expressions** — A malformed or forbidden **string** guard/arc expression now raises `PermissionError` at `Transition`/`InputArc`/`OutputArc` construction (and on reassignment) rather than being silently treated as a disabled transition at run time. Compiled objects stay in sync with the live `guard`/`expression`, so post-construction reassignment recompiles rather than evaluating a stale predicate.

### Notes

- Lazy `itertools.product` binding enumeration (a commonly suggested optimization) was intentionally **not** implemented: the engine resolves a single deterministic binding per transition (no Cartesian product across input places), so there is no combinatorial explosion to short-circuit.

---

## [0.2.0] — 2026-06-26

### Added

- **`SinkPlace`** — A new terminal place type that counts and observes tokens without retaining them, resolving potential memory leak issues in long-lived, high-throughput pipelines. Supports an optional ring buffer to retain the most recent N tokens for inspection/debugging.
- **`on_token_dead_lettered`** — A new lifecycle callback invoked when a data token is dead-lettered to the error place after exhausting retries or failing immediately.
- **Pull Request Template** — A standardized GitHub PR template including general and project-specific guidelines (concurrency, memory-safety, styling).

### Changed

- **Error Handling & Dead-lettering Redesign** — Restored and cleaned up the dead-lettering behavior. When a transition's action fails, the data token is dead-lettered to the `error_place` once `max_retries` are exhausted (or immediately if `max_retries=0`). Surplus resource tokens are returned to their source places on success. Added try-except wrapper to executor submit calls to prevent token leaks.
- **Window-First statistics in `SinkPlace`** — Calling `drain_stats()` on a `SinkPlace` now resets `_first_deposit_time` to `None` in addition to resetting counters, supporting window-first throughput calculations.

---

## [0.1.2] — 2026-06-26

### Added

- **`action_timeout_secs`** — New optional field on `Transition`. When set, the engine
  enforces a wall-clock deadline on the action callable. Timed-out actions trigger
  atomic rollback (all consumed tokens returned to source; data tokens with a one-second
  `available_at` delay to prevent livelock) and fire the `on_error` callback with a
  descriptive `RuntimeError`. Uses a dedicated secondary executor (`cpnx-action`) to
  avoid nested-future deadlock. The underlying OS thread is not killed; callers must
  apply native I/O timeouts inside their actions to prevent zombie thread accumulation.

### Fixed

- **Encapsulation** — `SubstitutionTransition` no longer writes a `_parent_transition`
  back-reference onto the child `PetriNet` instance. Double-mapping prevention is now
  tracked entirely on the parent side via a class-level `WeakSet`, keeping subnets
  fully agnostic of their parents.
- **Atomicity** — On transition failure, all consumed tokens (resource *and* data) are
  now returned to their original source places, preserving the formal Marking exactly.
  Previously, data tokens were routed to a dead-letter `error_place`, which altered
  the Marking in a way that could not be modelled as a clean rollback. Data tokens
  receive a one-second `available_at` delay on return to prevent livelock when an
  action raises persistently. The `on_error` callback continues to fire for
  observability.
- **Sandbox purity** — `verify_callable_purity` now inspects `FunctionDef` default
  argument values. Mutable literals (`list`, `dict`, `set`) as parameter defaults
  raise `PermissionError`, closing a loophole that permitted hidden persistent state
  between transition firings.
- **Sandbox deadlock** — `SandboxEvaluator.evaluate` now blocks all iteration
  constructs: `while`, `for`, and `async for` loops, as well as list, dict, and set
  comprehensions and generator expressions. These could previously hold the engine lock
  indefinitely; comprehensions were the critical gap as they are `ast.ListComp` nodes,
  not `ast.For`, and would have bypassed a loop-only check.

---

## [0.1.1] — 2025-06-01

### Added

- Python 3.13 and 3.14 to the CI test matrix.
- PyPI publication metadata (author, `AGENTS.md`, `.env` in `.gitignore`).

---

## [0.1.0] — initial release

### Added

- Core `PetriNet` executor with thread-pool-based transition firing.
- `Place`, `ResourcePlace`, `PacedResourcePlace`, `ThresholdPlace`.
- `Token` (immutable, `FrozenDict` payload) with `evolve()` for functional updates.
- `Transition` and `SubstitutionTransition` for hierarchical (nested) nets.
- `InputArc` and `OutputArc` with arc expressions and guard support.
- Timed tokens via `available_at` and a logical model clock (`advance_time()`).
- `SandboxEvaluator` for hermetic string expression evaluation.
- `verify_callable_purity` for AST-level callable safety checks.
- Nondeterministic conflict resolution using `random.choice`.
- Bipartite topology enforcement (no place-to-place or transition-to-transition arcs).
- Pre-flight deposit validation for atomic output commits.
- Configurable `expr_timeout_secs` to bound expression evaluation time.
- `on_token_deposited`, `on_transition_fired`, and `on_error` callbacks.
- Graphviz snapshot export via `visualization.py`.
