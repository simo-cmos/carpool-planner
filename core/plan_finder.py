"""The default planner: proven best plans for normal groups, a quick good plan for big ones."""

from __future__ import annotations

from math import comb
from typing import Sequence

from core.carpool_problem import CarpoolProblem, Clock, Solution
from core.config import SEARCH_SECONDS
from core.logging_config import LOG_INFO
from core.neighbourhood import improve

try:
    from core.optimal import CarpoolModel
except ImportError:  # no HiGHS wheel for this machine: plans are still good, only not proven
    CarpoolModel = None

# Possible passenger lists up to which every car is listed: about 24 people in five-seat cars.
# Beyond that the proof costs seconds and improves plans by a few percent at most.
MAX_PASSENGER_LISTS = 15_000
# Search steps per person in SEARCH_SECONDS for the recommended plan, and both limits for the
# alternatives shown next to it. The time is a limit: normal groups need a small part of it.
STEPS_PER_PERSON = 60
QUICK_SECONDS = 0.3
QUICK_STEPS_PER_PERSON = 15


class PlanFinder:
    """Answers "what is the best plan?" for one problem, also with the drivers given."""

    def __init__(self, problem: CarpoolProblem, seconds: float = SEARCH_SECONDS):
        self.problem = problem
        self.seconds = seconds
        biggest = max(problem.capacity.values(), default=0)
        lists = sum(comb(problem.n, size) for size in range(min(biggest, problem.n) + 1))
        self.model = CarpoolModel(problem) if CarpoolModel and lists <= MAX_PASSENGER_LISTS else None

    def best(self, drivers: Sequence[int] | None = None, *, quick: bool = False) -> Solution:
        """Best plan; exactly *drivers* drive if given. *quick* is for plans that are only alternatives."""
        clock = Clock(QUICK_SECONDS if quick else self.seconds)
        if self.model:
            solution = self.model.solve(drivers, clock)
        else:
            # The steps grow with the time, because the search cools down over them.
            per_person = QUICK_STEPS_PER_PERSON if quick else STEPS_PER_PERSON * self.seconds / SEARCH_SECONDS
            steps = max(int(self.problem.n * per_person), 1)
            solution = improve(self.problem, drivers=drivers, steps=steps, clock=clock)
        LOG_INFO(
            f"best plan: {len(solution.cars)} cars, cost {solution.cost:.1f}, "
            f"{'proven' if solution.proven else 'not proven'}"
        )
        return solution
