"""The carpool planning problem as numbers: places, seats, rules, time windows and what a car costs.

Both solvers (core/optimal.py and core/neighbourhood.py) work on this, so they agree on every km.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter, thread_time
from typing import Callable, Mapping, Sequence

import numpy as np

from core.config import (
    CAR_KM,
    COMFORT_KM_PER_MINUTE,
    ESTIMATED_AVERAGE_SPEED_KMH,
    FAIR_RIDE_RATIO,
    FAIR_RIDE_SLACK_MIN,
    PICKUP_ORDER_KM,
    PICKUP_STOP_MINUTES,
    WINDOW_KM_PER_MINUTE,
)
from core.models import Location, Participant
from core.utils import haversine_distance

# Far above any real trip, so leaving somebody out or breaking a rule is always the last resort.
UNASSIGNED_KM = 1e5
BROKEN_RULE_KM = 1e6

MatrixSource = Callable[[list[Location]], tuple[list, list]]


@dataclass(frozen=True)
class Weights:
    """What a plan is charged, in km."""

    comfort_per_min: float = COMFORT_KM_PER_MINUTE
    car: float = CAR_KM
    window_per_min: float = WINDOW_KM_PER_MINUTE
    pickup_order: float = PICKUP_ORDER_KM


FEWEST_KM_WEIGHTS = Weights(comfort_per_min=0.0, car=0.0)


@dataclass(frozen=True)
class MeetupOption:
    """A place where a passenger can be collected instead, and how far they travel to reach it."""

    place: Location
    self_transfer_km: float


@dataclass
class Solution:
    """Pickup order per driver, as participant indices."""

    cars: dict[int, list[int]]
    unassigned: list[int]
    cost: float
    lower_bound: float
    proven: bool
    meetups: dict[int, int]  # passenger -> index into the meetup options given for them
    nodes: dict[int, list[int]]  # pickup nodes per driver, for the solvers


class Clock:
    """Budget in CPU seconds: a shared server may give this thread a tenth of a core."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.cpu = thread_time()
        self.wall = perf_counter()

    def left(self) -> float:
        return self.seconds - (thread_time() - self.cpu)

    def wall_left(self) -> float:
        """The same budget for HiGHS, which only understands wall time."""
        pace = (perf_counter() - self.wall) / max(thread_time() - self.cpu, 1e-3)
        return max(self.left(), 0.1) * min(max(pace, 1.0), 20.0)


