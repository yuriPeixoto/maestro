# Maestro — Claude Context

## What This Project Is

**On-premise observability and telemetry platform. NOT a cloud SaaS.**
Born from real on-premise infrastructure pain (no Datadog, no Sentry, no cloud), and maintained as an
open-source portfolio project. Data never leaves the monitored infrastructure.

Part of a small ecosystem of the author's open-source ops tools: **Orquestra** (deployments) and
**Aegis** (ticketing) — see #29 and #85 for the planned integrations.

## Architecture

```
maestro/
├── agent/      # Go 1.27 — collector binary (cmd/agent) and the external watchdog (cmd/watchdog)
├── api/        # Python 3.14 + FastAPI — ingestion, the alerting service, ML, REST API
├── frontend/   # React + Vite + Tailwind + ECharts + TanStack Query + Zustand
├── migrations/ # ClickHouse SQL migrations
└── docs/       # roadmap.md, deployment.md, adrs/
```

**Data flow:**
```
[Go Agent] ─┬→ Redis Streams  → [worker: Redis consumers] ─┐
            └→ NATS JetStream → [ingest: pull consumers] ──┴→ ClickHouse (each message once, app.dedup)
                     │                    └→ events → Postgres (agents, packages, DB connections)
                     └ MAESTRO_HEARTBEAT: last heartbeat per server, read by direct get (app.heartbeats)
                                    ↓
        [alerting service: evaluator, cached config] → Telegram / webhook / Slack / email
                                    ↓
              [worker: seasonal baseline, disk trend] → anomaly scores and episodes, forecasts

[API: HTTP only] ← dashboard
[Watchdogs, one per host] → the other host's /health, nats:, heartbeat:<server> → Telegram
[Agent] ← maestro.cmd.<server> (request/reply; no action allowed yet, every command answered "not allowed")
```

