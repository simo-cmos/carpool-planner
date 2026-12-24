# Who drives: searching combinations on one common scale

Written 2026-12-24. Code: `core/plan_search.py`, `_solve_all` in `app/services/planner.py`.

## Problem

- `DriverSelector` scores drivers one by one and proposes at most four sets. Who should drive
  depends on who else drives, so good combinations were never tried.
- The winner was picked by fitness, but the Detour-Aware set uses a different fitness formula, so
  the numbers were not comparable.
- Nothing measured time on board. In the demo trip the first passenger rode for hours.

## Change

Every driver combination with enough seats is screened with the insertion seed; up to eight are
solved in full. All plans, old and new, are ranked by one cost in km:

    total km + 0.5 x unfair ride minutes + 5 x cars + 10 x missed-window minutes

A ride is unfair beyond 1.5x the direct drive plus 15 minutes. The weights live in
`core/config.py`. They are judgement calls, not calibrated on real groups.

One road matrix is fetched per run and sliced, instead of one table request per driver set and
meetup variant plus one route request per car.

## Measured

20 random groups of 7-16 people with 4-6 possible drivers, straight-line distances at 60 km/h.
"Longest car" is the outbound time of the slowest car. Averages, before and after:

| | total km | longest car | cars |
|---|---|---|---|
| Before | 174 | 100 min | 2.6 |
| After | 173 | 88 min | 3.1 |

The search took 0.1-1.8 s per group. Not measured on real roads: the routing server was not
reachable from the machine that ran this.
