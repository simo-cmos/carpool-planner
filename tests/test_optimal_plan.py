"""The default planner: proven plans against brute force, rules, time windows, meetups, big groups."""

import itertools
import random
import unittest
from unittest.mock import patch

import core.plan_finder
from core.carpool_problem import (
    BROKEN_RULE_KM,
    FEWEST_KM_WEIGHTS,
    UNASSIGNED_KM,
    CarpoolProblem,
    MeetupOption,
    Weights,
)
from core.models import Car, Location, Participant
from core.neighbourhood import improve
from core.optimal import CarpoolModel
from core.plan_finder import PlanFinder


def _place(rng, name, spread=0.3):
    return Location(name, 44.5 + rng.uniform(-spread, spread), 15.3 + rng.uniform(-spread, spread))


def _group(seed, people, drivers, *, seats=(3, 4, 5), windows=False):
    rng = random.Random(seed)
    group = []
    for index in range(people):
        person = Participant(f"p{index}", _place(rng, f"p{index}"))
        if index < drivers:
            person.car = Car("gasoline", 6.0, rng.choice(seats))
        if windows and rng.random() < 0.6:
            person.outbound_earliest_time_min = rng.randrange(1020, 1110, 15)
            person.outbound_latest_time_min = person.outbound_earliest_time_min + rng.choice([15, 45])
        if windows and rng.random() < 0.4:
            person.return_latest_time_min = rng.randrange(1320, 1430, 15)
        if windows and rng.random() < 0.3:
            person.return_earliest_time_min = rng.randrange(1300, 1400, 15)
        group.append(person)
    return group, Location("dest", 44.6, 15.4, 1140 if windows else None)


def _brute_force(problem, only_drivers=None):
    """Cheapest cost over every choice of drivers, passengers, pickup order and meetup place."""
    nodes_of = {}
    for node, person in enumerate(problem.node_person):
        nodes_of.setdefault(person, []).append(node)
    cheapest_car = {}

    def car(driver, riders):
        if (driver, riders) not in cheapest_car:
            cheapest_car[driver, riders] = min(
                problem.car_cost(driver, nodes)
                for order in itertools.permutations(riders)
                for nodes in itertools.product(*(nodes_of[person] for person in order))
            )
        return cheapest_car[driver, riders]

    best = float("inf")
    choices = [only_drivers] if only_drivers else itertools.chain.from_iterable(
        itertools.combinations(problem.drivers, count) for count in range(1, len(problem.drivers) + 1)
    )
    for drivers in choices:
        if not set(problem.mandatory) <= set(drivers):
            continue
        riders = [person for person in range(problem.n) if person not in drivers]
        for labels in itertools.product(drivers, repeat=len(riders)):
            cars = {d: tuple(p for p, label in zip(riders, labels) if label == d) for d in drivers}
            if all(len(passengers) <= problem.capacity[d] for d, passengers in cars.items()):
                best = min(best, sum(car(d, passengers) for d, passengers in cars.items()))
    return best


