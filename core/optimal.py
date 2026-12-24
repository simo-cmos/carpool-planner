"""Provably best carpool plans by set partitioning.

Every plan splits the group into cars, and what a car costs depends only on who is in it. So the
planner works in two steps:

1. List the possible cars. Pickup orders grow backwards from the destination, one person at a time.
   Two orders of the same people with the same first pickup compete, and only orders that are
   cheaper or quicker survive (label-setting dynamic programming). Every driver is then tried
   with every list of people.
2. Pick cars so that everybody travels exactly once at the lowest total cost. A linear program over
   a growing subset of cars (column generation) gives a lower bound; the cars that could still beat
   the best plan within that bound go to a small integer program. That first plan comes from
   core/neighbourhood.py whenever the linear program does not already end in whole cars.

Who drives, who rides with whom, the pickup order and meetup places are decided together, and the
bound proves the result. Method: Baldacci, Maniezzo & Mingozzi (2004), see
docs/superpowers/specs/2026-12-24-optimal-solver.md.

Cars with many seats in big groups can have too many possible passenger lists. Then only the most
promising ones are kept and the plan is reported as not proven.
"""

from __future__ import annotations

from itertools import combinations, permutations
from typing import Sequence

import highspy
import numpy as np

from core.carpool_problem import BROKEN_RULE_KM, CarpoolProblem, Clock, Solution
from core.config import PICKUP_STOP_MINUTES
from core.neighbourhood import improve

MAX_PEOPLE = 62  # people are bits of a signed 64-bit integer
MAX_EXTENSIONS = 800_000  # pickup orders tried in total; bounds memory and time
MAX_ORDERED_STOPS = 7  # with time windows every order is tried; 8 stops would mean 40,320 per car


def solve(problem: CarpoolProblem, *, drivers: Sequence[int] | None = None, seconds: float = 1.0) -> Solution:
    """Best plan for one problem within about *seconds* of CPU time; see CarpoolModel.solve."""
    return CarpoolModel(problem).solve(drivers, Clock(seconds))


