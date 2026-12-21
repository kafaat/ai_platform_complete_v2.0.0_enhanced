"""Distance and accuracy-aware holdout buffer for WGS84 sample points."""

import math
from collections.abc import Sequence


def distance_m(a: Sequence[float], b: Sequence[float]) -> float:
    """Great-circle distance between two (latitude, longitude) points."""
    x, y = math.radians(a[0]), math.radians(b[0])
    d = math.radians(a[1] - b[1])
    h = math.sin((x - y) / 2) ** 2 + math.cos(x) * math.cos(y) * math.sin(d / 2) ** 2
    return 12742000 * math.asin(math.sqrt(min(1.0, h)))


def outside_buffer(distance: float, buffer_m: float, accuracy_a: float, accuracy_b: float) -> bool:
    """Keep the minimum separation after accounting for both error radii."""
    minimum = buffer_m + accuracy_a + accuracy_b
    return distance > 0 and distance >= minimum
