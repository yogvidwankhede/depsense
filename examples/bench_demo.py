"""Mixed workload: a pure-Python loop plus some numpy array math."""
import numpy as np


def python_part(n: int) -> int:
    total = 0
    for i in range(n):
        if i % 3 == 0:
            total += i * i
        else:
            total -= i
    return total


def numpy_part(n: int) -> float:
    a = np.arange(n, dtype=np.float64)
    return float(np.sqrt(a * a + 1.0).sum() + np.sort(a[::-1])[: n // 2].mean())


print(python_part(2_000_000), numpy_part(3_000_000))