Four processes: `app.main` (API, HTTP only), `app.worker` (`python -m app.worker`: the Redis consumers and
scheduled jobs; run exactly one), `app.ingest` (`python -m app.ingest`: the NATS consumers; needs ClickHouse,
Postgres and NATS, not Redis, so it can run on the API host or the NATS host) and `app.alert_service`
(`python -m app.alert_service`: the alert evaluator, outbox and retries; needs ClickHouse, NATS and Postgres, keeps
going without Postgres; meant for the NATS host; run one).
`MAESTRO_TRANSPORT` (`redis`, `nats`, `both`, like the agent's) says which paths are read: the worker's Redis
consumers run unless it is `nats`, the ingest process unless it is `redis`. Each task runs under
`task_health.supervise`, which restarts it; the consumers and the evaluator beat after each good cycle. Each
process writes its task reports to `process_health` in Postgres every 15 s (`worker_health.py`) and the API's
`/health` (no login) answers 503 when an expected process's report is older than 45 s or a watched task is
down or stale. CPU-heavy ML (baseline refit, forecasts)
goes through `app.ml.pool.run_in_ml_process` to a single nice'd child process; functions sent there must be
module-level (picklable). Consumers ack a message only after it was written: Redis through `stream_reader.py`
(re-reads its pending list first), NATS through `jetstream_reader.py` (durable pull consumers, nak with a growing
delay on failure, no delivery limit). Before writing, a batch claims its message ids in `ingested_messages` inside
the Postgres transaction that stays open during the ClickHouse insert (`dedup.py`): with the agent on `both`, the
first path to claim an id writes it and the other drops it. Redis splits one message into an entry per metric or
line, so an id Redis itself claimed is still written there. Heartbeats: `heartbeats.source()` reads the Redis hash,
`MAESTRO_HEARTBEAT` or the newest of both; every reader gets the same JSON (`heartbeat.heartbeat_state`).

Alerting: rules, channels and alert state in Postgres through `alert_store.py`; events (`alert_events`) and
deliveries (`notification_log`) in ClickHouse. `alert_evaluator.py` runs in the alerting service behind a Postgres
advisory lock and changes a rule's state with a compare-and-set on `alert_state.version` before notifying, so an
alert fires once even with two evaluators. Its configuration (rules, channels, silences, maintenance occurrences,
groups, labels) is `alert_config.AlertConfig`, a snapshot with pure lookups, held by `alert_cache.AlertCache`:
reloaded when Postgres notifies `maestro_alert_config` (statement triggers from Alembic 0007 on those tables; a
new configuration table needs its trigger), after a reconnect and every 10 min, and written to a file with the
last alert state read. The state is read from Postgres every cycle (`alert_store.with_states`). When the lock
check fails (Postgres unreachable) the evaluator judges from the cache with `alert_memory.MemoryStates` (same
compare-and-set rules, in memory; failed deliveries held there) and, once Postgres answers, writes each changed
state back with `alert_store.restore_state` (compare-and-set against the version it read; a row at version 0 counts
as untouched; a row that moved wins). `alert_health.py` answers the service's own `GET /health`
(`MAESTRO_ALERTS_HEALTH_LISTEN`) without Postgres, for the watchdog on the API host. `rule_values.py` (`heartbeat_age_seconds` comes from `app.heartbeats`, the rest from ClickHouse).
Rules, channels and silences belong to a place (`global`, a group, a server; ADR-013): per metric and severity
the most specific rule wins (`rule_scope.py`, pure), channels add up, and `alert_state` is keyed by rule and
server. `default_rules.py` stores the five defaults once as global rules (from the `health_status` limits) and
turns 0.2.0's per-server copies into them. `alert_channels.py` and `alerts.py` keep the per-server routes;
`scoped_alerts.py` takes the place in the request. `silences.py`, `maintenance.py` (weekly windows written ahead
into `maintenance_occurrences`, an exclusion constraint refuses overlaps) and `quiet.py`: while quiet, the
evaluator records but does not send. The alert cycle (ADR-014): states are FIRING, NO_DATA (the metric stopped
arriving; not sent while the server has no heartbeat, nor in the 3 minutes after it returns if it began during
the outage, so a metric that arrives a minute late is never announced as missing; told after that with "since the
server went silent") or calm; `alert_state.notified_state` is what the channels
last heard, and the evaluator announces whenever it differs from the state and nothing is quiet (so a change held
back by a silence is told when it ends), writing it with a compare-and-set before queuing the line. A firing alert
repeats every `cooldown_minutes` until acknowledged (`open_alerts.py`, `alerts.acknowledge`). ML rules fire on an
anomaly episode open for 5+ minutes. `alert_outbox.py` sends one message per server and channel per cycle, saying identical lines once (the
log keeps one row per alert);
`notification_retries.py` retries failed deliveries (1 to 32 minutes, then gives up) and drops a retry whose
alerts changed since. Telegram goes straight to the Bot API (`MAESTRO_TELEGRAM_API_URL` is changed only by tests
and the drill). `notification_dispatcher.py` writes one `notification_log` row per delivery and alert.
Deleting a rule or channel sets `deleted_at`. Failure reasons never carry a URL or token; httpx logs at WARNING
for that reason.

Servers: `servers` (filled from the heartbeats by the alerting service), `server_groups`, a shared `label` (admins,
`servers.manage`, shown beside the hostname in notifications) and `server_nicknames` (per account, any role, not
audited). The hostname stays the identity; the dashboard names a server through `useServerName` (nickname,
label, hostname).

Access: roles `viewer` < `operator` < `admin`, one matrix in `app/permissions.py` (ADR-012). Every write route takes
`Depends(app.auth.require(Permission.X))`; `tests/test_roles.py` fails when a write route answers anything but 403
to a viewer, and checks each role on the sensitive routes. The only exceptions are named there
(`_PERSONAL_PREFERENCE_ROUTES`: a server nickname), each with its own test. Acknowledging an alert is
`alerts.acknowledge` (operators and admins) and is audited with `app.audit.record`. The role is read from the database per request.
Accounts are deactivated, never deleted. Audit: a trigger (`maestro_audit_row`) logs row changes on `users`,
`alert_rules`, `alert_channels`, `servers`, `server_groups`, `alert_silences` and `maintenance_windows`; `db.session(audit_action)` passes the caller (set by `get_current_user`
in a contextvar) and an action name to it through `SET LOCAL`; the worker signs as `audit.WORKER_ACTOR`
(`maestro-worker`, also used by the alerting service), which the trigger only takes from the API's database user. The screen describes each entry's
target from the entry's own row (`audit.target_as_it_was`). `app.audit.record()` writes events that change
no row. `audit_log` is append-only. A new audited table needs its trigger in the migration.

## Stack

| Component | Technology | Role |
|-----------|-----------|------|
| Agent | Go 1.27 | Collect metrics/logs/inventory; `internal/transport` sends to Redis Streams, NATS JetStream or both (`transport` in `agent.yaml`); NATS messages wait in a disk queue (`internal/diskqueue`) until acked; `transport/commands.go` answers `maestro.cmd.<server>` from a closed, empty action list |
| Watchdog | Go 1.27 | `cmd/watchdog`: HTTP targets and, through NATS as `maestro-watchdog`, `nats:` and `heartbeat:<server>` targets (`internal/watchdog`) |
| API | Python 3.14, FastAPI, nats-py | Consume streams, write ClickHouse, alerts, ML, REST API |
| Storage | ClickHouse | Telemetry (MergeTree, hourly rollup in `metrics_hourly`) and history (alert events, deliveries, anomaly episodes) |
| Config & state | Postgres 16, SQLAlchemy 2 async + asyncpg, Alembic | Accounts and roles, login lockout, audit log, servers and groups, alert rules, channels, alert state, silences and maintenance (ADR-011 to ADR-013); process health, ingested message ids, agent registry, package snapshots and DB connection lists (ADR-015) |
| Queue | Redis Streams, NATS JetStream | Decouple agent from storage — resilience buffer. Both in parallel from 0.4.0, NATS alone at 1.0.0 |
| Frontend | React + Vite + ECharts + TanStack Query + Zustand | Dashboard |

## Go Conventions

- Module path: `github.com/yuriPeixoto/maestro/agent`
- Go version: see `agent/go.mod`
- Batching: send events in batches (size OR timeout) to reduce connection overhead
- Binary must be self-contained — no runtime dependencies

## Python Conventions

- Virtual environment: `api/.venv/` (gitignored)
- Dependencies: `api/pyproject.toml`, locked in `api/uv.lock` (`uv sync --locked`; `uv lock` after editing
  the dependency list). PyJWT signs the tokens; `MAESTRO_JWT_SECRET` is required (32+ characters).
- Async FastAPI — all endpoints `async def`
- Pydantic models for all request/response contracts
- Postgres: tables in `app/models.py`, every change with an Alembic revision in `api/alembic/versions`
  (`uv run alembic revision --autogenerate -m ...`, then review it; `uv run alembic check` must report nothing).
  Access through `app.db.session()`; query modules return dicts or plain dataclasses, never ORM rows.
  The API never creates tables. Let the database enforce what it can (CHECK, foreign keys, partial unique
  indexes); triggers are created in the migration (`maestro_touch_updated_at` keeps `updated_at`).
- Tests that touch Postgres use the `postgres` fixture (`tests/conftest.py`) and need
  `MAESTRO_TEST_DATABASE_URL` (compose: `docker compose up -d postgres`, database `maestro_test`).

## Key Design Decisions (see docs/adrs/ for full context)

- **Go for agent**: performance + single binary deployment
- **Python for API**: data ecosystem (pandas, NumPy, SciPy); ML choices are measured with `app.ml.evaluation` (ADR-010)
- **ClickHouse over PostgreSQL** for telemetry: columnar OLAP, MergeTree, TTL
- **Redis Streams over Kafka**: lower infra overhead, sufficient throughput for on-premise
- **NATS JetStream replaces Redis** (ADR-015, from 0.4.0 in parallel, alone at 1.0.0): the subject carries the
  server's identity (`maestro.ingest.<server>.*`), one NKey per server, permissions checked in CI
  (`docker compose run --rm nats-check`). Heartbeats move to the `MAESTRO_HEARTBEAT` stream, worker health to Postgres.
  Streams and the ingest consumers are infrastructure (`deploy/nats/`); Maestro's own users are `maestro-worker`
  (the ingest consumers and the heartbeats), `maestro-api`, `maestro-alerts` and `maestro-watchdog` (the heartbeats
  only), each with its `_INBOX_<user>` prefix. Nobody may publish commands yet.
  The agent's collectors hand data to a `transport.Sink`; the Router gives each message one id (UUIDv7) for every
  backend, so `both` sends the same id twice (`Nats-Msg-Id` on NATS, `msg_id` on Redis). Envelope in `docs/nats.md`
- **On-premise first**: no external cloud dependencies

## Language Policy

- Code, docs, issues, PRs: English
- `README.pt-BR.md`: Portuguese (Brazil) translation of the README

## Workflow

```bash
git checkout main && git pull origin main
git checkout -b feature/<slug>

# Go
cd agent && go vet ./... && go test ./...

# Python
cd api && uv run --locked python -m pytest

# Frontend
cd frontend && npm run build && npm run lint

# Commit (conventional commits)
git commit -m "feat(scope): description"
```

CI (`.github/workflows/ci.yml`) runs the same checks on every PR and on `main`.

## Versioning

- One version for the whole project in `VERSION`. A release bumps it together with `api/pyproject.toml`,
  `frontend/package.json` (and `uv lock` / `npm install --package-lock-only`); `tests/test_release.py`
  fails when they differ.
- Every release adds an entry to `CHANGELOG.md` (technical, English) and, when the dashboard's users
  notice something, to `api/app/release_notes.json` (short lines, `pt-BR` and `en`, a `**lead-in**` allowed).
  The newest notes must be for the current version. A release with nothing for users gets no notes entry, and
  the "what's new" modal stays closed.
- The agent gets the version at build time: `-ldflags "-X .../internal/heartbeat.Version=$(cat ../VERSION)"`.
  The About screen marks an agent whose version differs from Maestro's as outdated.
- After the merge: tag `vX.Y.Z` and a GitHub release, only when the maintainer asks.

## Current State (updated 2026-11-09)

- Version 0.3.1 (0.3.0's install fixes: adopted defaults keep the alert cycle, audit targets as they were, the
  worker signed as Maestro). 0.3.0: rules, channels and silences by place, maintenance windows, server names, and the alert cycle:
  acknowledge, repeat, no data, grouped messages, retried deliveries). 0.2.0 moved accounts, roles, the audit log
  and alerting state to Postgres. Phases 1–4 shipped: data pipeline, dashboard, anomaly detection, capacity planning.
  The ML approach was measured and replaced in 2026-11 (ADR-010).
- Work is planned by release in GitHub milestones (`0.4.0`, `1.0.0`, `1.1.0`, `Backlog`) and in `docs/roadmap.md`;
  the old `Phase` milestones are closed. 1.0.0: #124 (logs), #125 (processes and services), #126 (Redis out,
  GoReleaser). 1.1.0: #78 (cron jobs), #85 (Aegis log-pattern alerts).
