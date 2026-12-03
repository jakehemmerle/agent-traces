"""Run work in a pool, a bounded amount at a time, and hand back the results in order.

``in_order`` submits items in their given order while the items it holds stay
within a cost budget and a count, and yields each item with its future in that
same order. The consumer handles one result at a time, so what it does with the
results never depends on the order in which the workers finish.

An item is held from its submission until the consumer asks for the next item,
so the budget covers a result that has finished and waits for the consumer as
well as one that is still running. An item that costs more than the whole
budget waits until nothing else is held, then runs alone.
"""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Executor, Future


def in_order[T, R](
    submit: Callable[[T], Future[R]],
    items: Iterable[T],
    *,
    cost: Callable[[T], int],
    budget: int,
    window: int,
) -> Iterator[tuple[T, Future[R]]]:
    """Yield ``(item, future)`` for every item, in order, each once its future is done.

    At most ``window`` items are held at once, and their costs sum to at most
    ``budget`` unless a single item costs more.
    """
    if window < 1:
        raise ValueError("window must be at least 1")
    held: deque[tuple[T, int, Future[R]]] = deque()
    used = 0
    pending = iter(items)
    end = object()
    upcoming: object = next(pending, end)
    while True:
        while upcoming is not end and len(held) < window:
            item: T = upcoming  # type: ignore[assignment]
            size = cost(item)
            if held and used + size > budget:
                break
            held.append((item, size, submit(item)))
            used += size
            upcoming = next(pending, end)
        if not held:
            return
        item, size, future = held.popleft()
        future.exception()  # wait until it is done, without raising
        try:
            yield item, future
        finally:
            used -= size
            # Drop the result before more items start, so its memory is free.
            del item, future


class Inline(Executor):
    """An executor that runs each call at once in the calling thread."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future
