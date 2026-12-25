# Hosting Carpool Planner for many people

A normal install keeps one trip and trusts whoever can open it. Hosted mode gives every
visitor a separate trip and deletes it a fixed time after its last change. It is off unless
`DMPROJECT_HOSTED=1` is set.

## How it works

- **The app** runs on Render's free plan. That plan stops the app after 15 minutes without
  visitors, and the next visit takes about a minute to start it. Its disk is wiped each time.
- **The trip store** (`deploy/trip-store`) is a small Cloudflare Worker on the free plan. The
  app sends it a copy of a trip after every change and reads it back after a restart. A timer
  in the store deletes each copy when its time is up, even while the app is stopped.
- **Organizers** are recognised by a random cookie. Clearing cookies loses the trip, so
  exporting a backup is the way to keep it or move it to another browser.
- **Guest links** contain the trip they belong to. A link stops working when its trip is
  deleted, and an imported backup gets new links.

- **New visitors** start with their own copy of the example trip, already planned. An example
  nobody changed is deleted after an hour.

## Settings

| Variable | Meaning | Default |
| --- | --- | --- |
| `DMPROJECT_HOSTED` | `1` turns hosted mode on | off |
| `DMPROJECT_TRIP_TTL_HOURS` | Hours a trip is kept after its last change (up to 168 with the store) | `24` |
| `DMPROJECT_PUBLIC_URL` | Address used in guest links, such as `https://carpool.example.com` | the request's address |
| `DMPROJECT_CONTACT_URL` | Contact link on the privacy page | none |
| `DMPROJECT_STORE_URL` | Address of the trip store | none: trips are lost on restart |
| `DMPROJECT_STORE_KEY` | Shared secret for the trip store | none |
| `DMPROJECT_MAX_TRIPS` | Most trips held on the server at once | `1000` |

Each trip holds up to 40 people. Uploads are limited to 1 MB. Calls to the free
OpenStreetMap services are limited to one per second for all visitors together, so a plan with
many routes takes several seconds.

## Setup

1. Create a long random secret, for example with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Deploy the trip store from `deploy/trip-store`:
   ```bash
   npx wrangler deploy
   npx wrangler secret put STORE_KEY    # paste the secret
   ```
   Note the `workers.dev` address it prints.
3. In Render, choose **New > Blueprint** and pick this repository. Fill in the four values it
   asks for: the public address, the contact link, the trip store address and the secret.
4. In the Render service, open **Settings > Custom Domains** and add the subdomain. Render
   shows the DNS record to create. In Cloudflare, create it as "DNS only".

## Deploys

A commit on `main` goes live by itself once its tests pass: the `deploy` job in
`.github/workflows/ci.yml` calls Render's deploy hook. For this, copy the address under
**Settings > Deploy Hook** in the Render service and save it in the GitHub repository as an
Actions secret named `RENDER_DEPLOY_HOOK_URL`. Without the secret, the job deploys nothing.

`autoDeploy` stays off in `render.yaml`, because Render's own switch would need its GitHub
app on the repository.
