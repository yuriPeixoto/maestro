"""The alerting service's own health endpoint, for a watchdog on another host.

`GET /health` on MAESTRO_ALERTS_HEALTH_LISTEN (host:port; empty turns it off). The API's /health
reads the service's report from Postgres, so it cannot tell the alerting host being down from
Postgres being down, and runs on the host whose loss this service exists to survive. This one
is answered by the service itself.

It answers 503 only when the service cannot alert: the evaluator is down or stale, or NATS (the
servers' heartbeats) is unreachable. Postgres being unreachable is reported (`postgres: down`)
but answers 200, because the evaluator keeps going on its cache. The body has the shape of the
API's /health (`dependencies`, `tasks`), which the watchdog repeats in its message.

A plain asyncio server: one request per connection, no keep-alive, nothing but GET /health.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, timezone

from app.task_health import STATE_OK, STATE_STARTING, TaskRegistry

logger = logging.getLogger(__name__)

DEPENDENCY_OK = "ok"
DEPENDENCY_DOWN = "down"
_PROBE_TIMEOUT_SECONDS = 3.0
_READ_TIMEOUT_SECONDS = 5.0
_MAX_REQUEST_BYTES = 8192


def parse_listen(value: str) -> tuple[str, int]:
    """"host:port" or ":port" (every address). Raises ValueError on anything else."""
    host, sep, port = value.strip().rpartition(":")
    if not sep or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"MAESTRO_ALERTS_HEALTH_LISTEN must be host:port, got {value!r}")
    return host.strip("[]") or "0.0.0.0", int(port)


async def _probe(check: Callable[[], Awaitable[object]]) -> str:
    try:
        await asyncio.wait_for(check(), timeout=_PROBE_TIMEOUT_SECONDS)
    except Exception:
        return DEPENDENCY_DOWN
    return DEPENDENCY_OK


async def report(
    registry: TaskRegistry, ping_nats: Callable[[], Awaitable[object]], postgres_reachable: Callable[[], bool | None],
) -> tuple[int, dict]:
    """The status code and the body of one answer."""
    nats = await _probe(ping_nats)
    reachable = postgres_reachable()
    dependencies = {"nats": nats}
    if reachable is not None:
        dependencies["postgres"] = DEPENDENCY_OK if reachable else DEPENDENCY_DOWN
    tasks = registry.reports()
    tasks_ok = all(t.state in (STATE_OK, STATE_STARTING) for t in tasks if t.watched)
    healthy = tasks_ok and nats == DEPENDENCY_OK
    body = {
        "status": "healthy" if healthy else "unhealthy",
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "dependencies": dependencies,
        "tasks": [asdict(t) for t in tasks],
    }
    return (200 if healthy else 503), body


def _response(status: int, body: dict | None) -> bytes:
    reasons = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}
    payload = json.dumps(body).encode() if body is not None else b""
    head = (
        f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    )
    return head.encode() + payload


async def serve(
    listen: str,
    registry: TaskRegistry,
    ping_nats: Callable[[], Awaitable[object]],
    postgres_reachable: Callable[[], bool | None],
) -> None:
    """Answer until cancelled."""
    host, port = parse_listen(listen)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=_READ_TIMEOUT_SECONDS)
            method, _, rest = head[:_MAX_REQUEST_BYTES].decode("latin-1").partition(" ")
            path = rest.partition(" ")[0].partition("?")[0]
            if path != "/health":
                writer.write(_response(404, None))
            elif method not in ("GET", "HEAD"):
                writer.write(_response(405, None))
            else:
                status, body = await report(registry, ping_nats, postgres_reachable)
                writer.write(_response(status, body if method == "GET" else None))
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, host, port, limit=_MAX_REQUEST_BYTES)
    logger.info("alert_health: answering GET /health on %s:%d", host, port)
    async with server:
        await server.serve_forever()
