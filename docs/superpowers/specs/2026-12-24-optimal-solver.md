# The default planner: proven plans, quickly

Written 2026-12-24. Code: `core/plan_finder.py` (entry), `core/carpool_problem.py` (costs),
`core/optimal.py` (exact), `core/neighbourhood.py` (quick search). It replaces local search plus
the driver-combination search as the default; those stay available under Settings.

## The problem

Choose who drives, who rides with whom, the pickup order and, if wanted, meetup places. The cost is
the shared plan scale from [2026-12-24-plan-search.md](2026-12-24-plan-search.md): km, unfair ride
minutes, cars and missed time windows, plus 50 km for picking two people up against a pickup-order
rule. Leaving somebody out or splitting a ride-together pair costs so much that it only happens
when nothing else is possible.

## The method

A car's cost depends only on who sits in it, and cars are small. So for up to about 24 people in
five-seat cars (15,000 possible passenger lists):

1. **List every possible car.** Pickup orders grow backwards from the destination. Among orders of
   the same people with the same first pickup, only those not beaten on both cost and minutes
   survive.
2. **Choose cars.** A linear program picks cars so that everybody travels once (column generation;
   Baldacci, Maniezzo & Mingozzi 2004). Its value is a lower bound for every plan. Subset-row cuts
   (Jepsen et al. 2008) and the minimum number of cars tighten it.
3. **Prove it.** Only cars that fit in the gap between the best plan so far and the bound go to a
   small integer program (HiGHS). If that finishes, the plan is the best there is.

Time windows make the cost depend on the order in a way step 1 cannot handle. There the list holds
lower bounds, and every pickup order is tried for the cars the linear program asks for.

Bigger groups get a **large neighbourhood search** (Shaw 1998; Ropke & Pisinger 2006): remove
neighbours, whole cars or random people, often close a car or open one for a passenger who could
drive, and put people back starting with whoever loses most by waiting. It always holds a complete
plan. It also gives step 3 its first plan, and takes over if HiGHS is not installed.

Limits are in CPU time, 1 s for the recommended plan and 0.3 s for each alternative, so a throttled
server does the same work, only later. Seeds are fixed. A plan can differ between runs only when
such a limit ends the search.

## Measured

One press of Plan on random groups, straight-line distances, one core, no time windows. Cost is the
shared plan scale, averaged over the same groups.

| People (drivers) | Groups | CPU before | CPU now | Cost before | Cost now |
|---|---|---|---|---|---|
| 8 (4) | 10 | 0.37 s | 0.04 s | 170.1 | 169.5 |
| 12 (8) | 10 | 1.9 s | 0.16 s | 210.0 | 207.9 |
| 20 (12) | 10 | 14.3 s | 0.55 s | 292.7 | 283.3 |
| 30 (16) | 3 | 49 s | 1.4 s | 398.2 | 382.5 |
| 24 (14) | 4 | not run | 1.9 s | not run | 339.3 |
| 40 (14) | 3 | not run | 1.9 s | not run | 444.8 |

- `tests/test_optimal_plan.py` compares the exact solver with brute force on groups of 6 and 7,
  with time windows, rules, meetups, one-way roads and given drivers.
- The recommended plan was proven for all 6 groups of 20 checked and for 2 of 4 groups of 24, so
  "about 24" is where the time limit starts to cut proofs short.
- The quick search ended up to 3% above the best known plan on the groups of 30.
- OR-Tools' routing solver got 1 s per group for the same question. Its plans cost about 60% more
  on the groups of 12 and 20. It has no natural way to say that a driver who stays home becomes a
  passenger; the model was a first attempt and not tuned.
- Memory for the whole process stayed under 100 MB in these runs. HiGHS and numpy add about 26 MB.

Not measured on real roads or on the hosted server.

## Other changes

- The Detour-Aware driver set tried every driver combination, 12,870 for 16 drivers, and took most
  of the remaining time. It now combines only the best-scoring drivers when there are too many.
- Meetups are chosen inside the same search, for every flexible passenger instead of the first
  four. When none is worth it on the shared scale, the plan that spares the cars the most is still
  offered. A meetup that spares no driving at all is no longer offered.
- Settings saved while local search was the default move to the new default once.

## Settings for each method (2026-12-25)

The Settings page offers the values that change a plan: two for every method, and only those of the chosen method.

- **All methods:** the km charged per car and per minute beyond a fair ride. They do nothing when every
  ride is fair and no car can be spared, as in the example trip.
- **Best plan:** the search time. On random groups, 3 s instead of 1 s changed no plan for 8 or 20
  people, 1 of 3 for 24, 2 of 3 for 30 and 1 of 3 for 38.
- **Local search:** the restarts and the size of the shake-up before each. On 3 groups of 18, the
  average cost was 396 without restarts, 380 with 60 and 375 with 200 (three times slower).
- **Exhaustive:** nothing of its own, because it tries every split.

The hosted site allows at most 2 s and 120 restarts.
