"""Deterministic little-endian FP32 inputs and a scalar CPU golden."""

import math
import random
import sys
from array import array
from pathlib import Path


CASES = {"small": (4104, 307), "large": (262152, 409)}
ATOL = 1e-5
RTOL = 1e-5


def pack(values):
    data = array("f", values)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def unpack(data):
    values = array("f")
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def scalar(x, y):
    # Stable double-precision sigmoid, rounded only when stored as FP32.
    if x >= 0:
        sigmoid = 1 / (1 + math.exp(-x))
    else:
        exp_x = math.exp(x)
        sigmoid = exp_x / (1 + exp_x)
    return x * sigmoid + y


def generate(directory):
    for name, (elements, seed) in CASES.items():
        rng = random.Random(seed)
        x = [0.0, -16.0, 16.0, -1.0, 1.0, -0.25, 0.25, 0.0]
        y = [1.0, 0.0, 0.0, -2.0, 2.0, 1.5, -1.5, -0.5]
        x.extend((rng.getrandbits(12) - 2048) / 128 for _ in range(elements - len(x)))
        y.extend((rng.getrandbits(10) - 512) / 128 for _ in range(elements - len(y)))
        (directory / f"{name}.x.f32").write_bytes(pack(x))
        (directory / f"{name}.y.f32").write_bytes(pack(y))
        (directory / f"{name}.golden.f32").write_bytes(pack(scalar(a, b) for a, b in zip(x, y, strict=True)))


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
