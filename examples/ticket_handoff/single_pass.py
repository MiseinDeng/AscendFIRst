"""The draft supplied by the scripted author."""


def span(values):
    items = iter(values)
    low = high = next(items)
    for value in items:
        low = min(low, value)
        high = max(high, value)
    return high - low
