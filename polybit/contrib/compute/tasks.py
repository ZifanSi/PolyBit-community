"""What a rig can be asked to do. To add one, write a function and put it in TASKS.

Two rigs must give byte-identical answers, whatever the hardware: integers and strings
only, no floats, no clock, no randomness. Check the arguments hard, the rig trusts them.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from math import isqrt
from typing import Any

from polybit.errors import PolyBitError

Answer = dict[str, Any]


class TaskError(PolyBitError):
    pass


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise TaskError(message)


def _sieve(limit: int) -> list[int]:
    flags = bytearray([1]) * (limit + 1)
    flags[:2] = b"\x00\x00"[: limit + 1]
    for p in range(2, isqrt(limit) + 1):
        if flags[p]:
            flags[p * p :: p] = bytes(len(range(p * p, limit + 1, p)))
    return [i for i, f in enumerate(flags) if f]


def check_primes(start: int, end: int) -> None:
    _need(2 <= start <= end <= 10**12, "primes needs 2 <= start <= end <= 10^12")
    _need(end - start <= 5_000_000, "primes takes at most 5 million numbers at a time")


def primes(start: int, end: int) -> Answer:
    """How many primes in [start, end], and their sum."""
    flags = bytearray([1]) * (end - start + 1)
    for p in _sieve(isqrt(end)):
        first = max(p * p, (start + p - 1) // p * p)
        flags[first - start :: p] = bytes(len(range(first, end + 1, p)))
    found = [start + i for i, f in enumerate(flags) if f]
    return {"count": len(found), "sum": str(sum(found))}


def check_matmul(n: int, seed: int) -> None:
    _need(1 <= n <= 256, "matmul needs 1 <= n <= 256")
    _need(0 <= seed < 2**31, "matmul needs 0 <= seed < 2^31")


def matmul(n: int, seed: int) -> Answer:
    """Hash of the product of two n x n integer matrices grown from a seed."""
    state = seed

    def matrix() -> list[list[int]]:
        nonlocal state
        rows = []
        for _ in range(n):
            row = []
            for _ in range(n):
                state = (state * 1103515245 + 12345) % 2**31
                row.append(state >> 16)
            rows.append(row)
        return rows

    a, b = matrix(), list(zip(*matrix(), strict=True))
    digest = hashlib.sha256()
    for row in a:
        digest.update(json.dumps([sum(x * y for x, y in zip(row, col, strict=True)) for col in b]).encode())
    return {"sha256": digest.hexdigest()}


# name: (check, run, the argument names both take)
TASKS: dict[str, tuple[Callable[..., None], Callable[..., Answer], frozenset[str]]] = {
    "primes": (check_primes, primes, frozenset({"start", "end"})),
    "matmul": (check_matmul, matmul, frozenset({"n", "seed"})),
}


def check(task: str, args: Any) -> None:
    _need(task in TASKS, f"No task `{task}`. There is: {', '.join(TASKS)}.")
    checker, _, names = TASKS[task]
    _need(
        isinstance(args, dict) and set(args) == names
        and all(isinstance(v, int) and not isinstance(v, bool) for v in args.values()),
        f"{task} takes {', '.join(f'{n}=<number>' for n in sorted(names))}.",
    )
    checker(**args)


def run(task: str, args: Any) -> Answer:
    check(task, args)
    return TASKS[task][1](**args)
