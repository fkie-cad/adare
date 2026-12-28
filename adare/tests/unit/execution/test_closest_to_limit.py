"""``ClosestToStrategy`` with a position takes no match beyond ``max_distance``."""

import pytest

from adare.backend.experiment.target_resolver import MCPTargetResolver, TargetMatch
from adare.types.playbook import ClosestToStrategy

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ('limit', 'places', 'taken'),
    [
        (18, [(100, 300), (100, 210)], (100, 300)),
        (18, [(108, 306), (100, 210)], (108, 306)),
        (18, [(100, 210), (100, 390)], None),  # the icon at the place is covered: not its neighbor
        (None, [(100, 210), (100, 400)], (100, 210)),
    ],
)
def test_a_neighbor_is_not_taken(limit, places, taken):
    matches = [TargetMatch(coordinates=place, confidence=0.95, method='image') for place in places]
    found = MCPTargetResolver._select_closest_to_coords(matches, ClosestToStrategy(x=100, y=300, max_distance=limit))
    assert (found.coordinates if found else None) == taken
