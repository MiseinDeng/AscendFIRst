import json
import sys
from pathlib import Path
from time import perf_counter_ns

from vector_add import vector_add


left = list(range(512))
right = list(reversed(left))
verified = vector_add(left, right) == [511] * 512 and vector_add([], []) == []
start = perf_counter_ns()
for _ in range(200):
    vector_add(left, right)
elapsed_ns = (perf_counter_ns() - start) / 200
Path(sys.argv[1]).write_text(json.dumps({"verified": verified, "metrics": {"elapsed_ns": elapsed_ns}}), encoding="utf-8")