class CarpoolProblem:
    """One group under one set of weights."""

    def __init__(
        self,
        participants: Sequence[Participant],
        destination: Location,
        *,
        matrices: MatrixSource | None = None,
        pickup_order_rules: Sequence[tuple[int, int]] = (),
        ride_together_rules: Sequence[tuple[int, int]] = (),
        meetups: Mapping[int, Sequence[MeetupOption]] | None = None,
        weights: Weights = Weights(),
    ):
        self.participants = participants
        self.weights = weights
        self.n = len(participants)
        self.drivers = [i for i, person in enumerate(participants) if person.can_drive]
        self.capacity = {d: participants[d].car.available_seats for d in self.drivers}
        self.mandatory = [d for d in self.drivers if participants[d].force_drive_alone]
        self.ride_together_rules = sorted({tuple(sorted(rule)) for rule in ride_together_rules})
        self.must_precede = [0] * self.n  # bit masks of the people who should get in earlier
        for before, after in pickup_order_rules:
            self.must_precede[after] |= 1 << before
        self._build_nodes(destination, matrices, meetups or {})
        self._build_windows(destination)
        # Plain lists: much faster than arrays for the one-car-at-a-time cost below.
        self._km = self.km.tolist()
        self._minutes = self.minutes.tolist()
        self._fair = self.fair_minutes.tolist()
        self._windows = [None if flexible else tuple(row) for flexible, row in zip(self.flexible, self.outbound.tolist())]
        self._returns = [None if np.isinf(row).all() else tuple(row) for row in self.returning]
        self._partners: dict[int, list[int]] = {}
        for first, second in self.ride_together_rules:
            self._partners.setdefault(first, []).append(second)
            self._partners.setdefault(second, []).append(first)
        self.leave_out = [
            UNASSIGNED_KM + BROKEN_RULE_KM / 2 * len(self._partners.get(person, ())) for person in range(self.n)
        ]

    def _build_nodes(self, destination: Location, matrices: MatrixSource | None, meetups) -> None:
        """Pickup nodes first (usual place, then meetup options), driver homes, then the destination."""
        places = [person.effective_pickup_location for person in self.participants]
        node_person = list(range(self.n))
        node_option = [-1] * self.n
        node_charge = [0.0] * self.n
        for person, options in meetups.items():
            for number, option in enumerate(options):
                places.append(option.place)
                node_person.append(person)
                node_option.append(number)
                node_charge.append(option.self_transfer_km)
        self.pickup_count = len(places)
        self.node_person = node_person
        self.node_option = node_option
        self.node_charge = node_charge
        self.driver_node = {}
        for driver in self.drivers:
            self.driver_node[driver] = len(places)
            places.append(self.participants[driver].home_location or self.participants[driver].location)
        places.append(destination)

        km, minutes = matrices(places) if matrices else ([], [])
        size = len(places)
        self.km = np.array(
            [[haversine_distance(start, end) for end in places] for start in places], dtype=float
        ).reshape(size, size)
        self.minutes = self.km / ESTIMATED_AVERAGE_SPEED_KMH * 60.0
        if km:
            road = np.array(km, dtype=float)  # unknown legs arrive as None and become NaN
            self.km = np.where(np.isnan(road), self.km, road)
            self.minutes = self.km / ESTIMATED_AVERAGE_SPEED_KMH * 60.0
        if minutes:
            road = np.array(minutes, dtype=float)
            self.minutes = np.where(np.isnan(road), self.minutes, road)
        self.fair_minutes = self.minutes[:, -1] * FAIR_RIDE_RATIO + FAIR_RIDE_SLACK_MIN

    def _build_windows(self, destination: Location) -> None:
        def bounds(earliest: str, latest: str) -> np.ndarray:
            rows = [(getattr(person, earliest), getattr(person, latest)) for person in self.participants]
            return np.array(
                [(-np.inf if low is None else low, np.inf if high is None else high) for low, high in rows]
            ).reshape(self.n, 2)

        self.outbound = bounds("outbound_earliest_time_min", "outbound_latest_time_min")
        self.returning = bounds("return_earliest_time_min", "return_latest_time_min")
        self.flexible = np.isinf(self.outbound).all(axis=1)
        self.target = destination.target_arrival_time_min

    def car_cost(self, driver: int, nodes: Sequence[int]) -> float:
        """Everything one car is charged when *driver* visits the pickup *nodes* in this order."""
        weights, km, minutes = self.weights, self._km, self._minutes
        following = destination = len(km) - 1
        cost, ride, later = weights.car, 0.0, 0
        people = [driver]
        for node in reversed(nodes):
            person = self.node_person[node]
            ride += minutes[node][following] + (PICKUP_STOP_MINUTES if following != destination else 0.0)
            cost += km[node][following] + self.node_charge[node]
            if ride > self._fair[node]:
                cost += weights.comfort_per_min * (ride - self._fair[node])
            if self.must_precede[person] & later:
                cost += weights.pickup_order * (self.must_precede[person] & later).bit_count()
            later |= 1 << person
            people.append(person)
            following = node
        home = self.driver_node[driver]
        ride += minutes[home][following] + (PICKUP_STOP_MINUTES if following != destination else 0.0)
        cost += km[home][following] + weights.comfort_per_min * max(ride - self._fair[home], 0.0)
        for person in people:
            for partner in self._partners.get(person, ()):
                if partner not in people:
                    cost += BROKEN_RULE_KM / 2
        if any(self._windows[person] for person in people):
            cost += weights.window_per_min * self._missed_outbound(driver, nodes, ride)
        returns = [self._returns[person] for person in people if self._returns[person]]
        if returns:
            times = {time for window in returns for time in window if abs(time) != float("inf")}
            cost += weights.window_per_min * min(
                sum(max(low - time, 0.0) + max(time - high, 0.0) for low, high in returns) for time in times
            )
        return cost

    def _missed_outbound(self, driver: int, nodes: Sequence[int], duration: float) -> float:
        """Missed window minutes at the best departure (same rule as the route builder)."""
        at, previous, timed, flexible = 0.0, self.driver_node[driver], [], 0
        for position, node in enumerate([previous, *nodes]):
            if position:
                at += self._minutes[previous][node]
            window = self._windows[self.node_person[node] if position else driver]
            if window:
                timed.append((at, *window))
            else:
                flexible += 1
            at += PICKUP_STOP_MINUTES if position else 0.0
            previous = node
        departures = {bound - offset for offset, *window in timed for bound in window if abs(bound) != float("inf")}
        if self.target is not None:
            departures.add(self.target - duration)
        best = float("inf")
        for departure in departures:
            departure = min(max(departure, -1440.0), 1439.0)  # below zero is the evening before
            missed = sum(
                max(low - departure - offset, 0.0) + max(departure + offset - high, 0.0) for offset, low, high in timed
            )
            if self.target is not None:
                missed += 0.2 * flexible * abs(departure + duration - self.target)
            best = min(best, missed)
        return best

    def solution(self, cars: dict[int, list[int]], lower_bound: float = 0.0, proven: bool = False) -> Solution:
        """Check a plan given as pickup nodes per driver and price it from scratch."""
        riders = [self.node_person[node] for nodes in cars.values() for node in nodes]
        travelling = [*cars, *riders]
        if len(set(travelling)) != len(travelling):
            raise AssertionError("somebody travels twice")
        if any(len(nodes) > self.capacity[driver] for driver, nodes in cars.items()):
            raise AssertionError("a car is overfull")
        unassigned = sorted(set(range(self.n)) - set(travelling))
        cost = sum(self.car_cost(driver, nodes) for driver, nodes in cars.items())
        cost += sum(self.leave_out[person] for person in unassigned)
        return Solution(
            cars={driver: [self.node_person[node] for node in cars[driver]] for driver in sorted(cars)},
            unassigned=unassigned,
            cost=cost,
            lower_bound=cost if proven else lower_bound,
            proven=proven,
            meetups={
                self.node_person[node]: self.node_option[node]
                for nodes in cars.values() for node in nodes if self.node_option[node] >= 0
            },
            nodes={driver: list(nodes) for driver, nodes in cars.items()},
        )
