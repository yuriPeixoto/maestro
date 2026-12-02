# NATS: Maestro's transport

Maestro is moving its ingestion from Redis Streams to NATS JetStream (ADR-015). The agent publishes to it
with `transport: nats` or `both` (see [Agents](#agents)); the ingest process consumes it from 0.4.0 (see
[Maestro's consumers](#maestros-consumers)). This page installs the server and the credentials.

- One `nats-server` with JetStream, next to the alerting service (on a host other than the API's, so that
  alerts survive the loss of the API host).
- Clients connect over TLS on 4222. Monitoring listens on `127.0.0.1:8222`.
- Each monitored server has its own NKey. It may publish `maestro.ingest.<server>.>`, hear
  `maestro.cmd.<server>`, and answer the commands it receives. Nothing else.

Files in `deploy/nats/`:

| File | What it is |
|------|------------|
| `nats-server.conf.example` | Server configuration (TLS, JetStream limits, `include users.conf`) |
| `render-users.sh` | Writes `users.conf` from public keys: the operator, Maestro's users (`maestro-worker`, `maestro-api`, `maestro-alerts`, `maestro-watchdog`) and one user per server |
| `streams/*.json` | The four streams: `MAESTRO_METRICS`, `MAESTRO_LOGS`, `MAESTRO_EVENTS`, `MAESTRO_HEARTBEAT` |
| `consumers/*.json` | The ingest process's durable consumers, named `<STREAM>.<consumer>.json` |
| `create-streams.sh` | Creates the streams and consumers that do not exist yet (never edits one) |
| `check-permissions.sh` | Checks, from a monitored server, that its credential reaches only its own subjects and can answer, not send, commands |
| `check-maestro-users.sh` | Checks that Maestro's four users reach only what they need |
| `maestro-nats.service` | systemd unit, runs as the `maestro` user |

## Local development

```bash
docker compose up -d nats-streams        # nats-keys -> nats -> nats-streams
docker compose run --rm nats-check       # permission check: dev-a and dev-b (with a command answered), then Maestro's users
```

`nats-keys` generates NKeys into the `nats-dev` volume (operator `admin`, Maestro's `maestro-worker`,
`maestro-api`, `maestro-alerts` and `maestro-watchdog`, and the fake servers `dev-a`, `dev-b`). It keeps the seeds
a volume already has and adds the ones a newer version needs; restart the `nats` service afterwards
(`docker compose restart nats`) so it loads the new users file. The development server has the same accounts, permissions and streams as production, without TLS,
on host port `14222` (`NATS_HOST_PORT`). `docker compose down -v` drops the keys and the stored messages.

## Production

Requirements on the NATS host: a `maestro` system user, `/var/lib/maestro` owned by it, and a TLS certificate
for the host's address signed by your own CA (`/etc/maestro/tls/nats.crt` and `nats.key`, the key readable by
the `maestro` group). Every agent host needs the CA certificate, to verify the server.

### 1. Binaries

Download `nats-server` (and the `nats` CLI, for the operator) from the official releases and check them
against the release's `SHA256SUMS` before copying them to the host:

```bash
sha256sum -c --ignore-missing SHA256SUMS
install -m 755 nats-server /usr/local/bin/nats-server
install -m 755 nats /usr/local/bin/nats
```

An archive built or unpacked on Windows keeps mode 777: always install with an explicit mode, and extract with
`tar --no-same-permissions`.

### 2. Keys

One NKey per server, plus one for the operator. Generate them where `nk` is available (`go install
github.com/nats-io/nkeys/nk@latest`, or the `natsio/nats-box` image):

```bash
nk -gen user > admin.nk
nk -gen user > maestro-worker.nk  # the worker and ingest processes
nk -gen user > maestro-api.nk     # the API
nk -gen user > maestro-alerts.nk  # the alerting service
nk -gen user > maestro-watchdog.nk  # the watchdogs (same seed on each watching host)
nk -gen user > web-1.nk
nk -inkey web-1.nk -pubout        # the public key, for users.conf
```

The `.nk` file is the **seed**: it is the credential. Keep each one only on its own host (mode `0600`) and in
your password manager. Never commit one; `*.nk` is in `.gitignore`. The public keys are not secret.

### 3. Configuration

```bash
install -d -m 750 -o root -g maestro /etc/maestro/nats
install -d -m 750 -o maestro -g maestro /var/lib/maestro/nats
install -m 640 -o root -g maestro nats-server.conf /etc/maestro/nats/nats-server.conf
sh render-users.sh "$(nk -inkey admin.nk -pubout)"   "maestro-worker=$(nk -inkey maestro-worker.nk -pubout)" "maestro-api=$(nk -inkey maestro-api.nk -pubout)"   "maestro-alerts=$(nk -inkey maestro-alerts.nk -pubout)" "maestro-watchdog=$(nk -inkey maestro-watchdog.nk -pubout)"   "web-1=$(nk -inkey web-1.nk -pubout)" > users.conf
install -m 640 -o root -g maestro users.conf /etc/maestro/nats/users.conf
nats-server --config /etc/maestro/nats/nats-server.conf -t     # syntax check
```

The server name in `render-users.sh` is the server id its agent reports (its hostname), lowercase, with no dots.
`maestro-worker`, `maestro-api`, `maestro-alerts` and `maestro-watchdog` are Maestro's own users, not servers.
Set `max_file_store` below the disk's free space: it is the ceiling for the whole server, and the streams'
own limits (`max_bytes`) add up to less.

### 4. Service and streams

```bash
cp maestro-nats.service /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now maestro-nats
curl -s 'http://127.0.0.1:8222/healthz?js-enabled-only=true'
NATS_URL=tls://<nats-host>:4222 NATS_CA=/etc/maestro/tls/ca.crt NATS_NKEY=/root/admin.nk sh create-streams.sh streams consumers
```

Adding a server later: generate its key, render `users.conf` again with every server, install it and run
`systemctl reload maestro-nats` (connections stay up).

### 5. Checking a server's permissions

From the monitored server, with its own seed and the CA certificate:

```bash
NATS_URL=tls://<nats-host>:4222 NATS_CA=ca.crt sh check-permissions.sh web-1 web-1.nk web-2
```

Every line must read `ok`: publishing to its own subjects is allowed, the neighbour's subjects, its own command
subject and the JetStream API are refused with a permissions violation. On the NATS host, with the operator's seed
as a fourth argument, it also checks that the server can answer a command.

For Maestro's own users, from a host with both seeds:

```bash
NATS_URL=tls://<nats-host>:4222 NATS_CA=ca.crt sh check-maestro-users.sh   maestro-worker.nk maestro-api.nk maestro-alerts.nk maestro-watchdog.nk
```

Asking a consumer for a message, as the check does, may deliver one without acking it: it comes back after the
consumer's ack wait (one minute), and the ingest process does not write it twice.

## Agents

On each monitored server, with the seed and the CA certificate in place (`/etc/maestro/nats.nk`, mode `0600`, and
`/etc/maestro/nats-ca.crt`), set in `/etc/maestro/agent.yaml`:

```yaml
server_id: web-1          # the NKey user's name in users.conf
transport: both           # redis | nats | both
nats:
  url: tls://<nats-host>:4222
  nkey_file: /etc/maestro/nats.nk
  ca_file: /etc/maestro/nats-ca.crt
  buffer:
    dir: /var/lib/maestro/agent/buffer
    max_mb: 256
```

The agent connects with the inbox prefix `_INBOX_<server_id>`, the only inbox its credential may subscribe to,
and waits for JetStream's acknowledgement of every message. Metrics, logs and events are written to the buffer
directory first and deleted only once acknowledged, so a NATS outage or an agent restart delays them instead of
losing them; past `max_mb` the oldest go first. Heartbeats are not buffered. The agent starts even when NATS is
unreachable.

Messages are JSON envelopes, published with `Nats-Msg-Id` set to `id`:

```json
{"id": "<UUIDv7>", "server_id": "web-1", "type": "metrics", "sent_at": "...", "data": []}
```

| Subject | `type` | `data` |
|---------|--------|--------|
| `maestro.ingest.<server>.metrics` | `metrics` | a batch of metrics (up to 50, or 5 s) |
| `maestro.ingest.<server>.logs` | `logs` | `{"log_file", "lines": [{"timestamp", "line"}]}`, up to 500 lines or 512 KB |
| `maestro.ingest.<server>.heartbeat` | `heartbeat` | the heartbeat (version, watched logs, inventory) |
| `maestro.ingest.<server>.events` | `agent_registered`, `agent_deregistered` | hostname, OS, tags, agent version |
| `maestro.ingest.<server>.events` | `packages` | the OS package snapshot |
| `maestro.ingest.<server>.events` | `db_connections` | `{"db_type", "connections"}` |

With `transport: both` the Redis entries carry the same id in a `msg_id` field. The subject is the identity:
a consumer takes the server from the subject and drops a message whose `server_id` disagrees.

## Streams

| Stream | Subjects | Kept for | Size cap |
|--------|----------|----------|----------|
| `MAESTRO_METRICS` | `maestro.ingest.*.metrics` | 3 days | 4 GiB |
| `MAESTRO_LOGS` | `maestro.ingest.*.logs` | 3 days | 4 GiB |
| `MAESTRO_EVENTS` | `maestro.ingest.*.events` | 7 days | 512 MiB |
| `MAESTRO_HEARTBEAT` | `maestro.ingest.*.heartbeat` | last message per server | 64 MiB |

When a stream is full the oldest messages go first. Commands (`maestro.cmd.<server>`) are request/reply and are
never stored: a command for an agent that is offline is not run when it comes back.

## Maestro's consumers

The ingest process (`python -m app.ingest`, see [deployment](deployment.md)) reads three durable pull consumers,
connected as `maestro-worker` with the inbox prefix `_INBOX_maestro-worker`:

| Consumer | Stream | Into |
|----------|--------|------|
| `maestro-ingest-metrics` | `MAESTRO_METRICS` | ClickHouse `metrics` |
| `maestro-ingest-logs` | `MAESTRO_LOGS` | ClickHouse `logs` |
| `maestro-ingest-events` | `MAESTRO_EVENTS` | Postgres: `agents`, `server_packages`, `db_snapshots` |

Each takes every message in its stream from the start (`deliver_policy: all`), acks a batch only after it was
written, waits a minute for the ack and has no delivery limit: a batch that fails (ClickHouse down) is handed back
with a growing delay, up to a minute, until it is written. With several ingest processes each message goes to one
of them. Metrics and logs are written once even when the same message also arrives through Redis (the agent on
`both`) or is delivered again; events keep the newest by the time the agent sent them.

Heartbeats have no consumer. The worker reads each server's last one from `MAESTRO_HEARTBEAT` with a direct get
(as `maestro-worker`), and so do the API (as `maestro-api`) and the alerting service (as `maestro-alerts`), with
`MAESTRO_TRANSPORT` `nats` or `both`, and the watchdogs' `heartbeat:` targets (as `maestro-watchdog`).

The permissions in `users.conf`:

| User | May publish | May subscribe |
|------|-------------|---------------|
| `maestro-worker` | `$JS.API.CONSUMER.MSG.NEXT` and `$JS.ACK` of its three consumers; stream info and direct get of `MAESTRO_HEARTBEAT` | `_INBOX_maestro-worker.>` |
| `maestro-api` | stream info and direct get of `MAESTRO_HEARTBEAT` | `_INBOX_maestro-api.>` |
| `maestro-alerts` | stream info and direct get of `MAESTRO_HEARTBEAT` | `_INBOX_maestro-alerts.>` |
| `maestro-watchdog` | stream info and direct get of `MAESTRO_HEARTBEAT` | `_INBOX_maestro-watchdog.>` |

None of them publishes data or commands, lists or manages streams and consumers, or reads another stream. A consumer that has to
change is changed by the operator, with the `nats` CLI, as a stream is.

## Commands

Each agent listens on `maestro.cmd.<server>` for requests from Maestro (request/reply, never stored). It runs only
actions from a closed list in its code, never a command line, and the list is **empty**: every request is
answered `{"ok": false, "error": "not allowed", "id": ...}` and logged on the agent with the action, the id and who
asked. The body is `{"id": "...", "action": "...", "requested_by": "..."}`.

A server's credential hears only its own subject and answers through `allow_responses` (one reply, within a
minute); it cannot publish a command, not even to itself. None of Maestro's users may publish commands yet:
the user that will send them comes with the first allowed action, together with the roles and the audit entry
that decide who may ask for it.
