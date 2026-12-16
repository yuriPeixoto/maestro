# 🎼 Maestro

[![CI](https://github.com/yuriPeixoto/maestro/actions/workflows/ci.yml/badge.svg)](https://github.com/yuriPeixoto/maestro/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yuriPeixoto/maestro?sort=semver)](https://github.com/yuriPeixoto/maestro/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Go 1.27](https://img.shields.io/badge/Go-1.27-00ADD8?logo=go&logoColor=white)
![Python 3.14](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)

[🇧🇷 Versão em português](./README.pt-BR.md)

Self-hosted observability for on-premise infrastructure. A lightweight Go agent collects metrics, logs and inventory
from each server and ships them through NATS JetStream (and, until 1.0.0, Redis Streams) into ClickHouse. An alerting
service that lives apart from the dashboard judges the rules and notifies Telegram, Slack, email or a webhook, and keeps
working when the database or the dashboard's host is down. ML that was measured before it was kept finds what is
unusual for each hour of the week and forecasts disk capacity. No cloud services are involved: telemetry never leaves
your infrastructure.

<!--
## Screenshots

Space reserved for dashboard screenshots (generated with the demo seeder).
![Dashboard](docs/images/dashboard.png)
-->

---

## Why Maestro

- **It does not lose data.** Messages are acknowledged only after they are written; the agent keeps unsent data in a
  disk queue; with the agent sending through two transports, each message is written once.
- **Alerts survive failures.** The alerting service runs on another host, judges from a cached configuration when
  Postgres is away, and two watchdogs watch each other's host.
- **Alerts explain themselves.** "CPU above what is usual for a Tuesday at 10 am", "no data since the server went
  silent": a sentence, not a score.
- **Measured, not decorative, ML.** An evaluation bench decides which detector and forecast stay
  ([ADR-010](docs/adrs/010-ml-measured.md)); Prophet, Isolation Forest and River were removed after losing to simpler methods.
- **Decisions are written down.** Every architectural choice has an [ADR](docs/adrs/).

---

## Architecture

```mermaid
flowchart LR
    subgraph host["Monitored server"]
        agent["maestro-agent (Go)<br/>metrics · logs · inventory · DB pools<br/>disk queue · command channel"]
    end

    agent -- "NKey per server, TLS" --> nats[("NATS JetStream")]
    agent -. "until 1.0.0" .-> redis[("Redis Streams")]

    subgraph ingest["maestro-ingest"]
        pull["Durable pull consumers"]
    end
    subgraph worker["maestro-worker"]
        rc["Redis consumers (until 1.0.0)"]
        ml["ML jobs (low-priority child process)<br/>seasonal baseline · disk trend"]
    end
    subgraph alerts["maestro-alerts"]
        evaluator["Evaluator, outbox, retries<br/>cached configuration"]
    end

    nats --> pull
    redis -.-> rc
    pull --> ch[("ClickHouse<br/>telemetry · history")]
    rc --> ch
    pull --> pg[("Postgres<br/>accounts · rules · state · audit")]
    ml <--> ch
    evaluator <--> ch
    evaluator <--> pg
    nats -- "heartbeats" --> evaluator
    evaluator --> channels["Telegram · Slack · Email · Webhook"]

    subgraph apihost["maestro-api (FastAPI)"]
        rest["REST API + JWT, roles"]
    end
    rest <--> ch
    rest <--> pg
    ui["React dashboard"] --> rest

    wd["maestro-watchdog<br/>(one per host)"] --> channels
```

- **Transport.** The agent publishes each message with one id to NATS JetStream, Redis Streams or both
  (`transport: nats | redis | both`). On NATS, each server has its own NKey and may publish only on its own subjects
  ([ADR-015](docs/adrs/015-nats-transport.md)); unsent messages wait in a disk queue. Redis leaves at 1.0.0.
- **Storage.** ClickHouse keeps telemetry with per-table TTLs and an hourly rollup for two years. Postgres keeps
  everything that is edited: accounts, roles, the audit log, servers and groups, rules, channels, silences,
  maintenance windows and alert state ([ADR-011](docs/adrs/011-postgres-config-state.md)).
- **Four processes.** The API only serves HTTP. `maestro-ingest` runs the NATS consumers and writes each message once
  (ids claimed in Postgres in the same transaction as the insert). `maestro-worker` runs the Redis consumers and the
  scheduled jobs, with ML in a niced child process. `maestro-alerts` judges the rules; it is meant to run on the NATS
  host, so alerts keep flowing when the dashboard's host goes down. `/health` reports on all of them.
- **Watchdogs.** A small Go binary on each host checks the other host over HTTP and through NATS (heartbeats, the
  NATS server itself) and notifies Telegram directly ([docs/watchdog.md](docs/watchdog.md)).

---

## Features

**Collection (Go agent)**
- CPU, memory, disk I/O, disk space, network and process metrics, with Prometheus-style names
- Log file tailing (e.g. `auth.log`, `ufw.log`, application logs)
- Inventory of installed runtimes and services (Python, Node.js, PHP, Nginx, Apache, OpenSSH and others) with versions
- Installed OS packages on Debian, for the vulnerability scan
- Opt-in connection pool monitoring for MySQL/MariaDB, PostgreSQL and ClickHouse
- Heartbeats, YAML config with environment overrides, graceful shutdown, disk queue for unsent data
- A command channel that answers "not allowed" to everything: the path for future, closed-list actions

**Alerting**
- Threshold rules and ML rules (fire while a metric is out of its normal range for the hour of the week)
- Rules and channels for every server, a group or one server; the most specific rule wins
  ([ADR-013](docs/adrs/013-rule-scopes-silences-maintenance.md))
- Silences with a reason and an end, and one-off or weekly maintenance windows
- An alert cycle with acknowledgement, reminders until acknowledged, honest "no data", one message per server and
  cycle, and retried deliveries ([ADR-014](docs/adrs/014-alert-cycle.md))
- Telegram (straight to the Bot API), Slack, email (SMTP) and webhook channels
- A separate alerting service with a cached configuration, refreshed by Postgres `LISTEN/NOTIFY`, that keeps judging
  while Postgres is away and writes the state back when it returns

**Machine learning**
- Anomaly detection against a seasonal baseline (what is normal for this server at this hour of the week), reported
  as episodes that say what was unusual and what normal would have been
- Capacity: disk trend since its last level shift ("disk full in N days"); CPU and memory as the daily peak against
  the limit
- An evaluation bench (`python -m app.ml.evaluation`) that measures detectors and forecasts on real data
- Deploy and event impact: before/after comparison of key metrics with a t-test

**Security signals**
- SSH failed logins and invalid users, top attackers and attacks by hour
- UFW firewall summary and top blocked ports
- Known vulnerabilities for detected runtimes and Debian packages, from [OSV.dev](https://osv.dev), compared with
  Debian's own version rules so backported fixes count

**Dashboard (React)**
- Server list and per-server charts with anomaly markers, threshold lines and deploy/event annotations
- Infrastructure (database pools), Security, Alerts, Logs (live tail) and Capacity Planning views
- Server labels shared by everyone and personal nicknames
- Accounts with roles (`viewer`, `operator`, `admin`), an append-only audit log written by database triggers,
  temporary passwords, forced password change and lockout ([ADR-012](docs/adrs/012-roles-and-audit-log.md))
- "What's new" notes per release; English and Portuguese (pt-BR) interface

---

## Tech stack

| Component | Technology |
|-----------|------------|
| Agent and watchdog | Go 1.27, single static binaries |
| API, ingest, worker, alerting | Python 3.14, FastAPI, Pydantic, nats-py, SQLAlchemy 2 + asyncpg, Alembic |
| ML | pandas, NumPy, SciPy (scikit-learn in the evaluation bench) |
| Storage | ClickHouse (telemetry and history), Postgres 16 (configuration and state) |
| Transport | NATS JetStream with TLS and NKeys; Redis Streams until 1.0.0 |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, TanStack Query, Zustand, Apache ECharts |
| CI | GitHub Actions: Go vet/build/test, pytest with Postgres, NATS permission check, frontend build + lint |

---

## Getting started (local development)

### Option A: Docker Compose

Requires Docker Engine with Compose v2 (or Docker Desktop).

```bash
git clone https://github.com/yuriPeixoto/maestro.git
cd maestro

docker compose up                   # Postgres, ClickHouse, NATS, Redis, API, ingest, worker, alerts, frontend
docker compose --profile demo up    # same, plus the demo data seeder
docker compose run --rm nats-check  # proves the NATS permissions (as CI does)
```

| Service | Address |
|---------|---------|
| Frontend | http://localhost:5173 |
| API | http://localhost:8000 |
| API docs (OpenAPI) | http://localhost:8000/docs |
| Postgres | localhost:15432 (user `maestro`, password `maestro-local-only`) |
| ClickHouse (HTTP) | http://localhost:18123 |
| ClickHouse (native TCP) | localhost:19100 |
| NATS | localhost:14222 (monitoring on http://localhost:18222) |
| Redis | localhost:16379 |

- ClickHouse migrations run on first startup; the `migrate` service applies the Postgres (Alembic) migrations, and
  `nats-keys` and `nats-streams` create the development keys, streams and consumers.
- Host ports are not the defaults, so the stack does not clash with services already on your machine. Override them
  with `POSTGRES_HOST_PORT`, `CLICKHOUSE_HTTP_HOST_PORT`, `CLICKHOUSE_TCP_HOST_PORT`, `NATS_HOST_PORT`,
  `NATS_MONITOR_HOST_PORT` or `REDIS_HOST_PORT` in your shell or in a `.env` file at the repository root.
- API tests that need Postgres run against `maestro_test` in this stack (`docker compose up -d postgres`, then
  `MAESTRO_TEST_DATABASE_URL=postgresql://maestro:maestro-local-only@localhost:15432/maestro_test`); without that
  variable they are skipped.
- After pulling a change to the NATS users, recreate the development volume (`docker compose down -v`); this also
  removes the local Postgres and ClickHouse data.

### Option B: manual setup

**Prerequisites:** Go 1.27, Python 3.14, [uv](https://docs.astral.sh/uv/), Node.js 20.19+, a ClickHouse server, a
Postgres 16+ server and a NATS 2.15+ server with JetStream (Redis Streams still works until 1.0.0).

```bash
# Agent and watchdog
cd agent
go build -ldflags "-X github.com/yuriPeixoto/maestro/agent/internal/heartbeat.Version=$(cat ../VERSION)" -o maestro-agent ./cmd/agent
go build -o maestro-watchdog ./cmd/watchdog

# API, ingest, worker and alerting service
cd api && uv sync --locked  # creates .venv from uv.lock
cp .env.example .env        # MAESTRO_JWT_SECRET and MAESTRO_DATABASE_URL are required
uv run alembic upgrade head # Postgres schema
uv run uvicorn app.main:app --reload
uv run python -m app.ingest         # NATS consumers
uv run python -m app.worker         # Redis consumers and scheduled jobs
uv run python -m app.alert_service  # alerting

# Frontend
cd frontend && npm install && npm run dev

# ClickHouse migrations (once)
for f in migrations/*.sql; do
  clickhouse-client --multiquery < "$f"
done
```

The agent reads `/etc/maestro/agent.yaml` by default (`-config` to change it); see
[`agent.yaml.example`](agent/configs/agent.yaml.example) and the [agent README](agent/README.md).

### Production

- [docs/deployment.md](docs/deployment.md): bare-metal install with systemd or supervisor, the alerting service,
  channels, `/health` and the failure drill.
- [docs/nats.md](docs/nats.md): the NATS server, keys, streams and the permission check.
- [docs/watchdog.md](docs/watchdog.md): the watchdogs, one per host.

---

## Project structure

```
agent/       Go agent (cmd/agent) and watchdog (cmd/watchdog)
api/         Python: REST API, ingest, worker, alerting service, ML
frontend/    React dashboard
migrations/  ClickHouse SQL migrations
deploy/      NATS configuration, units, streams, consumers and key scripts
scripts/     Development helpers and the failure drill
docs/        Roadmap, deployment guides, architecture decision records
```

---

## Roadmap

Where the project is going, by release, is in [docs/roadmap.md](docs/roadmap.md) and in the
[milestones](https://github.com/yuriPeixoto/maestro/milestones). In short:

- **0.4.0** NATS JetStream next to Redis, the separate alerting service and cross-host watchdogs (merged, being installed)
- **1.0.0** Redis removed, application logs that matter (daily files, multiline, journald), processes and services,
  release binaries
- **1.1.0** Cron job and Laravel scheduler tracking, log-pattern alerts that open tickets in
  [Aegis](https://github.com/yuriPeixoto/aegis)

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Security reports go through
[SECURITY.md](SECURITY.md), not public issues.

## License

[MIT](LICENSE) © 2026 Yuri Peixoto
