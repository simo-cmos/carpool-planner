"""Search every useful driver combination and score plans on one common scale.

The default solver (core/plan_finder.py) picks drivers and routes together and only shares the
scale; the search here serves the other solvers offered under Settings.

DriverSelector proposes a handful of driver sets from per-driver scores. That misses good
combinations, because who should drive depends on who else drives. Groups here are small, so this
module tries the combinations directly and keeps the best ones.

A plan's cost is its total km plus a comfort charge: every minute somebody spends in the car beyond
a fair allowance counts as COMFORT_KM_PER_MINUTE km. Without it the shortest plan can keep the
first passenger on board for hours. Every car also counts as CAR_KM km (parking, one more person
who has to drive), so an extra car has to earn its place.
"""

from __future__ import annotations

from itertools import combinations, islice
from typing import Callable, Iterable, Sequence

from core.apca import APCAAlgorithm
from core.config import (
    CAR_KM,
    COMFORT_KM_PER_MINUTE,
    LOCAL_SEARCH_MAX_KICK,
    LOCAL_SEARCH_RESTARTS,
    WINDOW_KM_PER_MINUTE,
)
from core.logging_config import LOG_DEBUG, LOG_INFO
from core.models import DriverSet, Location, Participant

FEWEST_KM = "Fewest km"
BALANCED = "Balanced"

MAX_COMBINATIONS = 400
MAX_FULL_SOLVES = 8

ProblemBuilder = Callable[[Sequence[int]], tuple[list[Participant], list, list]]


def plan_cost(
    total_km: float,
    excess_min: float,
    cars: int,
    window_violation_min: float = 0.0,
    *,
    comfort_km_per_minute: float = COMFORT_KM_PER_MINUTE,
    car_km: float = CAR_KM,
) -> float:
    """Return the km-equivalent cost of a plan; lower is better."""
    return (
        total_km
        + comfort_km_per_minute * excess_min
        + car_km * cars
        + WINDOW_KM_PER_MINUTE * window_violation_min
    )


def make_driver_set(name: str, participants: Sequence[Participant], drivers: Iterable[int]) -> DriverSet:
    drivers = list(drivers)
    return DriverSet(name, drivers, sum(participants[index].car.available_seats for index in drivers))


def _solution_cost(
    solver: APCAAlgorithm, assignment: dict[int, list[int]], car_km: float = CAR_KM
) -> tuple[float, float]:
    """Return (km plus missed-window charge, full plan cost) for a solver-local assignment."""
    total_km = 0.0
    excess = 0.0
    violation = 0.0
    for driver, passengers in assignment.items():
        total_km += solver._route_distance(driver, passengers)
        violation += solver._route_time_analysis(driver, passengers)["violation_min"]
        excess += solver._excess_ride_minutes(driver, passengers)
    cost = plan_cost(
        total_km,
        excess,
        len(assignment),
        violation,
        comfort_km_per_minute=solver.comfort_km_per_minute,
        car_km=car_km,
    )
    return total_km + WINDOW_KM_PER_MINUTE * violation, cost


def feasible_driver_combinations(participants: Sequence[Participant]) -> list[tuple[int, ...]]:
    """Every driver combination with a seat for everyone, smallest first and capped."""
    drivers = [index for index, participant in enumerate(participants) if participant.can_drive]
    mandatory = tuple(index for index in drivers if participants[index].force_drive_alone)
    optional = [index for index in drivers if index not in mandatory]
    feasible = (
        mandatory + extra
        for count in range(len(optional) + 1)
        for extra in combinations(optional, count)
        if mandatory + extra
        and sum(participants[index].car.available_seats for index in mandatory + extra)
        >= len(participants) - len(mandatory + extra)
    )
    return list(islice(feasible, MAX_COMBINATIONS))


def search_driver_sets(
    participants: Sequence[Participant],
    destination: Location,
    build_problem: ProblemBuilder,
    *,
    pickup_order_rules: Sequence[tuple[int, int]] = (),
    ride_together_rules: Sequence[tuple[int, int]] = (),
    comfort_km_per_minute: float = COMFORT_KM_PER_MINUTE,
    car_km: float = CAR_KM,
    local_search_restarts: int = LOCAL_SEARCH_RESTARTS,
    local_search_max_kick: int = LOCAL_SEARCH_MAX_KICK,
) -> list[DriverSet]:
    """Return the driver set with the fewest km and the one with the best km/comfort balance.

    *build_problem* maps driver indices to (participants, distance matrix, duration matrix) in the
    node order APCAAlgorithm expects: drivers, passengers, destination.
    """
    combos = feasible_driver_combinations(participants)
    if not combos:
        return []

    screened = []
    for combo in combos:
        routed, distance_matrix, duration_matrix = build_problem(combo)
        solver = APCAAlgorithm(
            routed,
            list(combo),
            destination,
            pickup_order_rules=list(pickup_order_rules),
            ride_together_rules=list(ride_together_rules),
            road_distance_matrix_km=distance_matrix,
            road_duration_matrix_min=duration_matrix,
            comfort_km_per_minute=comfort_km_per_minute,
            local_search_restarts=local_search_restarts,
            local_search_max_kick=local_search_max_kick,
        )
        assignment, unassigned = solver._seed_insertion()
        broken = len(unassigned) + solver._ride_together_violation_count(assignment, unassigned)
        km, cost = _solution_cost(solver, assignment, car_km)
        screened.append((broken, km, cost, combo, solver))

    # Solve properly only the combinations that look promising on either measure.
    by_km = sorted(screened, key=lambda item: (item[0], item[1], item[3]))
    by_cost = sorted(screened, key=lambda item: (item[0], item[2], item[3]))
    shortlist = {item[3]: item for item in by_km[: MAX_FULL_SOLVES // 2] + by_cost[: MAX_FULL_SOLVES // 2]}
    solved = []
    for _broken, _km, _cost, combo, solver in shortlist.values():
        assignment, unassigned, fitness = solver._search_local()
        assignment, _fitness = solver._refine_pickup_orders(assignment, unassigned, fitness)
        broken = len(unassigned) + solver._ride_together_violation_count(assignment, unassigned)
        km, cost = _solution_cost(solver, assignment, car_km)
        solved.append((broken, km, cost, combo))
        LOG_DEBUG(f"driver combination {combo}: {km:.1f} km, cost {cost:.1f}")

    winners = [
        (BALANCED, min(solved, key=lambda item: (item[0], item[2], item[3]))),
        (FEWEST_KM, min(solved, key=lambda item: (item[0], item[1], item[3]))),
    ]
    LOG_INFO(f"driver search tried {len(combos)} combinations, solved {len(solved)} in full")
    results: list[DriverSet] = []
    for name, (_broken, _km, _cost, combo) in winners:
        if any(set(existing.driver_indices) == set(combo) for existing in results):
            continue
        results.append(make_driver_set(name, participants, combo))
    return results
