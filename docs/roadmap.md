# Maestro — Roadmap

> **Platform**: on-premise observability. Data never leaves the monitored infrastructure.
> **Architecture**: Go agent → NATS JetStream (Redis Streams until 1.0.0) → ingest → ClickHouse; configuration and
> state in Postgres; a separate alerting service; React dashboard.

The roadmap is organised by release. Each release has a
[milestone](https://github.com/yuriPeixoto/maestro/milestones) with its issues and pull requests; dates are not
promised. What shipped is in [CHANGELOG.md](../CHANGELOG.md).

---

## Shipped

| Release | Theme | Highlights |
|---------|-------|------------|
| 0.1.0 | Foundation | Hourly rollup and codecs in ClickHouse, a separate worker, ML measured and replaced by a seasonal baseline (ADR-010), versioning and "what's new" notes |
| 0.2.0 | Postgres and accounts | Accounts, roles (`viewer`, `operator`, `admin`), audit log by trigger, temporary passwords; alert rules, channels and state moved to Postgres (ADR-011, ADR-012) |
| 0.3.0 | Alert scopes and cycle | Global, group and server rules, silences, maintenance windows, server labels and nicknames (ADR-013); acknowledgement, reminders, "no data", grouped messages, retried deliveries (ADR-014) |
| 0.3.1 | Fixes | Adopted defaults keep the alert cycle, audit targets as they were, the worker signed as Maestro |

Before releases had numbers, the project went through five phases (data pipeline, dashboard and basic alerting, ML,
capacity planning, production hardening). Their issues are in the closed `Phase` milestones.

---

## 0.4.0 — NATS in parallel (merged, release pending installation)

Milestone: [0.4.0](https://github.com/yuriPeixoto/maestro/milestone/7)

| Area | What | PR |
|------|------|----|
| Transport | NATS JetStream with TLS, one NKey per server, permissions checked in CI (ADR-015) | #119 |
| Agent | `transport: redis \| nats \| both`, one id per message, disk queue, registration over NATS (machine authentication) | #120 |
| Ingest | `app.ingest` with durable pull consumers, once-only writes, heartbeats and process health off Redis | #121 |
| Alerting | `app.alert_service` on its own host with a cached configuration (`LISTEN/NOTIFY`), cross-host watchdogs, the agent's command channel (every command answered "not allowed") | #122 |
| Fixes | No "no data" for metrics that arrive just after a server returns; identical lines once | #123 |

---

## 1.0.0 — Redis out, install contract

Milestone: [1.0.0](https://github.com/yuriPeixoto/maestro/milestone/8). From this release on, installing Maestro is
Postgres, ClickHouse and NATS, and that stops changing.

| # | Title |
|---|-------|
| #124 | Agent: application logs that matter (daily files, multiline, level filter, journald) |
| #125 | Agent: top processes, periodic inventory and supervisor/systemd services |
| #126 | Remove Redis, upgrade gopsutil, release binaries with GoReleaser |

---

## 1.1.0 — Cron jobs and log alerts

Milestone: [1.1.0](https://github.com/yuriPeixoto/maestro/milestone/9)

| # | Title |
|---|-------|
| #78 | Cron job tracking: execution events, missed-run alerts, schedule discovery, Laravel scheduler (ADR-009) |
| #85 | Aegis integration: log-pattern alert rules and a ticket dispatcher |

---

## Backlog

Milestone: [Backlog](https://github.com/yuriPeixoto/maestro/milestone/10). Accepted, not tied to a release; picked up one
at a time, usually between releases.

| # | Title |
|---|-------|
| #127 | Dashboard: URL routing so alerts deep-link to a chart |
| #128 | Frontend tests: Vitest for components, Playwright smoke test |
| #91 | API: adopt Ruff |
| #129 | Frontend major upgrades: ESLint 10, TypeScript 7, Vite 8, Tailwind 4 |
| #130 | External checks: HTTP, TCP and certificate expiry |
| #131 | Maestro observes itself: pipeline metrics and a benchmark |
| #37 | API reference |
| #132 | ML: re-run the evaluation bench with 4 weeks and 3 servers |
| #29 | Orquestra integration: deploy events on the charts |
| #133 | Showcase: screenshots, static demo and articles |
| #134 | Redundant alerting: decide on a second evaluator with real data |
| #135 | Agent: Postgres internals (activity, autovacuum, bloat, top queries) |
| #136 | ClickHouse migrations: no fixed database name, applied-migrations table |
| #137 | Cost of Maestro queries on a shared ClickHouse |

---

## Later, if approved

- **Acting on cron jobs.** The command channel exists since 0.4.0 with an empty action list. Allowing actions (run now,
  pause) is a separate decision: a closed list, no free-form commands, with roles and the audit log.

## Out of scope

OpenTelemetry/OTLP ingestion, eBPF collectors, replacing ClickHouse, rewriting the consumers in Go, a Windows agent and
a worker pool in the agent. None of them solves a problem Maestro has today; they are revisited when one appears.
