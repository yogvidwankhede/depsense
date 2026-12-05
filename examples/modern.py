import tomllib
from itertools import batched

import numpy as np

type Pair = tuple[int, int]


def area(points: list[Pair]) -> float:
    xs = np.array([p[0] for p in points], dtype=float)
    ys = np.array([p[1] for p in points], dtype=float)
    return float(np.trapezoid(ys, xs))


match [list(b) for b in batched(range(6), 2)]:
    case [first, *rest]:
        print("first batch", first, "area", area([(0, 0), (1, 1), (2, 0)]))