- No public demo and no deploy workflow: merging to `main` deploys nothing. Installations are updated by hand
  (`docs/deployment.md`).
- Installation-specific context, when there is any, lives in `CLAUDE.local.md` (not versioned).

## Known Gaps

- **Machine authentication only on NATS.** With `transport: nats` or `both` the agent registers through an
  `agent_registered` event on its own subject, authenticated by its server's NKey (ADR-015), which the ingest
  process writes to `agents`; #78 can use the same path (ADR-009). With `transport: redis` (the default until
  0.4.0) the agent still calls `/agents/register`, which requires a user JWT and answers 401 (best-effort,
  collection is unaffected), so such an agent is missing from the registry. The vulnerability scanner discovers
  servers through heartbeats for that reason.
- **One duplicate window remains.** A crash between the ClickHouse insert and the commit of its claim in
  `ingested_messages` writes that batch twice, as a crash between the write and the ack always did. Ids are kept a
  week (`dedup.RETENTION`): a message the agent's disk buffer holds back longer is written again.
- The worker reads the Redis streams until 1.0.0; the Redis hashes (heartbeats, packages, DB connections) are read
  next to their Postgres or NATS counterparts until then.
- #78 (cron tracking): an `exit_code`-only wrapper misses jobs that fail but exit 0 (e.g. PHP `die()`);
  also match fatal-error patterns in stdout (`Fatal error`, `Uncaught`, `PDOException`, `SQLSTATE`).
