import numpy as np
import pandas as pd
from sklearn.datasets import load_boston
import yaml

arr = np.array([1, 2, 3], dtype=np.float)
print(np.NaN, arr)
df = pd.DataFrame({"a": [1, 2]})
for k, v in df.iteritems():
    print(k, v)
