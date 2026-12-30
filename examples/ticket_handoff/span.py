"""Baseline for nonempty sequences of integers."""


def span(values):
    return max(values) - min(values)