- Alerting only understands numeric-threshold/ML rules; log-pattern rules and an Aegis ticket
  dispatcher are needed for #85.
- Grouping covers one 30-second evaluation cycle: a burst spread over several cycles is several messages.
- **One alerting service, no redundancy yet.** With its host down no alert is judged (the watchdog on the other
  host reports it). Without Postgres there is no advisory lock, so a second service would send twice; a second
  evaluator with a lease and a NATS cluster are deferred. A service that never read the alert state (started with
  Postgres already down and no cache file) may repeat a message the channels already had; write-back logs it.
- While Postgres is away nobody can acknowledge, and a server seen for the first time is judged by global rules.
- The NATS host's loss stops ingestion for every server; the agents' disk buffers hold it until NATS returns.
- The 0.1.0 alert tables in ClickHouse (`alert_rules`, `alert_channels`) and Redis keys (`maestro:alert_state:*`,
  `maestro:default_rules_applied`) are no longer read; they stay until an installation has run 0.2.0 for a while.
- No URL routing in the frontend (view state lives in `useState`), so alerts cannot deep-link to a chart.
- The OS package scan only supports Debian; other distributions are skipped by the agent. A server with no
  package snapshot still gets a scan date and reads as "no known vulnerabilities".
- SSH screens depend on `auth.log`. A host that logs to journald only shows "no data" until the agent reads it.
- The agent reads inventory versions only at startup, and reports a stopped service and a client-only install
  alike as `inactive`, so the service list shows only `active` and `failed`.
