# SmartCity Pollution Monitoring — Django Ingestion Service

Django REST-style ingestion service for environmental readings from Raspberry Pi nodes. The service receives the enriched JSON emitted by `read_sensors.py`, validates an API key and readings, and writes raw events and typed time-series data to an **existing PostgreSQL 16 + TimescaleDB** database.

## Contents

1. [Architecture and data flow](#architecture-and-data-flow)
2. [Features](#features)
3. [Project layout](#project-layout)
4. [Prerequisites](#prerequisites)
5. [Database preparation](#database-preparation)
6. [Environment configuration](#environment-configuration)
7. [Authentication and API keys](#authentication-and-api-keys)
8. [Run with Docker Compose](#run-with-docker-compose)
9. [API reference](#api-reference)
10. [Raspberry Pi integration](#raspberry-pi-integration)
11. [Database mapping](#database-mapping)
12. [Tests and verification](#tests-and-verification)
13. [Operations, security, and troubleshooting](#operations-security-and-troubleshooting)
14. [Known limitations](#known-limitations)

## Architecture and data flow

```text
Raspberry Pi nodes (elb_1, elb_2, korca_1, korca_2)  — over Tailscale
    │  sensors (DHT11, BMP280, UV, rain, sound, SDS011)
    ▼
read_sensors.py
    ├── local CSV backup
    ├── SQLite offline queue and replay
    └── HTTP POST /api/v1/ingest/  (X-Api-Key)
                    │
                    ▼
               Django / Gunicorn
                ├── request validation
                ├── SHA-256 API-key matching and node scoping
                ├── transactional ingestion
                └── idempotency by event_id
                    │
                    ▼
             PostgreSQL 16 + TimescaleDB
                ├── smart_city_schema.ingest_events       (raw payload)
                ├── smart_city_schema.environmental_measurements (typed data)
                ├── cities / locations / gateways / nodes
                └── api_users
```

A successful request returns **HTTP 200** even when its event ID is a duplicate, to maintain compatibility with the Raspberry Pi sender and replay logic.

## Features

- Receives enriched JSON with UUID event IDs, timezone-aware timestamps, node metadata, location, measurements, raw sensor readings, and optional diagnostic/log information.
- Keeps unsupported sensor fields `null` rather than inventing readings.
- Validates measurement field names, numeric types, finite values, latitude/longitude and humidity ranges.
- Authenticates `X-Api-Key` against SHA-256 hashes in `smart_city_schema.api_users`; the authenticated `username` must equal the submitted `node_name`.
- Creates or updates city, location, gateway and node records, then inserts raw events and typed measurements atomically.
- Deduplicates retries using the event UUID; enforces the database's unique `(node_id, measured_at)` measurement rule.
- Serves an OpenAPI 3.1 JSON document and Swagger UI.
- Concurrent submissions of the same event (HTTP POST + MQTT relay, retries) are answered `duplicate`, never 503.
- `/health/ready/` checks the database **and** the schema (reports a missing `gateway_id` fix).
- Includes a Docker Compose service bound to the VM's Tailscale IP and opt-in database integration tests.

### Related repositories (deployed separately)

| Repository | Role |
|---|---|
| `smart-city-pollution-raspberrypi` | Sensor nodes: POST to this API, publish the same event over MQTT |
| `smartcity-pollution-ingestion` (this) | The only writer of `smart_city_schema` |
| `smartcity-web` | Dashboards, map, ML forecasts — reads the database, consumes MQTT |

Start order on the VM: database → **this service** → web app.

## Project layout

```text
smartcity-pollution-ingestion/
├── README.md
├── .env.example                 # runtime configuration template (Tailscale example IP)
├── Dockerfile
├── compose.yaml                 # API only; PostgreSQL runs on the VM
├── manage.py
├── requirements.txt
├── openapi.json                 # OpenAPI 3.1 contract
├── config/                      # settings.py, urls.py, wsgi.py
├── monitoring/
│   ├── models.py                # unmanaged models for existing tables
│   ├── views.py                 # endpoints, API-key verification, readiness
│   ├── services.py              # validation and transactional, idempotent writes
│   └── tests/                   # validation, endpoint, readiness/bridge, DB integration
└── sql/
    ├── original-db-schema.sql   # the schema as designed (has the gateway_id defect)
    ├── fix-gateway-id.sql       # ** run once on the existing VM database **
    ├── fresh-install.sql        # corrected schema for a NEW, empty database
    └── provision-api-user.sql   # example of registering a node API key
```

## Prerequisites

- Python **3.12** for local execution, or Docker Engine and the Docker Compose plugin for container execution.
- The supplied `requirements.txt` pins **Django 6.1.3** and specifies compatible dependency ranges for psycopg, python-dotenv, PyYAML and Gunicorn.
- A reachable **PostgreSQL 16** instance with **TimescaleDB** and the `smart_city_schema` tables installed.
- A PostgreSQL role with appropriate access to the schema and tables; a separate administrative role is needed for the schema repair.
- Network access from the Raspberry Pis to the API host/port, preferably through HTTPS or a secure private network.

## Database preparation

### Existing database (your VM) — apply `sql/fix-gateway-id.sql` once

`db-schema.sql` creates `idx_measurements_gateway_time` on
`environmental_measurements.gateway_id`, but the table has no such column. On
the VM that statement failed (`ERROR: column "gateway_id" does not exist`),
so the column, its **foreign key to `gateways`** and the index are missing —
and this service writes `gateway_id` on every insert, so ingestion fails until
the fix is applied.

The script adds the column, the foreign key (`ON DELETE SET NULL`) and the
index, back-fills `gateway_id` of existing rows from their ingest event, and
prints a verification line. It runs in one transaction, deletes nothing and is
safe to run twice. Run it as the schema owner, after a backup:

```bash
pg_dump -h <DB_HOST> -U <DB_ADMIN_USER> -d <DB_NAME> -n smart_city_schema -Fc -f smart_city_before_fix.dump
```

```bash
psql -h <DB_HOST> -U <DB_ADMIN_USER> -d <DB_NAME> -v ON_ERROR_STOP=1 -f sql/fix-gateway-id.sql
```

Expected last line: `1 | environmental_measurements_gateway_id_fkey | 1 | <n>`.
It was verified against a TimescaleDB built from the original schema exactly as
on the VM (including the failed index statement), applied twice, and checked
that an unknown `gateway_id` is rejected and deleting a gateway sets `NULL`.

### New, empty database

`sql/fresh-install.sql` contains a corrected schema for a new installation. Review and run it **only** for a fresh database:

```bash
psql -h <DB_HOST> -U <DB_ADMIN_USER> -d <DB_NAME> \
  -v ON_ERROR_STOP=1 -f sql/fresh-install.sql
```

**Do not** apply the fresh-install script blindly against your existing VM database. The service does not run `manage.py migrate` automatically, and unmanaged models do not create these tables.

## Environment configuration

From the repository root:

```bash
cp .env.example .env
```

Edit `.env`:

```dotenv
DJANGO_SECRET_KEY=replace-with-long-random-secret
DJANGO_DEBUG=false
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,100.64.12.34

DB_HOST=host.docker.internal
DB_PORT=5432
DB_NAME=smartcity
DB_USER=smartcity_api
DB_PASSWORD=replace-with-db-password
DB_SSLMODE=prefer

API_REQUIRE_HTTPS=false
API_MAX_BODY_BYTES=262144

API_BIND_ADDRESS=100.64.12.34
API_PORT=8000
INGEST_BRIDGE_USERNAMES=
```

`100.64.12.34` is an **example**: replace it everywhere with your VM's Tailscale
IP (`tailscale ip -4` on the VM).

| Setting | Description |
|---|---|
| `DJANGO_SECRET_KEY` | Random secret; must not use the code's development fallback in deployment |
| `DJANGO_DEBUG` | Keep `false` outside development |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hostnames/IPs accepted by Django |
| `DB_HOST`, `DB_PORT` | PostgreSQL host and port; `host.docker.internal` maps to the Linux host via Compose `host-gateway` |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD` | Existing database and application credentials |
| `DB_SSLMODE` | psycopg SSL mode (`prefer` by default); configure as required by your DB |
| `API_REQUIRE_HTTPS` | Reject non-secure Django requests when `true`; needs correct TLS/proxy integration |
| `API_MAX_BODY_BYTES` | Maximum request-body size (default 262144 bytes) |
| `API_BIND_ADDRESS`, `API_PORT` | Where Compose publishes the API. The VM's **Tailscale IP** keeps it inside the tailnet (Pis, web app); `0.0.0.0` = all interfaces |
| `INGEST_BRIDGE_USERNAMES` | Optional. API users allowed to post for **any** node (e.g. `mqtt-bridge` for the web app's MQTT relay). Empty = every key is scoped to its own node |

**Connectivity:** PostgreSQL on the VM must listen on an address accessible from the container, permit the application role in `pg_hba.conf`, and have the relevant firewall permissions. Do not expose database port 5432 publicly simply to make containers connect.

## Authentication and API keys

The endpoint uses the `X-Api-Key` request header. It hashes the supplied token with SHA-256 and compares that digest to the active hashes stored in `smart_city_schema.api_users.token_hash`. Create **one token per node** and set the database `username` equal to that node's `NODE_NAME`.

Generate a secure token and hash locally:

```bash
python3 - <<'PY'
import secrets, hashlib
key = secrets.token_urlsafe(32)
print('API_KEY:', key)
print('SHA256:', hashlib.sha256(key.encode()).hexdigest())
PY
```

Insert **only the digest** into PostgreSQL:

```sql
INSERT INTO smart_city_schema.api_users (username, full_name, token_hash, is_active)
VALUES ('elb_1', 'Elbasan Raspberry Pi 1', '<SHA256_HEX_DIGEST>', true);
```

Put the corresponding raw token in the `API_KEY` environment variable of **that** Raspberry Pi. Repeat for `elb_2`, `korca_1` and `korca_2` if those nodes are deployed. Never commit raw tokens to Git or include them in log output.

## Run with Docker Compose

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f api
```

The container runs Gunicorn on port `8000`; Compose publishes it on `API_BIND_ADDRESS:API_PORT` (your Tailscale IP).

Verify service process availability:

```bash
curl -i http://localhost:8000/health/
```

Expected HTTP 200 body:

```json
{"status":"ok"}
```

Readiness (database **and** schema):

```bash
curl -i http://localhost:8000/health/ready/
```

`200 {"status":"ok","database":"ok"}`, or `503` with the missing columns — e.g.
`"hint": "apply sql/fix-gateway-id.sql"`.

**Note:** `/health/` alone is a process/HTTP health check; it does **not** confirm PostgreSQL availability. Verify an authenticated ingestion request separately. In production, place the API behind a TLS reverse proxy and restrict network access as appropriate.

Local Python alternative:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py check
python manage.py runserver 127.0.0.1:8000
```

`runserver` is for development, not production.

## API reference

| Method | Endpoint | Purpose | Authentication |
|---|---|---|---|
| `GET` | `/health/` | HTTP liveness status | None |
| `GET` | `/health/ready/` | Database + schema readiness | None |
| `POST` | `/api/v1/ingest/` | Accept one Raspberry Pi event | `X-Api-Key` |
| `GET` | `/api/openapi.json` | OpenAPI 3.1 specification | None |
| `GET` | `/api/docs/` | Swagger UI | None |

Swagger UI uses CDN-hosted JavaScript and CSS; the OpenAPI JSON endpoint remains readable offline.

### Example ingestion request

This is a compact **valid-shape example**, not an exhaustive rendering of all measurements. The running Pi script generates the richer payload.

```bash
curl -i -X POST 'http://localhost:8000/api/v1/ingest/' \
  -H 'Content-Type: application/json' \
  -H 'X-Api-Key: <RAW_NODE_API_KEY>' \
  --data '{
    "event_id":"5d2584c2-3aa4-4e95-9434-b6c5f60fedab",
    "schema_version":"2.1",
    "source_type":"raspberry_pi_api",
    "event_time":"2026-11-23T12:00:00+01:00",
    "received_at":"2026-11-23T12:00:01+01:00",
    "node":{"node_name":"elb_1","node_external_id":"elb_1","microcontroller_model":"Raspberry Pi"},
    "location":{"city_name":"Elbasan","country_name":"Albania","location_name":"Pilot Site 1","latitude":41.1125,"longitude":20.0822},
    "measurements":{"temperature_c":23.4,"humidity_pct":55.2,"pressure_hpa":1013.2,"pm25_ug_m3":9.1,"pm10_ug_m3":16.8,"noise_db":null},
    "raw_sensor_data":{"example":"device readings and diagnostics"}
  }'
```

The request's `node.node_name` must match the API user's `username` or the service rejects it. When reusing the example, generate a **new UUID per new measurement** and a realistic event timestamp. Retain the *same* UUID and payload only when retrying an earlier event.

Typical successful body:

```json
{"event_id":"5d2584c2-3aa4-4e95-9434-b6c5f60fedab","status":"created","node_name":"elb_1","measurement_id":1}
```

Possible `status` values on HTTP 200 are `created`, `duplicate`, and `measurement_already_exists`. If an existing `event_id` is submitted with a different payload, the server rejects it.

### HTTP responses

| Status | Meaning |
|---|---|
| `200` | New event accepted, duplicate event replayed, or measurement timestamp already exists |
| `400` | Invalid JSON |
| `401` | Invalid/missing API key |
| `403` | HTTPS required when that option is enabled |
| `405` | Incorrect HTTP method |
| `413` | Request body exceeds configured maximum |
| `422` | Invalid payload, measurement data, timestamp or node authorization |
| `503` | Database error/unavailable |

## Raspberry Pi integration

The client lives in the separate **`smart-city-pollution-raspberrypi`**
repository (`src/read_sensors.py`). On each Pi set in `.env`:

```dotenv
NODE_NAME=elb_1
API_URL=http://100.64.12.34:8000/api/v1/ingest/
API_KEY=<RAW_NODE_API_KEY>
CONN_CHECK_HOST=100.64.12.34
CONN_CHECK_PORT=8000
```

`NODE_NAME` must equal the `api_users.username` of that Pi's key. Over
Tailscale the traffic is encrypted end to end (WireGuard), so plain HTTP on
the tailnet address is acceptable; use HTTPS if the API is ever exposed
outside the tailnet.

Buffered events keep their event IDs, so replay is idempotent. The Pi
publishes the same event over MQTT a moment before the HTTP POST; if a relay
forwards it here as well, this service answers `duplicate` (also when both
arrive concurrently).

### Optional: MQTT relay from the web app

The web app can forward MQTT readings here (useful for a node that only
speaks MQTT). It uses one key for all nodes, so register it and allow it
explicitly:

```sql
INSERT INTO smart_city_schema.api_users (username, full_name, token_hash, is_active)
VALUES ('mqtt-bridge', 'Web app MQTT relay', '<SHA256_HEX_DIGEST>', true);
```

```dotenv
INGEST_BRIDGE_USERNAMES=mqtt-bridge
```

Leave both unset if every Pi POSTs over HTTP (the default).

## Database mapping

| Table | API behavior |
|---|---|
| `api_users` | Reads active token hashes; updates `last_used_at` |
| `cities` | Upserts city metadata where provided |
| `locations` | Finds/creates or updates location metadata |
| `gateways` | Upserts gateway only when identified in payload |
| `nodes` | Upserts node identity, location association and metadata |
| `ingest_events` | Inserts event UUID, raw JSON, raw sensor snapshot, decoded JSON, timestamps and auth attribution |
| `environmental_measurements` | Inserts typed sensor values into the Timescale hypertable |
| `alert_rules`, `alerts`, `anomaly_events` | Models exist; ingestion does not generate alerts or anomaly records |

`environmental_measurements` has a composite primary key `(measured_at, id)` and a unique `(node_id, measured_at)` index. Ingestion uses raw SQL compatible with the schema. Do not use the Django measurement model's `.save()` or `.delete()` expecting a simple `id` primary key. The service stores original sensor snapshots, including diagnostic information, in `ingest_events` instead of fabricating columns for fields absent from the schema.

**Timestamp distinction:** `measured_at` is the sensor event time; request `received_at` is supplied by the Pi; database `ingested_at` is generated server-side. Legacy timestamps lacking an offset are interpreted in `Europe/Tirane`.

## Tests and verification

Run checks with Python 3.12 and installed dependencies:

```bash
python3.12 -m pip install -r requirements.txt
python3.12 manage.py check
python3.12 manage.py test monitoring.tests.test_validation monitoring.tests.test_endpoint monitoring.tests.test_readiness_bridge
```

An opt-in database integration test exists:

```bash
RUN_DB_INTEGRATION=1 python3.12 manage.py test \
  monitoring.tests.test_database_integration --keepdb
```

**Warning:** Run integration tests only with a dedicated, correctly initialized test database. Django's test runner may create a new test database lacking the external TimescaleDB schema; prepare an isolated test environment first. Do not target production for tests that create and delete records.

The integration tests cover: idempotent replay, four concurrent submissions of
the same event (one `created`, three `duplicate`, no errors), node scoping,
bridge users and storing `gateway_id`. They pass against a TimescaleDB built from
the original schema plus `sql/fix-gateway-id.sql`; this does not replace a
check on your own VM.

## Operations, security, and troubleshooting

**Logs and containers**

```bash
docker compose ps
docker compose logs --tail=100 api
docker compose restart api
docker compose down
```

**Common problems**

| Symptom | What to check |
|---|---|
| `400 DisallowedHost` | Add the incoming hostname/IP to `DJANGO_ALLOWED_HOSTS` |
| `401 Invalid API key` | Compare raw Pi token, DB SHA-256 digest and `is_active` |
| `422 API credential is not authorized for node` | DB `api_users.username` must match `node.node_name` exactly |
| `422 Invalid numeric value` | Replace missing/non-finite sensor readings with JSON `null` |
| `503 Database unavailable` | DB host/port, credentials, PostgreSQL listening address, `pg_hba.conf`, firewall, schema permissions |
| Database failure involving `gateway_id` | Apply `sql/fix-gateway-id.sql`; `/health/ready/` reports it |
| `/health/` succeeds but ingestion fails | Health check does not query PostgreSQL; test authenticated POST |
| Swagger UI not loading | External Swagger UI assets require CDN connectivity; use `/api/openapi.json` |
| Raspberry Pi queue keeps growing | API address/reachability, node token, response status, Pi logs and `.env` |

**Production hardening checklist**

- Use HTTPS termination, restrict inbound traffic, and configure Django's proxy security settings correctly before enabling `API_REQUIRE_HTTPS=true` behind a reverse proxy.
- Rotate node API keys; protect `.env` files and avoid committing raw tokens or DB passwords.
- Create least-privilege database accounts, and back up the existing PostgreSQL database and Pi SQLite buffers.
- Consider rate limiting, enhanced request logging/metrics and dedicated readiness checks before treating the deployment as production-ready.
- Restrict or protect API documentation endpoints if operational details should not be public.

## Known limitations

- No hardware packages were repinned because the original Raspberry Pi `requirements.txt` was not supplied.
- The provided Compose project runs **the API only**, connecting to PostgreSQL already hosted in your VM; it does not start a new PostgreSQL container.
- `api_users` does not carry an explicit node foreign key; authorization instead requires an exact match between the stored username and payload `node_name`.
- Only the `raspberry_pi_api` source type is accepted by this endpoint.
- With `INGEST_BRIDGE_USERNAMES` set, that key can submit for any node: protect it like an admin credential.
- Alert/anomaly generation, dashboard UI, sensor calibration and administrative CRUD are outside this implementation.
- A successful liveness check and syntactically valid project files are not evidence of a live end-to-end deployment.

---

**Reference files:** `openapi.json` is the machine-readable API contract; `sql/` contains database setup/repair scripts; `monitoring/services.py` is the definitive implementation of accepted fields and transactional ingestion behavior.
