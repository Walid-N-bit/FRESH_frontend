# FRESH Client Application

A self-contained client for running FRESH path-selection experiments on a single
laptop. It bundles a browser frontend, a local FastAPI backend, and a persistent
FRESH process that does the actual probing, heuristic decisions, and
application-data transmission. Each laptop runs its own client and writes to the
shared cloud backend independently.

```
browser UI (vanilla HTML/CSS/JS)
        │  HTTP /api/*
        ▼
local backend (FastAPI)  ──spawn/monitor──▶  FRESH process (persistent)
        │                                          │ probes, heuristic,
        │ cloud REST (auth, experiments,           │ path-bound transmission,
        ▼  results)                               ▼ typed measurement upload
                         cloud backend  ◀──────────┘
```

The FRESH process runs directly on the host OS (never inside Docker) so it can
bind sockets to specific network interfaces. Closing the browser does not stop
an experiment: the experiment lives in FRESH, not in the frontend.

## Requirements

- Python 3.10+
- Linux/macOS (path discovery uses `psutil`; socket binding works cross-platform)
- A reachable FRESH cloud backend (see `server_api.json`)

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Point cloud.base_url at your server (default http://127.0.0.1:9000)
# then start the client:
.venv/bin/python run_client.py
```

The UI is served at <http://localhost:8080> (port 8080 by default so it does not
collide with a cloud server on 8000). On first start, `config.json` is created
from `config.example.json` and a unique local client ID is generated and saved.

Sign in with a cloud account (or register one) from the UI. Experiments are
created and managed on the cloud server; the client mirrors them locally.

To stop the client, click **Stop client** in the UI, or press `Ctrl+C` in the
terminal. This stops FRESH and the backend, and ends any running experiment.

## Running the pieces separately

```bash
# Local backend only (serves the UI and starts FRESH unless auto_start=false)
.venv/bin/python -m uvicorn local_backend.main:app --host 127.0.0.1 --port 8080

# FRESH process only
.venv/bin/python -m fresh.main --config config.json --control-port 8100

# Mock cloud backend for offline development/testing
.venv/bin/python -m tools.mock_cloud --port 9000
```

## How the client talks to the cloud

The client follows `server_api.json`:

1. **User session** – `POST /users/register` and `POST /users/login` produce a
   bearer token used for experiment management (`/experiments/...`).
2. **Client registration** – when an experiment starts,
   `POST /clients/register` with the experiment UUID and the laptop name returns
   a server-assigned client UUID and a **client token** for the data plane.
3. **Path registration** – each local communication path is registered with
   `POST /paths` (identifier, interface, source address) and receives a server
   path UUID.
4. **Application data** – each payload is POSTed to `/data` with query
   parameters `update_id`, `transmission_id`, `path_identifier`, and
   `checksum_sha256` (the body is the raw payload).
5. **Measurements** – the client combines its observations with the server
   reception response into `MeasurementRecord`s and uploads them via
   `POST /measurements/batch`; probes go to `/measurements/probes/batch`.
6. **Results** – `GET /experiments/{id}/events` (typed arrays), `.../results`
   (counts and totals), and `.../export` feed the Results view and CSV/JSON
   export.

Credentials (user token and per-experiment client tokens) are stored in
`data/credentials.json` with owner-only permissions; they are never exposed to
the browser.

## Configuration

`config.json` (see `config.example.json`):

| Section | Purpose |
| --- | --- |
| `client` | Stable local identity (`id`, `name`) written on first start. |
| `cloud` | Cloud `base_url`, request timeout, upload batch size/interval, TLS verification. |
| `backend` | Local UI host/port (default 8080) and whether to open a browser. |
| `fresh` | FRESH control socket host/port, auto-start, startup/shutdown timeouts. |
| `paths` | Path discovery: auto-discovery, interface include/exclude, probe target/interval/timeout, manual paths. |
| `storage` | Data directory for SQLite databases and credentials (default `data/`). |
| `time` | Clock offset and uncertainty relative to the cloud (for delay analysis). |
| `experiment_defaults` | Defaults pre-filled in the experiment form. |

A manual path entry looks like:

```json
{ "path_id": "wifi", "name": "Wi-Fi", "source_ip": "192.168.1.10", "technology": "wifi" }
```

When a client interface is configured, its source address is used for both
probing and application-data transmission (path-specific socket binding).

### Two laptops

- Give each laptop its own `config.json` (IDs are generated automatically).
- Point both `cloud.base_url` values at the same cloud backend.
- Both laptops sign in (each may use its own account or share one).
- Set `paths.include_interfaces` / `exclude_interfaces` (or `manual` paths) so
  each laptop measures the paths it actually uses.

Every record carries the experiment UUID, client UUID, path UUID/identifier,
update UUID, and transmission UUID, so data from both laptops stays
distinguishable in the cloud database.

## FRESH heuristic

The implemented model (see `fresh/heuristic/fresh_heuristic.py` for the full
derivation) is:

- `s_i` = EWMA of binary probe success on path `i`
- `e_i` = EWMA of successful probe RTTs (failed probes lower `s_i`, never `e_i`)
- one-way delay mean `d_i = e_i / 2`, timely-delivery `q_i = 1 − exp(−T / d_i)`
- path delivery probability `p_i = s_i · q_i`
- DROP if the best `p_i` is below `drop_threshold`
- otherwise select the best path, then greedily add paths whose marginal gain
  `(1 − P(S)) · p_j` is at least `marginal_gain_threshold`
- SEND for one path, REPLICATE for two or more

**Modelling caveat:** RTT is *not* a measured one-way delay. The factor 1/2 and
the exponential delay assumption are explicit modelling choices; actual delivery
delay is evaluated separately from server reception timestamps. Clock offset
between client and server is recorded per update and in exported records,
because one-way delay across machines requires synchronisation.

Probe history keeps the latest `M` observations per path (default 30), including
failures, and the EWMA weight is `α` (default 0.3). Both are configurable per
experiment. Decisions are uploaded with `history_sizes`, `path_probabilities`,
`path_rtt_estimates`, and `candidate_gains`, so the heuristic can be audited
offline.

## Experimental data flow

1. FRESH generates an update (exact configured payload size, random bytes,
   generated once and reused for all replicas).
2. The heuristic selects zero or more paths using current measurements and the
   remaining deadline.
3. The payload is POSTed to `/data` over each selected path.
4. A `MeasurementRecord` (update + decision + transmission + reception) is
   written **only** when the payload has actually been handed to the transport.
   Failed hand-offs are recorded locally as transmission errors.
5. The server measures reception and returns timestamps; FRESH records them in
   the same measurement record.
6. Records go into a local SQLite outbox and are uploaded in batches until the
   server acknowledges them (the server deduplicates by record IDs, so retries
   are safe).

Temporary cloud outages never stop the experiment or lose events; the outbox
drains automatically when connectivity returns, including on the next start.

## Local API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/auth/register` \| `/api/auth/login` \| `/api/auth/logout` | Cloud session management. |
| `GET` | `/api/auth/me` | Current cloud user. |
| `GET` | `/api/status` | Client, user, cloud, FRESH, experiment, upload, path status. |
| `GET` | `/api/client` | Client configuration (never includes secrets). |
| `GET` | `/api/experiments` | Experiment history with configuration snapshots. |
| `POST` | `/api/experiments` | Create an experiment on the cloud and mirror it locally. |
| `POST` | `/api/experiments/{id}/start` \| `/stop` | Register client/paths, start the server experiment and FRESH (or stop both). |
| `DELETE` | `/api/experiments/{id}` | Remove local metadata only. |
| `GET` | `/api/experiments/{id}/results` | Results from cloud (fallback: local outbox). |
| `GET` | `/api/experiments/{id}/export?format=csv\|json` | Download results. |
| `GET` | `/api/monitoring` | Recent updates, decisions, transmissions, receptions, probes. |
| `GET` | `/api/paths` | Paths and current measurements (with server path IDs). |
| `POST` | `/api/paths/probe` \| `/discover` | Probe or rediscover paths. |
| `GET` | `/api/events/upload-status` | Outbox / upload status. |
| `POST` | `/api/system/shutdown` | Stop FRESH and the backend. |

## Project structure

```
frontend/            HTML, CSS, vanilla JS (auth, dashboard, experiments,
                     monitoring, paths, results)
local_backend/       FastAPI app, API routes, experiment store and cloud
                     orchestration, FRESH process manager, results services
fresh/               Persistent FRESH process: engine, control protocol,
                     networking, probing, heuristic, generation, transmission,
                     event logging and outbox
shared/              Schemas (including server_api mirror models), client
                     configuration, credentials, cloud client, utilities
tools/mock_cloud.py  Reference cloud backend for development/testing
server_api.json      OpenAPI description of the cloud server
tests/               Unit and integration tests
```

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Coverage includes the heuristic mathematics, EWMA and probe-history management,
DROP/SEND/REPLICATE decisions, N-path selection, exact payload sizes, UUID and
event buffering, typed batch uploads with count acknowledgements and retries,
path discovery, configuration and credential storage, the local backend API,
the cloud API (via the mock server), and end-to-end integration of the FRESH
engine against a real HTTP server.
