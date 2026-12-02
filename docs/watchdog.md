# Watchdog

Maestro sends alerts about the servers it watches, but no process can report its own host going down. The
watchdog is a small binary that runs on **another** host, checks targets and posts on Telegram when one stops
answering, again while it stays down, and when it comes back.

It has no dependencies (a static Go binary), keeps its state in memory and needs only outbound access to the
targets and to `api.telegram.org`.

## Watching each other

With the alerting service and NATS on one host and the API on another (docs/deployment.md), run a watchdog on
each, so that losing either host is reported from the other:

| Watchdog on | Targets | Reports |
|-------------|---------|---------|
| the NATS host | `Maestro=https://maestro.example.com/api/health`, `web-1=heartbeat:web-1` | the API (and every process whose report it reads) and the API host's own agent going quiet |
| the API host | `alerts=http://nats-host:8021/health`, `nats=nats:` | the alerting service (its own `/health`, answered without Postgres) and the NATS server |

The alerting service also sends "no signal" for a server whose heartbeat stops; the watchdog says the same
without depending on Postgres or ClickHouse.

## What counts as down

A target is healthy when it answers any 2xx within `WATCHDOG_TIMEOUT`. Anything else is a failure:
timeout, refused connection, unknown host, TLS error or a non-2xx status. The alert goes out after
`WATCHDOG_FAILURES` failures in a row, so a single slow answer does not page anyone.

Point it at the Maestro `/health` endpoint (through the proxy: `https://maestro.example.com/api/health`).
That endpoint answers 503 when a consumer or the alert evaluator stopped working or Redis or ClickHouse is
unreachable, and the watchdog repeats what failed:

```
🔴 Vigia: Maestro não responde (HTTP 503 (clickhouse: down, alert-evaluator: stale))
```

Any other service with a health URL can be a target too.

## NATS targets

Two kinds of target go through NATS instead of HTTP (ADR-015):

- `name=nats:` is healthy when the NATS server answers and JetStream works (the watchdog reads the heartbeat
  stream's info).
- `name=heartbeat:<server>` is healthy when that server's last heartbeat in `MAESTRO_HEARTBEAT` is younger than
  `WATCHDOG_HEARTBEAT_MAX_AGE`. The age is measured from the time NATS stored it, so the agent's clock does not
  matter. A server whose agent stopped and a server that is down look the same here; pair it with an HTTP target
  on that server when the difference matters.

The watchdog connects as `maestro-watchdog`, a NATS user that may only read the last heartbeats (docs/nats.md).
A failure says why: `NATS unreachable: connection refused`, `no heartbeat`, `last heartbeat 6 min ago`.

## Build

```bash
cd agent
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "-s -w" -o maestro-watchdog ./cmd/watchdog
```

## Configure

All settings come from the environment, usually an `EnvironmentFile` (start from
[`watchdog.env.example`](../agent/configs/watchdog.env.example)):

| Variable | Default | Meaning |
|----------|---------|---------|
| `WATCHDOG_TARGETS` | required | `name=target` pairs separated by commas; a target is an `http(s)://` URL, `nats:` or `heartbeat:<server>` |
| `TELEGRAM_BOT_TOKEN` | required | Bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | required | Chat that receives the messages |
| `WATCHDOG_INTERVAL` | `1m` | Time between polls (Go duration) |
| `WATCHDOG_TIMEOUT` | `10s` | Per request |
| `WATCHDOG_FAILURES` | `3` | Failures in a row before alerting |
| `WATCHDOG_REMIND` | `1h` | Repeat the alert while down; `0` never repeats |
| `WATCHDOG_LANGUAGE` | `pt-BR` | `pt-BR` or `en` |
| `WATCHDOG_ANNOUNCE` | `true` | Post a message on start, which also proves the token and chat work |
| `WATCHDOG_NATS_URL` | required by NATS targets | `tls://nats-host:4222` |
| `WATCHDOG_NATS_CA_FILE` | empty (no TLS) | The CA that signed the NATS server's certificate |
| `WATCHDOG_NATS_NKEY_FILE` | `$CREDENTIALS_DIRECTORY/nats.nk` | Seed of `maestro-watchdog` |
| `WATCHDOG_NATS_USER` | `maestro-watchdog` | NATS user, for the reply inbox prefix |
| `WATCHDOG_HEARTBEAT_MAX_AGE` | `3m` | A heartbeat older than this counts as missing |

The file holds the bot token: make it readable by root only (`chmod 600`).

## Run

With systemd, using [`maestro-watchdog.service`](../agent/configs/maestro-watchdog.service):

```bash
install -m 755 maestro-watchdog /usr/local/bin/maestro-watchdog
install -m 600 watchdog.env /etc/maestro/watchdog.env
cp maestro-watchdog.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now maestro-watchdog
journalctl -u maestro-watchdog -f
```

The unit runs as a dynamic unprivileged user, which cannot read a seed owned by root. For NATS targets, keep
the seed at `/etc/maestro/nats-watchdog.nk` (root, `0600`) and uncomment `LoadCredential=` in the unit:
systemd hands it to the service as `$CREDENTIALS_DIRECTORY/nats.nk`, where the watchdog looks by default. A message that Telegram did not accept is retried on the next
poll, and the error is logged without the token.