class CarpoolModel:
    """Every possible car of one problem, with its cost."""

    def __init__(self, problem: CarpoolProblem, max_extensions: int = MAX_EXTENSIONS):
        if problem.n > MAX_PEOPLE:
            raise ValueError(f"at most {MAX_PEOPLE} people")
        self.problem = problem
        self.max_extensions = max_extensions
        self.complete = True
        for name in (
            "n", "drivers", "capacity", "mandatory", "weights", "ride_together_rules", "pickup_count",
            "driver_node", "km", "minutes", "fair_minutes", "outbound", "returning", "flexible", "target",
        ):
            setattr(self, name, getattr(problem, name))
        self.node_person = np.array(problem.node_person)
        self.node_charge = np.array(problem.node_charge)
        self.has_windows = not self.flexible.all()
        # must_precede[p]: people who should already be in the car when p gets in.
        self.must_precede = np.array(problem.must_precede, dtype=np.int64)
        self._enumerate_orders()
        self._collect_cars()
        self.priced.clear()

    # ------------------------------------------------------------------
    # Step 1: the possible cars
    # ------------------------------------------------------------------

    def _enumerate_orders(self) -> None:
        """Grow pickup orders backwards from the destination, one car size at a time.

        A level holds, per surviving order: who is in it (mask), the first pickup node (head), its
        cost so far, the minutes from the head to the destination, and the order it extends.
        """
        nodes = [n for n in range(self.pickup_count) if self.node_person[n] not in self.mandatory]
        sizes = min(max(self.capacity.values(), default=0), self.n - 1)
        self.levels: list[dict[str, np.ndarray]] = []
        self.priced = [self._price_empty_cars()]
        start = {
            "mask": np.zeros(1, dtype=np.int64),
            "head": np.full(1, len(self.km) - 1),
            "cost": np.zeros(1),
            "ride": np.zeros(1),
        }
        budget = self.max_extensions
        for size in range(1, sizes + 1):
            previous = self.levels[-1] if self.levels else start
            rows = np.arange(len(previous["mask"]))
            allowed = max(budget // (sizes - size + 1) // max(len(nodes), 1), 1)
            if len(rows) > allowed:
                rows = self._most_promising(previous, allowed)
                self.complete = False
            budget -= len(rows) * len(nodes)
            # Orders only compete when they share the first pickup, so each node is pruned alone.
            parts = [self._drop_dominated(self._prepend(node, previous, rows, size)) for node in nodes]
            if not sum(len(part["mask"]) for part in parts):
                break
            by_people = np.argsort(np.concatenate([part["mask"] for part in parts]), kind="stable")
            level = {key: np.concatenate([part[key] for part in parts])[by_people] for key in parts[0]}
            del parts
            self.levels.append(level)
            self.priced.append(self._price_level(level, size))

    def _prepend(self, node: int, level, rows: np.ndarray, size: int) -> dict[str, np.ndarray]:
        """Put *node* in front of every given order that does not contain its person yet."""
        person = int(self.node_person[node])
        rows = rows[(level["mask"][rows] >> person) & 1 == 0]
        mask, head = level["mask"][rows], level["head"][rows]
        ride = level["ride"][rows] + self.minutes[node, head] + (PICKUP_STOP_MINUTES if size > 1 else 0.0)
        late = _popcount(mask & self.must_precede[person])
        cost = (
            level["cost"][rows]
            + self.km[node, head]
            + self.node_charge[node]
            + self.weights.comfort_per_min * np.maximum(ride - self.fair_minutes[node], 0.0)
            + self.weights.pickup_order * late
        )
        return {
            "mask": mask | (1 << person),
            "head": np.full(len(rows), node),
            "cost": cost,
            "ride": ride,
            "parent": rows,
        }

    def _drop_dominated(self, level):
        """Of the orders of the same people, keep those that no other one beats on cost and minutes."""
        if not len(level["mask"]):
            return level
        order = np.lexsort((level["ride"], level["cost"], level["mask"]))
        level = {key: values[order] for key, values in level.items()}
        mask = level["mask"]
        fresh = np.ones(len(mask), dtype=bool)
        fresh[1:] = mask[1:] != mask[:-1]
        keep = fresh
        if self.weights.comfort_per_min:
            # Running minimum of the minutes within each block; integers keep the block offset exact.
            ticks = np.rint(level["ride"] * 1e4).astype(np.int64)
            shifted = ticks - np.cumsum(fresh) * (int(ticks.max()) + 1)
            lowest = np.minimum.accumulate(shifted)
            keep = fresh.copy()
            keep[1:] |= shifted[1:] < lowest[:-1]
        return {key: values[keep] for key, values in level.items()}

    def _most_promising(self, level, count: int) -> np.ndarray:
        """The orders that look best against today's price of moving each person."""
        self._collect_cars()
        self.exact[:] = True  # rough prices are enough here; ignore the time windows
        prices, _bound = _Master(self).relax()
        worth = ((level["mask"][:, None] >> np.arange(self.n)) & 1) @ prices[: self.n]
        return np.sort(np.argpartition(level["cost"] - worth, count)[:count])

    def _price_empty_cars(self):
        homes = [self.driver_node[driver] for driver in self.drivers]
        excess = np.maximum(self.minutes[homes, -1] - self.fair_minutes[homes], 0.0)
        cost = self.weights.car + self.km[homes, -1] + self.weights.comfort_per_min * excess
        return np.zeros(1, dtype=np.int64), cost.reshape(-1, 1), np.full((len(homes), 1), -1)

    def _price_level(self, level, size: int):
        """Per passenger list and driver: the cheapest order and its cost."""
        mask, head = level["mask"], level["head"]
        starts = np.flatnonzero(np.r_[True, mask[1:] != mask[:-1]])
        car_masks = mask[starts]
        group = np.repeat(np.arange(len(starts)), np.diff(np.r_[starts, len(mask)]))
        costs = np.full((len(self.drivers), len(starts)), np.inf)
        labels = np.full((len(self.drivers), len(starts)), -1, dtype=np.int32)
        for row, driver in enumerate(self.drivers):
            if self.capacity[driver] < size:
                continue
            home = self.driver_node[driver]
            ride = level["ride"] + self.minutes[home, head] + PICKUP_STOP_MINUTES
            total = (
                level["cost"]
                + self.km[home, head]
                + self.weights.car
                + self.weights.comfort_per_min * np.maximum(ride - self.fair_minutes[home], 0.0)
            )
            lowest = np.minimum.reduceat(total, starts)
            hits = np.flatnonzero(total == lowest[group])[::-1]
            labels[row, group[hits]] = hits
            costs[row] = np.where((car_masks >> driver) & 1, np.inf, lowest)
        return car_masks, costs, labels

    def _collect_cars(self) -> None:
        """Put all car sizes in one table.

        ``cost[row, car]`` belongs to driver ``self.drivers[row]`` and passenger list ``car``; car 0
        is the empty one. With time windows it is a lower bound until ``_apply_windows`` ran.
        """
        masks, costs, labels = zip(*self.priced)
        self.masks = np.concatenate(masks)
        self.sizes = np.repeat(np.arange(len(masks)), [len(part) for part in masks])
        self.cost = np.concatenate(costs, axis=1)
        self.label = np.concatenate(labels, axis=1)
        self.members = ((self.masks[:, None] >> np.arange(self.n)) & 1).astype(np.float32)
        self._charge_ride_together()
        self._charge_return_windows()
        # Cars without anybody on a time window leave when they like: nothing to correct.
        timed = (self.members @ ~self.flexible) > 0
        self.exact = ~(timed[None, :] | ~self.flexible[self.drivers][:, None])
        self.orders: dict[tuple[int, int], list[int]] = {}

    def _charge_ride_together(self) -> None:
        """Split pairs pay half in each of their two cars."""
        for first, second in self.ride_together_rules:
            for row, driver in enumerate(self.drivers):
                has_first = self.members[:, first] + (driver == first)
                has_second = self.members[:, second] + (driver == second)
                self.cost[row] += BROKEN_RULE_KM / 2 * (has_first != has_second)

    def _charge_return_windows(self) -> None:
        """A car goes home at one time; charge the minutes by which that misses its people's windows."""
        times = np.unique(self.returning[np.isfinite(self.returning)])
        if not len(times):
            return
        missed = np.maximum(self.returning[:, :1] - times, 0) + np.maximum(times - self.returning[:, 1:], 0)
        passengers = self.members @ missed
        for row, driver in enumerate(self.drivers):
            self.cost[row] += self.weights.window_per_min * (passengers + missed[driver]).min(axis=1)

    # ------------------------------------------------------------------
    # Outbound time windows
    # ------------------------------------------------------------------

    def _apply_windows(self, rows: np.ndarray, cars: np.ndarray) -> None:
        """Replace lower bounds by true costs: try every pickup order against the time windows."""
        for size in np.unique(self.sizes[cars]):
            chosen = np.flatnonzero(self.sizes[cars] == size)
            batch = max(1, 200_000 // max(int(np.prod(np.arange(1, size + 1))), 1))
            for start in range(0, len(chosen), batch):
                part = chosen[start:start + batch]
                self._time_cars(rows[part], cars[part], int(size))

    def _time_cars(self, rows: np.ndarray, cars: np.ndarray, size: int) -> None:
        stops = self._label_nodes(rows, cars, size)
        if size > MAX_ORDERED_STOPS:
            shuffles = np.arange(size)[None, :]
            self.complete = False
        else:
            shuffles = np.array(list(permutations(range(size))), dtype=int)
        if self.pickup_count > self.n and size:
            self.complete = False  # only the order is searched here, not the choice of meetup places
        nodes = stops[:, shuffles].reshape(len(rows) * len(shuffles), size)
        homes = np.array([self.driver_node[self.drivers[row]] for row in rows])
        driver = np.repeat(np.array(self.drivers)[rows], len(shuffles))
        path = np.column_stack([np.repeat(homes, len(shuffles)), nodes, np.full(len(nodes), len(self.km) - 1)])
        legs = self.minutes[path[:, :-1], path[:, 1:]]
        reached = np.zeros(path.shape)
        reached[:, 1:] = np.cumsum(legs + np.r_[0.0, np.full(size, PICKUP_STOP_MINUTES)][None, :], axis=1)
        duration = reached[:, -1]
        # Minutes in the car: the driver leaves at 0, passengers after their own stop.
        ride = duration[:, None] - reached[:, :-1]
        ride[:, 1:] -= PICKUP_STOP_MINUTES
        order_cost = self.km[path[:, :-1], path[:, 1:]].sum(axis=1)
        order_cost += self.weights.comfort_per_min * np.maximum(ride - self.fair_minutes[path[:, :-1]], 0).sum(axis=1)
        people = np.column_stack([driver, self.node_person[nodes]])
        later = np.zeros(len(nodes), dtype=np.int64)
        for position in range(size, 0, -1):
            order_cost += self.weights.pickup_order * _popcount(later & self.must_precede[people[:, position]])
            later |= np.int64(1) << people[:, position]
        # The first shuffle is the order behind the lower bound.
        bound = order_cost[:: len(shuffles)].copy()
        order_cost += self.weights.window_per_min * self._missed_minutes(people, reached[:, :-1], duration)

        order_cost = order_cost.reshape(len(rows), len(shuffles))
        best = order_cost.argmin(axis=1)
        # The table also holds charges that do not depend on the order; keep those.
        self.cost[rows, cars] += order_cost[np.arange(len(rows)), best] - bound
        self.exact[rows, cars] = True
        for index, (row, car) in enumerate(zip(rows, cars)):
            self.orders[int(row), int(car)] = stops[index][shuffles[best[index]]].tolist()

    def _missed_minutes(self, people: np.ndarray, offsets: np.ndarray, duration: np.ndarray) -> np.ndarray:
        """Missed window minutes per order at its best departure (same rule as the route builder)."""
        low, high = self.outbound[people, 0], self.outbound[people, 1]
        flexible = self.flexible[people].sum(axis=1)
        departures = np.concatenate([low - offsets, high - offsets], axis=1)
        if self.target is not None:
            departures = np.column_stack([departures, self.target - duration])
        # Orders without any fixed time leave whenever they like.
        usable = np.isfinite(departures)
        departures = np.clip(np.where(usable, departures, 0.0), -1440.0, 1439.0)  # below zero is the evening before
        missed = np.zeros(departures.shape)
        for position in range(people.shape[1]):
            at = departures + offsets[:, position, None]
            missed += np.maximum(low[:, position, None] - at, 0) + np.maximum(at - high[:, position, None], 0)
        if self.target is not None:
            missed += 0.2 * flexible[:, None] * np.abs(departures + duration[:, None] - self.target)
        lowest = np.where(usable, missed, np.inf).min(axis=1)
        return np.where(usable.any(axis=1), lowest, 0.0)

    def _label_nodes(self, rows: np.ndarray, cars: np.ndarray, size: int) -> np.ndarray:
        """Pickup nodes, in order, of cars with *size* passengers."""
        nodes = np.zeros((len(rows), size), dtype=int)
        labels = self.label[rows, cars]
        for position in range(size):
            level = self.levels[size - 1 - position]
            nodes[:, position] = level["head"][labels]
            labels = level["parent"][labels]
        return nodes

    # ------------------------------------------------------------------
    # Step 2: the best split into cars
    # ------------------------------------------------------------------

    def solve(self, drivers: Sequence[int] | None = None, clock: Clock | None = None) -> Solution:
        """Best plan; with *drivers* given, exactly those people drive."""
        return _Master(self, drivers).solve(clock or Clock(1.0))

    def pickups(self, row: int, car: int) -> list[int]:
        """Pickup nodes in order for one car of the table."""
        nodes = self.orders.get((row, car))
        if nodes is None:
            nodes = self._label_nodes(np.array([row]), np.array([car]), int(self.sizes[car]))[0].tolist()
        return nodes


class _Master:
    """Choose cars so that everybody is in exactly one.

    A column is a pair (driver row, position in ``pool``).
    """

    NEW_CARS_PER_DRIVER = 40
    PROOF_CARS = (1_000, 5_000, 20_000)
    MAX_CUT_ROUNDS = 12
    CUTS_PER_ROUND = 15

    def __init__(self, model: CarpoolModel, drivers: Sequence[int] | None = None):
        self.model = model
        self.drivers_only = drivers
        fixed = 0 if drivers is None else sum(1 << driver for driver in set(drivers))
        self.pool = np.flatnonzero((model.masks & fixed) == 0)
        self.rows = np.array(
            [row for row, driver in enumerate(model.drivers) if drivers is None or driver in drivers], dtype=int
        )
        self.driver_people = np.array(model.drivers, dtype=int)[self.rows]
        self.members = model.members[self.pool]
        self.cost = model.cost[self.rows[:, None], self.pool[None, :]]
        self.leave_out = np.array(model.problem.leave_out)
        # Whoever drives, this many cars are needed to seat everybody.
        seats = np.cumsum(sorted((model.capacity[driver] + 1 for driver in self.driver_people.tolist()), reverse=True))
        self.fewest_cars = min(int(np.searchsorted(seats, model.n)) + 1, len(seats))
        self.inside = np.zeros(self.cost.shape, dtype=bool)
        self.columns: list[tuple[int, int]] = []
        self.cuts = np.zeros((0, 3), dtype=int)
        self.highs = self._empty_program()
        self._add(*np.nonzero(np.isfinite(self.cost[:, :1])))

    # -- the linear program --------------------------------------------

    def _empty_program(self) -> highspy.Highs:
        highs = highspy.Highs()
        highs.silent()
        highs.setOptionValue("threads", 1)
        highs.setOptionValue("mip_rel_gap", 0.0)
        highs.setOptionValue("mip_abs_gap", 1e-6)
        people = self.model.n
        nothing = np.array([], dtype=np.int32), np.array([])
        for _person in range(people):
            highs.addRow(1.0, 1.0, 0, *nothing)
        highs.addRow(float(self.fewest_cars), highspy.kHighsInf, 0, *nothing)
        # One column per person for leaving them out; that also excuses one car.
        lines = np.column_stack([np.arange(people), np.full(people, people)]).ravel().astype(np.int32)
        highs.addCols(
            people, self.leave_out, np.zeros(people), np.full(people, highspy.kHighsInf), len(lines),
            np.arange(0, len(lines), 2, dtype=np.int32), lines, np.ones(len(lines)),
        )
        for _cut in self.cuts:
            highs.addRow(-highspy.kHighsInf, 1.0, 0, *nothing)
        return highs

    def _seats(self, rows: np.ndarray, cars: np.ndarray) -> np.ndarray:
        """Who sits in each car, driver included."""
        seats = self.members[cars]
        seats[np.arange(len(rows)), self.driver_people[rows]] = 1
        return seats

    def _add(self, rows: np.ndarray, cars: np.ndarray, highs: highspy.Highs | None = None) -> None:
        """Offer cars to the program, with their true cost."""
        self._make_exact(rows, cars)
        if not len(rows):
            return
        seats = self._seats(rows, cars)
        entries = np.column_stack([seats > 0, np.ones(len(seats), dtype=bool), _holds_two(seats, self.cuts)])
        _column, line = np.nonzero(entries)
        starts = np.r_[0, np.cumsum(entries.sum(axis=1))[:-1]].astype(np.int32)
        (highs or self.highs).addCols(
            len(rows), self.cost[rows, cars], np.zeros(len(rows)), np.full(len(rows), highspy.kHighsInf),
            len(line), starts, line.astype(np.int32), np.ones(len(line)),
        )
        if highs is None:
            self.inside[rows, cars] = True
            self.columns.extend(zip(rows.tolist(), cars.tolist()))

    def _make_exact(self, rows: np.ndarray, cars: np.ndarray) -> None:
        model = self.model
        at = self.rows[rows], self.pool[cars]
        guess = ~model.exact[at]
        if guess.any():
            model._apply_windows(at[0][guess], at[1][guess])
        self.cost[rows, cars] = model.cost[at]

    def _reduced_cost(self, prices: np.ndarray, ceiling: float) -> np.ndarray:
        """Cost of every car minus what its people are worth; exact wherever it is below *ceiling*."""
        people = prices[: self.model.n]
        reduced = self.cost - (self.members @ people)[None, :] - people[self.driver_people][:, None] - prices[self.model.n]
        if len(self.cuts):
            # Cuts can only make a car less attractive, so the others need no correction.
            rows, cars = np.nonzero(reduced <= ceiling)
            reduced[rows, cars] -= _holds_two(self._seats(rows, cars), self.cuts) @ prices[self.model.n + 1:]
        return reduced

    def relax(self, clock: Clock | None = None) -> tuple[np.ndarray, float]:
        """Solve the linear program over all cars; return the prices and its value.

        Its value is a lower bound on every plan, or 0 when *clock* ran out first.
        """
        while True:
            self.highs.run()
            prices = np.array(self.highs.getSolution().row_dual)
            value = self.highs.getInfo().objective_function_value
            if not len(self.rows):
                return prices, value
            reduced = np.where(self.inside, np.inf, self._reduced_cost(prices, 0.0))
            count = min(self.NEW_CARS_PER_DRIVER, reduced.shape[1])
            cars = np.argpartition(reduced, count - 1, axis=1)[:, :count].ravel()
            rows = np.repeat(np.arange(len(reduced)), count)
            useful = reduced[rows, cars] < -1e-6
            if not useful.any():
                return prices, value
            if clock and clock.left() <= 0:
                return prices, 0.0
            rows, cars = rows[useful], cars[useful]
            before = self.cost[rows, cars]
            self._make_exact(rows, cars)
            still = reduced[rows, cars] + self.cost[rows, cars] - before < -1e-6
            self._add(rows[still], cars[still])

    def _tighten(self) -> bool:
        """Add subset-row cuts: of the cars that hold two of the same three people, only one can run.

        The linear program likes to split people over half cars; these cuts (Jepsen et al. 2008)
        forbid the common ways to do that and bring the bound close to the best real plan.
        """
        values = np.array(self.highs.getSolution().col_value)[self.model.n:]
        used = np.flatnonzero((values > 1e-6) & (values < 1 - 1e-6))
        if not len(used):
            return False
        columns = np.array(self.columns)
        triples = np.array(list(combinations(range(self.model.n), 3)), dtype=int)
        excess = values[used] @ _holds_two(self._seats(*columns[used].T), triples) - 1
        order = np.argsort(-excess, kind="stable")[: self.CUTS_PER_ROUND]
        found = triples[order[excess[order] > 0.02]]
        for hits in _holds_two(self._seats(*columns.T), found).T:
            index = (np.flatnonzero(hits) + self.model.n).astype(np.int32)
            self.highs.addRow(-highspy.kHighsInf, 1.0, len(index), index, np.ones(len(index)))
        self.cuts = np.concatenate([self.cuts, found])
        return bool(len(found))

    # -- whole plans ---------------------------------------------------

    def solve(self, clock: Clock) -> Solution:
        """Find a good plan, then prove it or replace it by the proven best one while time lasts.

        A better plan can only use cars whose reduced cost fits in the gap between the current plan
        and the lower bound. That drops nearly all cars before the integer program has to choose.
        """
        problem = self.model.problem
        prices, bound = self.relax(clock)
        values = np.array(self.highs.getSolution().col_value)
        if bound and np.all((values < 1e-6) | (values > 1 - 1e-6)):
            columns = np.array(self.columns)[values[self.model.n:] > 0.5]
            return problem.solution(self._plan(*columns.T), bound, self.model.complete)

        best = improve(problem, drivers=self.drivers_only, steps=20 * self.model.n, clock=clock, target=bound)
        proven = best.cost <= bound + 1e-5
        if not proven and bound:
            self._keep(prices, best.cost - bound)
            for _round in range(self.MAX_CUT_ROUNDS):
                if clock.left() <= 0 or not self._tighten():
                    break
                before = bound
                prices, tighter = self.relax(clock)
                if not tighter:
                    break
                bound = max(bound, tighter)
                self._keep(prices, best.cost - bound)
                if bound - before < 0.05 * (best.cost - bound):
                    break
            for size in self.PROOF_CARS:
                if clock.left() <= 0:
                    break
                rows, cars = self._cheapest(prices, size)
                plan, cost, best_of_these = self._pick(rows, cars, best.cost, clock)
                all_cars = len(rows) == np.isfinite(self.cost).sum()
                if plan is not None and cost < best.cost - 1e-6:
                    best = problem.solution(plan)
                    self._keep(prices, best.cost - bound)
                proven = (best_of_these and all_cars) or best.cost <= bound + 1e-5
                if proven:
                    break
        best.proven = proven and self.model.complete
        best.lower_bound = best.cost if best.proven else (bound if self.model.complete else 0.0)
        return best

    def _plan(self, rows: np.ndarray, cars: np.ndarray) -> dict[int, list[int]]:
        return {
            int(self.driver_people[row]): self.model.pickups(int(self.rows[row]), int(self.pool[car]))
            for row, car in zip(rows, cars)
        }

    def _keep(self, prices: np.ndarray, gap: float) -> None:
        """Forget the cars that cannot be part of a plan that closes the *gap*."""
        keep = self._reduced_cost(prices, gap + 1e-6) <= gap + 1e-6
        self.cost[~keep] = np.inf
        used = np.isfinite(self.cost).any(axis=0) | self.inside.any(axis=0)
        moved = np.cumsum(used) - 1
        self.columns = [(row, int(moved[car])) for row, car in self.columns]
        self.pool, self.members = self.pool[used], self.members[used]
        self.cost, self.inside = self.cost[:, used], self.inside[:, used]

    def _cheapest(self, prices: np.ndarray, count: int) -> tuple[np.ndarray, np.ndarray]:
        """The cars the linear program likes best."""
        flat = self._reduced_cost(prices, np.inf).ravel()
        picks = np.argpartition(flat, count)[:count] if count < flat.size else np.arange(flat.size)
        return np.unravel_index(picks[np.isfinite(flat[picks])], self.cost.shape)

    def _pick(self, rows: np.ndarray, cars: np.ndarray, beat: float, clock: Clock):
        """Best plan from the given cars as (plan or None, cost, proven best of these cars).

        Plans dearer than *beat* are ignored.
        """
        highs = self._empty_program()
        highs.setOptionValue("time_limit", clock.wall_left())
        if np.isfinite(beat):
            highs.setOptionValue("objective_bound", beat + 1e-6)
        self._add(rows, cars, highs)
        total = self.model.n + len(rows)
        highs.changeColsIntegrality(
            total, np.arange(total, dtype=np.int32), np.full(total, highspy.HighsVarType.kInteger)
        )
        highs.run()
        status = highs.getModelStatus()
        proven = status in (
            highspy.HighsModelStatus.kOptimal,
            highspy.HighsModelStatus.kInfeasible,
            highspy.HighsModelStatus.kObjectiveBound,
        )
        if highs.getInfo().primal_solution_status != highspy.SolutionStatus.kSolutionStatusFeasible:
            return None, np.inf, proven
        used = np.flatnonzero(np.array(highs.getSolution().col_value) > 0.5)
        unassigned = used[used < self.model.n]
        picks = used[used >= self.model.n] - self.model.n
        cost = float(self.cost[rows[picks], cars[picks]].sum() + self.leave_out[unassigned].sum())
        return self._plan(rows[picks], cars[picks]), cost, proven


def _holds_two(seats: np.ndarray, triples: np.ndarray) -> np.ndarray:
    """For every car and triple of people: 1 if at least two of the three sit in it."""
    return (seats[:, triples].sum(axis=2) >= 2).astype(float)


def _popcount(values: np.ndarray) -> np.ndarray:
    return np.bitwise_count(values.astype(np.uint64)).astype(float)