class ProvenPlanTests(unittest.TestCase):
    def _check(self, problem, only_drivers=None):
        solution = PlanFinder(problem).best(only_drivers)
        self.assertTrue(solution.proven)
        self.assertAlmostEqual(solution.cost, _brute_force(problem, only_drivers), places=4)
        self.assertEqual(solution.unassigned, [])
        return solution

    def test_matches_brute_force(self) -> None:
        for seed in range(6):
            with self.subTest(seed=seed):
                self._check(CarpoolProblem(*_group(seed, 7, 3)))

    def test_matches_brute_force_on_km_alone(self) -> None:
        for seed in range(3):
            with self.subTest(seed=seed):
                self._check(CarpoolProblem(*_group(seed, 7, 3), weights=FEWEST_KM_WEIGHTS))

    def test_matches_brute_force_with_time_windows(self) -> None:
        for seed in range(6):
            with self.subTest(seed=seed):
                self._check(CarpoolProblem(*_group(seed, 7, 3, windows=True)))

    def test_matches_brute_force_with_rules(self) -> None:
        for seed in range(6):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                rules = {
                    "pickup_order_rules": [tuple(rng.sample(range(7), 2)) for _ in range(2)],
                    "ride_together_rules": [tuple(rng.sample(range(7), 2))],
                }
                solution = self._check(CarpoolProblem(*_group(seed, 7, 3, windows=seed % 2 == 0), **rules))
                self.assertLess(solution.cost, BROKEN_RULE_KM / 2)

    def test_matches_brute_force_with_given_and_mandatory_drivers(self) -> None:
        group, destination = _group(3, 7, 3)
        self._check(CarpoolProblem(group, destination), (0, 2))
        group[1].force_drive_alone = True
        self.assertIn(1, self._check(CarpoolProblem(group, destination)).cars)

    def test_matches_brute_force_with_meetups(self) -> None:
        used = 0
        for seed in range(4):
            with self.subTest(seed=seed):
                group, destination = _group(seed, 6, 2, seats=(4, 5))
                rng = random.Random(seed)
                meetups = {
                    person: [
                        MeetupOption(
                            Location("spot", group[person].location.latitude + rng.uniform(-0.03, 0.03),
                                     group[person].location.longitude + rng.uniform(-0.03, 0.03)),
                            0.5,
                        )
                        for _option in range(2)
                    ]
                    for person in range(2, 6)
                }
                used += len(self._check(CarpoolProblem(group, destination, meetups=meetups)).meetups)
        self.assertGreater(used, 0)

    def test_one_way_roads_and_unknown_legs(self) -> None:
        group, destination = _group(5, 7, 3)
        rng = random.Random(5)

        def matrices(places):
            km = [[0.0 if a == b else rng.uniform(5, 60) for b in range(len(places))] for a in range(len(places))]
            km[0][1] = None
            return km, [[None if value is None else value * 1.2 for value in row] for row in km]

        self._check(CarpoolProblem(group, destination, matrices=matrices))

    def test_same_plan_every_time(self) -> None:
        group, destination = _group(8, 16, 6, seats=(4, 5))
        first, second = (PlanFinder(CarpoolProblem(group, destination)).best() for _run in range(2))
        self.assertTrue(first.proven)
        self.assertEqual(first.cars, second.cars)

    def test_too_few_seats_leaves_the_fewest_people_behind(self) -> None:
        group, destination = _group(1, 9, 1, seats=(4,))
        solution = PlanFinder(CarpoolProblem(group, destination)).best()
        self.assertEqual(len(solution.unassigned), 5)
        self.assertGreater(solution.cost, 5 * UNASSIGNED_KM)


class QuickSearchTests(unittest.TestCase):
    def test_finds_the_proven_plan_for_small_groups(self) -> None:
        for seed in range(4):
            problem = CarpoolProblem(*_group(seed, 10, 4, seats=(4, 5)))
            proven = PlanFinder(problem).best()
            self.assertLessEqual(improve(problem, steps=600).cost, proven.cost * 1.03, seed)

    def test_big_group_gets_a_complete_plan(self) -> None:
        problem = CarpoolProblem(*_group(2, 40, 14, seats=(4, 5, 7)))
        finder = PlanFinder(problem)
        self.assertIsNone(finder.model)
        solution = finder.best()
        travelling = sorted([*solution.cars, *(p for riders in solution.cars.values() for p in riders)])
        self.assertEqual(travelling, list(range(40)))
        self.assertFalse(solution.proven)

    def test_works_without_the_native_library(self) -> None:
        problem = CarpoolProblem(*_group(2, 10, 4))
        with patch.object(core.plan_finder, "CarpoolModel", None):
            self.assertEqual(PlanFinder(problem).best().unassigned, [])

    def test_time_running_out_still_gives_a_complete_plan(self) -> None:
        group, destination = _group(4, 20, 8, seats=(4, 5), windows=True)
        with patch.object(core.plan_finder, "SEARCH_SECONDS", 0.0):
            self.assertEqual(PlanFinder(CarpoolProblem(group, destination)).best().unassigned, [])

    def test_car_table_agrees_with_the_one_car_cost(self) -> None:
        problem = CarpoolProblem(*_group(9, 7, 3), weights=Weights(), pickup_order_rules=[(4, 5)])
        model = CarpoolModel(problem)
        for row, driver in enumerate(model.drivers):
            for car in range(len(model.masks)):
                if model.cost[row, car] < float("inf"):
                    self.assertAlmostEqual(model.cost[row, car], problem.car_cost(driver, model.pickups(row, car)))


if __name__ == "__main__":
    unittest.main()
