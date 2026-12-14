"""Bounded ground-path prefixes and run-local connector failure memory."""
import math


def surface_prefix(path, origin, budget):
    """Take complete surface samples only; do not invent a new endpoint."""
    prefix = []
    previous = origin
    used = 0.0
    for point in path:
        current = [point[axis] for axis in 'xyz']
        used += math.dist(previous, current)
        if used > budget:
            break
        prefix.append(point)
        previous = current
    if math.dist(origin[:2], previous[:2]) < .05:
        return []
    return prefix


def melee_surface_prefix(path, origin, target, budget):
    """Stop at the first grounded contact sample, or don't approach at all."""
    prefix = surface_prefix(path, origin, budget)
    for index, point in enumerate(prefix):
        if math.dist(tuple(point[axis] for axis in 'xyz'), target) <= 5.0:
            return prefix[:index + 1]
    return []


class ProjectionFailures:
    def __init__(self):
        self._keys = set()

    def contains(self, origin, destination):
        return (tuple(origin), tuple(destination)) in self._keys

    def record(self, origin, destination, error):
        text = str(error).strip()
        if ('endpoint projection exceeds 1 yard; arrival not authorized' in text
                or text == 'endpoint projection >1'):
            self._keys.add((tuple(origin), tuple(destination)))
