"""Tests for the driver-combination search and the comfort-aware plan cost."""

import random
import unittest

from core.apca import APCAAlgorithm
from core.driver_selection import DriverSelector
from core.config import COMFORT_KM_PER_MINUTE
from core.models import Car, Location, Participant
from core.plan_search import (
    BALANCED,
    _solution_cost,
    feasible_driver_combinations,
    plan_cost,
    search_driver_sets,
)
from core.utils import excess_ride_minutes


def _group(seed: int, people: int = 8, drivers: int = 4):
    rng = random.Random(seed)
    participants = [
        Participant(
            f"p{index}",
            Location(f"p{index}", 44.5 + rng.uniform(-0.25, 0.25), 15.3 + rng.uniform(-0.35, 0.35)),
            car=Car("gasoline", 6.0, 5) if index < drivers else None,
        )
        for index in range(people)
    ]
    return participants, Location("dest", 44.5 + rng.uniform(-0.3, 0.3), 15.3 + rng.uniform(-0.4, 0.4))


def _cost(participants, destination, driver_indices) -> float:
    solver = APCAAlgorithm(
        participants, list(driver_indices), destination, comfort_km_per_minute=COMFORT_KM_PER_MINUTE
    )
    assignment, _unassigned, _fitness = solver._search_local()
    return _solution_cost(solver, assignment)[1]


class PlanSearchTests(unittest.TestCase):
    def _search(self, participants, destination, **rules):
        return search_driver_sets(participants, destination, lambda _drivers: (participants, None, None), **rules)

    def test_short_rides_are_never_charged(self) -> None:
        self.assertEqual(excess_ride_minutes(30, 12), 0.0)
        self.assertEqual(excess_ride_minutes(100, 30), 40.0)

    def test_an_extra_car_has_to_save_more_than_it_costs(self) -> None:
        self.assertLess(plan_cost(100, 0, 2), plan_cost(98, 0, 3))
        self.assertGreater(plan_cost(100, 60, 2), plan_cost(105, 0, 3))

    def test_balanced_set_is_never_worse_than_the_scored_sets(self) -> None:
        for seed in range(5):
            participants, destination = _group(seed)
            balanced = next(item for item in self._search(participants, destination) if item.name == BALANCED)
            scored = DriverSelector(participants, destination).select_driver_sets()
            best_scored = min(_cost(participants, destination, item.driver_indices) for item in scored)
            self.assertLessEqual(_cost(participants, destination, balanced.driver_indices), best_scored + 1e-6, seed)

    def test_combinations_seat_everyone_and_keep_solo_drivers(self) -> None:
        participants, _destination = _group(1)
        participants[2].force_drive_alone = True
        combos = feasible_driver_combinations(participants)
        self.assertTrue(combos)
        for combo in combos:
            self.assertIn(2, combo)
            seats = sum(participants[index].car.available_seats for index in combo)
            self.assertGreaterEqual(seats, len(participants) - len(combo))

    def test_result_is_the_same_on_every_run(self) -> None:
        participants, destination = _group(3)
        first = [(item.name, item.driver_indices) for item in self._search(participants, destination)]
        self.assertEqual(first, [(item.name, item.driver_indices) for item in self._search(participants, destination)])

    def test_nobody_has_enough_seats(self) -> None:
        participants, destination = _group(4, people=12, drivers=1)
        self.assertEqual(self._search(participants, destination), [])


if __name__ == "__main__":
    unittest.main()