- `/security/{id}/attack-by-hour` groups by UTC hour and the screen shows it as is.
- Dashboard incidents cover only the focus server.

## Skills

`/sprint <issue(s)>` and `/pr` come from the author's global Claude Code setup (not this repo).
They read this file, so project-specific rules belong here:

- PR checks must mirror CI: `go vet ./... && go test ./...` and building `cmd/agent` and `cmd/watchdog` (agent), `uv run --locked python -m pytest` (api),
  `npm run build && npm run lint` (frontend).
- Before architectural decisions, read the relevant ADR in `docs/adrs/`.
- PR titles, descriptions and commits in English.

## Key Docs

- `docs/roadmap.md` — roadmap by release, matching the GitHub milestones
- `CONTRIBUTING.md`, `SECURITY.md` — contribution rules and private vulnerability reports
- `docs/deployment.md` — bare-metal deployment (systemd), the alerting service, alert channels, `/health`, the failure drill (`scripts/drill/`)
- `docs/watchdog.md` — the watchdogs: HTTP and NATS targets, one per host watching the other
- `docs/nats.md` — the NATS server (ADR-015): install, keys, streams, permission check; files in `deploy/nats/`
- `docs/adrs/` — architecture decision records (001–007 and 009–015; 008 was an operations note and was removed; 010 supersedes 005)
