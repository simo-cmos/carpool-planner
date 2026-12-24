"""Large neighbourhood search: take a plan apart around one spot and rebuild it better.

It always holds a complete plan, so it can stop at any time. That makes it the planner for groups
too big to solve to proof, and it hands the exact solver (core/optimal.py) a good first plan.
Method: Shaw (1998), Ropke & Pisinger (2006), with moves that change who drives.
"""

from __future__ import annotations

import math
import random
from typing import Sequence

from core.carpool_problem import CarpoolProblem, Clock, Solution

MAX_REMEMBERED_CARS = 100_000  # about 25 MB


def improve(
    problem: CarpoolProblem,
    *,
    drivers: Sequence[int] | None = None,
    start: dict[int, list[int]] | None = None,
    steps: int = 1_000,
    clock: Clock | None = None,
    target: float = 0.0,
) -> Solution:
    """Improve *start* (pickup nodes per driver), or a plan built from nothing.

    With *drivers* given exactly those people drive. Stops early at a cost of *target*. The random
    seed is fixed, so the same group gets the same plan unless the clock ends the search.
    """
    return _Search(problem, drivers).run(start, steps, clock, target)


class _Search:
    def __init__(self, problem: CarpoolProblem, drivers: Sequence[int] | None):
        self.problem = problem
        self.fixed = drivers is not None
        self.must_drive = set(problem.mandatory if drivers is None else drivers)
        self.may_drive = [d for d in problem.drivers if drivers is None or d in self.must_drive]
        self.random = random.Random(0)
        self.known: dict[tuple[int, tuple[int, ...]], float] = {}
        self.options: dict[int, list[int]] = {person: [] for person in range(problem.n)}
        for node, person in enumerate(problem.node_person):
            self.options[person].append(node)
        km = problem.km
        self.near = [
            sorted(range(problem.n), key=lambda other: (km[person, other] + km[other, person], other))
            for person in range(problem.n)
        ]

    def cost(self, driver: int, nodes: tuple[int, ...]) -> float:
        key = driver, nodes
        value = self.known.get(key)
        if value is None:
            if len(self.known) >= MAX_REMEMBERED_CARS:
                self.known.clear()
            value = self.known[key] = self.problem.car_cost(driver, nodes)
        return value

    def total(self, plan: dict[int, tuple[int, ...]], left: set[int]) -> float:
        return sum(self.cost(d, nodes) for d, nodes in plan.items()) + sum(self.problem.leave_out[p] for p in left)

    def run(self, start, steps: int, clock: Clock | None, target: float) -> Solution:
        if start is None:
            # Everybody who may drive does; closing cars is the search's easiest move.
            plan: dict[int, tuple[int, ...]] = {driver: () for driver in self.may_drive}
        else:
            plan = {driver: tuple(nodes) for driver, nodes in start.items()}
        node_person = self.problem.node_person
        left = set(range(self.problem.n)) - set(plan) - {node_person[node] for nodes in plan.values() for node in nodes}
        plan, left = self.rebuild(plan, left)
        cost = self.total(plan, left)
        best, best_cost = plan, cost
        warm = 0.02 * min(cost, 1e4)
        for step in range(steps):
            if best_cost <= target + 1e-6 or (clock and clock.left() <= 0):
                break
            trial, trial_left = self.rebuild(*self.take_apart(plan, left))
            trial_cost = self.total(trial, trial_left)
            heat = warm * (0.02 ** (step / steps)) + 1e-9
            if trial_cost < cost or self.random.random() < math.exp(max((cost - trial_cost) / heat, -50.0)):
                plan, left, cost = trial, trial_left, trial_cost
                if cost < best_cost - 1e-9:
                    best, best_cost = plan, cost
        return self.problem.solution({driver: list(nodes) for driver, nodes in best.items()})

    def take_apart(self, plan, left):
        """Remove neighbours, and often close a car or open one for somebody who is riding."""
        node_person, choose = self.problem.node_person, self.random
        plan, left = dict(plan), set(left)
        count = choose.randint(2, max(3, min(10, self.problem.n // 3)))
        centre = choose.choice(sorted(left)) if left else choose.randrange(self.problem.n)
        if not self.fixed:
            roll = choose.random()
            closable = [driver for driver in plan if driver not in self.must_drive]
            riding = [driver for driver in self.may_drive if driver not in plan]
            if roll < 0.35 and closable:
                centre = choose.choice(closable)
                left.add(centre)
                left.update(node_person[node] for node in plan.pop(centre))
            if (roll > 0.65 or roll < 0.15) and riding:
                centre = min(riding, key=self.near[centre].index) if choose.random() < 0.5 else choose.choice(riding)
                left.discard(centre)
                plan = {d: tuple(n for n in nodes if node_person[n] != centre) for d, nodes in plan.items()}
                plan[centre] = ()
        roll = choose.random()
        if roll < 0.3:  # everybody in the two or three cars around this spot
            out = set()
            for person in self.near[centre]:
                for driver, nodes in plan.items():
                    riders = {node_person[node] for node in nodes}
                    if (person == driver or person in riders) and len(out) < count + 3:
                        out |= riders
        elif roll < 0.5:  # anywhere: time windows and rules can tie people together who live far apart
            out = set(choose.sample(range(self.problem.n), min(count, self.problem.n))) - set(plan)
        else:  # neighbours, not always the very nearest
            pool = [person for person in self.near[centre] if person not in plan]
            out = {pool.pop(int(len(pool) * choose.random() ** 4)) for _ in range(min(count, len(pool)))}
        left |= out
        return {d: tuple(n for n in nodes if node_person[n] not in out) for d, nodes in plan.items()}, left

    def best_spot(self, driver: int, nodes: tuple[int, ...], person: int):
        """Cheapest way to add *person* to one car as (extra cost, new pickup nodes)."""
        if len(nodes) >= self.problem.capacity[driver]:
            return math.inf, nodes
        now = self.cost(driver, nodes)
        return min(
            (self.cost(driver, route) - now, route)
            for node in self.options[person]
            for route in (nodes[:at] + (node,) + nodes[at:] for at in range(len(nodes) + 1))
        )

    def rebuild(self, plan, left):
        """Put people back, first whoever loses most by not getting their best car now."""
        plan, left = dict(plan), set(left)
        spots = {person: {d: self.best_spot(d, nodes, person) for d, nodes in plan.items()} for person in left}
        while spots:
            pick = None
            for person in sorted(spots):
                ranked = sorted((extra, driver) for driver, (extra, _route) in spots[person].items())[:2]
                if not ranked or ranked[0][0] == math.inf:
                    continue
                regret = (ranked[1][0] if len(ranked) > 1 else math.inf) - ranked[0][0]
                if pick is None or (regret, -ranked[0][0]) > pick[0]:
                    pick = (regret, -ranked[0][0]), person, ranked[0][1]
            if pick is None:
                break
            _regret, person, driver = pick
            plan[driver] = spots.pop(person)[driver][1]
            left.discard(person)
            for other, by_car in spots.items():
                by_car[driver] = self.best_spot(driver, plan[driver], other)
        return plan, left
