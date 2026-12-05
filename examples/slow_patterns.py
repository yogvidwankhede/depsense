"""A script with a few slow-but-common patterns."""
import asyncio
import json
import random

import numpy as np

random.seed(0)
records = [{"id": i, "name": f"user{i}", "scores": [random.random() for _ in range(20)]} for i in range(20000)]

blob = json.dumps(records)
back = json.loads(blob)

queue = list(range(5000))
report = ""
while queue:
    item = queue.pop(0)
    if item % 1000 == 0:
        report += f"{item},"

clip = np.vectorize(lambda x: min(x, 0.5))
total = clip(np.array([r["scores"][0] for r in back])).sum()


async def main():
    await asyncio.sleep(0)
    return len(back)


print(len(blob), asyncio.run(main()), report, round(float(total), 3))
