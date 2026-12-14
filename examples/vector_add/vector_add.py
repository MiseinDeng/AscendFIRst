"""Small CPU example used by the local baseline."""


def vector_add(left: list[int], right: list[int]) -> list[int]:
    if len(left) != len(right):
        raise ValueError("Vectors must have equal lengths")
    return [a + b for a, b in zip(left, right)]
