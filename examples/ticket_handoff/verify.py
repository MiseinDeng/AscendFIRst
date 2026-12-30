"""Count logical element visits, not elapsed time or hardware memory traffic."""

import json
from pathlib import Path
import sys

from span import span


class CountedValues:
    def __init__(self, values):
        self.values = values
        self.visits = 0

    def __iter__(self):
        for value in self.values:
            self.visits += 1
            yield value


def check():
    visits = 0
    for row in [(7,), (-3, -1, -9, -9, -7), (5, 0, 11, 2, -4, 11)]:
        sample = CountedValues(row)
        if span(sample) != max(row) - min(row):
            return {"verified": False}
        visits += sample.visits
    return {"verified": True, "metrics": {"visits": visits}}


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(check()), encoding="utf-8")
