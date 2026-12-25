# Carpool Planner

[![CI](https://github.com/simo-cmos/carpool-planner/actions/workflows/ci.yml/badge.svg)](https://github.com/simo-cmos/carpool-planner/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Eight friends, one concert, four cars — who drives, who rides with whom, and what's the
shortest way to collect everyone? Carpool Planner works that out, collects the guests'
own pickup points through a shareable link, and shows what the shared ride saved.

Self-hosted: it runs on your machine and stores everything in a local SQLite file. No
account, no cloud service, no telemetry. The app calls itself *Drivers Manager* — same
project, older name.

![Cars, a taxi and a bike driving along the road strip on the app's home page](docs/screenshots/home-road.gif)

## What it does

- 🗺️ Plan a trip on a map: destination, participants, who has a car and how many seats
- 🚗 Choose drivers and assign passengers
- 🧠 Find the best plan — drivers, passengers and pickup order chosen together, proven best for
  groups up to about 24 people, with other solvers under Settings → Advanced optimizer
- 🔗 Invite guests by link: they add their own pickup point and time window, no account needed
- 📅 Add a date if you like: opening hours are then checked for that day
- 🍔 Find pizza, kebab, piadina, burgers, coffee and motorway service areas along the route, with their opening hours
- 🗳️ Let guests vote on what to eat, then add the place that costs all cars the least extra time; departures move earlier, the arrival stays
- 🎫 Show each guest their own ride: who drives, when and where. Until then guests see only their own reply
- 🌱 See the impact: cars, km, EUR and CO₂ saved against everyone driving alone
- 🔐 Optional organizer password — admin pages require login, guest links keep working
- 📱 Installable as a phone or desktop app, with light and dark themes
- 📋 Paste a list of names and addresses, or keep a trip as a file and open it again later
- 🌐 Interface and the messages you send in English, Italian, French and Spanish

## Screenshots

The Plan page: the map with both optimized routes, and the Results tab with
the recommended plan.

[![The Plan page: map with optimized routes next to the Results tab with the recommended plan](docs/screenshots/hero-plan.png)](docs/screenshots/hero-plan.png)

<table>
<tr>
<td width="20%" valign="top" align="center">
<a href="docs/screenshots/home.png"><img src="docs/screenshots/home.png" alt="Home page: destination sign, trip counters and the next action" width="100%"></a>
<br><sub><b>Home</b> — tonight's trip, one next action</sub>
</td>
<td width="20%" valign="top" align="center">
<a href="docs/screenshots/share.png"><img src="docs/screenshots/share.png" alt="Share page: per-driver pickup messages with copy and WhatsApp buttons" width="100%"></a>
<br><sub><b>Share</b> — one message per driver</sub>
</td>
<td width="20%" valign="top" align="center">
<a href="docs/screenshots/share-report.png"><img src="docs/screenshots/share-report.png" alt="Share report: route overview map, driver routes, distances and costs" width="100%"></a>
<br><sub><b>Report</b> — routes, legs and costs</sub>
</td>
<td width="20%" valign="top" align="center">
<a href="docs/screenshots/invite-mobile.png"><img src="docs/screenshots/invite-mobile.png" alt="Guest invite form on a phone: destination, name and pickup address" width="100%"></a>
<br><sub><b>Invite</b> — guests reply from a phone</sub>
</td>
<td width="20%" valign="top" align="center">
<a href="docs/screenshots/guest-ride.png"><img src="docs/screenshots/guest-ride.png" alt="A guest's page on a phone: pickups with times and addresses, the food stop, arrival and a Google Maps button" width="100%"></a>
<br><sub><b>Ride</b> — each guest sees their own</sub>
</td>
</tr>
</table>

Click any image to open it full size.

## Quick Start

Requires Python 3.11 or newer.

**macOS / Linux**

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --reload
```

**Windows** — `start-app.cmd` creates the virtualenv, installs dependencies, and runs the
app in the background so it survives closing the terminal:

```bat
start-app.cmd              :: status-app.cmd and stop-app.cmd to check and stop it
start-app.cmd -Port 8010   :: also -BindHost 0.0.0.0, -DataDir data
```

Either way, open <http://127.0.0.1:8000>.

## Demo data

To see a finished plan without entering anyone's details, press **Look at the example trip** on
the home page. Seven fictional friends from Reggio Emilia, Rio Saliceto, Carpi, Modena and
Formigine go to a club in Bologna, with a kebab on the way, guest replies and food votes
included. **Create your own plan** puts the example away again.

The example takes the place of your current trip. **Rules → Undo last replace** brings that trip back.
The example is made by `scripts/generate_demo_data.py`.

## Sharing a trip

The app is local, so guests need a public URL to reach the invite form. `start-tunnel.cmd`
opens a Cloudflare Quick Tunnel and writes the URL straight into the app's settings:

```bat
start-tunnel.cmd -Mode guest    :: the invite link for participants
start-tunnel.cmd -Mode admin    :: organizer access away from the machine
```

`status-tunnel.cmd` and `stop-tunnel.cmd` take the same `-Mode`. Requires
[cloudflared](https://developers.cloudflare.com/cloudflare-tunnel/) on your PATH. A quick
tunnel URL lasts as long as the process — restart it and Cloudflare usually hands you a
new one.

The Share page turns that into per-guest links with QR codes and WhatsApp sharing. If you
expose the admin tunnel, set an organizer password first under Settings → Security.

When the app is started with `start-app.cmd`, you also get desktop notifications when a
guest opens an invite or sends a response. Tunnels and notifications are Windows-only for
now; the app itself runs anywhere Python does.

To run one copy for many people instead, with a separate trip for each visitor that is deleted
after a day, see [docs/HOSTING.md](docs/HOSTING.md).

## Releases

Releases are named after the people who worked this problem out before there were
computers fast enough to care. **v0.1.0 "Dantzig"** is for George Dantzig and John Ramser,
whose 1959 paper *The Truck Dispatching Problem* introduced what we now call vehicle
routing — give a fleet a set of stops, find the shortest set of routes. Near enough what
this does, with friends instead of trucks.

## Contributing

Issues and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for setup,
tests and house rules, and [SECURITY.md](SECURITY.md) for reporting vulnerabilities
privately.

One rule worth repeating here: **never commit real personal data.** Home addresses and
coordinates are personal data, `data/` and `logs/` are gitignored, and the tests use
synthetic locations on purpose.

## License

[MIT](LICENSE) © Matteo Brunetti and Simone Gherardi

Food places in Italy (`app/food_places.csv.gz`) are © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), under the [ODbL](https://opendatacommons.org/licenses/odbl/). To refresh them, run the "Food places" workflow on a branch and merge it.
