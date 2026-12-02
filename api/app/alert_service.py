"""Maestro alerting service: judges the alert rules and sends the notifications.

`python -m app.alert_service`. A process of its own so that it can run on another host than the
API's, next to NATS (ADR-015): alerts then survive the loss of the API host. It needs ClickHouse
(rule values, the alert history), NATS (the servers' last heartbeats) and Postgres (configuration
and alert state), but keeps judging when Postgres is unreachable: its configuration is a cache
kept current by LISTEN/NOTIFY (app.alert_cache), and the state goes to memory until Postgres
returns (app.alert_memory). It starts without Postgres too, from the cache file the last run
wrote. Run one: the evaluator holds a Postgres advisory lock, and without Postgres there is no
lock to hold.

It writes its task reports to `process_health` like the worker, for the API's /health.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from app import alert_evaluator, alert_health, audit, db, heartbeats, nats_client, worker_health
from app.alert_cache import AlertCache
from app.alert_evaluator import EVAL_INTERVAL_SECONDS, run_alert_evaluator
from app.clickhouse import ClickHouseReader, ClickHouseWriter, create_client
from app.config import settings
from app.logging_config import configure_logging
from app.task_health import TaskRegistry, supervise

logger = logging.getLogger(__name__)

PROCESS = worker_health.ALERTS_PROCESS
PROCESS_NAME = "maestro-alerts"

# Five evaluation cycles without a beat: the evaluator is stuck or every cycle fails.
_EVALUATOR_STALE_SECONDS = EVAL_INTERVAL_SECONDS * 5


async def _start_cache(cache: AlertCache) -> None:
    """Check the schema and read the configuration; without Postgres, use the last run's file."""
    try:
        await db.check_schema_is_current()
    except RuntimeError:
        raise  # the database answered: it is behind the code
    except Exception as exc:
        if not cache.load_file():
            raise RuntimeError(
                f"Postgres is unreachable ({exc}) and there is no alert cache to start from"
                f" ({settings.alerts_cache_file or 'MAESTRO_ALERTS_CACHE_FILE is empty'})"
            ) from exc
        logger.warning("alert_service: Postgres unreachable at start (%s); judging from the cache file", exc)
        return
    await cache.reload()


async def run_alert_service(stop: asyncio.Event) -> None:
    db.set_application_name(PROCESS_NAME)
    # Registering servers, storing the default rules and writing maintenance ahead are Maestro's
    # own changes, signed like the worker's in the audit log.
    audit.set_actor(audit.WORKER_ACTOR)
    db.check_database_url(settings.database_url)
    if settings.alerts_health_listen:
        alert_health.parse_listen(settings.alerts_health_listen)  # a typo fails at start, not later
    cache = AlertCache(settings.alerts_cache_file)
    await _start_cache(cache)
    ch_client = await create_client()
    reader = ClickHouseReader(ch_client)
    writer = ClickHouseWriter(ch_client)
    heartbeats.open_source(nats_client.ALERTS_USER, settings.nats_alerts_nkey_file, PROCESS_NAME)

    registry = TaskRegistry()
    registry.register("alert-evaluator", stale_after_seconds=_EVALUATOR_STALE_SECONDS)
    registry.register("config-listener")
    tasks = [
        asyncio.create_task(supervise(
            registry, "alert-evaluator",
            lambda: run_alert_evaluator(reader, writer, cache, registry.beater("alert-evaluator")),
        ), name="alert-evaluator"),
        asyncio.create_task(supervise(
            registry, "config-listener", lambda: cache.listen_forever(registry.beater("config-listener")),
        ), name="config-listener"),
        asyncio.create_task(worker_health.publish_forever(PROCESS, registry), name="health-publisher"),
    ]
    if settings.alerts_health_listen:
        tasks.append(asyncio.create_task(
            alert_health.serve(
                settings.alerts_health_listen, registry, heartbeats.ping_nats, alert_evaluator.postgres_reachable,
            ),
            name="health-endpoint",
        ))
    logger.info("alert_service: started")

    try:
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await worker_health.withdraw(PROCESS)
        await heartbeats.close_source()
        await ch_client.close()
        await db.dispose_engine()
        logger.info("alert_service: stopped")


async def _main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    await run_alert_service(stop)


def main() -> None:
    configure_logging()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main())


if __name__ == "__main__":
    main()
