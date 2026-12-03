"""in_order: results in submission order, held items within the budget and the window."""

import random
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from agent_traces.parallel import Inline, in_order


class Ledger:
    """Track the cost of the items submitted and not yet consumed."""

    def __init__(self, pool: ThreadPoolExecutor, work) -> None:  # type: ignore[no-untyped-def]
        self.pool = pool
        self.work = work
        self.lock = threading.Lock()
        self.held = 0
        self.count = 0
        self.peaks: list[tuple[int, int]] = []

    def submit(self, item: tuple[int, int]) -> Future:
        with self.lock:
            self.held += item[1]
            self.count += 1
            self.peaks.append((self.held, self.count))
        return self.pool.submit(self.work, item)

    def consumed(self, item: tuple[int, int]) -> None:
        with self.lock:
            self.held -= item[1]
            self.count -= 1


def test_results_come_in_submission_order_whatever_order_workers_finish_in() -> None:
    rng = random.Random(3)
    items = list(range(40))
    delays = {i: rng.uniform(0, 0.01) for i in items}
    finished: list[int] = []

    def work(i: int) -> int:
        time.sleep(delays[i])
        finished.append(i)
        return i * i

    with ThreadPoolExecutor(8) as pool:
        got = [
            (i, f.result())
            for i, f in in_order(
                lambda i: pool.submit(work, i), items, cost=lambda _: 1, budget=100, window=16
            )
        ]

    assert got == [(i, i * i) for i in items]
    assert finished != items  # the workers did finish out of order


def test_held_items_stay_within_the_budget_and_the_window() -> None:
    rng = random.Random(5)
    items = [(i, rng.randint(1, 30)) for i in range(200)]
    with ThreadPoolExecutor(8) as pool:
        ledger = Ledger(pool, lambda item: time.sleep(rng.uniform(0, 0.002)))
        for item, future in in_order(
            ledger.submit, items, cost=lambda item: item[1], budget=50, window=6
        ):
            future.result()
            ledger.consumed(item)

    assert max(held for held, _ in ledger.peaks) <= 50
    assert max(count for _, count in ledger.peaks) <= 6
    assert ledger.held == 0


def test_an_item_above_the_budget_runs_alone() -> None:
    items = [(0, 10), (1, 10), (2, 500), (3, 10), (4, 10)]
    with ThreadPoolExecutor(4) as pool:
        ledger = Ledger(pool, lambda item: item[0])
        order = []
        for item, future in in_order(
            ledger.submit, items, cost=lambda item: item[1], budget=100, window=10
        ):
            order.append(future.result())
            ledger.consumed(item)

    assert order == [0, 1, 2, 3, 4]
    assert (500, 1) in ledger.peaks  # nothing else was held with the large item


def test_a_failed_item_does_not_stop_the_others() -> None:
    def work(i: int) -> int:
        if i == 3:
            raise ValueError("boom")
        return i

    with ThreadPoolExecutor(4) as pool:
        outcomes = []
        for _, f in in_order(
            lambda i: pool.submit(work, i), range(8), cost=lambda _: 1, budget=4, window=4
        ):
            outcomes.append(type(f.exception()).__name__ if f.exception() else f.result())

    assert outcomes == [0, 1, 2, "ValueError", 4, 5, 6, 7]


def test_the_consumer_holds_the_budget_until_it_asks_for_the_next_item() -> None:
    submitted = []

    def submit(i: int) -> Future:
        submitted.append(i)
        return Inline().submit(lambda: i)

    results = in_order(submit, range(5), cost=lambda _: 10, budget=20, window=10)
    first, _ = next(results)

    assert first == 0
    assert submitted == [0, 1]
    next(results)
    assert submitted == [0, 1, 2]


def test_a_window_below_one_is_refused() -> None:
    with pytest.raises(ValueError):
        list(in_order(Inline().submit, [], cost=len, budget=1, window=0))
